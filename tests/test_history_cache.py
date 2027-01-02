"""桌面摘要轮询在文件版本变化时刷新，空闲时只检查文件信息。"""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from say_pilot.hub import conversations
from say_pilot.voice import ui_bridge


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    hub = SimpleNamespace(cfg=SimpleNamespace(state_dir=tmp_path))
    instance = ui_bridge.VoiceUiBridge(start_services=False, hub=hub)
    monkeypatch.setattr(instance, "_session_rows", lambda: [])
    monkeypatch.setattr(instance, "emit", Mock())
    return instance


def _write(path, title):
    path.write_text(json.dumps({
        "active_id": "first",
        "conversations": [
            {"id": "first", "title": title, "created_at": 2, "sources": ["desktop"]},
            {"id": "old", "title": "Earlier", "created_at": 1},
        ],
    }), encoding="utf-8")


def test_idle_snapshot_shares_one_read_with_different_limits(bridge, tmp_path, monkeypatch):
    _write(conversations.conversations_path(tmp_path), "First")
    reads = Mock(wraps=conversations.read_json)
    monkeypatch.setattr(conversations, "read_json", reads)
    short = bridge.command({"action": "list_conversations", "limit": 1})["history"]
    assert len(short["conversations"]) == 1
    short["conversations"][0]["title"] = "Changed by caller"
    short["conversations"][0]["sources"].clear()
    for _ in range(10):
        bridge.snapshot()
    bridge.emit.assert_called_once()
    history = bridge.emit.call_args.args[0]["history"]
    assert len(history["conversations"]) == 2
    assert history["conversations"][0]["title"] == "First"
    assert history["conversations"][0]["sources"] == ["desktop"]
    bridge.snapshot(force=True)
    assert bridge.emit.call_count == 2
    reads.assert_called_once_with(conversations.conversations_path(tmp_path))


def test_external_changes_reach_the_next_snapshot(bridge, tmp_path):
    path = conversations.conversations_path(tmp_path)
    assert not bridge._conversation_snapshot()["conversations"]
    _write(path, "First")
    assert bridge._conversation_snapshot()["conversations"][0]["title"] == "First"
    _write(path, "Longer")
    assert bridge._conversation_snapshot()["conversations"][0]["title"] == "Longer"
    # 编辑器以相同尺寸和修改时间的临时文件原子替换原文件。
    other = tmp_path / "replacement"
    _write(other, "Newest")
    old = path.stat()
    os.utime(other, ns=(old.st_atime_ns, old.st_mtime_ns))
    other.replace(path)
    assert bridge._conversation_snapshot()["conversations"][0]["title"] == "Newest"
    conversations.clear_active(tmp_path)
    assert bridge._conversation_snapshot()["active_id"] == ""
    path.unlink()
    assert bridge._conversation_snapshot() == {"active_id": "", "conversations": []}
    # 旧版历史在启动之后才出现，仍需进入迁移逻辑。
    conversations.legacy_history_path(tmp_path).write_text(
        '{"messages":[{"role":"user","text":"legacy","at":1}]}', encoding="utf-8",
    )
    assert bridge._conversation_snapshot()["conversations"][0]["id"] == "legacy-web"


@pytest.mark.parametrize("switch_directory", [True, False])
def test_recheck_after_concurrent_update(bridge, tmp_path, monkeypatch, switch_directory):
    _write(conversations.conversations_path(tmp_path), "Before")
    started, resume = Event(), Event()
    original = conversations.list_conversations

    def slow_read(*args, **kwargs):
        result = original(*args, **kwargs)
        if not started.is_set():
            started.set()
            assert resume.wait(timeout=10)
        return result

    reads = Mock(side_effect=slow_read)
    monkeypatch.setattr(conversations, "list_conversations", reads)
    with ThreadPoolExecutor(max_workers=2) as pool:
        initial = pool.submit(bridge._conversation_snapshot)
        try:
            assert started.wait(timeout=10)
            dest = tmp_path / "new" if switch_directory else tmp_path
            dest.mkdir(exist_ok=True)
            _write(conversations.conversations_path(dest), "After")
            bridge._hub.cfg.state_dir = dest
            following = pool.submit(bridge._conversation_snapshot)
        finally:
            resume.set()
        assert initial.result()["conversations"][0]["title"] == "After"
        assert following.result()["conversations"][0]["title"] == "After"
    assert reads.call_count == 2


@pytest.mark.parametrize("suppressed", [True, False])
def test_read_failure_is_not_cached(bridge, tmp_path, monkeypatch, suppressed):
    _write(conversations.conversations_path(tmp_path), "Available")
    with monkeypatch.context() as patch:
        if suppressed:
            patch.setattr(conversations, "read_json", Mock(return_value={}))
        else:
            patch.setattr(conversations, "list_conversations", Mock(side_effect=OSError))
        assert not bridge._conversation_snapshot()["conversations"]
    assert bridge._conversation_snapshot() == conversations.list_conversations(tmp_path)


def test_valid_empty_history_stays_cached(bridge, tmp_path, monkeypatch):
    conversations.clear_active(tmp_path)
    reads = Mock(wraps=conversations.list_conversations)
    monkeypatch.setattr(conversations, "list_conversations", reads)
    for _ in range(5):
        assert bridge._conversation_snapshot() == {"active_id": "", "conversations": []}
    reads.assert_called_once_with(tmp_path)
