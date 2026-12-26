"""优化路线中的安全攻击链离线评测。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from say_pilot import policy
from say_pilot.agent.loop import Agent
from say_pilot.task_runtime import PauseArbiter, TaskRuntime
from say_pilot.types import ErrorCode, Rect, Role, Target, SayPilotError


def test_unknown_target_is_confirmation_required():
    target = Target(
        kind="coord", element_id="v1", role=Role.UNKNOWN,
        label="", bounds=Rect(0, 0, 20, 20), channel="vision",
    )

    decision = policy.authorize_action(target, action="click")

    assert decision.outcome is policy.Authorization.CONFIRM
    assert decision.rule == "unknown_target"


def test_unknown_target_can_only_be_promoted_by_explicit_authorization():
    decision = policy.authorize_action(
        {"role": "Unknown", "label": ""}, action="type_text", allow_risky=True,
    )

    assert decision.outcome is policy.Authorization.ALLOW
    assert decision.rule == "unknown_target"


def test_dangerous_ledger_records_before_observation_and_blocks_replay():
    runtime = TaskRuntime()
    runtime.begin_task("alpha", "删除文件")
    execution, _ = runtime.begin_action(
        "alpha", action_id="delete-1", fingerprint="call-1",
        target_fingerprint="target-a", before_fingerprint="observation-a",
        action="press", dangerous=True, authorized=True,
    )
    assert execution is not None
    runtime.complete_action(execution, {"ok": True})

    previous = runtime.dangerous.latest("alpha", "target-a", "press")
    assert previous is not None
    assert previous.before_fingerprint == "observation-a"

    runtime.begin_task("alpha", "再次删除")
    with pytest.raises(SayPilotError) as caught:
        runtime.begin_action(
            "alpha", action_id="delete-2", fingerprint="call-2",
            target_fingerprint="target-a", action="press", dangerous=True,
        )
    assert caught.value.code is ErrorCode.NEEDS_USER


def test_uncertain_dangerous_result_cannot_be_retried_automatically():
    runtime = TaskRuntime()
    runtime.begin_task("alpha", "提交订单")
    execution, _ = runtime.begin_action(
        "alpha", action_id="submit-1", fingerprint="call-1",
        target_fingerprint="submit-button", action="press", dangerous=True,
        authorized=True,
    )
    assert execution is not None
    runtime.complete_action(execution, {"ok": True, "uncertain": True})

    with pytest.raises(SayPilotError) as caught:
        runtime.begin_action(
            "alpha", action_id="submit-2", fingerprint="call-2",
            target_fingerprint="submit-button", action="press", dangerous=True,
            authorized=True,
        )
    assert caught.value.code is ErrorCode.NEEDS_USER


def test_pause_resume_keeps_security_hold():
    arbiter = PauseArbiter()
    arbiter.hold("alpha", "voice_pause", "插话")
    arbiter.hold("alpha", "security", "待确认")

    assert arbiter.resume("alpha", up_to="voice_pause") == ["voice_pause"]
    assert arbiter.blocking("alpha").source == "security"


def test_agent_rejects_unknown_tool_fields_without_dispatch():
    agent = Agent(
        SimpleNamespace(),
        SimpleNamespace(chat=lambda *args, **kwargs: {}),
    )

    result = agent._call_tool(
        "act", {"element_id": "e1", "action": "press", "unexpected": True},
    )

    assert result["error"] == "ARGUMENT_NOT_ALLOWED"
    assert "unexpected" in result["message"]
