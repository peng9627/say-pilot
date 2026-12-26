from __future__ import annotations

from types import SimpleNamespace

import pytest

from say_pilot import mcp_server
from say_pilot import windows as win_mod
from say_pilot.interaction import InteractionMonitor
from say_pilot.task_runtime import TaskRuntime
from say_pilot.types import ErrorCode, SayPilotError, WindowInfo


def _task(runtime: TaskRuntime, session: str = "s") -> None:
    runtime.begin_task(session, "完成任务")
    runtime.record_observation(
        session, kind="ui_snapshot", pid=42, window_id=10,
        fingerprint="tree", ttl=60,
    )


def _window(window_id: int, pid: int) -> WindowInfo:
    return WindowInfo(window_id, pid, "App", "t", SimpleNamespace())


def test_unavailable_probes_never_pause(monkeypatch):
    runtime = TaskRuntime()
    _task(runtime)
    monkeypatch.setattr(win_mod, "get_window", lambda wid: _window(wid, 42))
    calls = 0

    def unavailable():
        nonlocal calls
        calls += 1
        if calls == 1:
            return None
        raise OSError("probe unavailable")

    monitor = InteractionMonitor(
        runtime, "s", input_serial=unavailable, frontmost=lambda: None,
        synthetic_active=lambda: False,
    )
    monitor.observe()
    monitor.observe()
    assert runtime.active_task("s") is not None
    assert runtime.arbiter.snapshot("s") == []


def test_first_sample_is_baseline_then_change_pauses(monkeypatch):
    runtime = TaskRuntime()
    _task(runtime)
    monkeypatch.setattr(win_mod, "get_window", lambda wid: _window(wid, 42))
    serial = 10
    monitor = InteractionMonitor(
        runtime, "s", input_serial=lambda: serial,
        frontmost=lambda: _window(10, 42), synthetic_active=lambda: False,
    )
    before = runtime.ledger.epoch("s")
    monitor.observe()
    assert runtime.active_task("s") is not None
    serial = 11
    monitor.observe()
    assert runtime.active_task("s") is None
    assert runtime.ledger.epoch("s") == before + 1
    assert any(item["source"] == "user_input" for item in runtime.arbiter.snapshot("s"))


def test_synthetic_input_rebaselines_without_pausing(monkeypatch):
    runtime = TaskRuntime()
    _task(runtime)
    monkeypatch.setattr(win_mod, "get_window", lambda wid: _window(wid, 42))
    serial = 1
    synthetic = True
    monitor = InteractionMonitor(
        runtime, "s", input_serial=lambda: serial,
        frontmost=lambda: _window(10, 42), synthetic_active=lambda: synthetic,
    )
    monitor.observe()
    serial = 2
    monitor.observe()
    assert runtime.active_task("s") is not None
    synthetic = False
    monitor.observe()
    serial = 3
    monitor.observe()
    assert runtime.active_task("s") is None


def test_same_pid_popup_is_not_window_leave(monkeypatch):
    runtime = TaskRuntime()
    _task(runtime)
    monkeypatch.setattr(win_mod, "get_window", lambda wid: _window(wid, 42))
    monitor = InteractionMonitor(
        runtime, "s", frontmost=lambda: _window(11, 42),
        synthetic_active=lambda: False,
    )
    monitor.observe()
    assert runtime.active_task("s") is not None
    assert runtime.arbiter.snapshot("s") == []


def test_window_leave_remains_held_until_original_window_returns(monkeypatch):
    runtime = TaskRuntime()
    _task(runtime)
    monkeypatch.setattr(win_mod, "get_window", lambda wid: _window(wid, 42))
    front = _window(99, 7)
    monitor = InteractionMonitor(
        runtime, "s", frontmost=lambda: front, synthetic_active=lambda: False,
    )
    monitor.observe()
    assert runtime.active_task("s") is None
    assert monitor.snapshot()["window_held"] is True
    monitor.observe()
    assert any(item["source"] == "window_left" for item in runtime.arbiter.snapshot("s"))
    front = _window(10, 42)
    monitor.observe()
    assert monitor.snapshot()["window_held"] is False
    assert runtime.arbiter.snapshot("s") == []


def test_new_instruction_releases_user_input_and_monitor_rearms(monkeypatch):
    runtime = TaskRuntime()
    _task(runtime)
    monkeypatch.setattr(win_mod, "get_window", lambda wid: _window(wid, 42))
    serial = 1
    monitor = InteractionMonitor(
        runtime, "s", input_serial=lambda: serial,
        frontmost=lambda: _window(10, 42), synthetic_active=lambda: False,
    )
    monitor.observe()
    serial = 2
    monitor.observe()
    assert monitor.snapshot()["user_input_held"] is True
    runtime.begin_task("s", "新指令")
    monitor.observe()
    assert monitor.snapshot()["user_input_held"] is False
    serial = 3
    monitor.observe()
    assert runtime.active_task("s") is None
    assert any(item["source"] == "user_input" for item in runtime.arbiter.snapshot("s"))


def test_mcp_task_checkpoint_uses_interaction_monitor(tmp_path, monkeypatch):
    serial = 1
    monkeypatch.setattr(mcp_server, "sample_input_serial", lambda: serial)
    monkeypatch.setattr(win_mod, "frontmost_window", lambda: _window(10, 42))
    monkeypatch.setattr(win_mod, "get_window", lambda wid: _window(wid, 42))
    server = mcp_server.SayPilot(screenshot_dir=tmp_path, session_key="wired")
    server.begin_task("完成任务")
    server.task_runtime.record_observation(
        "wired", kind="ui_snapshot", pid=42, window_id=10,
        fingerprint="tree", ttl=60,
    )
    serial = 2
    with pytest.raises(SayPilotError) as caught:
        server.task_runtime.begin_action("wired", action_id="a1", fingerprint="f")
    assert caught.value.code in {ErrorCode.SESSION_RESET, ErrorCode.MODE_BLOCKED}
    assert server.task_runtime.active_task("wired") is None
    assert server.interaction_monitor.snapshot()["user_input_held"] is True
