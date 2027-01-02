"""Hub 悬浮窗的设置和长消息布局。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest


def _require_tk():
    tk = pytest.importorskip("tkinter")
    try:
        probe = tk.Tk()
        probe.withdraw()
        probe.destroy()
    except tk.TclError as exc:
        pytest.skip(f"Tk 不可用：{exc}")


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
            )

        def settings(self) -> dict[str, str]:
            return dict(state)

        def apply_settings(self, **kwargs) -> dict[str, object]:
            calls.append(dict(kwargs))
            state.update(kwargs)
            self.cfg = SimpleNamespace(
                **state,
                state_dir=tmp_path / "state",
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

    hub = SimpleNamespace(cfg=SimpleNamespace(state_dir=tmp_path))
    widget = widget_module.HubWidget(hub)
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
