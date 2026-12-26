from __future__ import annotations

import hashlib
import time
from types import SimpleNamespace

import pytest

from say_pilot.android import (
    AndroidDeviceManager, AndroidError, AndroidState, AndroidTarget, PhoneService,
)
from say_pilot.task_runtime import TaskRuntime
from say_pilot.types import ErrorCode, SayPilotError
from tests.test_android import FakeBackend, SERIAL, SESSION


@pytest.fixture
def phone(monkeypatch, tmp_path):
    monkeypatch.setenv("SAY_PILOT_AUDIT_FILE", str(tmp_path / "audit.jsonl"))
    monkeypatch.delenv("SAY_PILOT_AUDIT_OFF", raising=False)
    backend = FakeBackend()
    state_path = tmp_path / "task-state.json"
    runtime = TaskRuntime(state_path=state_path)
    manager = AndroidDeviceManager(
        backend, allowed_packages={"com.example.app"}, evidence_ttl=30.0,
        runtime=runtime,
    )
    service = PhoneService(runtime, SESSION, manager=manager)
    return SimpleNamespace(
        backend=backend, runtime=runtime, manager=manager, service=service,
        state_path=state_path, audit=tmp_path / "audit.jsonl",
    )


def _start(phone, *, max_steps: int = 8, ttl_s: float = 300.0):
    return phone.service.start_session(
        SERIAL, "打开设置并搜索账户 bluebird", max_steps=max_steps, ttl_s=ttl_s,
    )


def _code(fn) -> ErrorCode:
    with pytest.raises(SayPilotError) as caught:
        fn()
    return caught.value.code


def test_session_start_keeps_only_instruction_digest_and_length(phone):
    instruction = "打开设置并搜索账户 bluebird"
    session = phone.service.start_session(SERIAL, instruction, max_steps=4, ttl_s=120)

    assert session["state"] == "planning" and session["steps_used"] == 0
    assert session["max_steps"] == 4 and session["steps_remaining"] == 4
    assert "instruction" not in session
    assert session["instruction_length"] == len(instruction)
    assert session["instruction_sha256"] == hashlib.sha256(instruction.encode()).hexdigest()

    status = phone.service.session_status(session["session_id"])
    assert status["session_id"] == session["session_id"]
    assert status["fresh_capture"] is False and status["active"] is True
    persisted = phone.state_path.read_text(encoding="utf-8")
    assert instruction not in persisted and "bluebird" not in persisted
    if phone.audit.exists():
        assert "bluebird" not in phone.audit.read_text(encoding="utf-8")


def test_session_step_requires_confirmation_replays_and_detects_conflicts(phone):
    session_id = _start(phone)["session_id"]
    shot = phone.service.screenshot(SERIAL, session_id)
    assert shot["session_state"] == "ready"
    assert phone.service.session_status(session_id)["fresh_capture"] is True

    assert _code(lambda: phone.service.session_step(
        session_id, "step-1", "phone_tap",
        capture_id=shot["capture_id"], x=5, y=6,
    )) is ErrorCode.ANDROID_CONFIRM_REQUIRED
    status = phone.service.session_status(session_id)
    assert status["steps_used"] == 1 and status["state"] == "ready"
    assert status["fresh_capture"] is True

    replay = phone.service.session_step(
        session_id, "step-1", "phone_tap",
        capture_id=shot["capture_id"], x=5, y=6,
    )
    assert replay["idempotent_replay"] is True
    assert replay["error"] == str(ErrorCode.ANDROID_CONFIRM_REQUIRED)
    assert phone.service.session_status(session_id)["steps_used"] == 1
    assert phone.backend.of("tap") == []

    assert _code(lambda: phone.service.session_step(
        session_id, "step-1", "phone_tap",
        capture_id=shot["capture_id"], x=7, y=6,
    )) is ErrorCode.IDEMPOTENCY_CONFLICT

    ticket = phone.service.confirm(
        SERIAL, "phone_tap", capture_id=shot["capture_id"], x=5, y=6,
        task_id=status["task_id"],
    )
    done = phone.service.session_step(
        session_id, "step-2", "phone_tap",
        capture_id=shot["capture_id"], x=5, y=6,
        confirmation_id=ticket["confirmation_id"],
    )
    assert done["ok"] is True and done["session_state"] == "planning"
    assert done["steps_used"] == 2 and done["steps_remaining"] == 6
    assert phone.backend.of("tap") == [("tap", SERIAL, 5, 6)]
    assert phone.service.session_status(session_id)["fresh_capture"] is False
    with pytest.raises(AndroidError) as stale:
        phone.manager.validate_evidence(SERIAL, shot["capture_id"], session=SESSION)
    assert stale.value.code is ErrorCode.ANDROID_STALE_EVIDENCE

    replayed = phone.service.session_step(
        session_id, "step-2", "phone_tap",
        capture_id=shot["capture_id"], x=5, y=6,
    )
    assert replayed["idempotent_replay"] is True and replayed["ok"] is True
    assert len(phone.backend.of("tap")) == 1
    assert phone.service.session_status(session_id)["steps_used"] == 2


