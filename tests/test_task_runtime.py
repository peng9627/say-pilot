from __future__ import annotations

import json
import os
import subprocess
from types import SimpleNamespace

import pytest

from say_pilot import task_runtime as task_runtime_module
from say_pilot.task_runtime import (
    PauseArbiter,
    ReceiptStage,
    TaskRuntime,
    TaskState,
    checkpoint,
    execution_scope,
    mark_dispatched,
)
from say_pilot.types import ErrorCode, Rect, SayPilotError
from say_pilot.voice import barge_in


def test_epoch_advance_turns_old_handle_into_session_reset():
    runtime = TaskRuntime()
    runtime.begin_task("alpha", "旧任务")
    runtime.ledger.bind(
        "alpha", "e1", pid=42, window_id=7, channel="ax",
        target_identity="Button:保存",
    )

    runtime.begin_task("alpha", "新任务")

    with pytest.raises(SayPilotError) as caught:
        runtime.validate_handle("alpha", "e1")
    assert caught.value.code is ErrorCode.SESSION_RESET


def test_same_action_id_replays_without_second_execution():
    runtime = TaskRuntime()
    execution, replay = runtime.begin_action(
        "alpha", action_id="act-1", fingerprint="target-a", goal="保存",
    )
    assert execution is not None and replay is None
    done = runtime.complete_action(execution, {"ok": True, "detail": "saved"})

    again, replay = runtime.begin_action(
        "alpha", action_id="act-1", fingerprint="target-a",
    )

    assert again is None and replay is not None
    assert replay["idempotent_replay"] is True
    assert replay["task_id"] == done["task_id"]
    assert replay["receipt"]["stage"] == ReceiptStage.COMPLETED

    with pytest.raises(SayPilotError) as caught:
        runtime.begin_action("alpha", action_id="act-1", fingerprint="target-b")
    assert caught.value.code is ErrorCode.IDEMPOTENCY_CONFLICT


def test_implicit_action_keeps_legacy_path_outside_interaction_probe():
    calls = []
    runtime = TaskRuntime(interaction_probe=lambda: calls.append("probe"))
    execution, replay = runtime.begin_action(
        "alpha", action_id="legacy-1", fingerprint="target-a",
    )

    assert execution is not None and replay is None
    with execution_scope(execution):
        checkpoint("before_dispatch")
    assert calls == []


def test_batch_handle_binding_rolls_back_on_persistence_failure(tmp_path, monkeypatch):
    runtime = TaskRuntime(state_path=tmp_path / "state.json")

    def fail_write(_payload):
        raise OSError("disk full")

    monkeypatch.setattr(runtime, "_atomic_write_locked", fail_write)
    with pytest.raises(SayPilotError) as caught:
        runtime.bind_handles(
            "alpha",
            [
                {"handle_id": "e1", "pid": 1, "window_id": 2,
                 "channel": "ax", "target_identity": "one"},
                {"handle_id": "e2", "pid": 1, "window_id": 2,
                 "channel": "ax", "target_identity": "two"},
            ],
        )

    assert caught.value.code is ErrorCode.INTERNAL
    assert runtime.ledger.validate_if_bound("alpha", "e1") is None
    assert runtime.ledger.validate_if_bound("alpha", "e2") is None


def test_batch_handle_binding_rolls_back_on_invalid_later_spec():
    runtime = TaskRuntime()

    with pytest.raises(TypeError):
        runtime.bind_handles(
            "alpha",
            [
                {"handle_id": "e1", "pid": 1, "window_id": 2,
                 "channel": "ax", "target_identity": "one"},
                {"unexpected": True},
            ],
        )

    assert runtime.ledger.validate_if_bound("alpha", "e1") is None


