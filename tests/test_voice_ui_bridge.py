"""桌面桥接：固定会话、Hub 监听事件和云端中继。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from say_pilot.voice import ui_bridge


class FakeLoop:
    def __init__(self, hub, **kwargs):
        self.hub = hub
        self.options = kwargs
        self.active = False
        self.starts = 0
        self.stops = 0
        self.on_event = kwargs["on_event"]

    @property
    def running(self):
        return self.active

    def start(self):
        if self.active:
            return False
        self.active = True
        self.starts += 1
        return True

    def stop(self):
        self.stops += 1
        self.active = False

    def wait(self, timeout=None):
        return None


def _bridge(tmp_path, monkeypatch):
    monkeypatch.setattr(ui_bridge.registry, "visible_sessions", lambda: [])
    loop_holder = {}

    def loop_factory(hub, **kwargs):
        loop = FakeLoop(hub, **kwargs)
        loop_holder["loop"] = loop
        return loop

    bridge = ui_bridge.VoiceUiBridge(start_services=False, voice_loop_factory=loop_factory)
    cfg = SimpleNamespace(project=tmp_path, cloud_url="", cloud_token="")
    bridge._configure_hub(cfg, SimpleNamespace(name="fake-hub"))
    return bridge, loop_holder


def test_snapshot_always_contains_pinned_desktop_session(tmp_path, monkeypatch, capsys):
    bridge, _ = _bridge(tmp_path, monkeypatch)

    rows = bridge.snapshot(force=True)

    assert rows[0]["session_key"] == "desktop"
    assert rows[0]["kind"] == "desktop"
    assert rows[0]["pinned"] is True
    assert rows[0]["running"] is False


def test_desktop_toggle_starts_and_pauses_hub_voice_loop(tmp_path, monkeypatch):
    bridge, holder = _bridge(tmp_path, monkeypatch)

    started = bridge.command({"action": "toggle", "session_key": "desktop"})

    loop = holder["loop"]
    assert started["ok"] is True and started["running"] is True
    assert loop.starts == 1
    assert loop.options["session_key"] == "desktop"
    assert loop.options["source"] == "desktop"
    assert loop.options["speak_reply"] is True

    paused = bridge.command({"action": "toggle", "session_key": "desktop"})

    assert paused["ok"] is True and paused["running"] is False
    assert loop.stops == 1
    assert loop.starts == 1


def test_explicit_pause_does_not_restart_a_stopped_loop(tmp_path, monkeypatch):
    bridge, holder = _bridge(tmp_path, monkeypatch)
    bridge.command({"action": "toggle", "session_key": "desktop"})
    loop = holder["loop"]
    loop.active = False
    loop.on_event({"type": "stopped", "transcript": "停止监听"})

    result = bridge.command({"action": "toggle", "session_key": "desktop", "starting": False})

    assert result["ok"] is True and result["running"] is False
    assert loop.starts == 1 and not loop.running


def test_explicit_start_keeps_an_active_loop_running(tmp_path, monkeypatch):
    bridge, holder = _bridge(tmp_path, monkeypatch)
    command = {"action": "toggle", "session_key": "desktop", "starting": True}
    bridge.command(command)
    result = bridge.command(command)

    loop = holder["loop"]
    assert result["ok"] is True and result["running"] is True
    assert loop.starts == 1 and loop.stops == 0 and loop.running


def test_cloud_relay_starts_when_configured(tmp_path, monkeypatch):
    starts = []

    class RunningThread:
        def is_alive(self):
            return True

    class FakeRelay:
        def __init__(self, cfg, hub):
            self.cfg = cfg
            self.hub = hub

        def start(self):
            starts.append((self.cfg.cloud_url, self.hub))
            return RunningThread()

    bridge = ui_bridge.VoiceUiBridge(
        start_services=False,
        cloud_relay_factory=FakeRelay,
    )
    cfg = SimpleNamespace(
        project=tmp_path,
        cloud_url="https://example.test",
        cloud_token="test-cloud-credential",
    )
    hub = SimpleNamespace(name="fake-hub")

    bridge._configure_hub(cfg, hub)

    assert starts == [("https://example.test", hub)]
    cloud = bridge._services_snapshot()["cloud"]
    assert cloud["configured"] is True
    assert cloud["started"] is True
    assert cloud["running"] is True


def test_desktop_state_tracks_transcript_stream_and_answer(tmp_path, monkeypatch, capsys):
    bridge, holder = _bridge(tmp_path, monkeypatch)
    bridge.command({"action": "toggle", "session_key": "desktop"})
    loop = holder["loop"]

    loop.on_event({"type": "transcript", "text": "你好"})
    assert bridge._desktop_row()["last_transcript"] == "你好"

    loop.on_event({"type": "brain.text.delta", "text": "正在"})
    loop.on_event({"type": "brain.text.delta", "text": "处理"})
    row = bridge._desktop_row()
    assert row["last_result"]["message"] == "正在处理"
    assert row["last_event"] == "delta"
    assert row["sending"] is True

    loop.on_event({"type": "answer", "text": "处理完成"})
    loop.on_event({"type": "error", "message": "麦克风不可用"})
    row = bridge._desktop_row()
    assert row["last_result"]["message"] == "处理完成"
    assert row["last_error"] == "麦克风不可用"
    assert row["running"] is True

    loop.on_event({"type": "stopped", "transcript": "停止监听"})
    assert bridge._desktop_row()["running"] is False
