"""显示器枚举与跨屏坐标换算。

多屏下有三套坐标系，混用是坐标偏位的头号原因：

1. **全局逻辑坐标**（CGEvent / CGWindowList 用的就是它）：单位是 point，
   原点在主屏左上角，**副屏 origin 可能是负数**（副屏放在主屏左侧或上方时）。
2. **显示器逻辑 bounds**：`CGDisplayBounds`，同样是逻辑坐标，直接就是坐标系 1 里的矩形。
3. **物理像素**：`CGDisplayModeGetPixelWidth`（screencapture／截图像素），
   等于 ``逻辑宽度 × 该屏的 backingScaleFactor``。

因此**每块屏的 scale 要各自算**：Retina 2.0 + 外接 1.0 混用时，用主屏 scale 去换算
副屏截图会差一倍。窗口截图（``screencapture -l``）的 scale 本来就是从像素宽度反推的，
天然正确；会出错的是"按屏幕区域截图"和"模型直接给的全局像素坐标"这两类输入，
这里提供统一的换算入口。

本模块不依赖任何私有 API：macOS 走 Quartz；其他平台（Windows 等）退回系统级
显示器枚举，只为保证「目标点是否落在某块真实屏幕上」这道安全校验可用——
Windows 上本来就没有 Quartz，硬依赖会让每一次坐标注入都被误判成「不在任何显示器上」。
"""

from __future__ import annotations

import ctypes
import json
import subprocess
import sys
import time
from dataclasses import astuple, dataclass

from .types import SayPilotError, ErrorCode, Point, Rect


@dataclass(frozen=True)
class Display:
    """一块显示器。"""

    display_id: int
    #: 逻辑坐标 bounds（全局坐标系里就是这块屏占据的矩形）
    bounds: Rect
    #: 物理像素尺寸
    pixel_width: int
    pixel_height: int
    #: 物理像素 / 逻辑点
    scale: float
    #: 是否主屏（全局坐标原点所在的屏）
    is_main: bool = False

    def to_dict(self) -> dict:
        return {
            "display_id": self.display_id,
            "bounds": self.bounds.to_dict(),
            "pixel_size": {"width": self.pixel_width, "height": self.pixel_height},
            "scale": round(self.scale, 4),
            "is_main": self.is_main,
        }

    def contains(self, p: Point) -> bool:
        return self.bounds.contains(p)


def _Quartz():
    try:
        import Quartz
    except ImportError as e:  # pragma: no cover - 环境问题
        raise SayPilotError(
            ErrorCode.INTERNAL, "缺少 pyobjc-framework-Quartz", "pip install pyobjc-framework-Quartz"
        ) from e
    return Quartz


def _has_quartz() -> bool:
    try:
        import Quartz  # noqa: F401
    except ImportError:
        return False
    return True


# ---------------------------------------------------------------------------
# 非 macOS 回退：Windows 的显示器枚举
# ---------------------------------------------------------------------------

#: ``GetSystemMetrics`` 的系统度量：屏幕大小与虚拟桌面（含负 origin 的副屏）。
_SM_CXSCREEN = 0
_SM_CYSCREEN = 1
_SM_XVIRTUALSCREEN = 76
_SM_YVIRTUALSCREEN = 77
_SM_CXVIRTUALSCREEN = 78
_SM_CYVIRTUALSCREEN = 79
_SM_CMONITORS = 80


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", ctypes.c_uint32),
    ]


_MONITORINFOF_PRIMARY = 1


def _windows_monitor_rects(user32) -> list[tuple[Rect, bool]]:
    """枚举每块物理显示器的桌面坐标矩形。

    ``GetSystemMetrics`` 只给出所有屏幕的并集，无法表达副屏之间的间隙，也
    无法告诉调用方每块屏各自的 bounds。``EnumDisplayMonitors`` 是能拿到逐屏
    布局的公开 API；进程声明 DPI 感知后，得到的 RECT 已是物理像素。
    """
    try:
        callback_type = ctypes.WINFUNCTYPE(
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(_RECT),
            ctypes.c_void_p,
        )
    except AttributeError:
        return []

    found: list[tuple[Rect, bool]] = []

    def collect(hmonitor, _hdc, _clip, _lparam):
        info = _MONITORINFO()
        info.cbSize = ctypes.sizeof(info)
        try:
            ok = user32.GetMonitorInfoW(
                ctypes.c_void_p(hmonitor), ctypes.byref(info)
            )
        except (AttributeError, OSError, ValueError, ctypes.ArgumentError):
            return 1
        if ok:
            area = info.rcMonitor
            found.append(
                (
                    Rect(
                        x=float(area.left),
                        y=float(area.top),
                        width=float(area.right - area.left),
                        height=float(area.bottom - area.top),
                    ),
                    bool(info.dwFlags & _MONITORINFOF_PRIMARY),
                )
            )
        return 1

    callback = callback_type(collect)
    try:
        user32.EnumDisplayMonitors(None, None, callback, 0)
    except (AttributeError, OSError, ctypes.ArgumentError):
        return []
    return found


