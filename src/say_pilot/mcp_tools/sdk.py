"""在这里适配 MCP SDK 的版本差异，并统一生成工具调用错误。"""

from __future__ import annotations

import json
from functools import wraps
from typing import Any

from mcp.types import CallToolResult, TextContent

from ..types import SayPilotError

try:
    from mcp.server.mcpserver import MCPServer, Image
    from mcp_types import ToolAnnotations
except ModuleNotFoundError:
    from mcp.server.fastmcp import FastMCP as _FastMCP
    from mcp.server.fastmcp import Image
    from mcp.types import ToolAnnotations as _ToolAnnotations

    class _ToolCallResult(list):
        """兼容旧测试与宿主的内容列表，同时保留 MCP 序列语义。"""

        is_error = False

        @property
        def content(self):
            return self

    class ToolAnnotations(_ToolAnnotations):
        def __init__(
            self,
            *,
            read_only_hint: bool | None = None,
            destructive_hint: bool | None = None,
            idempotent_hint: bool | None = None,
            open_world_hint: bool | None = None,
            **kwargs,
        ):
            super().__init__(
                readOnlyHint=read_only_hint,
                destructiveHint=destructive_hint,
                idempotentHint=idempotent_hint,
                openWorldHint=open_world_hint,
                **kwargs,
            )

        @property
        def read_only_hint(self):
            return self.readOnlyHint

        @property
        def destructive_hint(self):
            return self.destructiveHint

        @property
        def idempotent_hint(self):
            return self.idempotentHint

        @property
        def open_world_hint(self):
            return self.openWorldHint

    class MCPServer(_FastMCP):
        def __init__(self, *, name: str, title: str | None = None, instructions: str | None = None):
            del title
            super().__init__(name=name, instructions=instructions)

        async def call_tool(self, name: str, arguments: dict[str, Any]):
            result = await super().call_tool(name, arguments)
            if isinstance(result, list) and not isinstance(result, _ToolCallResult):
                return _ToolCallResult(result)
            if hasattr(result, "isError") and not hasattr(result, "is_error"):
                try:
                    setattr(
                        result.__class__,
                        "is_error",
                        property(lambda value: bool(value.isError)),
                    )
                except Exception:  # pragma: no cover - 仅兼容旧 MCP 对象
                    pass
            return result


def tool(app: MCPServer, **hints: bool):
    """保留工具的签名及说明，在图片或文本转换完成前统一捕获业务错误。"""
    def register(fn):
        @wraps(fn)
        def handle(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except SayPilotError as exc:
                return CallToolResult(
                    content=[TextContent(
                        type="text",
                        text=json.dumps(exc.to_dict(), ensure_ascii=False, indent=2),
                    )],
                    isError=True,
                )

        return app.tool(annotations=ToolAnnotations(**hints))(handle)

    return register


__all__ = ["Image", "MCPServer", "ToolAnnotations", "tool"]