def test_session_dispatches_every_phone_action_without_persisting_text(phone):
    session_id = _start(phone, max_steps=8)["session_id"]

    shot = phone.service.screenshot(SERIAL, session_id)
    task_id = phone.service.session_status(session_id)["task_id"]
    ticket = phone.service.confirm(SERIAL, "phone_nav", nav="back", task_id=task_id)
    result = phone.service.session_step(
        session_id, "nav-1", "phone_nav", nav="back",
        confirmation_id=ticket["confirmation_id"],
    )
    assert result["ok"] is True and phone.backend.of("nav") == [("nav", SERIAL, "back")]

    shot = phone.service.screenshot(SERIAL, session_id)
    ticket = phone.service.confirm(
        SERIAL, "phone_launch_app", package="com.example.app", task_id=task_id,
    )
    result = phone.service.session_step(
        session_id, "launch-1", "phone_launch_app", package="com.example.app",
        confirmation_id=ticket["confirmation_id"],
    )
    assert result["ok"] is True
    assert phone.backend.of("launch_app") == [("launch_app", SERIAL, "com.example.app")]

    shot = phone.service.screenshot(SERIAL, session_id)
    ticket = phone.service.confirm(
        SERIAL, "phone_input_text", capture_id=shot["capture_id"], text="hello",
        task_id=task_id,
    )
    result = phone.service.session_step(
        session_id, "input-1", "phone_input_text", capture_id=shot["capture_id"],
        text="hello", confirmation_id=ticket["confirmation_id"],
    )
    assert result["ok"] is True
    assert phone.backend.of("input_text") == [("input_text", SERIAL, "hello")]

    shot = phone.service.screenshot(SERIAL, session_id)
    ticket = phone.service.confirm(
        SERIAL, "phone_swipe", capture_id=shot["capture_id"],
        x=1, y=2, x2=3, y2=4, duration_ms=300, task_id=task_id,
    )
    result = phone.service.session_step(
        session_id, "swipe-1", "phone_swipe", capture_id=shot["capture_id"],
        x=1, y=2, x2=3, y2=4, duration_ms=300,
        confirmation_id=ticket["confirmation_id"],
    )
    assert result["ok"] is True
    assert phone.backend.of("swipe") == [("swipe", SERIAL, 1, 2, 3, 4, 300)]
    assert phone.service.session_status(session_id)["steps_used"] == 4
    assert "hello" not in phone.state_path.read_text(encoding="utf-8")


def test_invalid_text_and_package_do_not_consume_session_budget(phone):
    session_id = _start(phone)["session_id"]
    shot = phone.service.screenshot(SERIAL, session_id)

    assert _code(lambda: phone.service.session_step(
        session_id, "bad-text", "phone_input_text",
        capture_id=shot["capture_id"], text="line\nfeed",
    )) is ErrorCode.ANDROID_TEXT_UNSUPPORTED
    assert _code(lambda: phone.service.session_step(
        session_id, "bad-package", "phone_launch_app",
        package="not a package",
    )) is ErrorCode.ANDROID_PACKAGE_NOT_ALLOWED

    status = phone.service.session_status(session_id)
    assert status["steps_used"] == 0
    assert status["state"] == "ready"


