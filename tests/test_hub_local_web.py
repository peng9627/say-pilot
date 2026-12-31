"""Hub 本地网页入口的启停与悬浮窗控制。"""

from __future__ import annotations

import socket
import time
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

from say_pilot.hub import __main__ as hub_cli
from say_pilot.hub.config import HubConfig
from say_pilot.hub.local_web import LocalWebService


class _FakeServer:
    def __init__(self, url: str = "http://127.0.0.1:8765/") -> None:
        self._url = url
        self.start_calls = 0
        self.stop_calls = 0

    @property
    def url(self) -> str:
        return self._url

    def start(self) -> int:
        self.start_calls += 1
        return 8765

    def stop(self) -> None:
        self.stop_calls += 1


def _require_tk():
    tk = pytest.importorskip("tkinter")
    try:
        probe = tk.Tk()
        probe.withdraw()
        probe.destroy()
    except tk.TclError as exc:
        pytest.skip(f"Tk 不可用：{exc}")


def _hub(web_users: str = "admin:test-pass") -> SimpleNamespace:
    return SimpleNamespace(cfg=SimpleNamespace(web_users=web_users))


def test_local_web_service_recreates_server_after_stop() -> None:
    created: list[_FakeServer] = []

    def factory(_hub: object, _cfg: object) -> _FakeServer:
        server = _FakeServer()
        created.append(server)
        return server

    service = LocalWebService(_hub(), server_factory=factory)
    assert service.configured is True
    assert service.running is False
    assert service.start() == "http://127.0.0.1:8765/"
    assert service.start() == "http://127.0.0.1:8765/"
    assert len(created) == 1
    assert created[0].start_calls == 1
    service.stop()
    assert service.running is False
    assert service.url == ""
    assert service.start() == "http://127.0.0.1:8765/"
    assert len(created) == 2
    assert created[0].start_calls == 1
    assert created[1].start_calls == 1


def test_local_web_service_uses_new_config_after_stop() -> None:
    old_cfg = SimpleNamespace(web_users="admin:old", web_port=1)
    new_cfg = SimpleNamespace(web_users="admin:new", web_port=2)
    hub = SimpleNamespace(cfg=old_cfg)
    configs: list[object] = []

    def factory(_hub: object, cfg: object) -> _FakeServer:
        configs.append(cfg)
        return _FakeServer()

    service = LocalWebService(hub, server_factory=factory)
    service.start()
    service.stop()
    hub.cfg = new_cfg
    service.start()

    assert configs == [old_cfg, new_cfg]


def test_local_web_service_retries_same_server_after_start_error() -> None:
    created: list[object] = []

    class FlakyServer(_FakeServer):
        def start(self) -> int:
            self.start_calls += 1
            if self.start_calls == 1:
                raise OSError(48, "address already in use")
            return 8765

    def factory(_hub: object, _cfg: object) -> FlakyServer:
        server = FlakyServer()
        created.append(server)
        return server

    service = LocalWebService(_hub(), server_factory=factory)
    with pytest.raises(OSError, match="address already in use"):
        service.start()
    assert service.running is False
    assert "address already in use" in service.error
    assert service.start() == "http://127.0.0.1:8765/"
    assert len(created) == 1
    assert created[0].start_calls == 2  # type: ignore[attr-defined]
    assert service.error == ""


def test_local_web_service_starts_and_releases_real_port(tmp_path) -> None:
    cfg = HubConfig(
        agent="codex",
        project=tmp_path,
        state_dir=tmp_path / "state",
        web_host="127.0.0.1",
        web_port=0,
        web_users="admin:test-pass",
    )
    listeners: list[object] = []
    hub = SimpleNamespace(
        cfg=cfg,
        add_listener=listeners.append,
        remove_listener=lambda callback: listeners.remove(callback),
    )
    service = LocalWebService(hub)
    try:
        url = service.start()
        parsed = urlparse(url)
        assert parsed.hostname == "127.0.0.1"
        with socket.create_connection((parsed.hostname, parsed.port), timeout=1):
            pass
        assert len(listeners) == 1
        service.stop()
        with pytest.raises(OSError):
            socket.create_connection((parsed.hostname, parsed.port), timeout=0.2)
        service.start()
        assert len(listeners) == 1
    finally:
        service.stop()


