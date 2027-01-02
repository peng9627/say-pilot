"""任务、证据、回执及授权记录。这里的 to_dict 定义调用方可见的数据。"""

from __future__ import annotations

import copy
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat().replace("+00:00", "Z")


class TaskState(StrEnum):
    ACCEPTED = "accepted"
    PLANNING = "planning"
    EXECUTING = "executing"
    WAITING_USER = "waiting_user"
    COMPLETED = "completed"
    VERIFIED = "verified"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"
    UNCERTAIN = "uncertain"


class ReceiptStage(StrEnum):
    ACCEPTED = "accepted"
    DISPATCHED = "dispatched"
    COMPLETED = "completed"
    VERIFIED = "verified"
    UNCERTAIN = "uncertain"
    REJECTED = "rejected"


@dataclass
class _SessionState:
    epoch: int = 0
    reason: str = "initialized"
    updated_at: float = field(default_factory=time.time)
    voice_generation: int | None = None


@dataclass
class HandleRecord:
    handle_id: str
    session_id: str
    epoch: int
    pid: int | None
    window_id: int | None
    channel: str
    target_identity: str
    created_at: float
    expires_at: float
    evidence_id: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "handle_id": self.handle_id, "session_id": self.session_id,
            "epoch": self.epoch, "pid": self.pid, "window_id": self.window_id,
            "channel": self.channel, "created_at": _iso(self.created_at),
        }


@dataclass
class Hold:
    source: str
    reason: str
    created_at: float
    priority: int


@dataclass
class EvidenceRecord:
    evidence_id: str
    kind: str
    session_id: str
    epoch: int
    action_seq: int
    observed_at: float
    expires_at: float
    pid: int | None = None
    window_id: int | None = None
    capture_id: str | None = None
    fingerprint: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "evidence_id": self.evidence_id, "kind": self.kind,
            "observed_at": _iso(self.observed_at), "session_id": self.session_id,
            "epoch": self.epoch, "action_seq": self.action_seq,
            "fingerprint": self.fingerprint,
        }
        if self.window_id is not None:
            out["window_id"] = self.window_id
        if self.pid is not None:
            out["pid"] = self.pid
        if self.capture_id is not None:
            out["capture_id"] = self.capture_id
        if self.metadata:
            out["meta"] = dict(self.metadata)
        return out


@dataclass
class ActionReceipt:
    action_id: str
    task_id: str
    session_id: str
    generation: int
    epoch: int
    fingerprint: str
    window_id: int | None
    element_id: str | None
    action: str
    stage: ReceiptStage = ReceiptStage.ACCEPTED
    irreversible: bool = False
    result: dict[str, Any] | None = None
    error: str | None = None
    before_fingerprint: str | None = None
    target_fingerprint: str | None = None
    dangerous: bool = False
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def to_dict(self, *, include_result: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "action_id": self.action_id, "task_id": self.task_id,
            "stage": str(self.stage), "generation": self.generation,
            "epoch": self.epoch, "window_id": self.window_id,
            "element_id": self.element_id, "action": self.action,
            "irreversible": self.irreversible, "created_at": _iso(self.created_at),
            "updated_at": _iso(self.updated_at),
        }
        if self.target_fingerprint is not None:
            out["target_fingerprint"] = self.target_fingerprint
        if self.before_fingerprint is not None:
            out["before_fingerprint"] = self.before_fingerprint
        if self.dangerous:
            out["dangerous"] = True
        if self.error:
            out["error"] = self.error
        if include_result and self.result is not None:
            out["result"] = copy.deepcopy(self.result)
        return out


@dataclass
class TaskRecord:
    task_id: str
    session_id: str
    generation: int
    epoch: int
    state: TaskState
    goal: str
    explicit: bool = True
    waiting_for: str | None = None
    hint: str | None = None
    actions: list[str] = field(default_factory=list)
    evidence: list[EvidenceRecord] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    last_action_seq: int = 0
    last_action_at: float = 0.0
    verification: dict[str, Any] | None = None
    cancel_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "task_id": self.task_id, "state": str(self.state),
            "goal": self.goal, "session_id": self.session_id,
            "generation": self.generation, "epoch": self.epoch,
            "waiting_for": self.waiting_for, "actions": list(self.actions),
            "evidence": [item.to_dict() for item in self.evidence],
            "created_at": _iso(self.created_at), "updated_at": _iso(self.updated_at),
        }
        if self.hint:
            out["hint"] = self.hint
        if self.verification is not None:
            out["verification"] = copy.deepcopy(self.verification)
        if self.cancel_reason:
            out["cancel_reason"] = self.cancel_reason
        return out


@dataclass(frozen=True)
class ConfirmationGrant:
    """绑定到一次任务目标的短期、有限次数授权票据。"""

    grant_id: str
    task_id: str
    session_id: str
    epoch: int
    window_id: int | None
    target_fingerprint: str
    action: str
    remaining_uses: int
    expires_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "confirmation_id": self.grant_id,
            "task_id": self.task_id,
            "epoch": self.epoch,
            "window_id": self.window_id,
            "target_fingerprint": self.target_fingerprint,
            "action": self.action,
            "remaining_uses": self.remaining_uses,
            "expires_at": _iso(self.expires_at),
        }


@dataclass(frozen=True)
class DangerousActionRecord:
    """危险动作前后摘要，用于诊断和阻止不确定结果的自动重试。"""

    action_id: str
    session_id: str
    task_id: str
    window_id: int | None
    target_fingerprint: str
    action: str
    before_fingerprint: str | None
    outcome: str
    created_at: float
