from __future__ import annotations

import json

from say_pilot import mcp_server
from say_pilot.vision.reviewer import (
    IndependentReviewer,
    OpenAICompatibleReviewerClient,
    independent_reviewer_from_env,
)


class _ReviewClient:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.payloads = []
        self.calls = []

    def __call__(self, payload):
        self.payloads.append(payload)
        if self.error is not None:
            raise self.error
        return self.response


def _walk_keys(value):
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _walk_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_keys(item)


def test_reviewer_only_approves_explicit_approve():
    for outcome in ("approve", "reject", "unknown"):
        decision = IndependentReviewer(_ReviewClient({"outcome": outcome})).review("目标", {})
        assert decision.approved is (outcome == "approve")
    for raw in (None, [], {}, {"outcome": "ok"}):
        assert IndependentReviewer(_ReviewClient(raw)).review("目标", {}).approved is False
    assert IndependentReviewer(None).review("目标", {}).outcome == "unknown"


def test_reviewer_errors_and_timeouts_fail_closed():
    for error in (RuntimeError("bad"), TimeoutError("slow")):
        decision = IndependentReviewer(_ReviewClient(error=error)).review("目标", {})
        assert decision.outcome == "unknown" and not decision.approved


def test_openai_compatible_client_requires_strict_json_and_no_tools():
    class Model:
        def __init__(self, content, tool_calls=None):
            self.content = content
            self.tool_calls = tool_calls or []
            self.calls = []

        def chat(self, messages, tools=None, **kwargs):
            self.calls.append((messages, tools, kwargs))
            return {"content": self.content, "tool_calls": self.tool_calls}

    valid = Model(json.dumps({"outcome": "approve", "reason": "已显示完成"}))
    decision = IndependentReviewer(OpenAICompatibleReviewerClient(valid)).review("目标", {"nodes": []})
    assert decision.approved and valid.calls[0][1] is None

    invalid = Model("```json\n{\"outcome\":\"approve\"}\n```")
    assert IndependentReviewer(OpenAICompatibleReviewerClient(invalid)).review("目标", {}).approved is False

    tool = Model('{"outcome":"approve"}', [{"name": "act"}])
    decision = IndependentReviewer(OpenAICompatibleReviewerClient(tool)).review("目标", {})
    assert decision.outcome == "unknown" and not decision.approved


def test_reviewer_requires_dedicated_configuration(monkeypatch):
    monkeypatch.setenv("SAY_PILOT_LLM_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("SAY_PILOT_LLM_MODEL", "main")
    monkeypatch.setenv("SAY_PILOT_LLM_API_KEY", "main-key")
    for name in (
        "SAY_PILOT_REVIEWER_BASE_URL", "SAY_PILOT_REVIEWER_MODEL",
        "SAY_PILOT_REVIEWER_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    assert independent_reviewer_from_env().configured is False
    assert independent_reviewer_from_env({
        "SAY_PILOT_REVIEWER_BASE_URL": "http://127.0.0.1:11434/v1",
        "SAY_PILOT_REVIEWER_MODEL": "reviewer",
    }).configured is True


def _server_with_tree(monkeypatch, tmp_path, roots):
    server = mcp_server.SayPilot(screenshot_dir=tmp_path, session_key="review")
    data = {
        "channel": "ax", "pid": 42, "window_id": 9,
        "node_count": 2, "truncated": False, "roots": roots,
    }
    monkeypatch.setattr(server, "get_ui_tree", lambda **kwargs: data)
    server.begin_task("确认保存已经完成")
    return server


def test_verify_task_uses_sanitized_reviewer_observation(monkeypatch, tmp_path):
    roots = [{
        "id": "e7", "role": "Button", "label": "完成", "value": "已保存",
        "bounds": {"x": 100, "y": 200, "width": 80, "height": 30},
        "actions": ["click"], "children": [{
            "id": "e8", "role": "Text", "label": "状态：完成",
            "bounds": {"x": 101, "y": 201, "width": 10, "height": 10},
        }],
    }]
    server = _server_with_tree(monkeypatch, tmp_path, roots)
    client = _ReviewClient({"outcome": "approve", "reason": "看到完成"})
    server.reviewer = IndependentReviewer(client)

    result = server.verify_task(window_id=9)
    assert result["ok"] is True and result["state"] == "verified"
    assert result["verification"]["review"]["outcome"] == "approve"
    assert client.payloads
    payload = client.payloads[0]
    assert payload["goal"] == "确认保存已经完成"
    assert not ({"id", "bounds", "actions", "window_id", "pid"} & set(_walk_keys(payload)))
    encoded = json.dumps(payload, ensure_ascii=False)
    assert "e7" not in encoded and "e8" not in encoded and "click" not in encoded


def test_deterministic_failure_cannot_be_overridden_by_reviewer(monkeypatch, tmp_path):
    roots = [{"id": "e1", "role": "Text", "label": "尚未完成"}]
    server = _server_with_tree(monkeypatch, tmp_path, roots)
    client = _ReviewClient({"outcome": "approve"})
    server.reviewer = IndependentReviewer(client)

    result = server.verify_task(
        window_id=9, checks=[{"kind": "present", "label": "已保存"}],
    )
    assert result["ok"] is False and result["state"] == "blocked"
    assert client.payloads == []
    assert result["verification"]["review"] is None


def test_no_checks_and_unconfigured_reviewer_stays_blocked(monkeypatch, tmp_path):
    server = _server_with_tree(
        monkeypatch, tmp_path, [{"id": "e1", "role": "Text", "label": "完成"}],
    )
    result = server.verify_task(window_id=9)
    assert result["ok"] is False and result["state"] == "blocked"
    assert result["checks"][0]["reason"] == "reviewer_unconfigured"