def test_hub_widget_toggles_local_web_and_opens_browser(tmp_path, monkeypatch) -> None:
    _require_tk()

    from say_pilot.hub import widget as widget_module

    class Hub:
        def __init__(self) -> None:
            self.cfg = SimpleNamespace(
                agent="codex",
                project=tmp_path,
                state_dir=tmp_path / "state",
                web_users="admin:test-pass",
            )

        def add_listener(self, _callback) -> None:
            pass

        def remove_listener(self, _callback) -> None:
            pass

    hub = Hub()
    service = LocalWebService(hub, server_factory=lambda _hub, _cfg: _FakeServer())
    widget = widget_module.HubWidget(hub, local_web=service)
    widget._root.withdraw()
    opened: list[str] = []
    monkeypatch.setattr(widget_module.webbrowser, "open", lambda url: opened.append(url) or True)

    def wait_for_idle() -> None:
        deadline = time.monotonic() + 2.0
        while widget._local_web_busy and time.monotonic() < deadline:
            widget._root.update()
            time.sleep(0.01)
        widget._root.update()

    try:
        widget._root.update()
        assert widget._web_status.cget("text") == "已关闭"
        assert widget._local_web_open_button.cget("cursor") == "arrow"
        widget._open_local_web()
        assert opened == []
        widget._toggle_local_web()
        wait_for_idle()
        assert service.running is True
        assert widget._web_status.cget("text") == "已开启 · http://127.0.0.1:8765/"
        assert widget._local_web_button.cget("text") == "关闭本地网页"
        assert widget._local_web_open_button.cget("cursor") == "hand2"
        widget._open_local_web()
        assert opened == ["http://127.0.0.1:8765/"]
        widget._toggle_local_web()
        wait_for_idle()
        assert service.running is False
        assert widget._web_status.cget("text") == "已关闭"
        assert widget._local_web_open_button.cget("cursor") == "arrow"
    finally:
        widget._close()


def test_hub_widget_settings_saves_and_refreshes_header(tmp_path) -> None:
    _require_tk()

    from say_pilot.hub import widget as widget_module

    workspace = tmp_path / "workspace"
    project = workspace / "demo"
    project.mkdir(parents=True)
    calls: list[dict[str, str]] = []
    state = {
        "agent": "codex",
        "brain_model": "gpt-5-codex",
        "workspace": str(tmp_path),
        "project": str(tmp_path),
    }

    class Hub:
        def __init__(self) -> None:
            self.cfg = SimpleNamespace(
                **state,
                state_dir=tmp_path / "state",
                web_users="admin:test-pass",
            )

        def settings(self) -> dict[str, str]:
            return dict(state)

        def apply_settings(self, **kwargs) -> dict[str, object]:
            calls.append(dict(kwargs))
            state.update(kwargs)
            self.cfg = SimpleNamespace(
                **state,
                state_dir=tmp_path / "state",
                web_users="admin:test-pass",
            )
            return {
                "ok": True,
                "settings": dict(state),
                "new_session": True,
                "config_path": str(tmp_path / "say-pilot.conf"),
            }

        def add_listener(self, _callback) -> None:
            pass

        def remove_listener(self, _callback) -> None:
            pass

    widget = widget_module.HubWidget(Hub())
    widget._root.withdraw()
    try:
        widget._open_settings()
        assert widget._settings_window is not None
        assert widget._settings_model_entry.get() == "gpt-5-codex"
        assert widget._settings_project_entry.get() == ""
        widget._choose_settings_agent("claude")
        assert widget._settings_model_entry.get() == ""
        widget._settings_model_entry.insert(0, "claude-sonnet-4-5")
        widget._settings_workspace_entry.delete(0, "end")
        widget._settings_workspace_entry.insert(0, str(workspace))
        widget._settings_project_entry.insert(0, "demo")

        result = widget._save_settings()

        assert result and result["ok"] is True
        assert calls == [{
            "agent": "claude",
            "brain_model": "claude-sonnet-4-5",
            "workspace": str(workspace),
            "project": "demo",
        }]
        assert widget._settings_window is None
        assert widget._title_label.cget("text") == "say-pilot hub · 大脑 claude"
        assert widget._project_label.cget("text") == "demo"
        assert widget._answer.get("1.0", "end-1c") == "大脑：—"
        assert "重启后仍生效" in widget._status.cget("text")
    finally:
        widget._close()


def test_hub_widget_long_reply_keeps_footer_scrollable(tmp_path) -> None:
    _require_tk()

    from say_pilot.hub import widget as widget_module

    widget = widget_module.HubWidget(_hub())
    widget._root.withdraw()
    try:
        answer = "很长的回复" * 200
        widget._apply_event({
            "type": "brain.turn.completed",
            "answer": answer,
            "ok": True,
        })
        widget._root.update_idletasks()

        assert widget._footer.pack_info()["side"] == "bottom"
        assert int(widget._answer.cget("height")) == 6
        assert widget._answer.get("1.0", "end-1c") == f"大脑：{answer}"
        assert widget._footer.winfo_manager() == "pack"
    finally:
        widget._close()


