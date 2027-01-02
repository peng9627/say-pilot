"""MCP 工具分组共用的注册、返回内容和旧版请求上下文契约。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mcp.types import CallToolRequest

from say_pilot import mcp_server
from say_pilot.mcp_tools import configure_requests
from say_pilot.types import ErrorCode, SayPilotError
from say_pilot.voice import session


@pytest.fixture
def service(monkeypatch):
    pilot = Mock()
    factory = Mock(return_value=pilot)
    monkeypatch.setattr(mcp_server, "SayPilot", factory)
    app = mcp_server.build_server()
    factory.assert_called_once()
    return app, pilot


def test_tool_signatures_survive_error_wrapper(service):
    app, _ = service
    tools = {t.name: t.model_dump(by_alias=True) for t in asyncio.run(app.list_tools())}
    for name, required in (
        ("begin_task", ["goal"]),
        ("phone_session_step", ["session_id", "action_id", "action"]),
        ("act", ["element_id", "action"]),
        ("voice_speak", ["text"]),
        ("screenshot", ["window_id"]),
    ):
        assert tools[name]["description"]
        assert tools[name]["inputSchema"]["required"] == required
    assert tools["act"]["inputSchema"]["properties"]["quiet"]["default"] is True
    assert tools["voice_listen"]["inputSchema"]["properties"]["execute"]["default"] is True


def test_all_tool_groups_preserve_structured_business_errors(service):
    app, pilot = service
    exc = SayPilotError(ErrorCode.UNRESOLVABLE, "不可用", "重试", {"step": 7})
    for name, method, arguments in (
        ("permissions", pilot.permissions, {}),
        ("list_windows", pilot.list_windows, {}),
        ("screenshot", pilot.screenshot, {"window_id": 1}),
        ("get_ui_tree", pilot.observe, {"window_id": 1}),
        ("phone_screenshot", pilot.phone.screenshot, {"device_serial": "test"}),
        ("voice_speak", pilot.voice_speak, {"text": "示例"}),
        ("begin_task", pilot.begin_task, {"goal": "示例"}),
    ):
        method.side_effect = exc
        result = asyncio.run(app.call_tool(name, arguments))
        assert result.is_error, name
        assert len(result.content) == 1
        assert json.loads(result.content[0].text) == exc.to_dict(), name
        method.assert_called_once()


def test_screenshot_tools_keep_original_metadata_private_and_intact(service, tmp_path):
    app, pilot = service
    path = tmp_path / "sample.png"
    path.write_bytes(b"png")
    for name, method, arguments, private in (
        ("screenshot", pilot.screenshot, {"window_id": 1}, {"path": str(path)}),
        ("get_ui_tree", pilot.observe, {"window_id": 1}, {"image_path": str(path)}),
        ("phone_screenshot", pilot.phone.screenshot, {"device_serial": "test"}, {"bytes": b"png"}),
    ):
        method.return_value = {"capture_id": "test", **private}
        result = asyncio.run(app.call_tool(name, arguments))
        assert not result.is_error, name
        assert [part.type for part in result.content] == ["image", "text"]
        assert json.loads(result.content[1].text) == {"capture_id": "test"}
        assert method.return_value == {"capture_id": "test", **private}


def test_legacy_request_restores_thread_after_error():
    async def dispatch(request):
        assert session.current_thread_id() == "inner"
        raise ValueError("request failed")

    handlers = {CallToolRequest: dispatch}
    app = SimpleNamespace(_mcp_server=SimpleNamespace(request_handlers=handlers))
    configure_requests(app, enable_voice_widget=False)
    request = SimpleNamespace(params=SimpleNamespace(meta={"threadId": "inner"}))

    async def check():
        token = session.set_current_thread_id("outer")
        try:
            with pytest.raises(ValueError, match="request failed"):
                await handlers[CallToolRequest](request)
            assert session.current_thread_id() == "outer"
        finally:
            session.reset_current_thread_id(token)

    asyncio.run(check())