def _displays_from_monitor_rects(
    monitors: list[tuple[Rect, bool]],
) -> list[Display]:
    """把逐屏 RECT 转成 Display；只接收物理像素，不再乘全局 DPI。"""
    valid = [
        (bounds, flag)
        for bounds, flag in monitors
        if bounds.width > 0 and bounds.height > 0
    ]
    if not valid:
        return []
    valid.sort(key=lambda item: (not item[1], item[0].y, item[0].x))
    has_main = any(flag for _, flag in valid)
    displays: list[Display] = []
    for index, (bounds, flag) in enumerate(valid, start=1):
        displays.append(
            Display(
                display_id=index,
                bounds=bounds,
                pixel_width=int(round(bounds.width)),
                pixel_height=int(round(bounds.height)),
                scale=1.0,
                is_main=flag if has_main else index == 1,
            )
        )
    return displays


def _windows_displays() -> list[Display]:
    """用 user32 枚举显示器。

    主屏左上角为原点，放在主屏左边/上边的副屏 origin 为负。Windows 下鼠标
    注入、窗口矩形与截图都使用物理像素，所以 ``scale`` 恒为 1.0。必须先声明
    DPI 感知，否则 150% / 200% 机器上的系统度量会被虚拟化成逻辑值。
    """
    from .windows import _ensure_dpi_aware

    _ensure_dpi_aware()
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]

    # EnumDisplayMonitors 能逐块返回真实布局（含负 origin 与屏间空隙）。
    # 它拿到的已经是 DPI-aware 物理坐标，绝不能再乘一次缩放倍率。
    per_monitor = _windows_monitor_rects(user32)
    if per_monitor:
        displays = _displays_from_monitor_rects(per_monitor)
        if displays:
            return displays

    # 极老的系统或 API 调用失败时才退回并集度量。此时 GetSystemMetrics
    # 在已声明 DPI 感知的进程里同样返回物理像素，直接使用原值。
    vx = int(user32.GetSystemMetrics(_SM_XVIRTUALSCREEN))
    vy = int(user32.GetSystemMetrics(_SM_YVIRTUALSCREEN))
    vw = int(user32.GetSystemMetrics(_SM_CXVIRTUALSCREEN))
    vh = int(user32.GetSystemMetrics(_SM_CYVIRTUALSCREEN))

    if vw <= 0 or vh <= 0:
        raise SayPilotError(ErrorCode.INTERNAL, "枚举显示器失败（虚拟桌面尺寸异常）")

    # 第一块永远是「主屏」：Windows 主屏左上角恒为 (0,0)，其余屏按虚拟桌面框成一块。
    main_w = int(user32.GetSystemMetrics(_SM_CXSCREEN))
    main_h = int(user32.GetSystemMetrics(_SM_CYSCREEN))
    main = Display(
        display_id=1,
        bounds=Rect(x=0.0, y=0.0, width=float(main_w), height=float(main_h)),
        pixel_width=main_w,
        pixel_height=main_h,
        scale=1.0,
        is_main=True,
    )
    # 只有一块屏时就别再造一个「副屏」：虚拟桌面与主屏完全重合说明没有别的屏，
    # 硬造一块会让 describe_rect 永远报「跨屏」并给出混合 DPI 警告。
    if (vx, vy, vw, vh) == (0, 0, main_w, main_h):
        return [main]

    return [
        main,
        Display(
            display_id=0,
            bounds=Rect(x=float(vx), y=float(vy), width=float(vw), height=float(vh)),
            pixel_width=vw,
            pixel_height=vh,
            scale=1.0,
            is_main=False,
        ),
    ]


