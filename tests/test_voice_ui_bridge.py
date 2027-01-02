"""桌面桥接：固定会话、Hub 监听事件和云端中继。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from say_pilot import plugin_config
from say_pilot.hub import conversations
from say_pilot.hub.config import HubConfig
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


def test_desktop_session_label_includes_agent_and_project(tmp_path, monkeypatch):
    bridge, _ = _bridge(tmp_path, monkeypatch)
    project = tmp_path / "demo"
    cfg = SimpleNamespace(project=project, agent="codex", cloud_url="", cloud_token="")
    bridge._configure_hub(cfg, SimpleNamespace(name="fake-hub"))

    row = bridge._desktop_row()

    assert row["project"] == "codex · demo"
    assert row["agent"] == "codex"
    assert row["project_path"] == str(project)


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


def test_old_web_config_is_inert_and_does_not_block_desktop(tmp_path, monkeypatch):
    path = tmp_path / "say-pilot.conf"
    legacy = (
        'SAY_PILOT_HUB_WEB_HOST = "127.0.0.1"\n'
        'SAY_PILOT_HUB_WEB_PORT = "invalid"\n'
        'SAY_PILOT_HUB_WEB_USERS = "test:unused"\n'
        'SAY_PILOT_HUB_WEB_SECRET = "unused"\n'
    )
    path.write_text(legacy, encoding="utf-8")
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(path))
    monkeypatch.setenv("SAY_PILOT_HUB_WEB_PORT", "invalid")
    for key in ("CLOUD_URL", "CLOUD_TOKEN", "TELEGRAM_TOKEN", "BRAIN_MODEL"):
        monkeypatch.delenv("SAY_PILOT_HUB_" + key, raising=False)
    assert plugin_config.load_config().values == {}
    plugin_config.update_config({"SAY_PILOT_HUB_BRAIN_MODEL": "test-model"})
    assert path.read_text(encoding="utf-8").startswith(legacy)
    with pytest.raises(plugin_config.ConfigError):
        plugin_config.update_config({"SAY_PILOT_HUB_WEB_PORT": "8765"})

    cfg = HubConfig.load()
    assert cfg.brain_model == "test-model"
    assert not any(key.startswith("web_") for key in cfg.public_dict())
    bridge = ui_bridge.VoiceUiBridge(start_services=False)
    bridge._configure_hub(cfg, SimpleNamespace(cfg=cfg))
    services = bridge._services_snapshot()
    assert "web" not in services and "local_web" not in services
    assert not services["cloud"]["configured"]
    assert bridge.command({"action": "open_local_web"})["error"] == "UNKNOWN_ACTION"


def test_cloud_web_command_opens_configured_url(tmp_path, monkeypatch):
    class FakeRelay:
        def __init__(self, cfg, hub):
            self.cfg = cfg

        def start(self):
            return SimpleNamespace(is_alive=lambda: True)

        def stop(self):
            return None

    opened = []
    monkeypatch.setattr(ui_bridge.webbrowser, "open", lambda url: opened.append(url) or True)
    cfg = SimpleNamespace(
        project=tmp_path,
        cloud_url="https://cloud.example.test",
        cloud_token="token",
    )
    hub = SimpleNamespace(cfg=cfg)
    bridge = ui_bridge.VoiceUiBridge(start_services=False, cloud_relay_factory=FakeRelay, hub=hub)
    bridge._configure_hub(cfg, hub)

    result = bridge.command({"action": "open_cloud_web"})

    assert result["ok"] is True
    assert opened == [cfg.cloud_url]


def test_delete_conversation_syncs_cloud_record(tmp_path, monkeypatch):
    class FakeRelay:
        def __init__(self, cfg, hub):
            self.cfg = cfg

        def start(self):
            return SimpleNamespace(is_alive=lambda: True)

        def stop(self):
            return None

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    conversation_id = conversations.record_exchange(
        state_dir,
        "",
        source="desktop",
        user_text="要删除的问题",
        answer="要删除的回答",
    )
    synced = []

    def fake_sync_delete(cfg, conversation_id, *, host_id=""):
        synced.append((conversation_id, host_id))
        return {"ok": True}

    monkeypatch.setattr("say_pilot.hub.cloud.sync_delete", fake_sync_delete)
    cfg = SimpleNamespace(
        project=tmp_path,
        state_dir=state_dir,
        cloud_url="https://cloud.example.test",
        cloud_token="token",
        host_id="host-1",
    )
    hub = SimpleNamespace(cfg=cfg)
    bridge = ui_bridge.VoiceUiBridge(start_services=False, cloud_relay_factory=FakeRelay, hub=hub)
    bridge._configure_hub(cfg, hub)

    result = bridge.command({"action": "delete_conversation", "conversation_id": conversation_id})

    assert result["ok"] is True
    assert result["cloud_sync"]["ok"] is True
    assert synced == [(conversation_id, "host-1")]
    assert conversations.get_conversation(state_dir, conversation_id) is None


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


def test_settings_commands_round_trip_through_bridge(tmp_path, monkeypatch):
    monkeypatch.setattr(ui_bridge.registry, "visible_sessions", lambda: [])

    class FakeHub:
        def __init__(self):
            self.values = {
                "agent": "codex",
                "brain_model": "",
                "workspace": str(tmp_path),
                "project": str(tmp_path),
                "state_dir": str(tmp_path / "state"),
            }

        def settings(self):
            return dict(self.values)

        def apply_settings(self, **kwargs):
            self.values.update({key: str(value) for key, value in kwargs.items()})
            return {"ok": True, "settings": self.settings(), "new_session": True}

    bridge = ui_bridge.VoiceUiBridge(start_services=False, hub=FakeHub())

    current = bridge.command({"action": "get_settings"})
    assert current["ok"] is True
    assert current["settings"]["agent"] == "codex"
    assert Path(current["settings"]["state_dir"]) == tmp_path / "state"

    changed = bridge.command({
        "action": "apply_settings",
        "agent": "claude",
        "brain_model": "claude-sonnet",
        "workspace": str(tmp_path),
        "project": str(tmp_path),
        "state_dir": str(tmp_path / "next-state"),
    })
    assert changed["ok"] is True
    assert changed["settings"]["agent"] == "claude"
    assert Path(changed["settings"]["state_dir"]) == tmp_path / "next-state"


def test_chat_window_resume_and_reset_preserve_voice_and_history(tmp_path, monkeypatch):
    """从磁盘恢复当前记录和实时轮次。仅确认成功后清空面板，保留历史与麦克风。"""
    from say_pilot.hub.brain import HubBrain

    cfg = HubConfig(workspace=tmp_path, project=tmp_path, state_dir=tmp_path)
    hub = HubBrain(cfg)
    bridge = ui_bridge.VoiceUiBridge(hub=hub, start_services=False)
    monkeypatch.setattr(ui_bridge.registry, "visible_sessions", lambda: [])
    monkeypatch.setattr(bridge, "emit", lambda event: None)
    identifier = conversations.record_exchange(tmp_path, "test-chat", user_text="第一问", answer="第一答", source="desktop")
    bridge._desktop_state.update(
        running=True, sending=True, last_transcript="问题", stream_text="片段",
        activities=[{"title": "进度"}], last_result={"message": "片段"},
    )
    with monkeypatch.context() as mock:
        mock.setattr(hub, "active_snapshot", lambda: {"turn_id": "t1", "stream_text": "片段"})
        state = bridge.command({"action": "get_chat_state"})
        assert state["active"]["turn_id"] == "t1" and state["busy"]
        assert state["history"]["active_id"] == identifier
        mock.setattr(hub, "reset_session", lambda: {"ok": False, "message": "未确认"})
        assert not bridge.command({"action": "reset_session"})["ok"]
        assert bridge._desktop_state["last_transcript"] == "问题"
        assert bridge._desktop_state["stream_text"] == "片段"
    result = bridge.command({"action": "reset_session"})
    assert result["ok"] and result["history"]["active_id"] == ""
    assert result["history"]["conversations"][0]["id"] == identifier
    assert bridge._desktop_state["running"]
    for key in ("last_result", "last_transcript", "sending", "activities", "stream_text"):
        assert not bridge._desktop_state.get(key)


@pytest.mark.parametrize("source", ["web", "telegram"])
def test_chat_window_receives_external_turn_without_overwriting_voice(source, monkeypatch):
    bridge = ui_bridge.VoiceUiBridge(start_services=False)
    events = []
    monkeypatch.setattr(bridge, "emit", events.append)
    bridge._desktop_state["last_transcript"] = "本机转写"
    for kind in ("brain.turn.started", "brain.text.delta", "brain.turn.completed", "exchange"):
        bridge._on_hub_event({"type": kind, "source": source, "turn_id": "t1", "text": "外部输入"})
    assert [entry["type"] for entry in events] == ["chat.event"] * 3 + ["external.exchange"]
    assert [entry["event"]["type"] for entry in events[:3]] == [
        "brain.turn.started", "brain.text.delta", "brain.turn.completed",
    ]
    assert bridge._desktop_state["last_transcript"] == "本机转写"
