"""Windows UI Automation 变更订阅。

与 macOS 的 ``AXObserver`` 对应，Windows 用 UIA 的进程外事件回调等待界面
变化。PowerShell 桥接在独立进程中注册事件处理器并泵消息；这里负责把跨平台
通知名整理成 UIA 能订阅的属性 / 结构 / 焦点事件，并统一返回形状。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from typing import Any

from .. import platform as plat
from ..types import ErrorCode, SayPilotError

DEFAULT_TIMEOUT = 3.0

#: 默认订阅的 UIA 属性。刻意不含 ``ValuePatternIdentifiers.ValueProperty``：
#: 滚动、动画和逐字输入会连续触发它，导致「等到第一次变化」提前返回。
DEFAULT_PROPERTIES: tuple[str, ...] = (
    "AutomationElementIdentifiers.NameProperty",
    "AutomationElementIdentifiers.BoundingRectangleProperty",
    "AutomationElementIdentifiers.IsEnabledProperty",
    "AutomationElementIdentifiers.IsOffscreenProperty",
    "AutomationElementIdentifiers.ControlTypeProperty",
    "AutomationElementIdentifiers.HasKeyboardFocusProperty",
)

SUPPORTED_PROPERTIES: frozenset[str] = frozenset(
    DEFAULT_PROPERTIES
    + (
        "ValuePatternIdentifiers.ValueProperty",
        "TogglePatternIdentifiers.ToggleStateProperty",
        "RangeValuePatternIdentifiers.ValueProperty",
        "SelectionItemPatternIdentifiers.IsSelectedProperty",
        "ExpandCollapsePatternIdentifiers.ExpandCollapseStateProperty",
    )
)

EVENT_NOTIFICATIONS: tuple[str, ...] = (
    "UIAStructureChanged",
    "UIAFocusChanged",
)

NOTIFICATIONS: tuple[str, ...] = DEFAULT_PROPERTIES + EVENT_NOTIFICATIONS

#: 兼容跨平台调用方直接传 AX 通知名；含义映射到最接近的 UIA 事件。
_AX_ALIASES: dict[str, tuple[str, ...]] = {
    "AXTitleChanged": ("AutomationElementIdentifiers.NameProperty",),
    "AXWindowResized": ("AutomationElementIdentifiers.BoundingRectangleProperty",),
    "AXWindowMoved": ("AutomationElementIdentifiers.BoundingRectangleProperty",),
    "AXUIElementDestroyed": ("UIAStructureChanged",),
    "AXLayoutChanged": ("UIAStructureChanged",),
    "AXFocusedUIElementChanged": ("UIAFocusChanged",),
    "AXSelectedChildrenChanged": ("SelectionItemPatternIdentifiers.IsSelectedProperty",),
    "AXValueChanged": ("ValuePatternIdentifiers.ValueProperty",),
}

_EVENT_KINDS: frozenset[str] = frozenset(
    ("UIAPropertyChanged",) + EVENT_NOTIFICATIONS
)


def normalize_notifications(notifications: Iterable[str] | None = None) -> tuple[str, ...]:
    """把调用方通知名整理成桥接脚本能识别的 UIA 标识。

    支持三类输入：UIA 事件种类、官方 ``ProgrammaticName`` 属性名，以及 AX
    通知名别名。未知名称直接报错，避免静默注册 0 个处理器后假装在等。
    """
    raw = tuple(notifications) if notifications is not None else NOTIFICATIONS
    if not raw:
        raw = NOTIFICATIONS

    resolved: list[str] = []
    for item in raw:
        entry = ("%s" % item).strip()
        if not entry:
            continue
        if entry == "UIAPropertyChanged":
            targets: tuple[str, ...] = DEFAULT_PROPERTIES
        elif entry in _AX_ALIASES:
            targets = _AX_ALIASES[entry]
        elif entry in _EVENT_KINDS or entry in SUPPORTED_PROPERTIES:
            targets = (entry,)
        else:
            supported = sorted(_EVENT_KINDS | SUPPORTED_PROPERTIES)
            raise SayPilotError(
                ErrorCode.ACTION_UNSUPPORTED,
                f"Windows UIA 不支持订阅通知 {entry!r}",
                "可用 UIA 事件名、UIA 属性 ProgrammaticName 或 AX 通知名；"
                f"例如 {', '.join(supported[:4])}",
            )
        for value in targets:
            if value not in resolved:
                resolved.append(value)

    if not resolved:
        raise SayPilotError(
            ErrorCode.ACTION_UNSUPPORTED,
            "没有指定任何可订阅的 UIA 通知",
            "省略 notifications 使用默认集合，或传入 UIA 事件 / 属性名",
        )
    return tuple(resolved)


def wait_change(
    window_id: int,
    pid: int | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    notifications: Iterable[str] | None = None,
    abort_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """订阅目标窗口并等待一条界面变更，超时返回 ``timed_out=True``。

    UIA 事件处理器运行在 PowerShell 桥接进程内。桥接启动需要时间，所以 Python
    侧给子进程的硬超时在等待上限之外留出启动余量；用户可见的 ``timeout`` 只
    约束注册成功后的等待阶段。
    """
    plat.require_observer()
    from . import win as uia_win

    names = normalize_notifications(notifications)
    if abort_check is not None and abort_check():
        return {
            "pid": pid,
            "registered": 0,
            "timed_out": False,
            "count": 0,
            "changes": [],
            "aborted": True,
        }

    wait_ms = max(0, int(round(float(timeout) * 1000)))
    process_timeout = max(uia_win.DEFAULT_TIMEOUT, max(0.0, float(timeout)) + 8.0)
    data = uia_win._run(
        "wait_change",
        window_id,
        timeout=process_timeout,
        extra_env={
            "CU_UIA_WAIT_TIMEOUT_MS": str(wait_ms),
            "CU_UIA_WAIT_NOTIFICATIONS": json.dumps(list(names)),
        },
        abort_check=abort_check,
    )

    if data.get("aborted"):
        return {
            "pid": data.get("pid", pid),
            "registered": 0,
            "timed_out": False,
            "count": 0,
            "changes": [],
            "aborted": True,
        }

    registered = int(data.get("registered") or 0)
    if registered <= 0:
        raise SayPilotError(
            ErrorCode.ACTION_UNSUPPORTED,
            "没有成功订阅任何 UIA 通知",
            "该窗口可能已关闭或 UIA 未提供事件；改用 get_ui_tree 轮询",
        )

    changes = data.get("changes") or []
    if isinstance(changes, dict):
        changes = [changes]
    changes = [dict(change) for change in changes if isinstance(change, dict)]
    return {
        "pid": data.get("pid", pid),
        "registered": registered,
        "timed_out": bool(data.get("timed_out")) and not changes,
        "count": len(changes),
        "changes": changes,
    }


__all__ = [
    "DEFAULT_PROPERTIES",
    "DEFAULT_TIMEOUT",
    "EVENT_NOTIFICATIONS",
    "NOTIFICATIONS",
    "SUPPORTED_PROPERTIES",
    "normalize_notifications",
    "wait_change",
]