def test_session_budget_is_consumed_by_rejections_and_cannot_be_reset(phone):
    session_id = _start(phone, max_steps=1)["session_id"]
    shot = phone.service.screenshot(SERIAL, session_id)

    assert _code(lambda: phone.service.session_step(
        session_id, "only-step", "phone_tap",
        capture_id=shot["capture_id"], x=5, y=6,
    )) is ErrorCode.ANDROID_CONFIRM_REQUIRED
    status = phone.service.session_status(session_id)
    assert status["steps_used"] == 1 and status["steps_remaining"] == 0
    assert status["state"] == "blocked" and status["reason"] == "budget_exhausted"

    assert _code(lambda: phone.service.session_step(
        session_id, "over-budget", "phone_tap",
        capture_id=shot["capture_id"], x=5, y=6,
    )) is ErrorCode.ANDROID_SESSION_BUDGET_EXHAUSTED
    assert _code(lambda: phone.service.send_instruction(
        session_id, "重置预算",
    )) is ErrorCode.ANDROID_SESSION_BUDGET_EXHAUSTED
    shot = phone.service.screenshot(SERIAL, session_id)
    assert shot["session_state"] == "blocked"
    assert phone.service.session_status(session_id)["reason"] == "budget_exhausted"


def test_new_instruction_keeps_budget_ttl_and_requires_fresh_capture(phone, monkeypatch):
    clock = {"now": 1_700_000_000.0}
    monkeypatch.setattr(time, "time", lambda: clock["now"])
    first = _start(phone, max_steps=3, ttl_s=20)
    session_id = first["session_id"]
    shot = phone.service.screenshot(SERIAL, session_id)
    assert _code(lambda: phone.service.session_step(
        session_id, "reject-1", "phone_tap",
        capture_id=shot["capture_id"], x=5, y=6,
    )) is ErrorCode.ANDROID_CONFIRM_REQUIRED

    updated = phone.service.send_instruction(session_id, "继续输入新的搜索词")
    assert updated["state"] == "planning" and updated["fresh_capture"] is False
    assert updated["steps_used"] == 1 and updated["max_steps"] == 3
    assert updated["expires_at"] == first["expires_at"]
    assert updated["revision"] > first["revision"]
    assert updated["instruction_sha256"] != first["instruction_sha256"]
    with pytest.raises(AndroidError) as stale:
        phone.manager.validate_evidence(SERIAL, shot["capture_id"], session=SESSION)
    assert stale.value.code is ErrorCode.ANDROID_STALE_EVIDENCE

    shot = phone.service.screenshot(SERIAL, session_id)
    assert shot["session_state"] == "ready"
    clock["now"] += 21
    expired = phone.service.session_status(session_id)
    assert expired["state"] == "expired" and expired["fresh_capture"] is False
    assert _code(lambda: phone.service.session_step(
        session_id, "late-step", "phone_tap",
        capture_id=shot["capture_id"], x=5, y=6,
    )) is ErrorCode.ANDROID_SESSION_EXPIRED
    assert _code(lambda: phone.service.send_instruction(
        session_id, "不能复活",
    )) is ErrorCode.ANDROID_SESSION_EXPIRED


def test_session_follows_task_cancellation_completion_and_context_changes(phone):
    first = _start(phone)
    phone.runtime.cancel_task(SESSION, first["task_id"], "user_stop")
    assert phone.service.session_status(first["session_id"])["state"] == "cancelled"

    second = _start(phone)
    phone.runtime.finish_task(SESSION, second["task_id"])
    assert phone.service.session_status(second["session_id"])["state"] == "completed"

    third = _start(phone)
    phone.runtime.begin_task(SESSION, "新的桌面任务")
    assert phone.service.session_status(third["session_id"])["state"] == "cancelled"


def test_uncertain_session_blocks_retry_and_can_only_be_explicitly_cancelled(phone):
    session_id = _start(phone)["session_id"]
    shot = phone.service.screenshot(SERIAL, session_id)
    task_id = phone.service.session_status(session_id)["task_id"]
    ticket = phone.service.confirm(
        SERIAL, "phone_tap", capture_id=shot["capture_id"], x=5, y=6,
        task_id=task_id,
    )
    phone.backend.fail["tap"] = AndroidError(ErrorCode.ANDROID_COMMAND_FAILED, "backend down")

    out = phone.service.session_step(
        session_id, "tap-uncertain", "phone_tap",
        capture_id=shot["capture_id"], x=5, y=6,
        confirmation_id=ticket["confirmation_id"],
    )
    assert out["uncertain"] is True and out["session_state"] == "uncertain"
    assert phone.service.session_status(session_id)["state"] == "uncertain"
    assert _code(lambda: phone.service.send_instruction(
        session_id, "自动重试",
    )) is ErrorCode.NEEDS_USER
    assert _code(lambda: phone.service.session_step(
        session_id, "tap-new", "phone_tap",
        capture_id=shot["capture_id"], x=5, y=6,
    )) is ErrorCode.NEEDS_USER

    cancelled = phone.service.cancel_session(session_id)
    assert cancelled["state"] == "cancelled"
    assert phone.runtime.status(SESSION, task_id)["state"] == "cancelled"
    replacement = _start(phone)
    assert replacement["state"] == "planning"


