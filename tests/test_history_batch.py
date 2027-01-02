"""聊天历史批量读取应保持同一份快照，读取失败时不得清除附件。"""

import json
import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from say_pilot.hub import attachments, conversations
from say_pilot.hub.cloud import CloudRelay
from say_pilot.hub.config import HubConfig
from say_pilot.voice.ui_bridge import VoiceUiBridge


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    return SimpleNamespace(cfg=HubConfig(
        workspace=tmp_path, project=tmp_path, state_dir=tmp_path,
        host_id="test-host", host_name="test",
    ))


@pytest.fixture
def history_reads(hub, monkeypatch):
    records = [
        {
            "id": f"c{i}", "updated_at": 1000 + i,
            "messages": [{
                "role": "user", "text": f"第{i}条",
                "attachments": [{"id": f"a{i}", "name": "sample.txt"}],
            }],
        }
        for i in range(200)
    ]
    path = conversations.conversations_path(hub.cfg.state_dir)
    path.write_text(json.dumps({"active_id": "c173", "conversations": records}), encoding="utf-8")
    reads = Mock(wraps=conversations.read_json)
    monkeypatch.setattr(conversations, "read_json", reads)
    return reads


def _cleanup(hub):
    bridge = VoiceUiBridge(start_services=False, hub=hub)
    bridge._last_attachment_cleanup = -100
    bridge._cleanup_expired_attachments()


@pytest.mark.parametrize("failure", ["unreadable", "invalid-json"])
def test_bad_history_keeps_old_attachments(hub, monkeypatch, failure):
    path = conversations.conversations_path(hub.cfg.state_dir)
    if failure == "unreadable":
        path.mkdir()  # 读取目录会触发 OSError，即便以高权限运行也能复现。
    else:
        path.write_text('{"conversations":[', encoding="utf-8")
    folder = hub.cfg.state_dir / "attachments" / "a0"
    folder.mkdir(parents=True)
    sample = folder / "sample.txt"
    sample.write_text("保留", encoding="utf-8")
    os.utime(folder, (1000, 1000))
    cleanup = Mock(wraps=attachments.cleanup_expired)
    monkeypatch.setattr(attachments, "cleanup_expired", cleanup)
    _cleanup(hub)
    cleanup.assert_not_called()
    assert sample.read_text(encoding="utf-8") == "保留"


def test_attachment_cleanup_reads_all_references_once(hub, history_reads, monkeypatch):
    cleanup = Mock()
    monkeypatch.setattr(attachments, "cleanup_expired", cleanup)
    _cleanup(hub)
    history_reads.assert_called_once_with(conversations.conversations_path(hub.cfg.state_dir))
    cleanup.assert_called_once_with(hub.cfg.state_dir, {f"a{i}" for i in range(200)})


def test_cloud_import_reads_latest_50_details_once(hub, history_reads):
    relay = CloudRelay(hub.cfg, hub)
    relay.client = Mock()
    relay.client.import_conversations.return_value = {"ok": True}
    relay._last_import_attempt = -100
    relay._import_once()
    history_reads.assert_called_once_with(conversations.conversations_path(hub.cfg.state_dir))
    relay.client.import_conversations.assert_called_once()
    call = relay.client.import_conversations.call_args
    assert call.kwargs["active_id"] == "c173"
    assert [(item["id"], item["messages"][0]["text"]) for item in call.args[0]] == [
        (f"c{i}", f"第{i}条") for i in range(199, 149, -1)
    ]
