"""MCP ``phone_*`` 工具的服务导出。

工具注册在 ``mcp_server.py``；证据校验、确认票据、回执和审计由
``PhoneService`` 统一完成，这里不保留任何布尔授权入口。
"""

from .service import PhoneService

__all__ = ["PhoneService"]