def list_displays() -> list[Display]:
    """枚举当前活跃的显示器，主屏排在最前。"""
    if not _has_quartz():
        return _fallback_displays()

    Q = _Quartz()
    err, ids, count = Q.CGGetActiveDisplayList(64, None, None)
    if err != 0 or count == 0:
        raise SayPilotError(ErrorCode.INTERNAL, f"枚举显示器失败（CGError={err}）")

    main_id = int(Q.CGMainDisplayID())
    out: list[Display] = []
    for did in ids[:count]:
        did = int(did)
        b = Q.CGDisplayBounds(did)
        lw, lh = float(b.size.width), float(b.size.height)
        mode = Q.CGDisplayCopyDisplayMode(did)
        pw = int(Q.CGDisplayModeGetPixelWidth(mode)) if mode else int(Q.CGDisplayPixelsWide(did))
        ph = int(Q.CGDisplayModeGetPixelHeight(mode)) if mode else int(Q.CGDisplayPixelsHigh(did))
        # scale 用像素宽 / 逻辑宽算，别用 NSScreen.backingScaleFactor：
        # 后者在多屏混用时按主屏取值，对副屏不一定正确。
        scale = pw / lw if lw > 0 else 1.0
        out.append(
            Display(
                display_id=did,
                bounds=Rect(x=float(b.origin.x), y=float(b.origin.y), width=lw, height=lh),
                pixel_width=pw,
                pixel_height=ph,
                scale=scale,
                is_main=did == main_id,
            )
        )
    out.sort(key=lambda d: not d.is_main)
    return out


_MACOS_DISPLAY_CACHE: tuple[float, list[Display]] | None = None


