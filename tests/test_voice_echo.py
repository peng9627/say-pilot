"""TTS 回声抑制：朗读窗口标记、陈旧标记与录音暂停。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import types

import pytest

from say_pilot.voice import capture, echo, tts
from say_pilot.voice.endpoint import EndpointDetector
from say_pilot.voice.pipeline import listen_once


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(tmp_path / "say-pilot.conf"))
    return tmp_path


def _patch_tts_popen(monkeypatch, popen):
    isolated = types.SimpleNamespace(**vars(tts.subprocess))
    isolated.Popen = popen
    monkeypatch.setattr(tts, "subprocess", isolated)


def test_windows_pid_probe_does_not_send_console_control_event(monkeypatch):
    if os.name != "nt":
        pytest.skip("Windows 进程句柄分支")

    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        with monkeypatch.context() as patch:
            patch.setattr(
                echo.os,
                "kill",
                lambda *args: pytest.fail("Windows 进程探测不得调用 os.kill"),
            )
            assert echo._pid_alive(child.pid) is True
    finally:
        child.terminate()
        child.wait(timeout=5)


def test_speak_marks_echo_window_during_playback_and_tail(monkeypatch):
    seen = {}

    class Proc:
        def poll(self):
            seen.setdefault("during", echo.is_speaking())
            return 0

    def fake_popen(cmd, **kwargs):
        seen["cmd"] = cmd
        return Proc()

    monkeypatch.setattr(tts.sys, "platform", "darwin")
    monkeypatch.setattr(tts.shutil, "which", lambda name: "/usr/bin/say")
    _patch_tts_popen(monkeypatch, fake_popen)

    assert tts.speak("你好") is True
    assert seen["during"] is True
    assert echo.is_speaking() is True
    assert echo.is_speaking(now=time.time() + 5) is False


def test_scoped_interrupt_leaves_concurrent_playback_and_tail_intact():
    with echo.speaking(owner="alpha") as first:
        with echo.speaking(owner="beta") as second:
            assert echo.is_speaking_for("alpha") and echo.is_speaking_for("beta")
            echo.interrupt("alpha")
            assert echo.interrupted_since(first, owner="alpha")
            assert not echo.interrupted_since(second, owner="beta")
            assert not echo.is_speaking_for("alpha") and echo.is_speaking_for("beta")
    assert echo.is_speaking_for("beta") and not echo.is_speaking_for("alpha")
    echo.interrupt()
    assert echo.interrupted_since(second, owner="beta") and not echo.is_speaking()


def test_own_tail_does_not_override_another_live_player():
    with echo.speaking(owner="alpha"):
        pass
    with echo.speaking(owner="beta"):
        assert echo.should_suppress("alpha")
        assert not echo.should_suppress("beta")


def test_late_finish_cannot_shorten_another_window():
    with echo.speaking(owner="alpha"):
        with echo.speaking(owner="alpha"):
            pass
        assert echo.is_speaking(now=time.time() + 2)


def test_tts_explicit_session_ignores_other_interrupts(monkeypatch):
    class Proc:
        calls = 0

        def poll(self):
            self.calls += 1
            if self.calls == 1:
                assert tts.current_session_key() == "beta"
                echo.interrupt("alpha")
                return None
            return 0

    monkeypatch.setattr(tts.sys, "platform", "darwin")
    monkeypatch.setattr(tts.shutil, "which", lambda name: "/usr/bin/say")
    _patch_tts_popen(monkeypatch, lambda *args, **kwargs: Proc())
    assert tts.speak("继续播报", session_key="beta")


def test_interrupt_clears_speaking_window_for_listening():
    with echo.speaking() as started:
        assert echo.is_speaking() is True
        echo.interrupt()
        assert echo.is_speaking() is False
        assert echo.interrupted_since(started) is True
    assert echo.is_speaking() is False


def test_speak_terminates_playback_when_user_interrupts(monkeypatch):
    state = {"terminated": False}

    class Proc:
        returncode = None

        def poll(self):
            if state["terminated"]:
                self.returncode = -15
                return self.returncode
            echo.interrupt()
            return None

        def terminate(self):
            state["terminated"] = True

        def wait(self, timeout=None):
            self.returncode = -15
            return -15

        def kill(self):
            state["terminated"] = True

    monkeypatch.setattr(tts.sys, "platform", "darwin")
    monkeypatch.setattr(tts.shutil, "which", lambda name: "/usr/bin/say")
    _patch_tts_popen(monkeypatch, lambda cmd, **kwargs: Proc())

    assert tts.speak("很长的一段回答") is False
    assert state["terminated"] is True
    assert echo.is_speaking() is False


def test_previous_interrupt_does_not_cancel_later_speak(monkeypatch):
    echo.interrupt()
    time.sleep(0.01)

    class Proc:
        def poll(self):
            return 0

    monkeypatch.setattr(tts.sys, "platform", "darwin")
    monkeypatch.setattr(tts.shutil, "which", lambda name: "/usr/bin/say")
    _patch_tts_popen(monkeypatch, lambda cmd, **kwargs: Proc())

    assert tts.speak("你好") is True
    assert echo.is_speaking() is True


def test_stale_echo_window_from_dead_process_is_ignored(monkeypatch):
    now = time.time()
    echo.speaking_path().write_text(
        json.dumps({"pid": 424242, "started_at": now, "until": now + 60}),
        encoding="utf-8",
    )
    monkeypatch.setattr(echo, "_pid_alive", lambda pid: False)

    assert echo.is_speaking() is False


def _install_fake_sounddevice(monkeypatch, on_read=None):
    created = []

    class FakeStream:
        def __init__(self, **_kwargs):
            self.closed = False
            self.reads = 0
            created.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            self.closed = True
            return False

        def read(self, frames):
            self.reads += 1
            if on_read is not None:
                on_read(self.reads)
            return b"\x00\x00" * frames, False

    fake = types.SimpleNamespace(RawInputStream=FakeStream)
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    return created


def test_record_utterance_waits_out_echo_window_before_opening_mic(monkeypatch):
    created = _install_fake_sounddevice(monkeypatch)
    state = {"muted": True}

    def should_pause():
        if state["muted"]:
            state["muted"] = False
            return True
        return False

    pcm, reason = capture.record_utterance(
        EndpointDetector(max_ms=60), should_pause=should_pause
    )

    assert pcm == b"" and reason == "no_speech"
    assert len(created) == 1 and created[0].closed is True


def test_record_utterance_discards_audio_when_speaking_starts(monkeypatch):
    state = {"muted": False}
    created = _install_fake_sounddevice(
        monkeypatch, on_read=lambda _reads: state.update(muted=True)
    )

    pcm, reason = capture.record_utterance(
        EndpointDetector(max_ms=60), should_pause=lambda: state["muted"]
    )

    assert pcm == b"" and reason == "muted"
    assert created[0].closed is True and created[0].reads == 1


def test_record_utterance_echo_wait_respects_stop_event(monkeypatch):
    created = _install_fake_sounddevice(monkeypatch)
    stop = threading.Event()
    stop.set()

    pcm, reason = capture.record_utterance(
        EndpointDetector(max_ms=60), stop_event=stop, should_pause=lambda: True
    )

    assert pcm == b"" and reason == "cancelled" and created == []


def test_record_utterance_falls_back_to_device_default_sample_rate(monkeypatch):
    """WASAPI 设备拒绝 16 kHz 时退回设备默认采样率，再重采样回 16 kHz。

    实测 Windows WASAPI 麦克风只接受默认 48 kHz，16 kHz 打开报
    ``Invalid sample rate``（PaErrorCode -9997）；MME/DirectSound 会自动重采样。
    """
    opened_rates: list[int] = []
    created = []

    class FakeStream:
        def __init__(self, samplerate, blocksize, **_kwargs):
            opened_rates.append(int(samplerate))
            if int(samplerate) != 48000:
                raise RuntimeError(
                    "Error opening RawInputStream: Invalid sample rate [PaErrorCode -9997]"
                )
            self.blocksize = blocksize
            self.closed = False
            created.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            self.closed = True
            return False

        def read(self, frames):
            return b"\x00\x00" * frames, False

    fake = types.SimpleNamespace(
        RawInputStream=FakeStream,
        query_devices=lambda device=None, kind=None: {"default_samplerate": 48000.0},
    )
    monkeypatch.setitem(sys.modules, "sounddevice", fake)

    pcm, reason = capture.record_utterance(EndpointDetector(max_ms=60), device=15)

    assert opened_rates == [16000, 48000]
    assert created and created[0].blocksize == 48000 * 20 // 1000
    assert created[0].closed is True
    assert pcm == b"" and reason == "no_speech"


def test_record_utterance_reports_mic_error_when_open_fails_without_fallback(monkeypatch):
    class BadStream:
        def __init__(self, **_kwargs):
            raise RuntimeError("boom")

    fake = types.SimpleNamespace(RawInputStream=BadStream)
    monkeypatch.setitem(sys.modules, "sounddevice", fake)

    with pytest.raises(capture.MicError, match="打开麦克风失败"):
        capture.record_utterance(EndpointDetector(max_ms=60))


def test_listen_once_reports_muted_without_transcribing(monkeypatch):
    session = type("Session", (), {
        "sample_rate": 16000,
        "new_detector": lambda self, **kwargs: object(),
        "on_pause": staticmethod(lambda _pcm: None),
        "transcribe": lambda self, *a, **k: pytest.fail("静音窗口内不应转写"),
    })()
    monkeypatch.setattr(capture, "record_utterance", lambda *a, **k: (b"", "muted"))

    out = listen_once(object(), session=session)

    assert out["error"] == "MUTED" and out["muted"] is True
