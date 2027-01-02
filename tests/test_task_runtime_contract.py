"""任务运行时拆分前的公共入口、旧状态文件和回调契约。"""

from __future__ import annotations

import json

import pytest

from say_pilot import task_runtime as runtime
from say_pilot.types import ErrorCode, SayPilotError


def test_runtime_exports_keep_original_types_and_execution_context():
    ledger = runtime.SessionLedger()
    manager = runtime.TaskRuntime(ledger)
    assert manager.ledger is ledger
    assert isinstance(manager.arbiter, runtime.PauseArbiter)
    assert isinstance(manager.dangerous, runtime.DangerousActionLedger)
    task = manager.begin_task("one", "打开面板")
    assert isinstance(task, runtime.TaskRecord)
    assert task.state is runtime.TaskState.PLANNING
    handle = manager.bind_handle(
        "one", "e1", pid=1, window_id=2, channel="ax", target_identity="panel",
    )
    assert isinstance(handle, runtime.HandleRecord)
    evidence = manager.record_observation(
        "one", kind="ui_snapshot", pid=1, window_id=2, fingerprint="panel",
    )
    assert isinstance(evidence, runtime.EvidenceRecord)
    execution, _ = manager.begin_action("one", action_id="open", fingerprint="panel")
    other, _ = manager.begin_action("two", action_id="open", fingerprint="panel")
    assert isinstance(execution, runtime.ActionExecution)
    assert isinstance(execution.receipt, runtime.ActionReceipt)
    with runtime.execution_scope(execution):
        with runtime.execution_scope(other):
            runtime.checkpoint("before_dispatch")
            runtime.mark_dispatched()
        assert other.receipt.stage is runtime.ReceiptStage.DISPATCHED
        assert execution.receipt.stage is runtime.ReceiptStage.ACCEPTED
        runtime.mark_dispatched()
    assert execution.receipt.stage is runtime.ReceiptStage.DISPATCHED


def test_schema_one_replays_existing_receipt_and_preserves_holds(tmp_path):
    # 直接构造已有安装的文件，避免序列化与反序列化同时改变而未被发现。
    path = tmp_path / "task.json"
    payload = {
        "schema": 1, "seq": 8, "action_seq": {"s": 1}, "latest": {"s": "t"},
        "tasks": [{
            "task_id": "t", "session_id": "s", "state": "completed",
            "epoch": 3, "goal": "<redacted>", "actions": ["a"],
        }],
        "receipts": [{
            "task_id": "t", "action_id": "a", "stage": "completed",
            "fingerprint": "panel", "action": "click", "result": {"ok": True},
        }],
        "ledger": {"sessions": [{"session_id": "s", "epoch": 3}]},
        "holds": [{"session_id": "s", "source": "stop"}],
        "dangerous": [{
            "session_id": "s", "task_id": "t", "action_id": "a",
            "action": "click", "target_fingerprint": "panel",
            "outcome": "completed", "created_at": 1,
        }],
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    manager = runtime.TaskRuntime(state_path=path)
    assert manager.ledger.epoch("s") == 3
    assert manager.resume("s", up_to="voice_pause") == []
    assert manager.arbiter.blocking("s").source == "stop"
    previous = manager.dangerous.latest("s", "panel", "click")
    assert isinstance(previous, runtime.DangerousActionRecord)
    replay = manager.replay_action("s", action_id="a", fingerprint="panel")
    assert replay["idempotent_replay"]
    assert replay["receipt"]["stage"] == "completed"
    with pytest.raises(SayPilotError) as caught:
        manager.replay_action("s", action_id="a", fingerprint="different")
    assert caught.value.code is ErrorCode.IDEMPOTENCY_CONFLICT
    manager.persist()
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["schema"] == 1
    assert saved["action_seq"] == payload["action_seq"]
    assert saved["receipts"][0]["action_id"] == "a"
    assert saved["holds"][0]["source"] == "stop"
    assert runtime.TaskRuntime(state_path=path).status("s") == manager.status("s")


def test_grants_and_handles_survive_external_reload_and_failed_mutation(tmp_path, monkeypatch):
    path = tmp_path / "task.json"
    manager = runtime.TaskRuntime(state_path=path)
    task = manager.begin_task("s", "提交")
    grant = manager.issue_confirmation(
        "s", task.task_id, window_id=4, target_fingerprint="button", action="press",
    )
    assert isinstance(grant, runtime.ConfirmationGrant)
    handle = manager.bind_handle(
        "s", "e1", pid=1, window_id=4, channel="ax", target_identity="button",
    )
    runtime.TaskRuntime(state_path=path).set_module_state("example", {"count": 2})

    def fail(_payload):
        raise OSError("storage unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(manager, "_atomic_write_locked", fail)
        with pytest.raises(SayPilotError) as caught:
            manager.consume_confirmation(
                "s", grant.grant_id, task_id=task.task_id, window_id=4,
                target_fingerprint="button", action="press",
            )
        assert caught.value.code is ErrorCode.INTERNAL
    assert manager.active_task("s") is task
    assert manager.ledger.validate("s", "e1") is handle
    assert manager.get_module_state("example") == {"count": 2}
    manager.consume_confirmation(
        "s", grant.grant_id, task_id=task.task_id, window_id=4,
        target_fingerprint="button", action="press",
    )
    assert json.loads(path.read_text(encoding="utf-8"))["grants"] == []