def _macos_plist_displays() -> list[Display]:
    """Quartz 不可导入时，从公开的 WindowServer plist 读取当前布局。

    这是能力回退而不是私有 API。plist 里只有当前用户的显示器几何和像素尺寸，
    不包含截图或输入权限，因此不能绕过系统安全设置。读取结果短暂缓存，避免
    每次坐标动作都启动一次 ``plutil``。
    """
    global _MACOS_DISPLAY_CACHE
    now = time.monotonic()
    if _MACOS_DISPLAY_CACHE is not None and now - _MACOS_DISPLAY_CACHE[0] < 2.0:
        return list(_MACOS_DISPLAY_CACHE[1])
    try:
        completed = subprocess.run(
            [
                "plutil", "-convert", "json", "-o", "-",
                "/Library/Preferences/com.apple.windowserver.plist",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=1.5,
        )
        payload = json.loads(completed.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, TypeError, ValueError) as exc:
        raise SayPilotError(
            ErrorCode.INTERNAL,
            "缺少 Quartz，且无法读取 macOS WindowServer 显示器布局",
            "安装 pyobjc-framework-Quartz，或确认当前用户能读取 WindowServer 配置",
        ) from exc

    sets = payload.get("DisplayAnyUserSets")
    if not isinstance(sets, list):
        raise SayPilotError(
            ErrorCode.INTERNAL,
            "macOS WindowServer 配置中没有显示器布局",
            "安装 pyobjc-framework-Quartz 后重试",
        )

    entries: list[dict] = []
    for candidate in sets:
        if not isinstance(candidate, list):
            continue
        current = [item for item in candidate if isinstance(item, dict) and item.get("Active", 1)]
        if current:
            entries = current
            break
    if not entries:
        raise SayPilotError(
            ErrorCode.INTERNAL,
            "macOS WindowServer 配置中没有活动显示器",
            "确认当前用户已登录图形桌面",
        )

    displays: list[Display] = []
    seen_ids: set[int] = set()
    for entry in entries:
        try:
            display_id = int(entry.get("DisplayID"))
            logical_width = float(entry.get("Width") or entry.get("UnmirroredWidth"))
            logical_height = float(entry.get("Height") or entry.get("UnmirroredHeight"))
            origin_x = float(entry.get("OriginX", entry.get("UnmirroredOriginX", 0)))
            origin_y = float(entry.get("OriginY", entry.get("UnmirroredOriginY", 0)))
        except (TypeError, ValueError):
            continue
        if display_id in seen_ids or logical_width <= 0 or logical_height <= 0:
            continue
        mode = entry.get("Mode") if isinstance(entry.get("Mode"), dict) else {}
        try:
            pixel_width = int(
                mode.get("kCGDisplayPixelsWide")
                or entry.get("UnmirroredLimitsWidth")
                or round(logical_width * float(entry.get("Resolution", 1) or 1))
            )
            pixel_height = int(
                mode.get("kCGDisplayPixelsHigh")
                or entry.get("UnmirroredLimitsHeight")
                or round(logical_height * float(entry.get("Resolution", 1) or 1))
            )
        except (TypeError, ValueError):
            continue
        if pixel_width <= 0 or pixel_height <= 0:
            continue
        seen_ids.add(display_id)
        displays.append(
            Display(
                display_id=display_id,
                bounds=Rect(origin_x, origin_y, logical_width, logical_height),
                pixel_width=pixel_width,
                pixel_height=pixel_height,
                scale=pixel_width / logical_width,
                is_main=origin_x == 0.0 and origin_y == 0.0,
            )
        )
    if not displays:
        raise SayPilotError(
            ErrorCode.INTERNAL,
            "无法从 macOS WindowServer 配置解析显示器几何",
            "安装 pyobjc-framework-Quartz 后重试",
        )
    if not any(display.is_main for display in displays):
        displays[0] = Display(
            display_id=displays[0].display_id,
            bounds=displays[0].bounds,
            pixel_width=displays[0].pixel_width,
            pixel_height=displays[0].pixel_height,
            scale=displays[0].scale,
            is_main=True,
        )
    displays.sort(key=lambda display: not display.is_main)
    _MACOS_DISPLAY_CACHE = (now, displays)
    return list(displays)


def _fallback_displays() -> list[Display]:
    """没有 Quartz 时的显示器枚举。"""
    if sys.platform == "win32":
        return _windows_displays()
    if sys.platform == "darwin":
        return _macos_plist_displays()
    raise SayPilotError(
        ErrorCode.INTERNAL,
        f"当前平台（{sys.platform}）没有可用的显示器枚举实现",
        "macOS 请安装 pyobjc-framework-Quartz；Windows 使用系统 API",
    )


def display_at(point: Point, displays: list[Display] | None = None) -> Display:
    """点所在的显示器。点落在所有屏之外时报 OUT_OF_BOUNDS。

    macOS 的多屏布局不保证连续：副屏可以斜挂在主屏上方，屏幕之间留有"空洞"，
    落在空洞里的点不会有任何屏幕接收，事件会被丢弃——这种情况必须显式报错。
    """
    ds = displays if displays is not None else list_displays()
    for d in ds:
        if d.contains(point):
            return d
    layout = "、".join(
        f"({d.bounds.x:.0f},{d.bounds.y:.0f}) {d.bounds.width:.0f}x{d.bounds.height:.0f}" for d in ds
    )
    raise SayPilotError(
        ErrorCode.OUT_OF_BOUNDS,
        f"点 ({point.x:.1f}, {point.y:.1f}) 不在任何显示器范围内",
        f"当前显示器布局：{layout}。注意副屏 origin 可能为负值",
    )


def scale_at(point: Point, displays: list[Display] | None = None) -> float:
    """点所在显示器的 scale。"""
    return display_at(point, displays).scale


def to_global_pixel(point: Point, displays: list[Display] | None = None) -> Point:
    """全局逻辑坐标 → 该屏的物理像素坐标。

    注意像素坐标是**屏内**的：外接屏拼在主屏左边时，逻辑 x 是负的，
    直接乘 scale 会得到负数，那不是合法的像素位置。
    """
    d = display_at(point, displays)
    return to_display_pixel(d, point)


def from_display_pixel(display: Display, px: float, py: float) -> Point:
    """某块屏的**屏内**像素坐标 → 全局逻辑坐标。

    模型看区域截图时给的是屏内像素，这一步负责还原。
    """
    if display.scale <= 0:
        raise SayPilotError(ErrorCode.INTERNAL, "显示器 scale 非法")
    return Point(
        x=display.bounds.x + px / display.scale,
        y=display.bounds.y + py / display.scale,
    )


def to_display_pixel(display: Display, point: Point) -> Point:
    """全局逻辑坐标 → 该屏的屏内像素坐标。"""
    return Point(
        x=(point.x - display.bounds.x) * display.scale,
        y=(point.y - display.bounds.y) * display.scale,
    )


def displays_for_rect(rect: Rect, displays: list[Display] | None = None) -> list[Display]:
    """与 ``rect`` 相交的所有显示器，按重合面积从大到小排序。

    窗口跨屏时不能只取「中心点所在那屏」：中心点可能落在两屏之间的空隙，
    也可能在副屏上而窗口大部分在主屏上。两者都会让后续的 scale 判断选错屏。
    """
    ds = displays if displays is not None else list_displays()
    scored: list[tuple[float, Display]] = []
    for d in ds:
        ox = max(0.0, min(rect.x + rect.width, d.bounds.x + d.bounds.width) - max(rect.x, d.bounds.x))
        oy = max(0.0, min(rect.y + rect.height, d.bounds.y + d.bounds.height) - max(rect.y, d.bounds.y))
        area = ox * oy
        if area > 0:
            scored.append((area, d))
    scored.sort(key=lambda t: t[0], reverse=True)
    return [d for _, d in scored]


def describe_rect(rect: Rect, displays: list[Display] | None = None) -> dict:
    """窗口矩形所在的显示环境，用于在视觉通道输出里说清楚 scale 从哪里来。

    这里只描述、不报错：窗口可能有一小部分超出屏幕（悬浮面板、阴影），
    那不是错，但调用方应该知道自己的坐标换算参照的是哪块屏。
    """
    ds = displays if displays is not None else list_displays()
    hits = displays_for_rect(rect, ds)
    info: dict = {
        "displays": [d.to_dict() for d in ds],
        "window_displays": [d.display_id for d in hits],
    }
    if not hits:
        info["warning"] = "窗口与任何显示器都不相交（可能已最小化或拖到屏幕外）"
        return info
    info["primary_display"] = hits[0].display_id
    info["scale"] = round(hits[0].scale, 4)
    scales = {round(d.scale, 4) for d in hits}
    if len(scales) > 1:
        # 跨屏 + 混合 DPI：单一 scale 永远错一半，必须显式提醒。
        info["warning"] = (
            f"窗口跨多块屏且 scale 不同（{sorted(scales)}），"
            "截图像素换算在跨屏边界处会产生误差；建议分窗口操作"
        )
    return info


def fit_rect(
    rect: Rect, displays: list[Display] | None = None, tolerance: float = 2.0
) -> tuple[bool, str, Display | None]:
    """``rect`` 是否**完整**落在某一块显示器内，返回 (是否完整, 说明, 那块屏)。

    为什么必须是「完整」而不是「相交」：窗口截图（``screencapture -l`` /
    ``CGWindowListCreateImage``）在窗口越出屏幕时只交出**屏内那部分**，但
    调用方会按窗口的完整逻辑宽反推 scale——于是整张图的坐标被系统性放缩错。
    实测把窗口拖到只有半边在屏幕上，得到的图与完整窗口的像素宽差一半，
    而 ``scale = 像素宽 / 逻辑宽`` 不会报任何错。

    ``tolerance`` 是给窗口阴影/圆角留的余量：越界 1~2pt 属于正常现象，
    严格相等会把每一个普通窗口都判成异常。

    显示器枚举不可用时返回 ``True``（第三项 ``None``）：那属于「本机缺这项
    能力」，不是「窗口几何异常」，把它当异常会让无 Quartz 的无头环境彻底不能截图。
    """
    try:
        ds = displays if displays is not None else list_displays()
    except SayPilotError as e:
        return True, f"无法枚举显示器，跳过几何校验：{e.message}", None
    if not ds:
        return True, "没有枚举到显示器，跳过几何校验", None

    for d in ds:
        b = d.bounds
        if (
            rect.x >= b.x - tolerance
            and rect.y >= b.y - tolerance
            and rect.x + rect.width <= b.x + b.width + tolerance
            and rect.y + rect.height <= b.y + b.height + tolerance
        ):
            return True, f"完整位于显示器 {d.display_id}", d

    layout = "、".join(
        f"({d.bounds.x:.0f},{d.bounds.y:.0f}) {d.bounds.width:.0f}x{d.bounds.height:.0f}"
        for d in ds
    )
    hits = displays_for_rect(rect, ds)
    if not hits:
        return False, f"窗口与任何显示器都不相交（显示器：{layout}）", None
    return (
        False,
        f"窗口只有一部分在显示器 {hits[0].display_id} 内（显示器：{layout}），"
        "截图会只包含屏内区域",
        hits[0],
    )


def describe(point: Point, displays: list[Display] | None = None) -> dict:
    """给调用方看的坐标环境说明，用于让模型理解该用哪套坐标。"""
    ds = displays if displays is not None else list_displays()
    try:
        d = display_at(point, ds)
        info: dict = {
            "display_id": d.display_id,
            "scale": round(d.scale, 4),
            "display_bounds": d.bounds.to_dict(),
            "pixel_in_display": dict(zip(("x", "y"), astuple(to_display_pixel(d, point)))),
        }
    except SayPilotError as e:
        info = {"error": str(e.code), "message": e.message}
    info["displays"] = [x.to_dict() for x in ds]
    info["coordinate_system"] = (
        "全局逻辑坐标：单位为 point，原点主屏左上角，副屏可能为负；"
        "CGEvent 注入与窗口 bounds 都用这套坐标"
    )
    return info
