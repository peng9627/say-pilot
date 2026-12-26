from __future__ import annotations

import copy
import threading
import time

from say_pilot.voice import auto, full_duplex, stt
from say_pilot.voice.speculation import (
    PartialPlanner,
    ReadOnlyPlanningModel,
    partial_planner_from_env,
)


def _wait_until(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return False


def test_new_partial_cancels_slow_preview_and_only_new_result_is_visible():
    entered = threading.Event()
    old_cancelled = threading.Event()

    def plan(text, cancelled):
        if text == "旧":
            entered.set()
            if _wait_until(cancelled):
                old_cancelled.set()
            return "旧结果"
        return "新结果"

    planner = PartialPlanner(plan)
    try:
        planner.update("旧", 1)
        assert entered.wait(1)
        planner.update("新", 1)
        assert old_cancelled.wait(1)
        assert _wait_until(lambda: planner.preview() is not None)
        preview = planner.preview()
        assert preview is not None
        assert preview.text == "新结果" and preview.generation == 1
        assert preview.transcript == "新" and preview.stale is False
    finally:
        planner.close()


def test_generation_change_and_cancel_invalidate_completed_preview():
    planner = PartialPlanner(lambda text, cancelled: f"预览：{text}")
    try:
        planner.update("打开", 3)
        assert _wait_until(lambda: planner.preview() is not None)
        planner.update("打开", 4)
        assert _wait_until(lambda: planner.preview() is not None)
        assert planner.preview().generation == 4
        planner.cancel()
        assert planner.preview() is None
    finally:
        planner.close()


def test_preview_exception_is_ignored():
    planner = PartialPlanner(lambda text, cancelled: (_ for _ in ()).throw(RuntimeError("bad")))
    try:
        planner.update("失败", 1)
        assert _wait_until(lambda: planner._pending is None or planner._pending.future.done())
        assert planner.preview() is None
    finally:
        planner.close()


def test_read_only_model_never_exposes_tools_and_discards_tool_calls():
    calls = []

    class Client:
        def chat(self, messages, tools=None, **kwargs):
            calls.append((messages, tools, kwargs))
            if len(calls) == 1:
                return {"content": "先确认窗口", "tool_calls": []}
            return {"content": "不应展示", "tool_calls": [{"name": "act"}]}

    model = ReadOnlyPlanningModel(Client())
    assert model("打开设置", lambda: False) == "先确认窗口"
    assert model("立即执行", lambda: False) == ""
    assert all(tools is None for _, tools, _ in calls)
    assert calls[0][0][1]["content"] == "打开设置"


def test_partial_planner_requires_dedicated_configuration(monkeypatch):
    monkeypatch.setenv("SAY_PILOT_LLM_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("SAY_PILOT_LLM_MODEL", "main-model")
    monkeypatch.setenv("SAY_PILOT_LLM_API_KEY", "main-key")
    for name in (
        "SAY_PILOT_PARTIAL_PLANNER_BASE_URL", "SAY_PILOT_PARTIAL_PLANNER_MODEL",
        "SAY_PILOT_PARTIAL_PLANNER_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    assert partial_planner_from_env().configured is False

    monkeypatch.setenv("SAY_PILOT_PARTIAL_PLANNER_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("SAY_PILOT_PARTIAL_PLANNER_MODEL", "small-planner")
    configured = partial_planner_from_env()
    assert configured.configured is True
    configured.close()


def test_auto_publishes_ready_preview_and_clears_it_on_final(monkeypatch):
    ready = threading.Event()
    states = []
    public_states = []
    items = iter([
        {"kind": "partial", "transcript": "打开设"},
        {"kind": "partial", "transcript": "打开设"},
        {"pcm": b"stop"},
    ])

    def plan(text, cancelled):
        ready.set()
        return "准备打开设置"

    def read(listener, timeout):
        item = next(items)
        if item.get("kind") == "partial" and item.get("transcript") == "打开设":
            ready.wait(1)
        return item

    original_write = auto.write_state

    def capture(state, key=None):
        states.append(copy.deepcopy(state))
        original_write(state, key)
        public_states.append(auto.status())

    monkeypatch.setattr(auto, "partial_planner_from_env", lambda: PartialPlanner(plan))
    monkeypatch.setattr(auto, "write_state", capture)
    monkeypatch.setattr(auto, "pid_alive", lambda pid: True)
    monkeypatch.setattr(auto, "deliver", lambda text, tid: {"ok": True})
    monkeypatch.setattr(full_duplex.FullDuplexListener, "start", lambda self: None)
    monkeypatch.setattr(full_duplex.FullDuplexListener, "next_utterance", read)
    monkeypatch.setattr(stt.TranscriptionClient, "transcribe", lambda *args, **kwargs: "停止监听")
    state = auto.run_auto("thread", handle_signals=False, full_duplex=True)

    assert any(
        item.get("partial_plan", {}).get("status") == "ready"
        and item["partial_plan"].get("text") == "准备打开设置"
        for item in states
    )
    assert any(
        item["partial_plan"]["status"] == "ready"
        and item["partial_plan"]["text"] == "准备打开设置"
        for item in public_states
    )
    assert public_states[-1]["partial_plan"] == {"status": "idle", "text": None}
    assert public_states[-1]["partial_transcript"] == ""
    assert state["partial_plan"] == {"status": "idle", "text": None}
    assert state["partial_transcript"] == ""


def test_public_status_hides_partial_preview_from_stopped_listener():
    auto.write_state({
        "pid": 321,
        "status": "listening",
        "partial_transcript": "打开设",
        "partial_plan": {"status": "ready", "text": "准备打开设置", "generation": 2},
    })
    public = auto._public_state(auto.read_state(), alive=False)

    assert public["partial_transcript"] == ""
    assert public["partial_plan"] == {"status": "idle", "text": None}
