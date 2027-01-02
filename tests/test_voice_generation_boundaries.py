from __future__ import annotations

import threading
import time
from concurrent.futures import Future
from unittest.mock import Mock

from say_pilot.voice import barge_in, full_duplex
from say_pilot.voice.endpoint import EndpointEvent
from say_pilot.voice.pipeline import VoiceSession
from say_pilot.voice.widget import _bind_close


def _release_generation(key: str) -> None:
    try:
        barge_in.release(key, generation=barge_in.generation(key))
    except OSError:
        pass


def test_stt_watchdog_resets_worker_and_allows_a_new_task():
    started = threading.Event()
    release = threading.Event()

    class StalledRecognizer:
        calls = 0

        def transcribe(self, pcm, rate, language):
            del pcm, rate, language
            self.calls += 1
            if self.calls == 1:
                started.set()
                release.wait(2)
                return "旧 worker"
            return "新 worker"

    recognizer = StalledRecognizer()
    session = VoiceSession(recognizer, watchdog_seconds=0.1)
    try:
        first = session.prepare(b"old")
        assert first is not None and started.wait(1)
        deadline = time.monotonic() + 1
        while session._worker_generation == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert session._worker_generation == 1
        assert session.transcribe(b"new") == "新 worker"
        release.set()
    finally:
        release.set()
        session.close()


def test_replacing_a_queued_partial_allows_synchronous_cancel_callbacks(monkeypatch):
    session = VoiceSession(Mock())

    class QueuedFuture(Future):
        def cancel(self):
            # 旧实现此处会在 finish 回调里永久阻塞，先检查锁避免挂住测试进程。
            assert not session._state_lock.locked()
            return super().cancel()

    monkeypatch.setattr(session._pool, "submit", lambda *args: QueuedFuture())
    try:
        first = session.prepare_partial(b"first")
        second = session.prepare_partial(b"second")
        assert first.cancelled()
        assert second is session._partial_future and not second.done()
    finally:
        session.close()


def test_partial_watchdog_resubmits_only_the_unstarted_final(monkeypatch):
    started, release = threading.Event(), threading.Event()
    calls = []

    class Recognizer:
        def transcribe(self, pcm, rate, language):
            calls.append(pcm)
            if pcm == b"part":
                started.set()
                release.wait(5)
                return "预览"
            return "完整语句"

    session = VoiceSession(Recognizer(), watchdog_seconds=10)
    wait = session._wait_future

    def expire_partial_after_final_is_queued(future):
        if session._worker_generation == 0:
            assert not future.running()
            session._watch_future(partial, 0)
        return wait(future)

    monkeypatch.setattr(session, "_wait_future", expire_partial_after_final_is_queued)
    try:
        partial = session.prepare_partial(b"part")
        assert started.wait(2)
        assert session.transcribe(b"full") == "完整语句"
        assert calls == [b"part", b"full"]
    finally:
        release.set()
        session.close()


def test_old_generation_future_cannot_submit_a_transcript():
    key = "generation-boundary-test"
    session = VoiceSession(lambda: None, session_key=key)

    class Recognizer:
        def transcribe(self, pcm, rate, language):
            del pcm, rate, language
            return "旧句子"

    session.stt = Recognizer()
    try:
        future = session.prepare(b"old")
        assert future is not None
        old_generation = barge_in.generation(key)
        barge_in.arm(key)
        assert barge_in.generation(key) > old_generation
        assert session.transcribe(b"old", early=future) == ""
    finally:
        session.close()
        _release_generation(key)