def test_confirmed_action_replay_does_not_require_consumed_ticket():
    runtime = TaskRuntime()
    task = runtime.begin_task("alpha", "点击")
    grant = runtime.issue_confirmation(
        "alpha", task.task_id, window_id=None,
        target_fingerprint="target", action="phone_tap",
    )
    execution, replay = runtime.begin_confirmed_action(
        "alpha", action_id="tap-1", fingerprint="same", task_id=task.task_id,
        confirmation_id=grant.grant_id, window_id=None,
        target_fingerprint="target", action="phone_tap",
    )
    assert execution is not None and replay is None
    runtime.complete_action(execution, {"ok": True})

    repeated, replay = runtime.begin_confirmed_action(
        "alpha", action_id="tap-1", fingerprint="same", task_id=task.task_id,
        confirmation_id=grant.grant_id, window_id=None,
        target_fingerprint="target", action="phone_tap",
    )

    assert repeated is None
    assert replay is not None and replay["idempotent_replay"] is True


def test_expired_confirmation_removal_is_persisted(tmp_path, monkeypatch):
    clock = {"now": 1_700_000_000.0}
    monkeypatch.setattr(task_runtime_module.time, "time", lambda: clock["now"])
    path = tmp_path / "state.json"
    runtime = TaskRuntime(state_path=path)
    task = runtime.begin_task("alpha", "点击")
    grant = runtime.issue_confirmation(
        "alpha", task.task_id, window_id=None,
        target_fingerprint="target", action="phone_tap", ttl=1,
    )
    clock["now"] += 2

    with pytest.raises(SayPilotError) as caught:
        runtime.consume_confirmation(
            "alpha", grant.grant_id, task_id=task.task_id, window_id=None,
            target_fingerprint="target", action="phone_tap",
        )

    assert caught.value.code is ErrorCode.RISKY_BLOCKED
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["grants"] == []


def test_interrupt_before_dispatch_rejects_action_without_side_effect():
    runtime = TaskRuntime()
    runtime.begin_task("alpha", "保存")
    execution, _ = runtime.begin_action(
        "alpha", action_id="act-1", fingerprint="target-a",
    )
    barge_in.arm("alpha")

    with execution_scope(execution), pytest.raises(SayPilotError) as caught:
        checkpoint("before_dispatch")

    assert caught.value.code is ErrorCode.VOICE_INTERRUPTED
    receipt = runtime.status("alpha")["receipts"][0]
    assert receipt["stage"] == ReceiptStage.REJECTED
    assert receipt["irreversible"] is False


def test_interrupt_after_dispatch_marks_receipt_uncertain_and_irreversible():
    runtime = TaskRuntime()
    runtime.begin_task("alpha", "提交")
    execution, _ = runtime.begin_action(
        "alpha", action_id="act-1", fingerprint="target-a",
    )
    with execution_scope(execution):
        mark_dispatched()
        barge_in.arm("alpha")
        with pytest.raises(SayPilotError) as caught:
            checkpoint("before_commit")

    assert caught.value.code is ErrorCode.VOICE_INTERRUPTED
    state = runtime.status("alpha")
    receipt = state["receipts"][0]
    assert receipt["stage"] == ReceiptStage.UNCERTAIN
    assert receipt["irreversible"] is True
    assert state["state"] == TaskState.UNCERTAIN


def test_uncertain_result_cannot_finish_or_auto_verify():
    runtime = TaskRuntime()
    runtime.begin_task("alpha", "提交")
    execution, _ = runtime.begin_action(
        "alpha", action_id="act-1", fingerprint="target-a",
    )
    runtime.complete_action(execution, {"ok": True, "uncertain": True})
    evidence = runtime.record_observation(
        "alpha", kind="ui_snapshot", pid=42, window_id=7,
        fingerprint="fresh", metadata={"bounds": Rect(0, 0, 10, 10).to_dict()},
    )

    with pytest.raises(SayPilotError) as finish:
        runtime.finish_task("alpha")
    assert finish.value.code is ErrorCode.NEEDS_USER
    with pytest.raises(SayPilotError) as verify:
        runtime.verify_task("alpha", None, evidence, True, [])
    assert verify.value.code is ErrorCode.NEEDS_USER
    with pytest.raises(SayPilotError) as next_action:
        runtime.begin_action("alpha", action_id="act-2", fingerprint="target-b")
    assert next_action.value.code is ErrorCode.NEEDS_USER