def test_session_restart_clears_capture_and_executing_becomes_uncertain(phone):
    session_id = _start(phone)["session_id"]
    old_shot = phone.service.screenshot(SERIAL, session_id)

    runtime = TaskRuntime(state_path=phone.state_path)
    backend = FakeBackend()
    manager = AndroidDeviceManager(
        backend, allowed_packages={"com.example.app"}, evidence_ttl=30.0,
        runtime=runtime,
    )
    service = PhoneService(runtime, SESSION, manager=manager)
    restored = service.session_status(session_id)
    assert restored["state"] == "planning" and restored["fresh_capture"] is False
    assert restored["reason"] == "restart_requires_fresh_capture"
    with pytest.raises(AndroidError) as stale:
        manager.validate_evidence(SERIAL, old_shot["capture_id"], session=SESSION)
    assert stale.value.code is ErrorCode.ANDROID_STALE_EVIDENCE
    assert service.screenshot(SERIAL, session_id)["session_state"] == "ready"


def test_restart_during_execution_is_uncertain_and_never_redispatches(phone):
    session_id = _start(phone)["session_id"]
    shot = phone.service.screenshot(SERIAL, session_id)
    prepared = phone.service.sessions.prepare_step(
        session_id, "prepared-1", "phone_tap", {
            "capture_id": shot["capture_id"], "x": 5, "y": 6,
            "x2": None, "y2": None, "duration_ms": 300,
            "text": None, "nav": None, "package": None,
        },
    )
    assert prepared.replay is None
    assert phone.service.session_status(session_id)["state"] == "executing"

    runtime = TaskRuntime(state_path=phone.state_path)
    backend = FakeBackend()
    manager = AndroidDeviceManager(
        backend, allowed_packages={"com.example.app"}, evidence_ttl=30.0,
        runtime=runtime,
    )
    service = PhoneService(runtime, SESSION, manager=manager)
    restored = service.session_status(session_id)
    assert restored["state"] == "uncertain"
    assert restored["reason"] == "restarted_during_execution"
    assert backend.of("tap") == []
    assert _code(lambda: service.session_step(
        session_id, "prepared-1", "phone_tap",
        capture_id=shot["capture_id"], x=5, y=6,
    )) is ErrorCode.NEEDS_USER


def test_session_device_loss_blocks_then_recovers_with_a_new_capture(phone):
    session_id = _start(phone)["session_id"]
    phone.service.screenshot(SERIAL, session_id)
    phone.backend.targets = []

    assert _code(lambda: phone.service.screenshot(SERIAL, session_id)) is ErrorCode.ANDROID_DEVICE_NOT_FOUND
    blocked = phone.service.session_status(session_id)
    assert blocked["state"] == "blocked" and blocked["fresh_capture"] is False

    phone.backend.targets = [AndroidTarget(SERIAL, AndroidState.DEVICE, "Pixel", "usb")]
    shot = phone.service.screenshot(SERIAL, session_id)
    assert shot["session_state"] == "ready"

    phone.backend.targets = []
    assert _code(lambda: phone.service.session_step(
        session_id, "offline-step", "phone_tap",
        capture_id=shot["capture_id"], x=1, y=1,
    )) is ErrorCode.ANDROID_DEVICE_NOT_FOUND
    status = phone.service.session_status(session_id)
    assert status["state"] == "blocked" and status["steps_used"] == 1
    replay = phone.service.session_step(
        session_id, "offline-step", "phone_tap",
        capture_id=shot["capture_id"], x=1, y=1,
    )
    assert replay["idempotent_replay"] is True
    assert phone.service.session_status(session_id)["steps_used"] == 1

    phone.backend.targets = [AndroidTarget(SERIAL, AndroidState.DEVICE, "Pixel", "usb")]
    assert phone.service.screenshot(SERIAL, session_id)["session_state"] == "ready"


def test_other_session_keys_cannot_access_the_session(phone):
    session_id = _start(phone)["session_id"]
    other = PhoneService(phone.runtime, "other-session", manager=phone.manager)
    assert _code(lambda: other.session_status(session_id)) is ErrorCode.ANDROID_SESSION_NOT_FOUND
