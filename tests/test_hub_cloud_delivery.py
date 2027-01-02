"""本机 CloudRelay 与云端之间的传输边界。"""

import base64
import io
import json
from http.client import IncompleteRead
from unittest.mock import Mock

import pytest

from say_pilot.hub import attachments, cloud
from say_pilot.hub.config import HubConfig


def _response(payload, *, with_length=True):
    data = json.dumps(payload).encode()
    response = io.BytesIO(data)
    response.headers = {"Content-Length": str(len(data))} if with_length else {}
    return response


@pytest.mark.parametrize("with_length", [True, False])
def test_attachment_response_includes_base64_overhead(monkeypatch, with_length):
    data = base64.b64encode(b"x" * attachments.MAX_ATTACHMENT_BYTES).decode()
    item = {"name": "test.txt", "data": "data:text/plain;base64," + data}
    response = _response({"ok": True, "attachment": item}, with_length=with_length)
    monkeypatch.setattr(cloud.urllib.request, "urlopen", Mock(return_value=response))
    client = cloud.CloudClient("https://cloud.example", "test")
    result = client.attachment("file")
    assert result["ok"]
    assert len(result["attachment"]["data"]) == len(item["data"])


def test_poll_still_enforces_normal_response_limit(monkeypatch):
    monkeypatch.setattr(cloud, "_MAX_CLOUD_RESPONSE_BYTES", 10)
    response = _response({"ok": True, "job": None}, with_length=False)
    monkeypatch.setattr(cloud.urllib.request, "urlopen", Mock(return_value=response))
    assert cloud.CloudClient("https://cloud.example", "test").poll({})["error"] == "CLOUD_RESPONSE_TOO_LARGE"


def test_interrupted_http_response_retries_original_result(tmp_path, monkeypatch):
    cfg = HubConfig(
        workspace=tmp_path, project=tmp_path, state_dir=tmp_path / "state",
        host_id="host", cloud_url="https://cloud.example", cloud_token="test",
    )
    hub = Mock()
    hub.ask.return_value = {"ok": True, "answer": "任务已完成"}
    relay = cloud.CloudRelay(cfg, hub)
    post = Mock(side_effect=[IncompleteRead(b""), _response({"ok": True})])
    monkeypatch.setattr(cloud.urllib.request, "urlopen", post)
    relay._handle_job({"id": "j1", "kind": "ask", "text": "执行一次"})
    relay._last_receipt_attempt = -10
    relay._retry_results()
    assert hub.ask.call_count == 1
    first, retry = post.call_args_list
    assert json.loads(first.args[0].data)["answer"] == "任务已完成"
    assert first.args[0].data == retry.args[0].data
    assert not relay._receipts.pending()


def test_stopped_relay_ignores_late_poll(tmp_path, monkeypatch):
    cfg = HubConfig(workspace=tmp_path, project=tmp_path, state_dir=tmp_path / "state")
    hub = Mock(cfg=cfg)
    relay = cloud.CloudRelay(cfg, hub)
    relay.client = Mock()
    relay._imported = True
    start = Mock()
    decide = Mock()
    monkeypatch.setattr(relay, "_start_job", start)
    monkeypatch.setattr(cloud.approvals, "decide", decide)

    def late_response(status):
        relay._stop.set()
        return {
            "ok": True, "job": {"id": "old", "kind": "reset"},
            "approval_decisions": [{"id": "old", "decision": "decline"}],
        }

    relay.client.poll.side_effect = late_response
    thread = relay.start()
    try:
        thread.join(3)
        assert not thread.is_alive()
        relay.client.poll.assert_called_once()
        start.assert_not_called()
        decide.assert_not_called()
    finally:
        relay.stop()
    hub.add_listener.assert_called_once_with(relay._on_hub_event)
    hub.remove_listener.assert_called_once_with(relay._on_hub_event)


def test_desktop_reset_reports_only_explicit_scoped_reset(tmp_path, monkeypatch):
    from say_pilot.hub.brain import HubBrain

    cfg = HubConfig(workspace=tmp_path, project=tmp_path, state_dir=tmp_path / "state")
    hub = HubBrain(cfg)
    relay = cloud.CloudRelay(cfg, hub)
    assert "reset_conversation_id" not in relay._status()

    monkeypatch.setattr(hub, "_run", Mock(return_value={"ok": True, "answer": "回复", "session_id": "sid"}))
    original = hub.ask("旧话题", sync=False)["conversation_id"]
    assert relay._status()["conversation_id"] == original
    hub.reset_session()
    hub.reset_session()
    status = cloud.CloudRelay(cfg, hub)._status()
    assert status["conversation_id"] == ""
    assert status["reset_conversation_id"] == original
    assert cloud.conversations.get_conversation(cfg.state_dir, original)["messages"]

    other = HubConfig(workspace=tmp_path, project=tmp_path / "other", state_dir=cfg.state_dir)
    assert "reset_conversation_id" not in cloud.CloudRelay(other, Mock(cfg=other))._status()
    fresh = hub.ask("新话题", sync=False)["conversation_id"]
    assert fresh != original
    assert relay._status()["conversation_id"] == fresh
    assert "reset_conversation_id" not in relay._status()


def test_reset_job_identifies_active_history_and_propagates_failure(tmp_path, monkeypatch):
    from say_pilot.hub.brain import HubBrain

    cfg = HubConfig(workspace=tmp_path, project=tmp_path, state_dir=tmp_path / "state")
    hub = HubBrain(cfg)
    relay = cloud.CloudRelay(cfg, hub)
    reply = Mock()
    monkeypatch.setattr(relay, "_send_job_result", reply)
    active = cloud.conversations.record_exchange(cfg.state_dir, "", source="desktop", user_text="恢复的记录")
    relay._process_job({"id": "one", "kind": "reset"})
    assert reply.call_args.args[1]["reset_conversation_id"] == active
    assert relay._status()["reset_conversation_id"] == active

    monkeypatch.setattr(hub, "reset_session", lambda: {"ok": False, "message": "切换失败"})
    relay._process_job({"id": "two", "kind": "reset"})
    result = reply.call_args.args[1]
    assert not result["ok"] and result["message"] == "切换失败"