def test_rejected_result_blocks_task_and_cannot_be_finished():
    runtime = TaskRuntime()
    runtime.begin_task("alpha", "保存")
    execution, _ = runtime.begin_action(
        "alpha", action_id="act-rejected", fingerprint="target-a",
    )

    result = runtime.complete_action(
        execution, {"ok": False, "error": "ACTION_REJECTED"},
    )

    assert result["receipt"]["stage"] == ReceiptStage.REJECTED
    assert runtime.status("alpha")["state"] == TaskState.BLOCKED
    with pytest.raises(SayPilotError) as caught:
        runtime.finish_task("alpha")
    assert caught.value.code is ErrorCode.NEEDS_USER


def test_verify_requires_observation_after_last_action():
    runtime = TaskRuntime()
    runtime.begin_task("alpha", "保存")
    before = runtime.record_observation(
        "alpha", kind="ui_snapshot", pid=42, window_id=7, fingerprint="before",
    )
    execution, _ = runtime.begin_action(
        "alpha", action_id="act-1", fingerprint="target-a",
    )
    runtime.complete_action(execution, {"ok": True})

    with pytest.raises(SayPilotError) as stale:
        runtime.verify_task("alpha", None, before, True, [])
    assert stale.value.code is ErrorCode.STALE_EVIDENCE

    after = runtime.record_observation(
        "alpha", kind="ui_snapshot", pid=42, window_id=7, fingerprint="after",
    )
    task = runtime.verify_task("alpha", None, after, True, [{"ok": True}])
    assert task.state is TaskState.VERIFIED


def test_capture_evidence_rejects_changed_window_bounds():
    runtime = TaskRuntime()
    window = SimpleNamespace(
        pid=42, window_id=7, bounds=Rect(100, 100, 400, 300), title="T",
    )
    capture = SimpleNamespace(
        window=window, pixel_width=800, pixel_height=600, scale=2.0,
        path="missing.png",
    )
    runtime.record_capture("alpha", "img1", capture)
    moved = SimpleNamespace(
        pid=42, window_id=7, bounds=Rect(120, 100, 400, 300), title="T",
    )

    with pytest.raises(SayPilotError) as caught:
        runtime.validate_capture("alpha", "img1", moved)
    assert caught.value.code is ErrorCode.STALE_EVIDENCE


def test_weaker_resume_does_not_clear_stronger_pause():
    arbiter = PauseArbiter()
    arbiter.hold("alpha", "voice_pause", "语音暂停")
    arbiter.hold("alpha", "security", "需要安全确认")

    removed = arbiter.resume("alpha", up_to="voice_pause")

    assert removed == ["voice_pause"]
    assert arbiter.blocking("alpha").source == "security"


def test_invalidate_pause_cancels_active_task_and_advances_epoch():
    runtime = TaskRuntime()
    task = runtime.begin_task("alpha", "保存")
    before = runtime.ledger.epoch("alpha")

    result = runtime.pause("alpha", "stop", "用户点击停止", invalidate=True)

    assert result["cancelled_tasks"] == 1
    assert result["epoch"] == before + 1
    assert runtime.status("alpha", task.task_id)["state"] == TaskState.CANCELLED
    assert runtime.status("alpha")["pauses"][0]["source"] == "stop"


def test_task_state_restores_dispatched_receipt_and_blocks_new_dangerous_action(tmp_path):
    path = tmp_path / "state.json"
    runtime = TaskRuntime(state_path=path)
    task = runtime.begin_task("alpha", "提交付款")
    execution, _ = runtime.begin_action(
        "alpha", action_id="pay-1", fingerprint="payload-a", task_id=task.task_id,
        goal="提交付款", window_id=7, element_id="e1", action="press",
        target_fingerprint="付款按钮", dangerous=True,
    )
    runtime.mark_dispatched(execution)

    restored = TaskRuntime(state_path=path)

    receipt = restored.status("alpha", task.task_id)["receipts"][0]
    assert receipt["action_id"] == "pay-1"
    assert receipt["stage"] == ReceiptStage.DISPATCHED
    assert restored.persistence_status()["restored_records"] >= 2
    with pytest.raises(SayPilotError) as caught:
        restored.begin_action(
            "alpha", action_id="pay-2", fingerprint="payload-b", task_id=task.task_id,
            action="press", target_fingerprint="付款按钮", dangerous=True,
        )
    assert caught.value.code is ErrorCode.NEEDS_USER