def test_hub_widget_shows_local_web_start_error_and_retries(tmp_path) -> None:
    _require_tk()

    from say_pilot.hub import widget as widget_module

    class FlakyServer(_FakeServer):
        def start(self) -> int:
            self.start_calls += 1
            if self.start_calls == 1:
                raise OSError(48, "address already in use")
            return 8765

    server = FlakyServer()
    hub = SimpleNamespace(
        cfg=SimpleNamespace(
            agent="codex",
            project=tmp_path,
            state_dir=tmp_path / "state",
            web_users="admin:test-pass",
        ),
        add_listener=lambda _callback: None,
        remove_listener=lambda _callback: None,
    )
    service = LocalWebService(hub, server_factory=lambda _hub, _cfg: server)
    with pytest.raises(OSError, match="address already in use"):
        service.start()

    widget = widget_module.HubWidget(hub, local_web=service)
    widget._root.withdraw()

    def wait_for_idle() -> None:
        deadline = time.monotonic() + 2.0
        while widget._local_web_busy and time.monotonic() < deadline:
            widget._root.update()
            time.sleep(0.01)
        widget._root.update()

    try:
        widget._root.update()
        assert widget._web_status.cget("text").startswith("操作失败：")
        assert widget._local_web_button.cget("cursor") == "hand2"
        assert widget._local_web_open_button.cget("cursor") == "arrow"

        widget._toggle_local_web()
        wait_for_idle()
        assert service.running is True
        assert widget._web_status.cget("text") == "已开启 · http://127.0.0.1:8765/"
        assert server.start_calls == 2

        widget._toggle_local_web()
        wait_for_idle()
        assert service.running is False
        assert widget._web_status.cget("text") == "已关闭"
    finally:
        widget._close()


def test_command_widget_keeps_manual_local_web_in_cloud_mode(tmp_path, monkeypatch) -> None:
    from say_pilot.hub import local_web as local_web_module
    from say_pilot.hub import widget as widget_module

    captured: dict[str, object] = {}

    class FakeLocalWeb:
        def __init__(self, _hub) -> None:
            self.configured = True
            self.running = False
            self.url = ""
            self.start_calls = 0
            self.stop_calls = 0
            captured["local_web"] = self

        def start(self) -> str:
            self.start_calls += 1
            self.running = True
            self.url = "http://127.0.0.1:8765/"
            return self.url

        def stop(self) -> None:
            self.stop_calls += 1
            self.running = False
            self.url = ""

    class FakeWidget:
        def __init__(self, _hub, **kwargs) -> None:
            captured["widget_kwargs"] = kwargs

        def run(self) -> None:
            pass

    class FakeCloud:
        stopped = False

        def stop(self) -> None:
            self.stopped = True

    cloud = FakeCloud()
    cfg = SimpleNamespace(
        agent="codex",
        project=tmp_path,
        cloud_url="https://cloud.example",
        cloud_token="test-token",
    )
    monkeypatch.setattr(hub_cli, "_load_cfg", lambda _args: cfg)
    monkeypatch.setattr(hub_cli, "HubBrain", lambda _cfg: SimpleNamespace(cfg=cfg))
    monkeypatch.setattr(hub_cli, "_start_cloud", lambda _cfg, _hub: cloud)
    monkeypatch.setattr(local_web_module, "LocalWebService", FakeLocalWeb)
    monkeypatch.setattr(widget_module, "HubWidget", FakeWidget)
    monkeypatch.setattr(widget_module.webbrowser, "open", lambda url: True)
    args = SimpleNamespace(
        no_web=False,
        no_telegram=True,
        seconds=30.0,
        device=None,
        language=None,
        speak=True,
    )

    result = hub_cli.command_widget(args)

    local_web = captured["local_web"]
    kwargs = captured["widget_kwargs"]
    assert local_web.start_calls == 0  # type: ignore[attr-defined]
    assert local_web.stop_calls == 1  # type: ignore[attr-defined]
    assert kwargs["local_web"] is local_web
    assert kwargs["open_web_label"] == "云端网页"
    assert callable(kwargs["on_open_web"])
    assert cloud.stopped is True
    assert result["local_web"] is False
