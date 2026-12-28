"""``SayPilot.wait_change`` 的工具层契约。

覆盖参数解析、通知默认值、错误包装，以及 Windows 向 UIA observer、
macOS 向 AX observer 的平台分派；各底层观察器另有独立测试。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from say_pilot import mcp_server
from say_pilot.types import SayPilotError, ErrorCode


@pytest.fixture
def captured(monkeypatch):
    """拦住真正的 AXObserver，记录传下去的参数。"""
    calls: list[dict] = []

    def fake(pid, element=None, timeout=3.0, notifications=None, abort_check=None):
        calls.append({
            "pid": pid,
            "timeout": timeout,
            "notifications": tuple(notifications or ()),
            "abort_check": abort_check,
        })
        return {"pid": pid, "registered": 1, "timed_out": False, "count": 0, "changes": []}

    monkeypatch.setattr(mcp_server.ax_observer, "wait_change", fake)
    monkeypatch.setattr(
        mcp_server.win_mod, "get_window", lambda wid: type("W", (), {"pid": 4321, "window_id": wid})()
    )
    return calls


def test_window_id_resolves_pid(captured):
    out = mcp_server.SayPilot().wait_change(window_id=777, timeout=1.5)
    assert out["pid"] == 4321
    assert captured[0]["pid"] == 4321
    assert captured[0]["timeout"] == 1.5
    assert callable(captured[0]["abort_check"])


def test_pid_passthrough(captured):
    mcp_server.SayPilot().wait_change(pid=999)
    assert captured[0]["pid"] == 999


def test_default_notifications_exclude_value_changed():
    """AXValueChanged 会在滚动时光速触发，必须排除在默认集之外。"""
    assert "AXValueChanged" not in mcp_server._WAIT_NOTIFICATIONS
    assert "AXWindowResized" in mcp_server._WAIT_NOTIFICATIONS


def test_default_timeout_is_bounded(captured):
    mcp_server.SayPilot().wait_change(pid=1)
    assert 0 < captured[0]["timeout"] <= 3.0


def test_custom_notifications_override(captured):
    mcp_server.SayPilot().wait_change(pid=1, notifications=["AXTitleChanged"])
    assert captured[0]["notifications"] == ("AXTitleChanged",)


def test_missing_target_raises(captured):
    with pytest.raises(SayPilotError) as ei:
        mcp_server.SayPilot().wait_change()
    assert ei.value.code is ErrorCode.UNRESOLVABLE
    assert not captured


def test_windows_dispatches_to_uia_observer(monkeypatch):
    monkeypatch.setattr(mcp_server.plat, "WINDOWS", True)
    monkeypatch.setattr(mcp_server.plat, "MACOS", False)
    win = SimpleNamespace(pid=4321, window_id=777)
    calls: list[dict] = []

    def fake_uia(window_id, *, pid, timeout, notifications, abort_check):
        calls.append({
            "window_id": window_id,
            "pid": pid,
            "timeout": timeout,
            "notifications": tuple(notifications),
            "abort_check": abort_check,
        })
        return {"pid": pid, "changes": [], "timed_out": True}

    monkeypatch.setattr(
        mcp_server.win_mod, "get_window", lambda window_id: win
    )
    monkeypatch.setattr(
        mcp_server.uia_observer, "wait_change", fake_uia
    )

    mcp_server.SayPilot().wait_change(window_id=777, timeout=1.5)

    assert calls == [{
        "window_id": 777,
        "pid": 4321,
        "timeout": 1.5,
        "notifications": mcp_server.uia_observer.NOTIFICATIONS,
        "abort_check": calls[0]["abort_check"],
    }]
    assert callable(calls[0]["abort_check"])


def test_windows_pid_only_uses_resolved_frontmost_window(monkeypatch):
    monkeypatch.setattr(mcp_server.plat, "WINDOWS", True)
    monkeypatch.setattr(mcp_server.plat, "MACOS", False)
    win = SimpleNamespace(pid=555, window_id=888)
    calls: list[dict] = []

    monkeypatch.setattr(
        mcp_server.win_mod,
        "resolve_window",
        lambda window_id=None, pid=None: win,
    )
    monkeypatch.setattr(
        mcp_server.uia_observer,
        "wait_change",
        lambda window_id, **kwargs: calls.append({"window_id": window_id, **kwargs})
        or {"changes": []},
    )

    mcp_server.SayPilot().wait_change(
        pid=555, timeout=2.0, notifications=["AXTitleChanged"]
    )

    assert calls[0]["window_id"] == 888
    assert calls[0]["pid"] == 555
    assert calls[0]["notifications"] == ("AXTitleChanged",)


def test_windows_rejects_pid_window_mismatch_before_subscribe(monkeypatch):
    monkeypatch.setattr(mcp_server.plat, "WINDOWS", True)
    monkeypatch.setattr(mcp_server.plat, "MACOS", False)
    monkeypatch.setattr(
        mcp_server.win_mod,
        "get_window",
        lambda window_id: SimpleNamespace(pid=100, window_id=window_id),
    )
    monkeypatch.setattr(
        mcp_server.uia_observer,
        "wait_change",
        lambda *args, **kwargs: pytest.fail("pid 冲突时不应订阅"),
    )

    with pytest.raises(SayPilotError) as caught:
        mcp_server.SayPilot().wait_change(pid=200, window_id=777)
    assert caught.value.code is ErrorCode.UNRESOLVABLE
    assert "不属于同一进程" in caught.value.message


def test_windows_wait_change_invalidates_observation(monkeypatch):
    monkeypatch.setattr(mcp_server.plat, "WINDOWS", True)
    monkeypatch.setattr(mcp_server.plat, "MACOS", False)
    monkeypatch.setattr(
        mcp_server.win_mod,
        "get_window",
        lambda window_id: SimpleNamespace(pid=321, window_id=window_id),
    )
    monkeypatch.setattr(
        mcp_server.uia_observer,
        "wait_change",
        lambda *args, **kwargs: {
            "pid": 321,
            "changes": [{"notification": "UIAPropertyChanged"}],
        },
    )
    invalidated: list[str] = []
    pilot = mcp_server.SayPilot()
    monkeypatch.setattr(
        pilot,
        "_invalidate_observation",
        lambda reason="action": invalidated.append(reason),
    )

    pilot.wait_change(window_id=777)

    assert invalidated == ["notification"]