def test_partial_callback_after_new_utterance_is_discarded():
    class NonCancellingFuture(Future):
        def cancel(self):
            return False

    first = NonCancellingFuture()
    second = NonCancellingFuture()
    futures = iter([first, second])
    listener = full_duplex.FullDuplexListener(
        session_key="partial-boundary-test",
        on_partial=lambda pcm, generation: next(futures),
    )

    listener._consume_events([EndpointEvent("pause", pcm=b"first")])
    listener._consume_events([EndpointEvent("speech_start")])
    listener._consume_events([EndpointEvent("pause", pcm=b"second")])
    first.set_result("旧 partial")
    assert listener.next_utterance(timeout=0) is None
    second.set_result("新 partial")
    item = listener.next_utterance(timeout=0)
    assert item and item["kind"] == "partial" and item["transcript"] == "新 partial"


def test_partial_generation_change_is_discarded():
    key = "partial-generation-test"
    future = Future()
    listener = full_duplex.FullDuplexListener(
        session_key=key,
        on_partial=lambda pcm, generation: future,
    )
    try:
        listener._consume_events([EndpointEvent("pause", pcm=b"audio")])
        barge_in.arm(key)
        future.set_result("过期 partial")
        assert listener.next_utterance(timeout=0) is None
    finally:
        listener.stop()
        _release_generation(key)


def test_partial_is_only_a_queue_hint_and_full_utterance_wins_when_full():
    listener = full_duplex.FullDuplexListener(session_key="partial-queue-test")
    for index in range(7):
        listener._enqueue({"pcm": bytes([index]), "generation": 0})
    listener._enqueue_partial({"kind": "partial", "transcript": "提示", "generation": 0})
    listener._enqueue({"pcm": b"complete", "generation": 0})

    items = [listener.next_utterance(timeout=0) for _ in range(8)]
    assert any(item and item.get("pcm") == b"complete" for item in items)
    assert not any(item and item.get("kind") == "partial" for item in items)


def test_legacy_single_argument_pause_callback_remains_compatible():
    seen = []
    listener = full_duplex.FullDuplexListener(on_pause=lambda pcm: seen.append(pcm))

    listener._consume_events([EndpointEvent("pause", pcm=b"audio")])

    assert seen == [b"audio"]


class _FakeRoot:
    def __init__(self):
        self.handlers = {}
        self.timers = []

    def protocol(self, name, callback):
        self.close_callback = callback

    def bind(self, name, callback):
        self.handlers[name] = callback

    def after(self, delay, callback):
        self.timers.append((delay, callback))


def test_single_escape_closes_after_delay_and_double_escape_pauses(monkeypatch):
    import say_pilot.voice.widget as widget

    root = _FakeRoot()
    close = Mock()
    pause = Mock()
    now = [10.0]
    monkeypatch.setattr(widget.sys, "platform", "linux")
    monkeypatch.setattr(widget.time, "monotonic", lambda: now[0])
    _bind_close(root, close, pause=pause)

    assert root.handlers["<Escape>"](None) == "break"
    assert close.call_count == 0 and pause.call_count == 0
    root.timers.pop()[1]()
    assert close.call_count == 1

    close.reset_mock()
    now[0] += 1
    root.handlers["<Escape>"](None)
    now[0] += 0.1
    root.handlers["<Escape>"](None)
    assert pause.call_count == 1 and close.call_count == 0
    root.timers.pop()[1]()
    assert close.call_count == 0


def test_floating_widget_escape_pause_route_and_panel_pause_callback(monkeypatch):
    import say_pilot.voice.widget as widget
    from say_pilot.voice.widget import FloatingVoiceWidget

    monkeypatch.setattr(widget.sys, "platform", "linux")
    floating = FloatingVoiceWidget.__new__(FloatingVoiceWidget)
    floating._auto_active = False
    floating._listening = True
    floating._pause = Mock()
    floating._pause_from_escape()
    floating._pause.assert_called_once_with("双击 Esc 已暂停")

    pause_all = Mock()
    root = _FakeRoot()
    close = Mock()
    _bind_close(root, close, pause=pause_all)
    root.handlers["<Escape>"](None)
    root.handlers["<Escape>"](None)
    pause_all.assert_called_once()
