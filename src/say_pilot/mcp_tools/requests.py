"""把 tools/call 的会话上下文传给桌面工具，可选登记语音浮窗。"""

from __future__ import annotations

import atexit
from types import SimpleNamespace

from ..voice import session as voice_session
from .sdk import MCPServer


def configure_requests(app: MCPServer, *, enable_voice_widget: bool) -> None:
    middleware = None
    if enable_voice_widget:
        from ..voice.widget_host import VoiceWidgetHost, widget_activity_middleware

        host = VoiceWidgetHost(session_label=voice_session.session_label(), panel=True)
        atexit.register(host.stop)
        middleware = widget_activity_middleware(host)

    if hasattr(app, "middleware"):
        if middleware is not None:
            app.middleware.append(middleware)
        return

    # FastMCP 仅暴露底层请求处理器。在未开启浮窗时仍需隔离不同客户端的会话。
    from mcp.types import CallToolRequest

    handlers = getattr(getattr(app, "_mcp_server", None), "request_handlers", {})
    original_handler = handlers.get(CallToolRequest)
    if original_handler is None:
        return

    async def handle_tool_request(request):
        meta = getattr(request.params, "meta", None)
        if hasattr(meta, "model_dump"):
            meta = meta.model_dump(exclude_none=True, by_alias=True)
        if middleware is not None:
            context = SimpleNamespace(
                method="tools/call", params={"name": request.params.name}, meta=meta,
            )

            async def call_next(_context):
                return await original_handler(request)

            return await middleware(context, call_next)

        token = voice_session.set_current_thread_id(voice_session.extract_thread_id(meta))
        try:
            return await original_handler(request)
        finally:
            voice_session.reset_current_thread_id(token)

    handlers[CallToolRequest] = handle_tool_request
