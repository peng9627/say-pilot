"""MCP WebSocket 的本地 ASGI 传输入口。"""

from __future__ import annotations

from typing import Any

from mcp.server.websocket import websocket_server


class WebSocketMCPApp:
    """把 MCP SDK 的 WebSocket 会话接到现有 FastMCP 工具处理器。

    每个 WebSocket 连接拥有独立的 MCP 会话，但共享同一个服务实例与任务运行时。
    握手校验由外层 LoopbackASGIMiddleware 完成；这里只处理路径与 MCP 子协议。
    """

    def __init__(self, server: Any, *, path: str = "/mcp") -> None:
        self._server = getattr(server, "_mcp_server", server)
        self._path = path
        self._options = self._server.create_initialization_options()

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "lifespan":
            while True:
                message = await receive()
                if message.get("type") == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message.get("type") == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope.get("type") != "websocket":
            await send({
                "type": "http.response.start",
                "status": 404,
                "headers": [(b"content-type", b"text/plain; charset=utf-8")],
            })
            await send({"type": "http.response.body", "body": b"WebSocket only"})
            return
        if scope.get("path") != self._path:
            await send({
                "type": "websocket.close",
                "code": 1008,
                "reason": "未知 WebSocket 路径",
            })
            return
        if "mcp" not in scope.get("subprotocols", []):
            await send({
                "type": "websocket.close",
                "code": 1008,
                "reason": "WebSocket 必须请求 mcp 子协议",
            })
            return
        async with websocket_server(scope, receive, send) as (read_stream, write_stream):
            await self._server.run(
                read_stream,
                write_stream,
                self._options,
                stateless=False,
            )


__all__ = ["WebSocketMCPApp"]
