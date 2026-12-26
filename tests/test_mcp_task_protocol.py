"""MCP 任务协议端到端离线测试：epoch、幂等回执、插话闸门与验证证据。

全部外部界面都是替身：只验证 SayPilot 这一层的协议行为，不碰真实窗口。
"""

from __future__ import annotations

import inspect
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from say_pilot import mcp_server as srv
from say_pilot.ax import observer, provider
from say_pilot.task_runtime import mark_dispatched
from say_pilot.types import (
    ActionResult,
    ErrorCode,
    Rect,
    Role,
    SayPilotError,
    TreeSnapshot,
    TreeNode,
    WindowInfo,
)
from say_pilot.vision import capture as vision_capture
from say_pilot.voice import barge_in


WIN = WindowInfo(window_id=9, pid=7, app="Notes", title="笔记", bounds=Rect(0, 0, 800, 600))


@pytest.fixture
def desktop(monkeypatch, tmp_path):
    state = SimpleNamespace(
        win=WIN,
        nodes=[
            TreeNode(
                "e0", Role.BUTTON, label="保存", bounds=Rect(10, 10, 60, 24),
                actions=("press",), real_role="AXButton",
            ),
        ],
        dispatched=[],
        truncated=False,
    )

    class Observer:
        def __init__(self, pid, names):
            pass

        def add_app(self):
            return 0

        def run(self, timeout):
            return [], True

        def close(self):
            pass

    def snapshot(*args, **kwargs):
        roots = [replace(node, element_id=f"e{i}") for i, node in enumerate(state.nodes)]
        return (
            TreeSnapshot("ax", roots, node_count=len(roots), truncated=state.truncated),
            [],
        )

    def shoot(window_id, out_dir, fmt="png", max_dimension=None, region=None):
        win = state.win
        path = tmp_path / f"shot-{window_id}.png"
        vision_capture._pixel_bgra_to_png(20, 20, bytes(range(80)) * 20, path)
        return vision_capture.Capture(
            path, win, int(win.bounds.width * 2), int(win.bounds.height * 2), 2,
        )

    monkeypatch.setattr(observer, "Observer", Observer)
    monkeypatch.setattr(srv.permissions, "require_accessibility", lambda: None)
    monkeypatch.setattr(srv.win_mod, "get_window", lambda wid: state.win)
    monkeypatch.setattr(srv.win_mod, "frontmost_window_of_pid", lambda pid: state.win)
    monkeypatch.setattr(srv.win_mod, "frontmost_window", lambda: state.win)
    monkeypatch.setattr(srv.win_mod, "list_windows_by_pid", lambda pid: [state.win])
    monkeypatch.setattr(srv.screens, "describe_rect", lambda _: {})
    monkeypatch.setattr(provider, "snapshot", snapshot)
    monkeypatch.setattr(vision_capture, "capture_window", shoot)

    cu = srv.SayPilot(screenshot_dir=tmp_path, session_key="alpha")

    def fake_act(*, pid, window_id, element_id, action, value=None,
                 allow_risky=False, verify=False, quiet=True):
        state.dispatched.append(
            {"via": "act", "element_id": element_id, "action": action, "value": value}
        )
        return ActionResult(
            ok=True, element_id=element_id, action=str(action), channel="ax", elapsed_ms=1.0,
        )

    def fake_dispatch(target, pid, window_id, action, value=None,
                      allow_risky=False, verify=False, quiet=True):
        state.dispatched.append(
            {"via": "dispatch", "action": action, "value": value}
        )
        return ActionResult(
            ok=True, element_id=getattr(target, "element_id", ""),
            action=str(action), channel="ax", elapsed_ms=1.0,
        )

    monkeypatch.setattr(cu.dispatcher, "act", fake_act)
    monkeypatch.setattr(cu.dispatcher, "dispatch", fake_dispatch)
    state.cu = cu
    return state


def _observe(cu) -> str:
    out = cu.get_ui_tree(window_id=9, refresh=True, auto_vision=False)
    return out["roots"][0]["id"]


