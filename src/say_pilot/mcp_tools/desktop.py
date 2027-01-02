"""桌面窗口、观察、动作与截图工具。"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from .sdk import Image, MCPServer, tool

if TYPE_CHECKING:
    from ..mcp_server import SayPilot


def register_windows(app: MCPServer, cu: SayPilot) -> None:
    @tool(app, read_only_hint=True, idempotent_hint=True)
    def permissions() -> dict:
        """检查辅助功能与屏幕录制权限是否已授予。"""
        return cu.permissions()

    @tool(app, read_only_hint=True, idempotent_hint=True)
    def list_windows(include_offscreen: bool = False) -> list:
        """列出可操作的窗口（窗口 ID、进程、应用名、标题、逻辑坐标边界）。"""
        return cu.list_windows(include_offscreen)

    @tool(
        app,
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    )
    def open_target(target: str, app: str | None = None) -> dict:
        """打开应用、文件或 URL；app 可指定用于打开的应用（如 Google Chrome）。"""
        return cu.open_target(target, app)


def register_actions(app: MCPServer, cu: SayPilot) -> None:
    # 注解不是给模型看的（那靠 docstring），是给宿主的权限层看的：
    # 只读的观察类工具被自动放行，而 act / register_points 这类会改变界面
    # 或占用光标坐标空间的工具必须让宿主有机会拦下来问用户。
    # 只读工具同时标 idempotent：重读一百次界面也不会多按一个键。
    @tool(app, read_only_hint=True, idempotent_hint=True)
    def get_ui_tree(pid: int | None = None, window_id: int | None = None,
                    force_vision: bool = False,
                    max_dimension: int | None = None,
                    query: str | None = None,
                    max_nodes: int | None = None,
                    max_depth: int | None = None,
                    text_limit: int | None = None,
                    region: list[int] | None = None, strategy: str = "balanced",
                    for_action: bool = True, compact: bool = True, refresh: bool = False):
        """按窗口或 pid 观察界面。节点 tree 按缩进显示层级、ID 和 actions，编号最长有效 30 秒。

        优先传 query（如 保存、role=button label=保存），保留祖先。compact=false 取完整 roots 和坐标。
        refresh=true 强制重新读树。region=[x,y,width,height] 为窗口内逻辑坐标，左上角为原点。
        strategy=balanced 综合耗时、额外模型调用与输入量，speed 偏速度，economy 偏节省，tree 禁图。
        只阅读传 for_action=false。复杂界面可能直接返回图。颜色、画布或无节点时用 force_vision=true。
        max_dimension 默认 1280，0 为原图。按图定位用 register_points(pixel=true,capture_id=...)。
        """
        out = cu.observe(
            pid, window_id, force_vision=force_vision, max_dimension=max_dimension, query=query,
            max_nodes=max_nodes, max_depth=max_depth, text_limit=text_limit, region=region,
            strategy=strategy, for_action=for_action, compact=compact, refresh=refresh,
        )
        img = out.get("image_path") if isinstance(out, dict) else None
        if not img:
            return out
        # image_path 只是传输用的内部字段，不对外暴露：同时给出路径与图片二进制
        # 会让模型困惑该用哪个，也可能误导它去读本地文件。
        meta = {k: v for k, v in out.items() if k != "image_path"}
        return [Image(path=Path(img)), meta]

    # act / quick / act_sequence / voice_listen 都会真的投键鼠事件或触发动作，
    # 因而是 destructive；同一串点击重复两次跟一次不一样，所以不标 idempotent。
    @tool(
        app,
        read_only_hint=False, destructive_hint=True, idempotent_hint=False
    )
    def act(element_id: str, action: str, pid: int | None = None,
            window_id: int | None = None, value: str | None = None,
            allow_risky: bool = False, verify: bool = False,
            quiet: bool = True, task_id: str | None = None,
            action_id: str | None = None,
            confirmation_id: str | None = None) -> dict:
        """对元素执行动作。

        语义动作（走 AX，无系统输入事件，**不需要前台**）：
          press / set_value / focus / increment / decrement
        坐标注入（由前台应用接收，必须目标窗口在前台）：
          click / right_click / double_click / middle_click / triple_click /
          scroll / drag / type_text / key_press

        鼠标类动作（click / right_click / double_click / middle_click / triple_click /
        scroll / drag）对 e* 与 v* 都可直接用：对 e* 会先投影成坐标目标再注入。
        控件 AXPress 无响应（自绘 / 被遮挡）时改用它。
        triple_click 用于选中整段/整行（多用于文本框与列表）；
        middle_click 用于浏览器新标签页打开。两者只走坐标通道。

        quiet（默认 true）：不打扰用户。判据是「这次动作会不会改变当前前台窗口」：
          - 目标已是前台 → 不改变前台 → 放行（用户正在用那个窗口）
          - 目标在后台 + 需要系统事件流 → 拒绝，返回 NOT_QUIET_CAPABLE，不抢焦点
          - AX 语义动作 / activate / CDP → 与前台无关，永远放行
        包含降级链路：AX 的 press 失败会退化成 click（要前台），quiet 下同样拒绝，
        且错误消息保留原动作名 press。确实需要点击并愿意占用前台时才传 quiet=false。

        value 的约定：
          set_value / type_text → 文本
          key_press           → "cmd+shift+t"（修饰键可多个，不识别会报错）
          scroll              → "down" / "up" / "left" / "right" / "down:3"
          drag                → "x,y" 拖拽终点（**全局逻辑坐标**，与 list_windows 的 bounds 同系）

        type_text 的落点校验（Windows / UIA）：它注入的是全局键盘事件，落点是
        **当前焦点控件**而不是 element_id，所以「窗口在前台」不等于「文本会写进这个
        输入框」。执行前会先问一次 UIA 焦点是谁，不满足就拒绝，不会盲打：
          RISKY_BLOCKED    焦点在别的控件 / 不在本窗口内（传 quiet=false 也不放行）
          ACTION_UNSUPPORTED 焦点不是 Edit/Document，或控件只读
          UNRESOLVABLE     焦点完全查不出，且窗口内有多个可编辑控件（无法确定落点）
          PLATFORM_UNSUPPORTED UIA 通道不可用，无法校验
        遇到这些错误先对目标调用 act(action='focus') 显式置焦；能不按键就不要按键，
        直接用 set_value 走 ValuePattern 赋值更可靠。浏览器页面优先走 CDP。

        verify=True 时对坐标注入动作做前后截图 diff，结果放在 change 字段：
        changed=false 且 suspect=no_visible_change 说明点下去了但界面没动
        （元素失效、被遮挡或点偏），应重取树而不是直接重试。
        """
        return cu.act(
            element_id, action, pid=pid, window_id=window_id, value=value,
            allow_risky=allow_risky, verify=verify, quiet=quiet,
            task_id=task_id, action_id=action_id, confirmation_id=confirmation_id,
        )

    @tool(
        app,
        read_only_hint=False, destructive_hint=True, idempotent_hint=False
    )
    def quick(text: str, pid: int | None = None, window_id: int | None = None,
              allow_risky: bool = False, quiet: bool = True,
              verify: bool = False, task_id: str | None = None,
              action_id: str | None = None,
              confirmation_id: str | None = None) -> dict:
        """本地快命令：一句固定句式直接执行，**不调用任何模型**。

        适合「向下滚动三行」「按 cmd+f」「双击」「输入：你好」这类明确动作，
        省掉一次模型往返。命中时返回 matched=true 与执行结果；没命中返回
        matched=false，原样把 text 交给模型规划（不要换别的句式反复试）。

        支持（中英文）：scroll up/down [N]，上下/左右+滚动 [N 行]，下一页/上一页，
        滚到底/顶，click / double click / right click（在**当前指针处**），
        press <键和弦>（cmd+shift+t / ctrl+c / 回车 / 空格），type/write/输入 <文本>
        （多步任务句式不会命中），浏览器限定快捷键 find / go back / go forward /
        reload / new tab / close tab（只在已知浏览器里生效），通用 undo / copy /
        paste / cut / select all / zoom in / zoom out，以及 15 秒内「再来一次 /
        a little more」重复上一次滚动。

        不传 pid / window_id 时作用于当前前台窗口；点击类动作要求指针在该窗口内。
        执行走与 act 完全相同的安全检查：危险词拦截（RISKY_BLOCKED）、前台校验、
        坐标边界、Windows 键入落点校验与审计；allow_risky 默认 false。
        """
        return cu.quick(
            text, pid, window_id, allow_risky, quiet, verify,
            task_id=task_id, action_id=action_id, confirmation_id=confirmation_id,
        )

    @tool(
        app,
        read_only_hint=False, destructive_hint=True, idempotent_hint=False
    )
    def act_sequence(steps: list[dict], allow_risky: bool = False,
                     verify: bool = False, quiet: bool = True,
                     stop_on_error: bool = True,
                     observe_window_id: int | None = None,
                     observe_query: str | None = None,
                     task_id: str | None = None,
                     action_id: str | None = None,
                     confirmation_id: str | None = None,
                     check_steps: bool = False) -> dict:
        """一次调用顺序执行多步动作，每步仍走 act / quick 的完整校验。

        每步可用以下任一形式。精确定位仅支持 press/focus/set_value，标题与角色须唯一匹配。
          {"window_id":7,"role":"Button","label":"保存","action":"press"}
          {"element_id": "e3", "action": "press"}
          {"text": "向下滚动三行"}
        可选 pid / window_id。某步失败默认立即停止，后续步骤不执行，返回里
        executed / total / stopped_early 说明实际做到哪一步。
        传 observe_window_id 时，动作结束后附带一次 get_ui_tree（可用
        observe_query 收窄）作为新的界面快照，替代单独的「做一步、看一眼」往返。
        """
        return cu.act_sequence(
            steps, allow_risky, verify, quiet, stop_on_error,
            observe_window_id, observe_query, task_id, action_id, confirmation_id,
            check_steps,
        )


def register_capture(app: MCPServer, cu: SayPilot) -> None:
    # 截图只读且幂等，但 open_world_hint 保持开启：截图只能反映调用那一刻的
    # 屏幕内容，两次调用的结果不一定相同（界面可能在变）。
    @tool(
        app,
        read_only_hint=True, idempotent_hint=False, open_world_hint=True
    )
    def screenshot(window_id: int, fmt: str = "png", max_dimension: int | None = None):
        """截取单个窗口**并直接返回图像内容**，供多模态模型查看。

        返回顺序：[图片, 元数据]。元数据含窗口逻辑 bounds、像素尺寸、scale，
        模型据此把"图上看到的位置"换算成全局逻辑坐标后传给 register_points。

        max_dimension 限制截图长边像素（常用 1280 / 1600，0 = 原始像素）。
        scale 由输出图宽反推，降采样后按 pixel / scale 换算仍准确；
        若元数据里 max_dimension_applied=false，说明这条平台路径无法缩放，
        请按返回的 pixel_size 换算。

        fmt 只接受 png / jpeg / jpg / tiff。tiff 会被推断成 application/octet-stream，
        模型看不到图，仅适合本地留存。
        """
        meta = cu.screenshot(window_id, fmt, max_dimension)
        if isinstance(meta, dict) and "error" in meta:
            return meta
        public = {k: v for k, v in meta.items() if k != "path"}
        return [Image(path=Path(meta["path"])), public]

    # 等待本身不改变界面（act 已经改完了），但它观察的是外部世界，
    # 结果取决于应用是否真的发了通知，所以只标只读。
    @tool(
        app,
        read_only_hint=True, idempotent_hint=False, open_world_hint=True
    )
    def wait_change(pid: int | None = None, window_id: int | None = None,
                    timeout: float = 2.0, notifications: list[str] | None = None) -> dict:
        """等待界面变更后再继续，替代固定 sleep。

        在 act 之后、重新 get_ui_tree 之前调用。返回 changes 列表（通知名 +
        受影响元素句柄），timed_out=True 表示超时无变化——这通常说明操作没生效，
        或该应用不响应无障碍通知（Electron 类常见），此时应退化为直接重取树。
        """
        return cu.wait_change(pid, window_id, timeout, notifications)

    # 只登记坐标、不投事件：不是只读（它往 resolver 里写 v* 编号），
    # 但也不是破坏性的——坐标算小了只是换算错，不会点到别的东西。
    @tool(app, read_only_hint=False, destructive_hint=False)
    def register_points(window_id: int, points: list[dict], pixel: bool = False,
                        max_dimension: int | None = None, capture_id: str | None = None) -> dict:
        """登记模型看图得到的坐标，返回可 act 的 v* 编号。

        points 每项：{"x":,"y":,"role":"button|textfield|text|icon|...","label":,"width":,"height":}。
        pixel=True 表示 x/y 是按截图像素给的（原点图像左上），服务端换算成逻辑坐标。
        优先传原图 capture_id 直接换算，局部图必须传它。旧整窗图无编号时传相同 max_dimension。
        """
        return cu.register_points(window_id, points, pixel, max_dimension, capture_id)
