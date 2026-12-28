"""Windows UIA 变更订阅的纯逻辑测试。

真实事件投递由 ``tests/test_uia.py`` 的 WPF 夹具覆盖；这里锁定通知映射、
桥接参数、返回形状与失败语义，保证跨平台单测不依赖 Windows 桌面。
"""

from __future__ import annotations

import json

import pytest

from say_pilot.types import ErrorCode, SayPilotError
from say_pilot.uia import observer as uia_observer
from say_pilot.uia import win as uia_win


def test_default_notifications_exclude_value_changes():
    names = uia_observer.normalize_notifications()
    assert "AutomationElementIdentifiers.NameProperty" in names
    assert "AutomationElementIdentifiers.BoundingRectangleProperty" in names
    assert "UIAStructureChanged" in names
    assert "UIAFocusChanged" in names
    assert "ValuePatternIdentifiers.ValueProperty" not in names


def test_ax_aliases_map_to_close_uia_events():
    names = uia_observer.normalize_notifications(
        ["AXTitleChanged", "AXLayoutChanged", "AXFocusedUIElementChanged"]
    )
    assert names == (
        "AutomationElementIdentifiers.NameProperty",
        "UIAStructureChanged",
        "UIAFocusChanged",
    )


def test_unknown_notification_is_rejected():
    with pytest.raises(SayPilotError) as caught:
        uia_observer.normalize_notifications(["NotARealNotification"])
    assert caught.value.code is ErrorCode.ACTION_UNSUPPORTED
    assert "NotARealNotification" in caught.value.message


def test_wait_change_passes_normalized_request_to_bridge(monkeypatch):
    calls: list[dict] = []

    def fake_run(action, window_id, **kwargs):
        calls.append({"action": action, "window_id": window_id, **kwargs})
        return {
            "ok": True,
            "pid": 4321,
            "registered": 2,
            "timed_out": True,
            "count": 0,
            "changes": [],
        }

    monkeypatch.setattr(uia_win, "_run", fake_run)
    result = uia_observer.wait_change(
        777,
        pid=4321,
        timeout=1.25,
        notifications=["AXTitleChanged", "UIAStructureChanged"],
        abort_check=lambda: False,
    )

    assert calls[0]["action"] == "wait_change"
    assert calls[0]["window_id"] == 777
    assert calls[0]["timeout"] >= 9.25
    assert calls[0]["extra_env"]["CU_UIA_WAIT_TIMEOUT_MS"] == "1250"
    assert json.loads(calls[0]["extra_env"]["CU_UIA_WAIT_NOTIFICATIONS"]) == [
        "AutomationElementIdentifiers.NameProperty",
        "UIAStructureChanged",
    ]
    assert callable(calls[0]["abort_check"])
    assert result == {
        "pid": 4321,
        "registered": 2,
        "timed_out": True,
        "count": 0,
        "changes": [],
    }


def test_single_change_object_is_normalized_to_list(monkeypatch):
    monkeypatch.setattr(
        uia_win,
        "_run",
        lambda *args, **kwargs: {
            "ok": True,
            "pid": 9,
            "registered": 7,
            "timed_out": True,
            "count": 99,
            "changes": {"notification": "UIAPropertyChanged"},
        },
    )

    result = uia_observer.wait_change(31, timeout=0.1)

    assert result["count"] == 1
    assert result["timed_out"] is False
    assert result["changes"][0]["notification"] == "UIAPropertyChanged"


def test_zero_registered_handlers_is_action_unsupported(monkeypatch):
    monkeypatch.setattr(
        uia_win,
        "_run",
        lambda *args, **kwargs: {
            "ok": True,
            "pid": 9,
            "registered": 0,
            "timed_out": True,
            "changes": [],
        },
    )

    with pytest.raises(SayPilotError) as caught:
        uia_observer.wait_change(31)
    assert caught.value.code is ErrorCode.ACTION_UNSUPPORTED


def test_pre_aborted_wait_skips_bridge(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("已取消时不应启动桥接进程")

    monkeypatch.setattr(uia_win, "_run", boom)
    result = uia_observer.wait_change(31, pid=9, abort_check=lambda: True)
    assert result["aborted"] is True
    assert result["changes"] == []
    assert result["timed_out"] is False


def test_bridge_abort_result_is_preserved(monkeypatch):
    monkeypatch.setattr(
        uia_win,
        "_run",
        lambda *args, **kwargs: {"ok": True, "aborted": True},
    )
    result = uia_observer.wait_change(31, pid=9, abort_check=lambda: False)
    assert result == {
        "pid": 9,
        "registered": 0,
        "timed_out": False,
        "count": 0,
        "changes": [],
        "aborted": True,
    }