def test_task_status_exposes_safe_runtime_diagnostics(desktop):
    cu = desktop.cu
    cu.begin_task("secret goal")
    element_id = _observe(cu)

    cu.act(element_id, "press", action_id="act-1")

    runtime = cu.task_status()["diagnostics"]["runtime"]
    assert runtime["session_id"] == "alpha"
    assert runtime["action"]["action_id"] == "act-1"
    assert runtime["action"]["stage"] == "completed"
    assert "secret goal" not in json.dumps(runtime, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 会话级 epoch 失效
# ---------------------------------------------------------------------------


def test_begin_task_rejects_old_ax_handle_with_session_reset(desktop):
    cu = desktop.cu
    eid = _observe(cu)
    old = cu.begin_task("旧任务")

    cu.begin_task("新任务")

    with pytest.raises(SayPilotError) as caught:
        cu.act(eid, "press")
    assert caught.value.code is ErrorCode.SESSION_RESET
    assert desktop.dispatched == []
    assert cu.task_status(old["task_id"])["state"] == "cancelled"


def test_begin_task_rejects_old_vision_handle_with_session_reset(desktop):
    cu = desktop.cu
    reg = cu.register_points(
        9, [{"x": 100, "y": 100, "label": "保存", "role": "button"}]
    )
    vid = reg["registered"][0]["id"]
    cu.begin_task("新任务")

    with pytest.raises(SayPilotError) as caught:
        cu.act(vid, "click")
    assert caught.value.code is ErrorCode.SESSION_RESET
    assert desktop.dispatched == []


def test_begin_task_rejects_old_cdp_handle_with_session_reset(monkeypatch, tmp_path):
    from tests.test_cdp import _patch_cdp

    win = WindowInfo(
        window_id=9, pid=77, app="Google Chrome", title="t", bounds=Rect(0, 0, 800, 600)
    )
    monkeypatch.setattr(srv.win_mod, "get_window", lambda wid: win)
    monkeypatch.setattr(srv.win_mod, "list_windows_by_pid", lambda pid: [win])
    nodes = [
        TreeNode(
            element_id="", role=Role.BUTTON, label="搜索",
            elements_ref={"backendNodeId": 11, "nodeId": "2"},
        )
    ]
    _patch_cdp(monkeypatch, nodes)
    cu = srv.SayPilot(screenshot_dir=tmp_path, session_key="alpha")
    out = cu.get_ui_tree(window_id=9)
    assert out["channel"] == "cdp"
    cid = out["roots"][0]["id"]

    cu.begin_task("新任务")

    with pytest.raises(SayPilotError) as caught:
        cu.act(cid, "click")
    assert caught.value.code is ErrorCode.SESSION_RESET


def test_stop_task_advances_epoch_and_blocks_old_handle(desktop):
    cu = desktop.cu
    task = cu.begin_task("保存笔记")
    eid = _observe(cu)

    stopped = cu.stop_task(task["task_id"], reason="user_stop")
    assert stopped["state"] == "cancelled"

    with pytest.raises(SayPilotError) as caught:
        cu.act(eid, "press", task_id=task["task_id"])
    assert caught.value.code is ErrorCode.SESSION_RESET


def test_handle_from_another_session_is_rejected(desktop, monkeypatch):
    cu = desktop.cu
    eid = _observe(cu)
    monkeypatch.setattr(cu, "_session_key", "beta")

    with pytest.raises(SayPilotError) as caught:
        cu.act(eid, "press")
    assert caught.value.code is ErrorCode.SESSION_RESET


# ---------------------------------------------------------------------------
# 幂等回执
# ---------------------------------------------------------------------------


def test_same_action_id_replays_without_second_dispatch(desktop):
    cu = desktop.cu
    eid = _observe(cu)

    first = cu.act(eid, "press", action_id="act-1")
    assert first["ok"] is True
    assert first["receipt"]["stage"] == "completed"
    assert first["action_id"] == "act-1"

    again = cu.act(eid, "press", action_id="act-1")

    assert len(desktop.dispatched) == 1
    assert again["idempotent_replay"] is True
    assert again["task_id"] == first["task_id"]
    assert again["action_id"] == "act-1"
    assert again["receipt"]["stage"] == "completed"
    assert again["receipt"]["action_id"] == "act-1"


def test_same_action_id_on_another_target_is_idempotency_conflict(desktop):
    cu = desktop.cu
    desktop.nodes.append(
        TreeNode(
            "e1", Role.BUTTON, label="取消", bounds=Rect(90, 10, 60, 24),
            actions=("press",), real_role="AXButton",
        )
    )
    out = cu.get_ui_tree(window_id=9, refresh=True, auto_vision=False)
    first_id, second_id = (node["id"] for node in out["roots"])

    cu.act(first_id, "press", action_id="act-1")
    with pytest.raises(SayPilotError) as caught:
        cu.act(second_id, "press", action_id="act-1")
    assert caught.value.code is ErrorCode.IDEMPOTENCY_CONFLICT
    assert len(desktop.dispatched) == 1


def test_replay_wins_over_stale_handle(desktop):
    cu = desktop.cu
    eid = _observe(cu)
    first = cu.act(eid, "press", action_id="act-1")

    cu.get_ui_tree(window_id=9, refresh=True, auto_vision=False)

    again = cu.act(eid, "press", action_id="act-1")
    assert again["idempotent_replay"] is True
    assert again["task_id"] == first["task_id"]
    assert len(desktop.dispatched) == 1


def test_quick_replay_returns_full_original_result(desktop):
    cu = desktop.cu
    first = cu.quick("向下滚动三行", window_id=9, action_id="q-1")
    assert first["matched"] is True and first["ok"] is True
    assert first["receipt"]["stage"] == "completed"

    again = cu.quick("向下滚动三行", window_id=9, action_id="q-1")

    assert len(desktop.dispatched) == 1
    assert again["idempotent_replay"] is True
    assert again["matched"] is True and again["ok"] is True
    assert again["result"]["ok"] is True
    assert again["receipt"]["stage"] == "completed"


def test_sequence_replay_does_not_dispatch_twice(desktop):
    cu = desktop.cu
    steps = [{"text": "向下滚动三行"}]

    first = cu.act_sequence(steps, action_id="seq-1")
    assert first["ok"] is True and first["executed"] == 1
    assert len(desktop.dispatched) == 1

    again = cu.act_sequence(steps, action_id="seq-1")

    assert len(desktop.dispatched) == 1
    assert again["ok"] is True and again["executed"] == 1
    assert again["steps"][0]["result"]["idempotent_replay"] is True


def test_coerce_action_result_accepts_result_dict_and_test_double():
    result = ActionResult(ok=True, element_id="e0", action="press", channel="ax", elapsed_ms=1.5)
    assert srv.SayPilot._coerce_action_result(result)["ok"] is True
    assert srv.SayPilot._coerce_action_result({"ok": True}) == {"ok": True}
    assert srv.SayPilot._coerce_action_result(Mock(ok=True))["ok"] is True


# ---------------------------------------------------------------------------
# 插话闸门
# ---------------------------------------------------------------------------


def test_interrupt_before_dispatch_blocks_side_effect(desktop, monkeypatch):
    cu = desktop.cu
    eid = _observe(cu)
    original = cu.task_runtime.begin_action

    def begin_then_interrupt(*args, **kwargs):
        outcome = original(*args, **kwargs)
        barge_in.arm("alpha")
        return outcome

    monkeypatch.setattr(cu.task_runtime, "begin_action", begin_then_interrupt)

    with pytest.raises(SayPilotError) as caught:
        cu.act(eid, "press", action_id="act-1")
    assert caught.value.code is ErrorCode.VOICE_INTERRUPTED
    assert desktop.dispatched == []
    receipt = cu.task_status()["receipts"][0]
    assert receipt["stage"] == "rejected"
    assert receipt["irreversible"] is False


def test_interrupt_after_dispatch_marks_receipt_uncertain(desktop, monkeypatch):
    cu = desktop.cu
    eid = _observe(cu)

    def dispatch_then_interrupt(*, pid, window_id, element_id, action, value=None,
                                allow_risky=False, verify=False, quiet=True):
        desktop.dispatched.append({"via": "act", "element_id": element_id, "action": action})
        mark_dispatched()
        barge_in.arm("alpha")
        return ActionResult(
            ok=True, element_id=element_id, action=str(action), channel="ax", elapsed_ms=1.0,
        )

    monkeypatch.setattr(cu.dispatcher, "act", dispatch_then_interrupt)

    with pytest.raises(SayPilotError) as caught:
        cu.act(eid, "press", action_id="act-1")
    assert caught.value.code is ErrorCode.VOICE_INTERRUPTED
    assert caught.value.details.get("side_effect_possible") is True

    status = cu.task_status()
    receipt = status["receipts"][0]
    assert receipt["stage"] == "uncertain"
    assert receipt["irreversible"] is True
    assert status["state"] == "uncertain"


# ---------------------------------------------------------------------------
# 证据生命周期
# ---------------------------------------------------------------------------


def test_screenshot_capture_rejected_after_window_bounds_change(desktop):
    cu = desktop.cu
    shot = cu.screenshot(window_id=9)
    desktop.win = replace(WIN, bounds=Rect(40, 0, 800, 600))

    with pytest.raises(SayPilotError) as caught:
        cu.register_points(
            9, [{"x": 100, "y": 80}], pixel=True, capture_id=shot["capture_id"],
        )
    assert caught.value.code is ErrorCode.STALE_ELEMENT


def test_vision_handle_is_stale_after_an_action(desktop):
    cu = desktop.cu
    reg = cu.register_points(
        9, [{"x": 100, "y": 100, "label": "保存", "role": "button"}]
    )
    vid = reg["registered"][0]["id"]
    cu.act(vid, "click")

    with pytest.raises(SayPilotError) as caught:
        cu.act(vid, "click")
    assert caught.value.code is ErrorCode.STALE_EVIDENCE


def test_capture_is_stale_after_an_action(desktop):
    cu = desktop.cu
    shot = cu.screenshot(window_id=9)
    eid = _observe(cu)
    cu.act(eid, "press")

    with pytest.raises(SayPilotError) as caught:
        cu.register_points(
            9, [{"x": 100, "y": 80}], pixel=True, capture_id=shot["capture_id"],
        )
    assert caught.value.code is ErrorCode.STALE_ELEMENT


# ---------------------------------------------------------------------------
# 目标核验
# ---------------------------------------------------------------------------


def test_verify_task_is_blocked_until_fresh_observation_matches(desktop):
    cu = desktop.cu
    task = cu.begin_task("保存笔记")
    eid = _observe(cu)
    cu.act(eid, "press", action_id="save-1", task_id=task["task_id"])

    blocked = cu.verify_task(
        task_id=task["task_id"], checks=[{"kind": "present", "label": "已保存"}],
    )
    assert blocked["ok"] is False
    assert blocked["state"] == "blocked"
    assert blocked["waiting_for"] == "replan"

    desktop.nodes = [TreeNode("e0", Role.TEXT, label="已保存")]
    verified = cu.verify_task(
        task_id=task["task_id"], checks=[{"kind": "present", "label": "已保存"}],
    )
    assert verified["ok"] is True
    assert verified["state"] == "verified"
    assert verified["checks"][0]["ok"] is True


def test_verify_task_without_checks_or_failed_observation_is_blocked(desktop, monkeypatch):
    cu = desktop.cu
    task = cu.begin_task("保存笔记")

    empty = cu.verify_task(task_id=task["task_id"], window_id=9)
    assert empty["ok"] is False
    assert empty["state"] == "blocked"

    desktop.truncated = True
    truncated = cu.verify_task(
        task_id=task["task_id"], window_id=9,
        checks=[{"kind": "present", "label": "保存"}],
    )
    assert truncated["ok"] is False
    assert truncated["state"] == "blocked"
    desktop.truncated = False

    def broken(*args, **kwargs):
        raise SayPilotError(ErrorCode.WINDOW_NOT_FOUND, "窗口不存在")

    monkeypatch.setattr(cu, "get_ui_tree", broken)
    failed = cu.verify_task(
        task_id=task["task_id"], window_id=9,
        checks=[{"kind": "present", "label": "保存"}],
    )
    assert failed["ok"] is False
    assert failed["state"] == "blocked"


def test_verify_task_rejects_caller_supplied_pass_flag(desktop):
    cu = desktop.cu
    cu.begin_task("保存笔记")

    assert "checks_passed" not in inspect.signature(srv.SayPilot.verify_task).parameters
    with pytest.raises(TypeError):
        cu.verify_task(checks_passed=True)
    with pytest.raises(SayPilotError) as caught:
        cu.verify_task(
            window_id=9,
            checks=[{"kind": "present", "label": "保存", "checks_passed": True}],
        )
    assert caught.value.code is ErrorCode.UNRESOLVABLE


def test_sequence_unknown_fields_are_rejected_before_dispatch(desktop):
    cu = desktop.cu
    with pytest.raises(SayPilotError) as caught:
        cu.act_sequence([{"text": "向下滚动三行", "unexpected": True}])
    assert caught.value.code is ErrorCode.UNRESOLVABLE
    assert desktop.dispatched == []


def test_sequence_check_produces_step_done_from_fresh_observation(desktop):
    cu = desktop.cu
    eid = _observe(cu)

    out = cu.act_sequence([{
        "element_id": eid,
        "action": "press",
        "window_id": 9,
        "checks": [{"kind": "present", "label": "保存"}],
    }])

    assert out["ok"] is True
    assert out["step_done"] == [True]
    assert out["steps"][0]["step_done"] is True
    assert out["needs_replan"] is False
    assert out["steps"][0]["checks"][0]["ok"] is True


def test_sequence_check_failure_stops_and_requests_replan(desktop):
    cu = desktop.cu
    eid = _observe(cu)

    out = cu.act_sequence([
        {
            "element_id": eid,
            "action": "press",
            "window_id": 9,
            "checks": [{"kind": "present", "label": "已保存"}],
        },
        {"text": "向下滚动三行"},
    ], stop_on_error=False)

    assert out["ok"] is False
    assert out["executed"] == 1
    assert out["stopped_early"] is True
    assert out["needs_replan"] is True
    assert out["steps"][0]["step_done"] is False
    assert desktop.dispatched == [{"via": "act", "element_id": eid, "action": "press", "value": None}]


def test_dangerous_confirmation_is_bound_to_task_window_and_target(desktop):
    cu = desktop.cu
    desktop.nodes[0] = TreeNode(
        "e0", Role.BUTTON, label="删除", bounds=Rect(10, 10, 60, 24),
        actions=("press",), real_role="AXButton",
    )
    task = cu.begin_task("删除文件")
    eid = _observe(cu)

    with pytest.raises(SayPilotError) as caught:
        cu.act(eid, "press", task_id=task["task_id"], allow_risky=True)
    assert caught.value.code is ErrorCode.RISKY_BLOCKED
    assert desktop.dispatched == []

    grant = cu.confirm_action(eid, "press", task_id=task["task_id"])
    out = cu.act(
        eid, "press", task_id=task["task_id"], allow_risky=True,
        confirmation_id=grant["confirmation_id"],
    )
    assert out["ok"] is True
    assert len(desktop.dispatched) == 1

    with pytest.raises(SayPilotError) as caught:
        cu.act(
            eid, "press", task_id=task["task_id"], allow_risky=True,
            confirmation_id=grant["confirmation_id"],
        )
    assert caught.value.code in (ErrorCode.RISKY_BLOCKED, ErrorCode.NEEDS_USER, ErrorCode.STALE_EVIDENCE)
