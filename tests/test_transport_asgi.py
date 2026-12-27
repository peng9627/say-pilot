from __future__ import annotations

import asyncio
import json
import sys

import pytest
from starlette.testclient import TestClient

from say_pilot import mcp_server
from say_pilot.transport_security import LoopbackASGIMiddleware
from say_pilot.websocket_transport import WebSocketMCPApp


def _resolver(hostname, port, **kwargs):
    del hostname, port, kwargs
    return [(2, 1, 6, "", ("127.0.0.1", 0))]


def _mcp_client():
    server = mcp_server.build_server(enable_voice_widget=False)
    app = LoopbackASGIMiddleware(server.streamable_http_app(), resolver=_resolver)
    return TestClient(
        app, base_url="http://127.0.0.1:8765",
        client=("127.0.0.1", 50000),
    )


def _websocket_mcp_client():
    server = mcp_server.build_server(enable_voice_widget=False)
    app = LoopbackASGIMiddleware(WebSocketMCPApp(server), resolver=_resolver)
    return TestClient(
        app,
        base_url="http://127.0.0.1:8765",
        client=("127.0.0.1", 50000),
    )


def _initialize_websocket(websocket, request_id):
    websocket.send_json({
        "jsonrpc": "2.0", "id": request_id, "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    })
    initialized = websocket.receive_json()
    assert initialized["id"] == request_id
    websocket.send_json({"jsonrpc": "2.0", "method": "notifications/initialized"})


def _call_websocket_tool(websocket, request_id, name, arguments, *, thread_id):
    websocket.send_json({
        "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
        "params": {"name": name, "arguments": arguments, "_meta": {"threadId": thread_id}},
    })
    response = websocket.receive_json()
    text = response["result"]["content"][0]["text"]
    return json.loads(text)


def test_streamable_http_mcp_initializes_through_loopback_middleware():
    with _mcp_client() as client:
        response = client.post(
            "/mcp",
            headers={
                "accept": "application/json, text/event-stream",
                "origin": "http://127.0.0.1:8765",
                "sec-fetch-site": "same-origin",
            },
            json={
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26", "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            },
        )
    assert response.status_code == 200
    assert "event: message" in response.text
    assert '"result"' in response.text and '"serverInfo"' in response.text


@pytest.mark.parametrize("headers", [
    {"host": "evil.example", "origin": "http://127.0.0.1:8765"},
    {"host": "127.0.0.1:8765", "origin": "http://evil.example:8765"},
    {"host": "127.0.0.1:8765", "sec-fetch-site": "cross-site"},
    {"host": "127.0.0.1:8765", "x-forwarded-host": "evil.example"},
])
def test_streamable_http_rejects_host_origin_fetch_site_and_forwarding(headers):
    with _mcp_client() as client:
        response = client.post(
            "/mcp",
            headers={"accept": "application/json, text/event-stream", **headers},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
    assert response.status_code == 403


def test_streamable_http_rejects_duplicate_host_header():
    with _mcp_client() as client:
        response = client.post(
            "/mcp",
            headers=[
                ("accept", "application/json, text/event-stream"),
                ("host", "127.0.0.1:8765"),
                ("host", "127.0.0.1:8765"),
                ("origin", "http://127.0.0.1:8765"),
            ],
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
    assert response.status_code == 403


def _websocket_call(scope):
    called = []
    sent = []

    async def app(inner_scope, receive, send):
        called.append(inner_scope)
        await send({"type": "websocket.accept"})

    async def receive():
        return {"type": "websocket.connect"}

    async def send(message):
        sent.append(message)

    asyncio.run(LoopbackASGIMiddleware(app, resolver=_resolver)(scope, receive, send))
    return called, sent


def test_websocket_handshake_requires_same_loopback_origin():
    base = {
        "type": "websocket", "client": ("127.0.0.1", 50000),
        "headers": [(b"host", b"127.0.0.1:8765")],
    }
    called, sent = _websocket_call(base)
    assert called == []
    assert sent == [{"type": "websocket.close", "code": 1008, "reason": "WebSocket 握手必须携带 Origin"}]

    allowed = {**base, "headers": [
        (b"host", b"127.0.0.1:8765"), (b"origin", b"http://127.0.0.1:8765"),
    ]}
    called, sent = _websocket_call(allowed)
    assert called == [allowed] and sent == [{"type": "websocket.accept"}]


def test_websocket_handshake_rejects_duplicate_origin():
    scope = {
        "type": "websocket", "client": ("127.0.0.1", 50000),
        "headers": [
            (b"host", b"127.0.0.1:8765"),
            (b"origin", b"http://127.0.0.1:8765"),
            (b"origin", b"http://127.0.0.1:8765"),
        ],
    }
    called, sent = _websocket_call(scope)
    assert called == []
    assert sent == [{
        "type": "websocket.close", "code": 1008,
        "reason": "不接受重复的 origin 头",
    }]


@pytest.mark.parametrize("headers", [
    [(b"host", b"evil.example"), (b"origin", b"http://evil.example")],
    [(b"host", b"127.0.0.1:8765"), (b"origin", b"http://evil.example:8765")],
    [
        (b"host", b"127.0.0.1:8765"),
        (b"origin", b"http://127.0.0.1:8765"),
        (b"x-forwarded-for", b"127.0.0.1"),
    ],
    [
        (b"host", b"127.0.0.1:8765"),
        (b"origin", b"http://127.0.0.1:8765"),
        (b"sec-fetch-site", b"cross-site"),
    ],
])
def test_websocket_handshake_rejects_host_origin_forwarding_and_cross_site(headers):
    scope = {
        "type": "websocket", "client": ("127.0.0.1", 50000),
        "headers": headers,
    }
    called, sent = _websocket_call(scope)
    assert called == []
    assert len(sent) == 1 and sent[0]["type"] == "websocket.close"
    assert sent[0]["code"] == 1008


def test_websocket_mcp_initializes_and_lists_task_tools_through_loopback():
    with _websocket_mcp_client() as client:
        with client.websocket_connect(
            "/mcp",
            headers={
                "host": "127.0.0.1:8765",
                "origin": "http://127.0.0.1:8765",
            },
            subprotocols=["mcp"],
        ) as websocket:
            assert websocket.accepted_subprotocol == "mcp"
            websocket.send_json({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26", "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            })
            initialized = websocket.receive_json()
            assert initialized["id"] == 1
            assert initialized["result"]["serverInfo"]["name"] == "say-pilot"
            websocket.send_json({"jsonrpc": "2.0", "method": "notifications/initialized"})
            websocket.send_json({
                "jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {},
            })
            listed = websocket.receive_json()
            names = {tool["name"] for tool in listed["result"]["tools"]}
            assert {"begin_task", "task_status", "act", "phone_list_devices"} <= names


def test_websocket_connections_isolate_thread_sessions_without_voice_widget():
    with _websocket_mcp_client() as client:
        headers = {
            "host": "127.0.0.1:8765",
            "origin": "http://127.0.0.1:8765",
        }
        with client.websocket_connect("/mcp", headers=headers, subprotocols=["mcp"]) as first:
            with client.websocket_connect("/mcp", headers=headers, subprotocols=["mcp"]) as second:
                _initialize_websocket(first, 1)
                _initialize_websocket(second, 2)
                first_task = _call_websocket_tool(
                    first, 3, "begin_task", {"goal": "websocket-a"}, thread_id="thread-a",
                )
                second_task = _call_websocket_tool(
                    second, 4, "begin_task", {"goal": "websocket-b"}, thread_id="thread-b",
                )
                first_status = _call_websocket_tool(
                    first, 5, "task_status", {}, thread_id="thread-a",
                )
                second_status = _call_websocket_tool(
                    second, 6, "task_status", {}, thread_id="thread-b",
                )

    assert first_task["session_id"] != second_task["session_id"]
    assert first_status["goal"] == "websocket-a"
    assert second_status["goal"] == "websocket-b"


def test_websocket_business_error_sets_mcp_is_error():
    with _websocket_mcp_client() as client:
        with client.websocket_connect(
            "/mcp",
            headers={
                "host": "127.0.0.1:8765",
                "origin": "http://127.0.0.1:8765",
            },
            subprotocols=["mcp"],
        ) as websocket:
            _initialize_websocket(websocket, 1)
            websocket.send_json({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "begin_task",
                    "arguments": {"goal": ""},
                    "_meta": {"threadId": "protocol-error"},
                },
            })
            response = websocket.receive_json()

    assert response["result"]["isError"] is True
    assert json.loads(response["result"]["content"][0]["text"])["error"] == "UNRESOLVABLE"


@pytest.mark.parametrize(("path", "subprotocols"), [
    ("/wrong", ["mcp"]),
    ("/mcp", []),
    ("/mcp", ["other"]),
])
def test_websocket_mcp_rejects_wrong_path_or_subprotocol(path, subprotocols):
    server = mcp_server.build_server(enable_voice_widget=False)
    app = WebSocketMCPApp(server)
    sent = []

    async def receive():
        return {"type": "websocket.connect"}

    async def send(message):
        sent.append(message)

    asyncio.run(app({
        "type": "websocket", "path": path, "subprotocols": subprotocols,
        "client": ("127.0.0.1", 50000), "headers": [],
    }, receive, send))
    assert sent == [{
        "type": "websocket.close",
        "code": 1008,
        "reason": "未知 WebSocket 路径" if path != "/mcp" else "WebSocket 必须请求 mcp 子协议",
    }]


@pytest.mark.parametrize("transport", ["streamable-http", "websocket"])
def test_cli_refuses_non_loopback_local_bind(monkeypatch, transport):
    monkeypatch.setattr(sys, "argv", [
        "say-pilot", "--transport", transport, "--host", "0.0.0.0",
    ])
    with pytest.raises(SystemExit, match="只允许绑定"):
        mcp_server.main()
