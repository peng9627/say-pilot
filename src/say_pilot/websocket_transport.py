"""MCP WebSocket 的本地 ASGI 传输入口。"""

from __future__ import annotations

import inspect
from collections.abc import Mapping
from typing import Any

import anyio

try:
    import mcp_types as types
except ModuleNotFoundError:
    from mcp import types

try:
    from mcp.shared._context_streams import create_context_streams
except ModuleNotFoundError:
    create_context_streams = anyio.create_memory_object_stream
from mcp.shared.message import SessionMessage

from .voice import session as voice_session


def _parse_jsonrpc_message(payload: str) -> Any:
    adapter = getattr(types, "jsonrpc_message_adapter", None)
    if adapter is not None:
        return adapter.validate_json(payload, by_name=False)
    return types.JSONRPCMessage.model_validate_json(payload)


class WebSocketMCPApp:
    """把 MCP SDK 的 WebSocket 会话接到现有服务实例。

    MCP 2.x 没有稳定的 WebSocket transport 模块，所以这里把 ASGI WebSocket
    帧转换为 SDK 使用的 ``SessionMessage`` 流。每个连接单独运行一个 server
    loop，但共享服务实例与任务运行时。
    """

    def __init__(self, server: Any, *, path: str = "/mcp") -> None:
        service = getattr(server, "_lowlevel_server", server)
        self._server = getattr(service, "_mcp_server", service)
        self._path = path
        self._options = self._server.create_initialization_options()
        self._install_thread_context_middleware()

    def _install_thread_context_middleware(self) -> None:
        middleware = getattr(self._server, "middleware", None)
        if not isinstance(middleware, list):
            return
        if any(getattr(item, "_say_pilot_thread_context", False) for item in middleware):
            return

        async def handle_request(context: Any, call_next: Any) -> Any:
            raw_meta = getattr(context, "meta", None)
            if hasattr(raw_meta, "model_dump"):
                raw_meta = raw_meta.model_dump(exclude_none=True, by_alias=True)
            meta = raw_meta if isinstance(raw_meta, Mapping) else None
            thread_id = voice_session.extract_thread_id(meta)
            context_token = voice_session.set_current_thread_id(thread_id)
            try:
                return await call_next(context)
            finally:
                voice_session.reset_current_thread_id(context_token)

        setattr(handle_request, "_say_pilot_thread_context", True)
        middleware.append(handle_request)

    async def _read_websocket(self, receive: Any, send_stream: Any) -> None:
        try:
            while True:
                message = await receive()
                message_type = message.get("type")
                if message_type == "websocket.disconnect":
                    return
                if message_type != "websocket.receive":
                    continue
                payload = message.get("text")
                if payload is None:
                    raw = message.get("bytes")
                    if raw is not None:
                        try:
                            payload = raw.decode("utf-8")
                        except UnicodeDecodeError as exc:
                            await send_stream.send(exc)
                            continue
                if payload is None:
                    continue
                try:
                    parsed = _parse_jsonrpc_message(payload)
                except Exception as exc:
                    await send_stream.send(exc)
                    continue
                await send_stream.send(SessionMessage(message=parsed))
        finally:
            await send_stream.aclose()

    @staticmethod
    async def _write_websocket(send: Any, receive_stream: Any) -> None:
        try:
            async for session_message in receive_stream:
                payload = session_message.message.model_dump_json(by_alias=True, exclude_unset=True)
                await send({"type": "websocket.send", "text": payload})
        except (anyio.ClosedResourceError, anyio.BrokenResourceError):
            return

    async def _run_websocket(self, receive: Any, send: Any) -> None:
        client_to_server_send, client_to_server_receive = create_context_streams[SessionMessage | Exception](1)
        server_to_client_send, server_to_client_receive = create_context_streams[SessionMessage](1)
        run_kwargs: dict[str, Any] = {}
        if "stateless" in inspect.signature(self._server.run).parameters:
            run_kwargs["stateless"] = False

        async with (
            client_to_server_send,
            client_to_server_receive,
            server_to_client_send,
            server_to_client_receive,
            anyio.create_task_group() as task_group,
        ):
            task_group.start_soon(self._read_websocket, receive, client_to_server_send)
            task_group.start_soon(self._write_websocket, send, server_to_client_receive)
            try:
                await self._server.run(
                    client_to_server_receive,
                    server_to_client_send,
                    self._options,
                    **run_kwargs,
                )
            finally:
                task_group.cancel_scope.cancel()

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
        connection = await receive()
        if connection.get("type") != "websocket.connect":
            await send({"type": "websocket.close", "code": 1002, "reason": "握手顺序无效"})
            return
        await send({"type": "websocket.accept", "subprotocol": "mcp"})
        await self._run_websocket(receive, send)


__all__ = ["WebSocketMCPApp"]