def test_persisted_diagnostics_redact_credentials_and_plain_bodies(tmp_path):
    path = tmp_path / "state.json"
    runtime = TaskRuntime(state_path=path)
    runtime.begin_task("alpha", "password=hunter2 登录")
    runtime.record_observation(
        "alpha", kind="ui_snapshot", pid=1, window_id=2,
        fingerprint="digest", metadata={
            "token": "secret-token", "label": "账户余额 12345",
            "message": "api_key=abc123",
        },
    )

    content = path.read_text(encoding="utf-8")
    assert "hunter2" not in content
    assert "secret-token" not in content
    assert "abc123" not in content
    assert "账户余额 12345" not in content


def test_corrupt_task_state_fails_closed(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{broken", encoding="utf-8")

    with pytest.raises(SayPilotError) as caught:
        TaskRuntime(state_path=path)

    assert caught.value.code is ErrorCode.INTERNAL


def test_task_state_file_permissions_are_hardened(tmp_path):
    path = tmp_path / "state.json"
    runtime = TaskRuntime(state_path=path)
    runtime.begin_task("alpha", "保存")
    if os.name == "nt":
        granted = subprocess.run(
            ["icacls", str(path), "/grant", "*S-1-1-0:R"],
            capture_output=True,
            timeout=10,
        )
        assert granted.returncode == 0
    else:
        os.chmod(path, 0o644)

    restored = TaskRuntime(state_path=path)

    assert restored.persistence_status()["permission_hardened"] is True
    if os.name != "nt":
        assert path.stat().st_mode & 0o077 == 0
    else:
        listed = subprocess.run(
            ["icacls", str(path)],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        entries = [line for line in listed.stdout.splitlines() if ":(" in line]
        assert len(entries) == 1
        assert "(I)" not in entries[0]
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["schema"] == 1


def test_interleaved_runtimes_keep_other_sessions_and_modules(tmp_path):
    path = tmp_path / "state.json"
    first = TaskRuntime(state_path=path)
    second = TaskRuntime(state_path=path)

    alpha = first.begin_task("alpha", "搜索")
    beta = second.begin_task("beta", "滚动")
    first.set_module_state("android", {"cursor": 3})
    second.set_module_state("desktop", {"cursor": 5})

    restored = TaskRuntime(state_path=path)
    assert restored.status("alpha")["task_id"] == alpha.task_id
    assert restored.status("beta")["task_id"] == beta.task_id
    assert restored.get_module_state("android") == {"cursor": 3}
    assert restored.get_module_state("desktop") == {"cursor": 5}


def test_live_receipt_survives_other_process_writing_state(tmp_path):
    path = tmp_path / "state.json"
    first = TaskRuntime(state_path=path)
    task = first.begin_task("one", "继续滚动")
    execution, _ = first.begin_action(
        "one", action_id="scroll-1", fingerprint="scroll", task_id=task.task_id,
    )
    other = TaskRuntime(state_path=path)
    other.set_module_state("notes", {"count": 1})
    first.mark_dispatched(execution)
    assert first.status("one")["goal"] == "继续滚动"
    assert other.status("one")["receipts"][0]["stage"] == ReceiptStage.DISPATCHED
    assert first.get_module_state("notes") == {"count": 1}


def test_module_state_roundtrip_is_isolated_from_caller(tmp_path):
    path = tmp_path / "state.json"
    runtime = TaskRuntime(state_path=path)
    runtime.set_module_state("android", {"cursor": 3, "ids": ["a", "b"]})

    snapshot = runtime.get_module_state("android")
    snapshot["cursor"] = 99
    assert runtime.get_module_state("android")["cursor"] == 3

    restored = TaskRuntime(state_path=path)
    assert restored.get_module_state("android") == {"cursor": 3, "ids": ["a", "b"]}
    assert restored.get_module_state("missing") == {}


def test_module_state_old_state_file_without_field_still_loads(tmp_path):
    path = tmp_path / "state.json"
    runtime = TaskRuntime(state_path=path)
    runtime.begin_task("alpha", "保存")
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload.pop("module_state", None)
    path.write_text(json.dumps(payload), encoding="utf-8")

    restored = TaskRuntime(state_path=path)

    assert restored.get_module_state("android") == {}
    assert restored.status("alpha")["goal"] == "<redacted>"


def test_module_state_redacts_credentials_and_plain_bodies(tmp_path):
    path = tmp_path / "state.json"
    runtime = TaskRuntime(state_path=path)
    runtime.set_module_state("android", {
        "token": "{{SECRET_r6k2k0m9m2x1}}",
        "note": "password=hunter2 登录",
        "label": "账户余额 12345",
    })

    content = path.read_text(encoding="utf-8")
    assert "secret-token" not in content
    assert "hunter2" not in content
    assert "账户余额 12345" not in content
    assert runtime.get_module_state("android")["token"] == "<redacted>"


def test_module_state_rolls_back_when_persist_fails(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    runtime = TaskRuntime(state_path=path)
    runtime.set_module_state("android", {"cursor": 1})

    def broken_write(payload):
        raise OSError("disk full")

    monkeypatch.setattr(runtime, "_atomic_write_locked", broken_write)
    with pytest.raises(SayPilotError):
        runtime.set_module_state("android", {"cursor": 2})

    assert runtime.get_module_state("android") == {"cursor": 1}


def test_module_state_corrupt_payload_fails_closed(tmp_path):
    path = tmp_path / "state.json"
    runtime = TaskRuntime(state_path=path)
    runtime.set_module_state("android", {"cursor": 1})
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["module_state"] = {"android": "not-an-object"}
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(SayPilotError) as caught:
        TaskRuntime(state_path=path)

    assert caught.value.code is ErrorCode.INTERNAL


def test_module_state_rejects_invalid_namespace():
    runtime = TaskRuntime()
    with pytest.raises(SayPilotError):
        runtime.get_module_state("   ")
    with pytest.raises(SayPilotError):
        runtime.set_module_state("x" * 129, {})
    with pytest.raises(SayPilotError):
        runtime.set_module_state("android", ["not", "a", "dict"])  # type: ignore[arg-type]


def test_diagnostics_exposes_runtime_summary_without_bodies():
    runtime = TaskRuntime()
    runtime.begin_task("alpha", "secret goal")
    execution, _ = runtime.begin_action(
        "alpha", action_id="act-1", fingerprint="target-a",
        action="press", window_id=7, element_id="e1",
    )
    runtime.complete_action(
        execution, {
            "ok": True, "channel": "ax", "degraded": True,
            "degraded_from": "uia", "degraded_reason": "permission",
            "detail": "secret body",
        },
    )
    evidence = runtime.record_observation(
        "alpha", kind="ui_snapshot", pid=42, window_id=7,
        fingerprint="digest", metadata={"label": "secret label"},
    )
    runtime.verify_task(
        "alpha", None, evidence, True,
        [{"kind": "text", "ok": True, "reason": "secret reason"}],
        review={
            "outcome": "approve", "reason": "secret reviewer reason",
            "evidence_refs": [evidence.evidence_id],
        },
    )

    diagnostics = runtime.diagnostics("alpha")

    assert diagnostics["session_id"] == "alpha"
    assert diagnostics["state"] == "verified"
    assert diagnostics["action"]["action_id"] == "act-1"
    assert diagnostics["action"]["channel"] == "ax"
    assert diagnostics["action"]["degraded"] is True
    assert diagnostics["evidence"]["recent"][0]["evidence_id"] == evidence.evidence_id
    assert diagnostics["verification"]["checks"] == [{"kind": "text", "ok": True}]
    assert diagnostics["verification"]["review"] == {
        "outcome": "approve", "evidence_refs": [evidence.evidence_id],
    }
    serialized = json.dumps(diagnostics, ensure_ascii=False)
    assert "secret goal" not in serialized
    assert "secret body" not in serialized
    assert "secret label" not in serialized
    assert "secret reason" not in serialized


def test_diagnostics_without_task_returns_safe_session_state():
    diagnostics = TaskRuntime().diagnostics("alpha")

    assert diagnostics["session_id"] == "alpha"
    assert diagnostics["task_id"] is None
    assert diagnostics["action"] is None
    assert diagnostics["evidence"] == {"recent": [], "invalidated": []}
