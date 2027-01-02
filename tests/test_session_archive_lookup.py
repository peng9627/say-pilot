"""会话搜索跨越旧扫描上限，缓存随目录和文件变化刷新。"""

import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest

from say_pilot.hub import brain_mcp
from say_pilot.hub.config import HubConfig


@pytest.fixture
def archive(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("CLAUDE_PROJECTS_DIR", str(tmp_path / "claude"))
    return HubConfig(workspace=tmp_path, project=tmp_path, state_dir=tmp_path / "state")


def _write(path: Path, session_id: str, *, engine="codex", title="测试会话"):
    if engine == "codex":
        rows = [
            {"type": "session_meta", "payload": {"id": session_id, "cwd": str(path.parent)}},
            {"type": "response_item", "payload": {
                "type": "message", "role": "user", "content": title,
            }},
        ]
    else:
        rows = [{
            "type": "user", "sessionId": session_id, "cwd": str(path.parent),
            "message": {"content": title},
        }]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def test_search_includes_sessions_older_than_2000_files(archive):
    root = archive.workspace / "codex"
    old = _write(root / "archived_sessions" / "old.jsonl", "legacy-001", title="历史退款问题")
    os.utime(old, (1_600_000_000, 1_600_000_000))
    recent = root / "sessions"
    recent.mkdir()
    for i in range(2001):
        row = {"type": "session_meta", "payload": {"id": f"recent-{i}"}}
        (recent / f"rollout-{i}.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")

    assert brain_mcp._find_session_file("legacy-001") == ("codex", old)
    matches = brain_mcp._list_sessions(archive, query="退款", limit=1)
    assert [item["session_id"] for item in matches["sessions"]] == ["legacy-001"]


def test_exact_lookup_tracks_newest_fragment_move_and_removal(archive):
    root = archive.workspace / "codex" / "sessions"
    sid = "thread-0123"
    _write(root / f"rollout-{sid}.jsonl", sid + "-extra")
    assert brain_mcp._find_session_file(sid) is None
    old = _write(root / "rollout-old.jsonl", sid, title="旧记录")
    os.utime(old, (1_600_000_000, 1_600_000_000))
    assert brain_mcp._find_session_file(sid) == ("codex", old)
    new = _write(root / "rollout-new.jsonl", sid, title="新记录")
    assert brain_mcp._find_session_file(sid) == ("codex", new)
    matches = brain_mcp._list_sessions(archive)["sessions"]
    assert [item["title"] for item in matches if item["session_id"] == sid] == ["新记录"]

    moved = new.rename(root / "rollout-renamed.jsonl")
    assert brain_mcp._find_session_file(sid) == ("codex", moved)
    moved.unlink()
    assert brain_mcp._find_session_file(sid) == ("codex", old)
    old.unlink()
    assert brain_mcp._find_session_file(sid) is None


@pytest.mark.parametrize("engine", ["codex", "claude"])
def test_atomic_replacement_with_same_size_and_mtime_refreshes_session(archive, engine):
    directory = "codex/sessions" if engine == "codex" else "claude/project"
    path = archive.workspace / directory / "rollout-sample.jsonl"
    _write(path, "session-old", engine=engine, title="旧标题")
    before = path.stat()
    assert brain_mcp._find_session_file("session-old") == (engine, path)
    assert brain_mcp._list_sessions(archive)["sessions"][0]["title"] == "旧标题"

    replacement = _write(path.with_suffix(".tmp"), "session-new", engine=engine, title="新标题")
    os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
    replacement.replace(path)
    after = path.stat()
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    assert brain_mcp._find_session_file("session-old") is None
    assert brain_mcp._find_session_file("session-new") == (engine, path)
    assert brain_mcp._list_sessions(archive)["sessions"][0]["title"] == "新标题"


def _event(kind, **extra):
    return json.dumps({"type": "event_msg", "payload": {"type": kind, **extra}}, ensure_ascii=False)


def test_status_reuses_unchanged_logs_but_refreshes_on_append(archive, monkeypatch):
    sid = "active-001"
    path = _write(archive.workspace / "codex/sessions/rollout-main.jsonl", sid)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(_event("task_started") + "\n")
    first = brain_mcp._session_status(archive, sid)["session"]
    assert first["running"] and first["turns"] == 1
    first["last_message"]["text"] = "不能污染缓存"

    original_open = Path.open

    def check_read(self, *args, **kwargs):
        if self == path:
            pytest.fail("未变更的会话日志被重新打开")
        return original_open(self, *args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(Path, "open", check_read)
        second = brain_mcp._session_status(archive, sid)["session"]
        assert second["running"] and second["last_message"]["text"] == "测试会话"
        assert brain_mcp._list_sessions(archive)["sessions"][0]["running"]
        expired = path.stat().st_mtime + brain_mcp._ROLLOUT_RUNNING_WINDOW_SECONDS + 1
        assert not brain_mcp._codex_rollout_running(path, now=expired)

    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"type": "response_item", "payload": {
            "type": "message", "role": "assistant", "content": "已完成",
        }}) + "\n")
        stream.write(_event("task_complete"))
    final = brain_mcp._session_status(archive, sid)["session"]
    assert not final["running"]
    assert final["last_message"]["text"] == "已完成"
    assert not brain_mcp._list_sessions(archive)["sessions"][0]["running"]


@pytest.mark.parametrize("terminal", ["task_complete", "task_failed", "turn_aborted"])
def test_rollout_reads_latest_event_across_blocks(tmp_path, terminal):
    path = tmp_path / "rollout-latest.jsonl"
    # 最后一次开始事件跨越多个块，后面还有未完成的 JSON 行。
    records = [
        _event(terminal), _event("task_started", text="中文" * 40_000),
        _event("token_count"), '{"type":"event_msg"',
    ]
    path.write_bytes("\r\n".join(records).encode())
    assert brain_mcp._codex_rollout_running(path)
    with path.open("a", encoding="utf-8") as stream:
        stream.write("\n" + _event(terminal) + "\n")
    assert not brain_mcp._codex_rollout_running(path)


def test_rollout_does_not_parse_earlier_events(tmp_path, monkeypatch):
    path = tmp_path / "rollout-recent.jsonl"
    path.write_text(_event("task_started") + "\n" + _event("task_complete"), encoding="utf-8")
    parser = Mock(wraps=json)
    monkeypatch.setattr(brain_mcp, "json", parser)
    assert not brain_mcp._codex_rollout_running(path)
    parser.loads.assert_called_once_with(_event("task_complete"))


def test_transient_read_failure_is_not_cached(archive, monkeypatch):
    path = _write(archive.workspace / "claude/project/demo.jsonl", "claude-real", engine="claude")
    original_open = Path.open

    def unavailable(self, *args, **kwargs):
        if self == path:
            raise OSError("暂时不能读取")
        return original_open(self, *args, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(Path, "open", unavailable)
        assert brain_mcp._find_session_file("demo") is None
    assert brain_mcp._find_session_file("claude-real") == ("claude", path)
