"""桌面 MCP 工具注册。仅在构建 MCP 服务时加载 SDK。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from . import desktop, phone, tasks, voice
from .requests import configure_requests
from .sdk import MCPServer

if TYPE_CHECKING:
    from ..mcp_server import SayPilot


def register_tools(app: MCPServer, cu: SayPilot) -> None:
    """按 Hub 工具清单的顺序注册，各组共用本次服务唯一的 SayPilot 实例。"""
    desktop.register_windows(app, cu)
    tasks.register(app, cu)
    phone.register(app, cu)
    desktop.register_actions(app, cu)
    voice.register(app, cu)
    desktop.register_capture(app, cu)


__all__ = ["MCPServer", "configure_requests", "register_tools"]
