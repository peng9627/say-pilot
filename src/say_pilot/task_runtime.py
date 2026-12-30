"""任务生命周期、动作回执与会话级失效账本。

这一层不依赖任何平台 API。Dispatcher 在真正发送输入前调用 checkpoint，MCP
层负责创建任务并按 action_id 缓存回执，从而把“动作已发送”“动作完成”和
“用户目标已验证”分开表达。
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Iterator

from .types import ErrorCode, SayPilotError
from .voice import barge_in
from .voice._process import lifecycle_lock


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat().replace("+00:00", "Z")


def _session_key(session: str | None) -> str:
    return str(session or barge_in.DEFAULT_SESSION_KEY)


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


_ACTIVE_STATES = {
    TaskState.ACCEPTED, TaskState.PLANNING, TaskState.EXECUTING,
    TaskState.WAITING_USER, TaskState.BLOCKED,
}
_EPOCH_RESET_REASONS = {
    "new_instruction", "stop", "pause", "user_input", "worker_reset",
    "connection_reset", "reconnect", "handoff", "window_switch", "voice_interrupt",
}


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


class SessionLedger:
    """给 e*/v*/c*/capture 句柄记录 session、epoch 与来源通道。"""

    def __init__(self) -> None:
        self._sessions: dict[str, _SessionState] = {}
        self._handles: dict[tuple[str, str], HandleRecord] = {}
        self._tombstones: dict[tuple[str, str], tuple[HandleRecord, str]] = {}
        self._lock = threading.RLock()

    def _state(self, session: str | None) -> _SessionState:
        key = _session_key(session)
        return self._sessions.setdefault(key, _SessionState())

    def epoch(self, session: str | None) -> int:
        with self._lock:
            return self._state(session).epoch

    def summary(self, session: str | None) -> dict[str, Any]:
        with self._lock:
            state = self._state(session)
            active = sum(1 for (sid, _) in self._handles if sid == _session_key(session))
            return {
                "session_id": _session_key(session), "epoch": state.epoch,
                "reason": state.reason, "active_handles": active,
                "updated_at": _iso(state.updated_at),
            }

    def sync_voice_generation(self, session: str | None, current: int) -> str | None:
        """外部语音进程推进 generation 时，同步推进本地 epoch。"""
        with self._lock:
            state = self._state(session)
            if state.voice_generation is None:
                state.voice_generation = current
                return None
            if state.voice_generation == current:
                return None
            state.voice_generation = current
            self._advance_locked(session, "voice_interrupt")
            return "voice_interrupt"

    def advance(self, session: str | None, reason: str) -> int:
        with self._lock:
            return self._advance_locked(session, reason)

    def _advance_locked(self, session: str | None, reason: str) -> int:
        key = _session_key(session)
        state = self._state(key)
        state.epoch += 1
        state.reason = reason
        state.updated_at = time.time()
        for handle_key in [k for k in self._handles if k[0] == key]:
            record = self._handles.pop(handle_key)
            self._tombstones[handle_key] = (record, reason)
        if len(self._tombstones) > 4000:
            for handle_key in list(self._tombstones)[:1000]:
                self._tombstones.pop(handle_key, None)
        return state.epoch

    def bind(
        self, session: str | None, handle_id: str, *, pid: int | None,
        window_id: int | None, channel: str, target_identity: str,
        evidence_id: str | None = None, ttl: float = 30.0,
        metadata: dict[str, Any] | None = None,
    ) -> HandleRecord:
        with self._lock:
            key = _session_key(session)
            if (not isinstance(handle_id, str)
                    or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.:-]{0,127}", handle_id)):
                raise SayPilotError(
                    ErrorCode.UNRESOLVABLE,
                    "句柄编号格式无效",
                    "句柄编号只能以字母开头，并包含字母、数字、下划线、点、冒号或短横线",
                )
            if (key, handle_id) in self._handles:
                raise SayPilotError(
                    ErrorCode.UNRESOLVABLE,
                    f"句柄 {handle_id} 已在当前会话登记",
                    "重新观察后使用新的句柄编号，不能覆盖仍有效的句柄",
                )
            if not isinstance(channel, str) or not channel.strip():
                raise SayPilotError(ErrorCode.UNRESOLVABLE, "句柄通道不能为空")
            try:
                ttl_value = float(ttl)
            except (TypeError, ValueError) as exc:
                raise SayPilotError(ErrorCode.UNRESOLVABLE, "句柄 ttl 必须是正的有限数字") from exc
            if not math.isfinite(ttl_value) or ttl_value <= 0:
                raise SayPilotError(ErrorCode.UNRESOLVABLE, "句柄 ttl 必须是正的有限数字")
            if not isinstance(metadata, (dict, type(None))):
                raise SayPilotError(ErrorCode.UNRESOLVABLE, "句柄 metadata 必须是对象")
            state = self._state(key)
            now = time.time()
            record = HandleRecord(
                handle_id=handle_id, session_id=key, epoch=state.epoch, pid=pid,
                window_id=window_id, channel=channel,
                target_identity=str(target_identity), created_at=now,
                expires_at=now + ttl_value, evidence_id=evidence_id,
                metadata=dict(metadata or {}),
            )
            self._handles[(key, handle_id)] = record
            return record

    def validate_if_bound(
        self, session: str | None, handle_id: str,
    ) -> HandleRecord | None:
        """未登记的句柄交给旧调用路径判断；已登记或已失效的句柄必须过账本。"""
        key = _session_key(session)
        with self._lock:
            if ((key, handle_id) not in self._handles
                    and (key, handle_id) not in self._tombstones):
                return None
            return self.validate(key, handle_id)

    def validate(self, session: str | None, handle_id: str) -> HandleRecord:
        key = _session_key(session)
        with self._lock:
            record = self._handles.get((key, handle_id))
            if record is not None:
                if time.time() > record.expires_at:
                    self._handles.pop((key, handle_id), None)
                    self._tombstones[(key, handle_id)] = (record, "expired")
                    raise SayPilotError(
                        ErrorCode.STALE_ELEMENT, f"元素 {handle_id} 已超过句柄有效期",
                        "重新观察界面并获取新的编号",
                    )
                return record
            old = self._tombstones.get((key, handle_id))
            if old is None:
                raise SayPilotError(
                    ErrorCode.STALE_ELEMENT, f"元素 {handle_id} 不存在于当前会话账本",
                    "重新观察界面并获取新的编号",
                )
            _, reason = old
            if reason in _EPOCH_RESET_REASONS:
                raise SayPilotError(
                    ErrorCode.SESSION_RESET,
                    f"元素 {handle_id} 属于旧 epoch，已因 {reason} 失效",
                    "旧计划不能继续；从当前 generation 重新观察后再规划",
                )
            raise SayPilotError(
                ErrorCode.STALE_ELEMENT, f"元素 {handle_id} 因 {reason} 失效",
                "重新观察界面并获取新的编号",
            )

    def invalidate_scope(
        self, session: str | None, pid: int, window_id: int | None,
        prefixes: tuple[str, ...], reason: str = "snapshot_refreshed",
    ) -> int:
        key = _session_key(session)
        removed = 0
        with self._lock:
            for handle_key, record in list(self._handles.items()):
                if (handle_key[0] == key and record.pid == pid
                        and record.window_id == window_id
                        and record.handle_id.startswith(prefixes)):
                    self._handles.pop(handle_key, None)
                    self._tombstones[handle_key] = (record, reason)
                    removed += 1
        return removed


_HOLD_PRIORITY = {
    "confirm": 1, "window_left": 2, "voice_pause": 3,
    "user_input": 4, "stop": 5, "policy": 6, "security": 7,
}


@dataclass
class Hold:
    source: str
    reason: str
    created_at: float
    priority: int


class PauseArbiter:
    """暂停来源仲裁：恢复信号只能清除不高于自身优先级的 hold。"""

    def __init__(self) -> None:
        self._holds: dict[tuple[str, str], Hold] = {}
        self._lock = threading.RLock()

    def hold(self, session: str | None, source: str, reason: str = "") -> Hold:
        with self._lock:
            item = Hold(source, reason or source, time.time(), _HOLD_PRIORITY.get(source, 5))
            self._holds[(_session_key(session), source)] = item
            return item

    def release(self, session: str | None, source: str) -> bool:
        with self._lock:
            return self._holds.pop((_session_key(session), source), None) is not None

    def resume(self, session: str | None, up_to: str = "voice_pause") -> list[str]:
        ceiling = _HOLD_PRIORITY.get(up_to, 0)
        removed: list[str] = []
        with self._lock:
            key = _session_key(session)
            for hold_key, item in list(self._holds.items()):
                if hold_key[0] == key and item.priority <= ceiling:
                    self._holds.pop(hold_key, None)
                    removed.append(item.source)
        return removed

    def blocking(self, session: str | None) -> Hold | None:
        key = _session_key(session)
        with self._lock:
            items = [v for (sid, _), v in self._holds.items() if sid == key]
            return max(items, key=lambda item: item.priority, default=None)

    def snapshot(self, session: str | None) -> list[dict[str, Any]]:
        key = _session_key(session)
        with self._lock:
            return [
                {"source": v.source, "reason": v.reason, "priority": v.priority,
                 "created_at": _iso(v.created_at)}
                for (sid, _), v in self._holds.items() if sid == key
            ]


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


@dataclass
class ActionExecution:
    manager: "TaskRuntime"
    receipt: ActionReceipt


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


class DangerousActionLedger:
    """进程内危险动作因果账本，不保存标签或输入正文。"""

    def __init__(self) -> None:
        self._records: dict[tuple[str, str], DangerousActionRecord] = {}
        self._lock = threading.RLock()

    def record(
        self, *, action_id: str, session_id: str, task_id: str, window_id: int | None,
        target_fingerprint: str, action: str, before_fingerprint: str | None,
        outcome: str,
    ) -> DangerousActionRecord:
        item = DangerousActionRecord(
            action_id=action_id, session_id=session_id, task_id=task_id,
            window_id=window_id, target_fingerprint=target_fingerprint,
            action=action, before_fingerprint=before_fingerprint,
            outcome=outcome, created_at=time.time(),
        )
        with self._lock:
            self._records[(session_id, action_id)] = item
            if len(self._records) > 2000:
                for key in list(self._records)[:500]:
                    self._records.pop(key, None)
        return item

    def latest(self, session_id: str, target_fingerprint: str, action: str) -> DangerousActionRecord | None:
        with self._lock:
            candidates = [
                item for item in self._records.values()
                if item.session_id == session_id
                and item.target_fingerprint == target_fingerprint
                and item.action == action
            ]
            return max(candidates, key=lambda item: item.created_at, default=None)

    def reject_uncertain_retry(
        self, session_id: str, target_fingerprint: str, action: str,
    ) -> None:
        previous = self.latest(session_id, target_fingerprint, action)
        if previous is not None and previous.outcome == "uncertain":
            raise SayPilotError(
                ErrorCode.NEEDS_USER,
                "上一次危险动作结果不确定，不能自动重试",
                "先重新观察目标并由用户决定是否继续",
            )

    def reject_automatic_retry(
        self, session_id: str, target_fingerprint: str, action: str,
        *, authorized: bool = False,
    ) -> None:
        """阻止危险目标在同一上下文中被无确认地再次投递。"""
        previous = self.latest(session_id, target_fingerprint, action)
        if previous is None:
            return
        if previous.outcome == "uncertain":
            self.reject_uncertain_retry(session_id, target_fingerprint, action)
        if previous.outcome == "completed" and not authorized:
            raise SayPilotError(
                ErrorCode.NEEDS_USER,
                "同一危险目标已经有完成回执，不能自动再次投递",
                "先重新观察目标并由用户明确确认是否继续",
            )


_execution_context: ContextVar[ActionExecution | None] = ContextVar(
    "say_pilot_current_action", default=None,
)


def checkpoint(stage: str) -> None:
    """Dispatcher 在发送输入和提交回执前调用；没有任务上下文时保持旧行为。"""
    current = _execution_context.get()
    if current is not None:
        current.manager.checkpoint(current, stage)


def mark_dispatched() -> None:
    current = _execution_context.get()
    if current is not None:
        current.manager.mark_dispatched(current)


@contextmanager
def execution_scope(execution: ActionExecution) -> Iterator[ActionExecution]:
    token = _execution_context.set(execution)
    try:
        yield execution
    finally:
        _execution_context.reset(token)


_ACTION_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")

_PERSIST_SCHEMA = 1
_PERSIST_MAX_BYTES = 16 * 1024 * 1024

class _PersistenceFailure(SayPilotError):
    """标记落盘失败，让状态事务回滚而不暴露内部标记。"""

    pass

_PERSIST_SECRET_KEY = re.compile(
    r"(?:password|passwd|secret|token|credential|api[_-]?key|authorization|cookie)",
    re.IGNORECASE,
)
_PERSIST_SENSITIVE_KEY = re.compile(
    r"^(?:value|text|label|title|content|goal|instruction|query|message|result|metadata|note)$",
    re.IGNORECASE,
)
_PERSIST_SECRET_TEXT = re.compile(
    r"(?i)\b(password|passwd|token|secret|api[_-]?key)\s*[:=]\s*[^\s,;]+"
)


def _persistent_value(
    value: Any, *, depth: int = 0, redact_strings: bool = False,
) -> Any:
    """转成有限大小的 JSON 数据，并去掉诊断文件中的凭据和输入正文。"""
    if depth > 8:
        return "<depth-limited>"
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if value == value and abs(value) != float("inf") else None
    if isinstance(value, StrEnum):
        return str(value)
    if isinstance(value, str):
        if redact_strings:
            return "<redacted>"
        scrubbed = _PERSIST_SECRET_TEXT.sub(r"\1=<redacted>", value)
        return scrubbed[:4000]
    if isinstance(value, dict):
        output: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= 256:
                break
            name = str(key)[:120]
            if _PERSIST_SECRET_KEY.search(name):
                output[name] = "<redacted>"
            elif _PERSIST_SENSITIVE_KEY.fullmatch(name):
                output[name] = _persistent_value(
                    item, depth=depth + 1, redact_strings=True,
                )
            else:
                output[name] = _persistent_value(
                    item, depth=depth + 1, redact_strings=redact_strings,
                )
        return output
    if isinstance(value, (list, tuple, set)):
        return [
            _persistent_value(item, depth=depth + 1, redact_strings=redact_strings)
            for item in list(value)[:512]
        ]
    if hasattr(value, "to_dict") and callable(value.to_dict):
        try:
            return _persistent_value(
                value.to_dict(), depth=depth + 1, redact_strings=redact_strings,
            )
        except Exception:  # noqa: BLE001 - 持久化降级为类型名
            pass
    return f"<{type(value).__name__}>"


def _required_dict(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} 不是对象")
    return value


def _required_list(value: Any, label: str) -> list[Any]:
    if not isinstance(value, list):
        raise ValueError(f"{label} 不是列表")
    return value


def _transactional_mutation(method: Callable[..., Any]) -> Callable[..., Any]:
    """给少数读路径中的隐式状态同步补上持久化失败回滚。"""
    @wraps(method)
    def wrapped(self: "TaskRuntime", *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            with self._mutation_locked():
                return method(self, *args, **kwargs)

    return wrapped


class TaskRuntime:
    """会话内任务、证据与幂等回执的进程内账本。"""

    def __init__(
        self,
        ledger: SessionLedger | None = None,
        *,
        interaction_probe: Callable[[], Any] | None = None,
        state_path: str | Path | None = None,
    ) -> None:
        self.ledger = ledger or SessionLedger()
        self.interaction_probe = interaction_probe
        self.arbiter = PauseArbiter()
        self.dangerous = DangerousActionLedger()
        self._tasks: dict[str, TaskRecord] = {}
        self._latest: dict[str, str] = {}
        self._receipts: dict[tuple[str, str], ActionReceipt] = {}
        self._grants: dict[tuple[str, str], ConfirmationGrant] = {}
        self._evidence: dict[tuple[str, str], EvidenceRecord] = {}
        self._capture_index: dict[tuple[str, str], str] = {}
        self._invalidated_captures: dict[tuple[str, str], str] = {}
        self._module_state: dict[str, dict[str, Any]] = {}
        self._action_seq: dict[str, int] = {}
        self._seq = 0
        self._lock = threading.RLock()
        self.state_path = Path(state_path).expanduser() if state_path is not None else None
        self._persist_saved_at: float | None = None
        self._persist_saves = 0
        self._persist_restored = False
        self._persist_restored_records = 0
        self._persist_error: str | None = None
        self._persist_dirty = False
        self._persist_permission_hardened = False
        self._storage_busy = False
        self._storage_version: tuple[int, int, int] | None = None
        if self.state_path is not None and self.state_path.exists():
            with self._lock, lifecycle_lock(self.state_path):
                self._load_state_locked()
                self._storage_version = self._file_version()

    # -- 持久化与诊断 -------------------------------------------------------

    def _state_snapshot_locked(self) -> dict[str, Any]:
        """复制所有业务状态，供一次持久化事务失败时恢复。"""
        with self.ledger._lock:
            ledger_state = {
                "sessions": copy.deepcopy(self.ledger._sessions),
                "handles": copy.deepcopy(self.ledger._handles),
                "tombstones": copy.deepcopy(self.ledger._tombstones),
            }
        with self.arbiter._lock:
            holds = copy.deepcopy(self.arbiter._holds)
        with self.dangerous._lock:
            dangerous = copy.deepcopy(self.dangerous._records)
        return {
            "tasks": copy.deepcopy(self._tasks),
            "latest": copy.deepcopy(self._latest),
            "receipts": copy.deepcopy(self._receipts),
            "grants": copy.deepcopy(self._grants),
            "evidence": copy.deepcopy(self._evidence),
            "capture_index": copy.deepcopy(self._capture_index),
            "invalidated_captures": copy.deepcopy(self._invalidated_captures),
            "module_state": copy.deepcopy(self._module_state),
            "action_seq": copy.deepcopy(self._action_seq),
            "seq": self._seq,
            "ledger": ledger_state,
            "holds": holds,
            "dangerous": dangerous,
        }

    def _restore_state_snapshot_locked(self, snapshot: dict[str, Any]) -> None:
        def restore_objects(target: dict[Any, Any], saved: dict[Any, Any]) -> None:
            restored: dict[Any, Any] = {}
            for key, old in saved.items():
                current = target.get(key)
                if (current is not None and hasattr(current, "__dict__")
                        and hasattr(old, "__dict__")):
                    current.__dict__.clear()
                    current.__dict__.update(copy.deepcopy(old.__dict__))
                    restored[key] = current
                else:
                    restored[key] = copy.deepcopy(old)
            target.clear()
            target.update(restored)

        restore_objects(self._tasks, snapshot["tasks"])
        self._latest.clear()
        self._latest.update(snapshot["latest"])
        restore_objects(self._receipts, snapshot["receipts"])
        self._grants.clear()
        self._grants.update(snapshot["grants"])
        restore_objects(self._evidence, snapshot["evidence"])
        self._capture_index.clear()
        self._capture_index.update(snapshot["capture_index"])
        self._invalidated_captures.clear()
        self._invalidated_captures.update(snapshot["invalidated_captures"])
        self._module_state.clear()
        self._module_state.update(snapshot["module_state"])
        self._action_seq.clear()
        self._action_seq.update(snapshot["action_seq"])
        self._seq = snapshot["seq"]
        with self.ledger._lock:
            restore_objects(self.ledger._sessions, snapshot["ledger"]["sessions"])
            restore_objects(self.ledger._handles, snapshot["ledger"]["handles"])
            self.ledger._tombstones.clear()
            self.ledger._tombstones.update(snapshot["ledger"]["tombstones"])
        with self.arbiter._lock:
            self.arbiter._holds.clear()
            self.arbiter._holds.update(snapshot["holds"])
        with self.dangerous._lock:
            self.dangerous._records.clear()
            self.dangerous._records.update(snapshot["dangerous"])

    @contextmanager
    def _storage_locked(self) -> Iterator[None]:
        if self.state_path is None or self._storage_busy:
            yield
            return
        with lifecycle_lock(self.state_path):
            version = self._file_version()
            if version != self._storage_version:
                # 用临时实例校验完整快照，再原地更新仍被执行器引用的任务和回执。
                loaded = TaskRuntime()
                loaded.state_path = self.state_path
                loaded._load_state_locked()
                for task_id, task in loaded._tasks.items():
                    previous = self._tasks.get(task_id)
                    if previous and task.session_id == previous.session_id:
                        task.goal = previous.goal
                self._restore_state_snapshot_locked(loaded._state_snapshot_locked())
                self._persist_saved_at = loaded._persist_saved_at
                self._storage_version = version
            self._storage_busy = True
            try:
                yield
            finally:
                self._storage_busy = False

    def _file_version(self) -> tuple[int, int, int] | None:
        assert self.state_path is not None
        try:
            stat = self.state_path.stat()
        except FileNotFoundError:
            return None
        return stat.st_ino, stat.st_mtime_ns, stat.st_size

    @contextmanager
    def _mutation_locked(self, *, rollback_exceptions: bool = False) -> Iterator[None]:
        """让业务状态和持久化状态保持同一事务边界。"""
        with self._storage_locked():
            snapshot = self._state_snapshot_locked()
            try:
                yield
            except _PersistenceFailure:
                self._restore_state_snapshot_locked(snapshot)
                raise
            except Exception:
                if rollback_exceptions:
                    self._restore_state_snapshot_locked(snapshot)
                raise

    def persistence_status(self) -> dict[str, Any]:
        return {
            "enabled": self.state_path is not None,
            "path": str(self.state_path) if self.state_path is not None else None,
            "schema": _PERSIST_SCHEMA,
            "restored": self._persist_restored,
            "restored_records": self._persist_restored_records,
            "saves": self._persist_saves,
            "last_saved_at": _iso(self._persist_saved_at) if self._persist_saved_at else None,
            "dirty": self._persist_dirty,
            "last_error": self._persist_error,
            "permission_hardened": self._persist_permission_hardened,
        }

    @staticmethod
    def _diagnostic_check(value: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            return {"kind": "unknown", "ok": False}
        item: dict[str, Any] = {
            "kind": str(value.get("kind") or "unknown")[:64],
            "ok": bool(value.get("ok")),
        }
        outcome = value.get("outcome")
        if isinstance(outcome, str) and outcome in {"approve", "reject", "unknown"}:
            item["outcome"] = outcome
        error = value.get("error")
        if isinstance(error, str) and re.fullmatch(r"[A-Z0-9_.:-]{1,80}", error):
            item["error"] = error
        return item

    def diagnostics(self, session: str | None, task_id: str | None = None) -> dict[str, Any]:
        """返回可供排障的结构摘要，不包含任务正文、标签或模型理由。"""
        sid = _session_key(session)
        with self._lock, self._storage_locked():
            selected_id = task_id or self._latest.get(sid)
            task = self._tasks.get(selected_id) if selected_id else None
            base: dict[str, Any] = {
                "session_id": sid,
                "generation": barge_in.generation(sid),
                "epoch": self.ledger.epoch(sid),
                "task_id": task.task_id if task else None,
                "state": str(task.state) if task else None,
                "waiting_for": task.waiting_for if task else None,
                "uncertain": bool(task and task.state is TaskState.UNCERTAIN),
                "action": None,
                "evidence": {"recent": [], "invalidated": []},
                "verification": None,
            }
            if task is None:
                return base

            receipts = [
                receipt for (receipt_session, _), receipt in self._receipts.items()
                if receipt_session == sid and receipt.task_id == task.task_id
            ]
            receipt = max(receipts, key=lambda item: item.updated_at, default=None)
            if receipt is not None:
                result = receipt.result if isinstance(receipt.result, dict) else {}
                channel = result.get("channel")
                if not isinstance(channel, str) or len(channel) > 32:
                    channel = None
                degraded = bool(result.get("degraded"))
                degraded_from = result.get("degraded_from")
                if not isinstance(degraded_from, str) or len(degraded_from) > 32:
                    degraded_from = None
                degraded_reason = result.get("degraded_reason")
                if (not isinstance(degraded_reason, str)
                        or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", degraded_reason)):
                    degraded_reason = "fallback" if degraded else None
                base["uncertain"] = bool(
                    base["uncertain"] or receipt.stage is ReceiptStage.UNCERTAIN
                    or result.get("uncertain")
                )
                base["action"] = {
                    "action_id": receipt.action_id,
                    "action": receipt.action[:64],
                    "stage": str(receipt.stage),
                    "window_id": receipt.window_id,
                    "element_id": receipt.element_id,
                    "channel": channel,
                    "degraded": degraded,
                    "degraded_from": degraded_from,
                    "degraded_reason": degraded_reason,
                    "uncertain": base["uncertain"],
                    "waiting_for": task.waiting_for,
                }

            now = time.time()
            recent = sorted(task.evidence, key=lambda item: item.observed_at, reverse=True)[:8]
            base["evidence"]["recent"] = [
                {
                    "evidence_id": item.evidence_id,
                    "kind": item.kind[:64],
                    "observed_at": _iso(item.observed_at),
                    "expires_at": _iso(item.expires_at),
                    "capture_id": item.capture_id,
                    "expired": now > item.expires_at,
                    "invalidated_reason": (
                        self._invalidated_captures.get((sid, item.capture_id))
                        if item.capture_id else None
                    ),
                }
                for item in recent
            ]
            base["evidence"]["invalidated"] = [
                {"capture_id": capture_id, "reason": reason}
                for (capture_session, capture_id), reason
                in list(self._invalidated_captures.items())[::-1]
                if capture_session == sid
            ][:8]

            verification = task.verification
            if isinstance(verification, dict):
                review = verification.get("review")
                review_out: dict[str, Any] | None = None
                if isinstance(review, dict):
                    review_out = {
                        "outcome": review.get("outcome")
                        if review.get("outcome") in {"approve", "reject", "unknown"}
                        else "unknown",
                        "evidence_refs": [
                            str(item)[:128] for item in review.get("evidence_refs", [])[:8]
                            if isinstance(item, str)
                        ],
                    }
                base["verification"] = {
                    "evidence_id": str(verification.get("evidence_id") or "")[:128],
                    "checks": [
                        self._diagnostic_check(item)
                        for item in verification.get("checks", [])[:16]
                    ] if isinstance(verification.get("checks"), list) else [],
                    "review": review_out,
                }
            return base

    def _state_payload_locked(self) -> dict[str, Any]:
        with self.ledger._lock:
            sessions = [
                {
                    "session_id": session_id, "epoch": state.epoch,
                    "reason": state.reason, "updated_at": state.updated_at,
                    "voice_generation": state.voice_generation,
                }
                for session_id, state in self.ledger._sessions.items()
            ]
            handles = [
                {
                    "session_id": session_id, "handle_id": record.handle_id,
                    "epoch": record.epoch, "pid": record.pid, "window_id": record.window_id,
                    "channel": record.channel, "target_identity": record.target_identity,
                    "created_at": record.created_at, "expires_at": record.expires_at,
                    "evidence_id": record.evidence_id, "metadata": record.metadata,
                }
                for (session_id, _), record in self.ledger._handles.items()
            ]
            tombstones = [
                {
                    "session_id": session_id, "handle_id": handle_id,
                    "record": {
                        "session_id": record.session_id, "handle_id": record.handle_id,
                        "epoch": record.epoch, "pid": record.pid,
                        "window_id": record.window_id, "channel": record.channel,
                        "target_identity": record.target_identity,
                        "created_at": record.created_at, "expires_at": record.expires_at,
                        "evidence_id": record.evidence_id, "metadata": record.metadata,
                    },
                    "reason": reason,
                }
                for (session_id, handle_id), (record, reason)
                in self.ledger._tombstones.items()
            ]
        with self.arbiter._lock:
            holds = [
                {
                    "session_id": session_id, "source": item.source,
                    "reason": item.reason, "created_at": item.created_at,
                    "priority": item.priority,
                }
                for (session_id, _), item in self.arbiter._holds.items()
            ]
        with self.dangerous._lock:
            dangerous = [
                {
                    "action_id": item.action_id, "session_id": item.session_id,
                    "task_id": item.task_id, "window_id": item.window_id,
                    "target_fingerprint": item.target_fingerprint, "action": item.action,
                    "before_fingerprint": item.before_fingerprint,
                    "outcome": item.outcome, "created_at": item.created_at,
                }
                for item in self.dangerous._records.values()
            ]
        return {
            "schema": _PERSIST_SCHEMA,
            "saved_at": time.time(),
            "seq": self._seq,
            "action_seq": self._action_seq,
            "tasks": [
                {
                    "task_id": task.task_id, "session_id": task.session_id,
                    "generation": task.generation, "epoch": task.epoch,
                    "state": str(task.state), "goal": _persistent_value(task.goal),
                    "explicit": task.explicit, "waiting_for": task.waiting_for,
                    "hint": task.hint, "actions": task.actions,
                    "evidence": [self._evidence_payload(item) for item in task.evidence],
                    "created_at": task.created_at, "updated_at": task.updated_at,
                    "last_action_seq": task.last_action_seq,
                    "last_action_at": task.last_action_at,
                    "verification": task.verification, "cancel_reason": task.cancel_reason,
                }
                for task in self._tasks.values()
            ],
            "latest": self._latest,
            "receipts": [
                {
                    "action_id": receipt.action_id, "task_id": receipt.task_id,
                    "session_id": receipt.session_id, "generation": receipt.generation,
                    "epoch": receipt.epoch, "fingerprint": receipt.fingerprint,
                    "window_id": receipt.window_id, "element_id": receipt.element_id,
                    "action": receipt.action,
                    "stage": str(receipt.stage), "irreversible": receipt.irreversible,
                    "result": receipt.result, "error": receipt.error,
                    "before_fingerprint": receipt.before_fingerprint,
                    "target_fingerprint": receipt.target_fingerprint,
                    "dangerous": receipt.dangerous, "created_at": receipt.created_at,
                    "updated_at": receipt.updated_at,
                }
                for receipt in self._receipts.values()
            ],
            "grants": [
                {
                    "grant_id": grant.grant_id, "task_id": grant.task_id,
                    "session_id": grant.session_id, "epoch": grant.epoch,
                    "window_id": grant.window_id,
                    "target_fingerprint": grant.target_fingerprint,
                    "action": grant.action, "remaining_uses": grant.remaining_uses,
                    "expires_at": grant.expires_at,
                }
                for grant in self._grants.values()
            ],
            "evidence": [self._evidence_payload(item) for item in self._evidence.values()],
            "capture_index": [
                {"session_id": key[0], "capture_id": key[1], "evidence_id": value}
                for key, value in self._capture_index.items()
            ],
            "invalidated_captures": [
                {"session_id": key[0], "capture_id": key[1], "reason": value}
                for key, value in self._invalidated_captures.items()
            ],
            "ledger": {"sessions": sessions, "handles": handles, "tombstones": tombstones},
            "holds": holds,
            "dangerous": dangerous,
            "module_state": self._module_state,
        }

    @staticmethod
    def _evidence_payload(item: EvidenceRecord) -> dict[str, Any]:
        return {
            "evidence_id": item.evidence_id, "kind": item.kind,
            "session_id": item.session_id, "epoch": item.epoch,
            "action_seq": item.action_seq, "observed_at": item.observed_at,
            "expires_at": item.expires_at, "pid": item.pid,
            "window_id": item.window_id, "capture_id": item.capture_id,
            "fingerprint": item.fingerprint, "metadata": item.metadata,
        }

    def _atomic_write_locked(self, payload: dict[str, Any]) -> None:
        assert self.state_path is not None
        safe = _persistent_value(payload)
        encoded = json.dumps(
            safe, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
        ).encode("utf-8")
        if len(encoded) > _PERSIST_MAX_BYTES:
            raise ValueError("state_too_large")
        target = self.state_path
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        try:
            fd, name = tempfile.mkstemp(
                prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent),
            )
            temporary = Path(name)
            if os.name == "nt":
                from .windows_acl import harden_private_file

                harden_private_file(temporary)
            try:
                os.fchmod(fd, 0o600)
            except (AttributeError, OSError):
                pass
            with os.fdopen(fd, "wb") as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, target)
            temporary = None
            if os.name == "nt":
                from .windows_acl import harden_private_file

                harden_private_file(target)
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
            if os.name != "nt":
                try:
                    directory = os.open(str(target.parent), os.O_RDONLY)
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
                except OSError:
                    pass
        finally:
            if temporary is not None:
                try:
                    temporary.unlink()
                except OSError:
                    pass

    def _persist_locked(self) -> None:
        if self.state_path is None:
            return
        try:
            payload = self._state_payload_locked()
            self._atomic_write_locked(payload)
            self._storage_version = self._file_version()
        except Exception as exc:  # noqa: BLE001 - 统一转成可诊断的失败
            self._persist_error = type(exc).__name__
            self._persist_dirty = True
            raise _PersistenceFailure(
                ErrorCode.INTERNAL,
                "任务状态无法持久化，已停止继续修改状态",
                "检查 SAY_PILOT_STATE_FILE 的目录、剩余空间和文件权限",
                details={"reason": type(exc).__name__},
            ) from exc
        self._persist_saved_at = float(payload["saved_at"])
        self._persist_saves += 1
        self._persist_error = None
        self._persist_dirty = False

    def persist(self) -> dict[str, Any]:
        with self._lock, self._storage_locked():
            self._persist_locked()
            return self.persistence_status()

    def get_module_state(self, namespace: str) -> dict[str, Any]:
        """读取模块自己的持久化状态；返回值与账本隔离，避免调用方原地修改。"""
        key = self._module_namespace(namespace)
        with self._lock, self._storage_locked():
            return copy.deepcopy(self._module_state.get(key, {}))

    @_transactional_mutation
    def set_module_state(self, namespace: str, value: dict[str, Any]) -> None:
        """原子替换模块状态；落盘失败时恢复旧值，防止内存与磁盘分叉。"""
        key = self._module_namespace(namespace)
        if not isinstance(value, dict):
            raise SayPilotError(
                ErrorCode.INTERNAL, "模块状态必须是对象",
            )
        safe = _persistent_value(value)
        if not isinstance(safe, dict):
            raise SayPilotError(ErrorCode.INTERNAL, "模块状态无法转换为对象")
        with self._lock:
            previous = self._module_state.get(key)
            self._module_state[key] = safe
            try:
                self._persist_locked()
            except Exception:
                if previous is None:
                    self._module_state.pop(key, None)
                else:
                    self._module_state[key] = previous
                raise

    @staticmethod
    def _module_namespace(namespace: str) -> str:
        if (not isinstance(namespace, str) or not namespace.strip()
                or len(namespace) > 128):
            raise SayPilotError(
                ErrorCode.INTERNAL, "模块状态命名空间必须是非空短字符串",
            )
        return namespace

    def bind_handle(
        self,
        session: str | None,
        handle_id: str,
        *,
        pid: int | None,
        window_id: int | None,
        channel: str,
        target_identity: str,
        evidence_id: str | None = None,
        ttl: float = 30.0,
        metadata: dict[str, Any] | None = None,
        persist: bool = True,
    ) -> HandleRecord:
        """登记句柄并立即落盘，避免新编号只存在于当前进程。"""
        with self._lock:
            with self._mutation_locked():
                record = self.ledger.bind(
                    session, handle_id, pid=pid, window_id=window_id, channel=channel,
                    target_identity=target_identity, evidence_id=evidence_id, ttl=ttl,
                    metadata=metadata,
                )
                if persist:
                    self._persist_locked()
                return record

    def bind_handles(
        self, session: str | None, handles: list[dict[str, Any]],
    ) -> list[HandleRecord]:
        """一次登记一批句柄，只有整批落盘成功后才提交内存状态。"""
        with self._lock:
            with self._mutation_locked(rollback_exceptions=True):
                records = [
                    self.ledger.bind(session, **spec)
                    for spec in handles
                ]
                self._persist_locked()
                return records

    def invalidate_scope(
        self, session: str | None, pid: int, window_id: int | None,
        prefixes: tuple[str, ...], reason: str = "snapshot_refreshed",
    ) -> int:
        with self._lock:
            with self._mutation_locked():
                removed = self.ledger.invalidate_scope(
                    session, pid, window_id, prefixes, reason=reason,
                )
                if removed:
                    self._persist_locked()
                return removed

    def _load_state_locked(self) -> None:
        assert self.state_path is not None
        if not self.state_path.exists():
            return
        try:
            if self.state_path.stat().st_size > _PERSIST_MAX_BYTES:
                raise ValueError("state_too_large")
            if os.name != "nt":
                mode = self.state_path.stat().st_mode
                if mode & 0o077:
                    try:
                        os.chmod(self.state_path, 0o600)
                        self._persist_permission_hardened = True
                    except OSError:
                        pass
            else:
                from .windows_acl import harden_private_file

                if harden_private_file(self.state_path):
                    self._persist_permission_hardened = True
            payload = _required_dict(
                json.loads(self.state_path.read_text(encoding="utf-8")), "根",
            )
            if payload.get("schema") != _PERSIST_SCHEMA:
                raise ValueError("不支持的 schema")
            self._seq = max(0, int(payload.get("seq", 0)))
            self._action_seq = {
                str(key): max(0, int(value))
                for key, value in _required_dict(payload.get("action_seq", {}), "action_seq").items()
            }
            self._tasks = {}
            for raw in _required_list(payload.get("tasks", []), "tasks"):
                item = _required_dict(raw, "task")
                evidence = [self._evidence_from_payload(value) for value in _required_list(item.get("evidence", []), "task.evidence")]
                task = TaskRecord(
                    task_id=str(item["task_id"]), session_id=str(item["session_id"]),
                    generation=int(item.get("generation", 0)), epoch=int(item.get("epoch", 0)),
                    state=TaskState(str(item["state"])), goal=str(item.get("goal", "")),
                    explicit=bool(item.get("explicit", True)),
                    waiting_for=item.get("waiting_for"), hint=item.get("hint"),
                    actions=[str(value) for value in _required_list(item.get("actions", []), "task.actions")],
                    evidence=evidence, created_at=float(item.get("created_at", 0.0)),
                    updated_at=float(item.get("updated_at", 0.0)),
                    last_action_seq=int(item.get("last_action_seq", 0)),
                    last_action_at=float(item.get("last_action_at", 0.0)),
                    verification=copy.deepcopy(item.get("verification")),
                    cancel_reason=item.get("cancel_reason"),
                )
                self._tasks[task.task_id] = task
            self._latest = {
                str(key): str(value)
                for key, value in _required_dict(payload.get("latest", {}), "latest").items()
            }
            self._receipts = {}
            for raw in _required_list(payload.get("receipts", []), "receipts"):
                item = _required_dict(raw, "receipt")
                task = self._tasks.get(str(item["task_id"]))
                if task is None:
                    raise ValueError("receipt 引用了不存在的 task")
                receipt = ActionReceipt(
                    action_id=str(item["action_id"]), task_id=task.task_id,
                    session_id=task.session_id, generation=task.generation, epoch=task.epoch,
                    fingerprint=str(item["fingerprint"]), window_id=item.get("window_id"),
                    element_id=item.get("element_id"), action=str(item.get("action", "")),
                    stage=ReceiptStage(str(item["stage"])),
                    irreversible=bool(item.get("irreversible", False)),
                    result=copy.deepcopy(item.get("result")),
                    error=item.get("error"), before_fingerprint=item.get("before_fingerprint"),
                    target_fingerprint=item.get("target_fingerprint"),
                    dangerous=bool(item.get("dangerous", False)),
                    created_at=float(item.get("created_at", 0.0)),
                    updated_at=float(item.get("updated_at", 0.0)),
                )
                self._receipts[(receipt.session_id, receipt.action_id)] = receipt
            self._grants = {}
            for raw in _required_list(payload.get("grants", []), "grants"):
                item = _required_dict(raw, "grant")
                grant = ConfirmationGrant(
                    grant_id=str(item["grant_id"]), task_id=str(item["task_id"]),
                    session_id=str(item["session_id"]), epoch=int(item["epoch"]),
                    window_id=item.get("window_id"),
                    target_fingerprint=str(item["target_fingerprint"]),
                    action=str(item["action"]), remaining_uses=int(item["remaining_uses"]),
                    expires_at=float(item["expires_at"]),
                )
                self._grants[(grant.session_id, grant.grant_id)] = grant
            self._evidence = {}
            for raw in _required_list(payload.get("evidence", []), "evidence"):
                evidence = self._evidence_from_payload(raw)
                self._evidence[(evidence.session_id, evidence.evidence_id)] = evidence
            self._capture_index = {
                (str(item["session_id"]), str(item["capture_id"])): str(item["evidence_id"])
                for item in (_required_dict(raw, "capture_index") for raw in _required_list(payload.get("capture_index", []), "capture_index"))
            }
            self._invalidated_captures = {
                (str(item["session_id"]), str(item["capture_id"])): str(item["reason"])
                for item in (_required_dict(raw, "invalidated_capture") for raw in _required_list(payload.get("invalidated_captures", []), "invalidated_captures"))
            }
            ledger_state = _required_dict(payload.get("ledger", {}), "ledger")
            sessions: dict[str, _SessionState] = {}
            for raw in _required_list(ledger_state.get("sessions", []), "ledger.sessions"):
                item = _required_dict(raw, "session")
                sessions[str(item["session_id"])] = _SessionState(
                    epoch=int(item.get("epoch", 0)), reason=str(item.get("reason", "restored")),
                    updated_at=float(item.get("updated_at", 0.0)),
                    voice_generation=item.get("voice_generation"),
                )
            handles: dict[tuple[str, str], HandleRecord] = {}
            for raw in _required_list(ledger_state.get("handles", []), "ledger.handles"):
                item = _required_dict(raw, "handle")
                record = HandleRecord(
                    handle_id=str(item["handle_id"]), session_id=str(item["session_id"]),
                    epoch=int(item["epoch"]), pid=item.get("pid"), window_id=item.get("window_id"),
                    channel=str(item["channel"]), target_identity=str(item.get("target_identity", "")),
                    created_at=float(item["created_at"]), expires_at=float(item["expires_at"]),
                    evidence_id=item.get("evidence_id"),
                    metadata=dict(item.get("metadata") or {}),
                )
                handles[(record.session_id, record.handle_id)] = record
            tombstones: dict[tuple[str, str], tuple[HandleRecord, str]] = {}
            for raw in _required_list(ledger_state.get("tombstones", []), "ledger.tombstones"):
                item = _required_dict(raw, "tombstone")
                record_raw = _required_dict(item["record"], "tombstone.record")
                record = HandleRecord(
                    handle_id=str(record_raw["handle_id"]), session_id=str(record_raw["session_id"]),
                    epoch=int(record_raw["epoch"]), pid=record_raw.get("pid"),
                    window_id=record_raw.get("window_id"), channel=str(record_raw["channel"]),
                    target_identity=str(record_raw.get("target_identity", "")),
                    created_at=float(record_raw["created_at"]), expires_at=float(record_raw["expires_at"]),
                    evidence_id=record_raw.get("evidence_id"),
                    metadata=dict(record_raw.get("metadata") or {}),
                )
                tombstones[(str(item["session_id"]), str(item["handle_id"]))] = (
                    record, str(item["reason"]),
                )
            with self.ledger._lock:
                self.ledger._sessions = sessions
                self.ledger._handles = handles
                self.ledger._tombstones = tombstones
            holds: dict[tuple[str, str], Hold] = {}
            for raw in _required_list(payload.get("holds", []), "holds"):
                item = _required_dict(raw, "hold")
                hold = Hold(
                    source=str(item["source"]), reason=str(item.get("reason", "")),
                    created_at=float(item.get("created_at", 0.0)),
                    priority=int(item.get("priority", _HOLD_PRIORITY.get(str(item["source"]), 5))),
                )
                holds[(str(item["session_id"]), hold.source)] = hold
            with self.arbiter._lock:
                self.arbiter._holds = holds
            dangerous: dict[tuple[str, str], DangerousActionRecord] = {}
            for raw in _required_list(payload.get("dangerous", []), "dangerous"):
                item = _required_dict(raw, "dangerous_record")
                record = DangerousActionRecord(
                    action_id=str(item["action_id"]), session_id=str(item["session_id"]),
                    task_id=str(item["task_id"]), window_id=item.get("window_id"),
                    target_fingerprint=str(item["target_fingerprint"]), action=str(item["action"]),
                    before_fingerprint=item.get("before_fingerprint"), outcome=str(item["outcome"]),
                    created_at=float(item["created_at"]),
                )
                dangerous[(record.session_id, record.action_id)] = record
            with self.dangerous._lock:
                self.dangerous._records = dangerous
            module_state_raw = _required_dict(
                payload.get("module_state", {}), "module_state",
            )
            if len(module_state_raw) > 64:
                raise ValueError("module_state 命名空间过多")
            module_state: dict[str, dict[str, Any]] = {}
            for raw_namespace, raw_value in module_state_raw.items():
                namespace = str(raw_namespace)
                if not namespace.strip() or len(namespace) > 128:
                    raise ValueError("module_state 命名空间不合法")
                module_state[namespace] = copy.deepcopy(
                    _required_dict(raw_value, "module_state.value")
                )
            self._module_state = module_state
            if self._repair_evidence_indexes_locked():
                self._persist_dirty = True
            self._persist_restored = True
            self._persist_restored_records = (
                len(self._tasks) + len(self._receipts) + len(self._evidence)
                + len(handles) + len(tombstones) + len(dangerous)
            )
            self._persist_saved_at = float(payload.get("saved_at") or 0.0) or None
        except SayPilotError:
            raise
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            self._persist_error = type(exc).__name__
            raise SayPilotError(
                ErrorCode.INTERNAL,
                "任务状态文件损坏或格式不兼容，无法安全恢复",
                "保留原文件用于排障；使用新的 SAY_PILOT_STATE_FILE 或先备份再移走损坏文件",
                details={"reason": type(exc).__name__},
            ) from exc

    @staticmethod
    def _evidence_from_payload(raw: Any) -> EvidenceRecord:
        item = _required_dict(raw, "evidence")
        return EvidenceRecord(
            evidence_id=str(item["evidence_id"]), kind=str(item["kind"]),
            session_id=str(item["session_id"]), epoch=int(item["epoch"]),
            action_seq=int(item.get("action_seq", 0)), observed_at=float(item["observed_at"]),
            expires_at=float(item["expires_at"]), pid=item.get("pid"),
            window_id=item.get("window_id"), capture_id=item.get("capture_id"),
            fingerprint=str(item.get("fingerprint", "")),
            metadata=dict(item.get("metadata") or {}),
        )

    def _repair_evidence_indexes_locked(self) -> bool:
        """清理旧版本可能留下的 capture、任务 evidence 悬空引用。"""
        changed = False
        for capture_key, evidence_id in list(self._capture_index.items()):
            record = self._evidence.get((capture_key[0], evidence_id))
            if record is None or record.capture_id != capture_key[1]:
                self._capture_index.pop(capture_key, None)
                self._invalidated_captures.setdefault(capture_key, "capacity")
                changed = True
        for key, record in self._evidence.items():
            if not record.capture_id:
                continue
            capture_key = (record.session_id, record.capture_id)
            if self._capture_index.get(capture_key) != record.evidence_id:
                self._capture_index[capture_key] = record.evidence_id
                self._invalidated_captures.pop(capture_key, None)
                changed = True
        valid_evidence = set(self._evidence)
        for task in self._tasks.values():
            repaired: list[EvidenceRecord] = []
            for item in task.evidence:
                key = (item.session_id, item.evidence_id)
                current = self._evidence.get(key)
                if key not in valid_evidence or current is None:
                    if item.capture_id:
                        self._invalidated_captures.setdefault(
                            (item.session_id, item.capture_id), "capacity",
                        )
                    changed = True
                    continue
                repaired.append(current)
            if len(repaired) != len(task.evidence) or any(
                left is not right for left, right in zip(repaired, task.evidence)
            ):
                task.evidence = repaired
                changed = True
        for capture_key in list(self._invalidated_captures):
            if capture_key in self._capture_index:
                self._invalidated_captures.pop(capture_key, None)
                changed = True
        return changed

    # -- 任务 ---------------------------------------------------------------

    def _new_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{int(time.time() * 1000)}-{self._seq}"

    @staticmethod
    def fingerprint(payload: Any) -> str:
        """只保存摘要，避免把输入文本或凭据写进回执与诊断记录。"""
        return hashlib.sha256(repr(payload).encode("utf-8", "replace")).hexdigest()

    def begin_task(self, session: str | None, goal: str) -> TaskRecord:
        sid = _session_key(session)
        with self._lock:
            with self._mutation_locked():
                self.arbiter.release(sid, "stop")
                self.arbiter.release(sid, "voice_pause")
                # 新指令本身就是一次明确的用户操作，可以解除键鼠接管 hold；
                # window_left 仍须等目标窗口回到前台才能恢复。
                self.arbiter.release(sid, "user_input")
                hold = self.arbiter.blocking(sid)
                if hold is not None:
                    raise SayPilotError(
                        ErrorCode.MODE_BLOCKED,
                        f"会话当前被 {hold.source} 暂停：{hold.reason}",
                        "先由对应用户操作解除接管或安全暂停，再开始新任务",
                    )
                self.ledger.sync_voice_generation(sid, barge_in.generation(sid))
                for task in self._tasks.values():
                    if task.session_id == sid and task.state in _ACTIVE_STATES:
                        self._cancel_locked(task, "superseded", "新指令已取代旧任务")
                epoch = self.ledger.advance(sid, "new_instruction")
                task = TaskRecord(
                    task_id=self._new_id("task"), session_id=sid,
                    generation=barge_in.generation(sid), epoch=epoch,
                    state=TaskState.PLANNING, goal=str(goal or "").strip()[:500],
                )
                self._tasks[task.task_id] = task
                self._latest[sid] = task.task_id
                self._persist_locked()
                return task

    def _active_for(self, sid: str) -> TaskRecord | None:
        task_id = self._latest.get(sid)
        task = self._tasks.get(task_id) if task_id else None
        if task is not None and task.state in _ACTIVE_STATES:
            return task
        for task in reversed(list(self._tasks.values())):
            if task.session_id == sid and task.state in _ACTIVE_STATES:
                return task
        return None

    def _cancel_locked(self, task: TaskRecord, reason: str, hint: str) -> None:
        task.state = TaskState.CANCELLED
        task.cancel_reason = reason
        task.waiting_for = None
        task.hint = hint
        task.updated_at = time.time()

    def _check_task_epoch(self, task: TaskRecord, *, before_dispatch: bool = True) -> None:
        sid = task.session_id
        # 旧版 MCP 允许直接调用单次动作。该路径创建的是隐式任务，没有完整
        # 的前台窗口/用户接管上下文，不能因为探测到宿主窗口变化就误杀动作。
        # 显式任务仍在每个检查点执行交互探测。
        if task.explicit and self.interaction_probe is not None:
            try:
                self.interaction_probe()
            except Exception as exc:  # noqa: BLE001 - 接管探测失败必须阻止继续执行
                self.pause(sid, "policy", "交互接管探测失败", invalidate=True)
                raise SayPilotError(
                    ErrorCode.MODE_BLOCKED,
                    "无法确认用户是否正在接管，当前任务已停止",
                    "重新观察界面后，由用户明确发起新任务",
                ) from exc
        if barge_in.cancelled():
            self._cancel_locked(task, "voice_interrupt", "用户已经插话，旧任务失效")
            self._persist_locked()
            raise SayPilotError(
                ErrorCode.VOICE_INTERRUPTED, "用户已经开口插话，旧任务已停止",
                "不要继续旧计划或重试刚才的动作，收到新的用户消息后再重新规划",
            )
        changed = self.ledger.sync_voice_generation(sid, barge_in.generation(sid))
        current_generation = barge_in.generation(sid)
        if changed == "voice_interrupt" or current_generation != task.generation:
            self.arbiter.hold(sid, "voice_pause", "generation 已变化，旧任务失效")
            self._cancel_locked(task, "voice_interrupt", "用户已经插话，旧任务失效")
            self._persist_locked()
            raise SayPilotError(
                ErrorCode.VOICE_INTERRUPTED, "用户已经开口插话，旧任务已停止",
                "不要继续旧计划或重试刚才的动作，收到新的用户消息后再重新规划",
            )
        if barge_in.active(sid):
            self._cancel_locked(task, "voice_interrupt", "用户正在说话，旧任务失效")
            self._persist_locked()
            raise SayPilotError(
                ErrorCode.VOICE_INTERRUPTED, "用户已经开口插话，旧任务已停止",
                "等待新的用户指令并重新观察界面",
            )
        if self.ledger.epoch(sid) != task.epoch:
            self._cancel_locked(task, "session_reset", "会话 epoch 已推进")
            self._persist_locked()
            raise SayPilotError(
                ErrorCode.SESSION_RESET, "任务所属会话 epoch 已失效",
                "旧计划不能继续；在新 epoch 中重新观察并规划",
            )
        hold = self.arbiter.blocking(sid)
        if hold is not None:
            code = ErrorCode.VOICE_INTERRUPTED if hold.source == "voice_pause" else ErrorCode.MODE_BLOCKED
            raise SayPilotError(code, f"会话当前被 {hold.source} 暂停：{hold.reason}",
                                "恢复信号必须来自不低于该暂停优先级的用户操作")

    def _task_for_action(
        self, session: str | None, task_id: str | None, goal: str,
    ) -> TaskRecord:
        sid = _session_key(session)
        if task_id:
            task = self._tasks.get(task_id)
            if task is None or task.session_id != sid:
                raise SayPilotError(
                    ErrorCode.UNRESOLVABLE, f"任务 {task_id} 不存在于当前会话",
                    "先调用 begin_task，或省略 task_id 使用当前任务",
                )
            if task.state not in _ACTIVE_STATES:
                code = ErrorCode.SESSION_RESET if task.state is TaskState.CANCELLED else ErrorCode.NEEDS_USER
                raise SayPilotError(code, f"任务 {task_id} 当前状态为 {task.state}，不能继续执行",
                                    "重新开始任务并重新观察界面")
            self._check_task_epoch(task)
            return task

        task = self._active_for(sid)
        if task is not None:
            try:
                self._check_task_epoch(task)
                return task
            except SayPilotError as exc:
                if exc.code is not ErrorCode.VOICE_INTERRUPTED:
                    raise
                # 旧调用上下文里的排队动作必须失败；插话释放后的新调用可以开启新任务。
                if barge_in.cancelled() or barge_in.active(sid):
                    raise
                task = None
        hold = self.arbiter.blocking(sid)
        if hold is not None:
            raise SayPilotError(
                ErrorCode.MODE_BLOCKED,
                f"会话当前被 {hold.source} 暂停：{hold.reason}",
                "先由对应用户操作解除接管或安全暂停，再执行动作",
            )
        latest = self._tasks.get(self._latest.get(sid, ""))
        if latest is not None and latest.state is TaskState.UNCERTAIN:
            raise SayPilotError(
                ErrorCode.NEEDS_USER, "上一任务结果不确定，不能自动开始新的动作",
                "先重新观察界面，由用户决定继续、重试或取消",
            )
        task = TaskRecord(
            task_id=self._new_id("task"), session_id=sid,
            generation=barge_in.generation(sid), epoch=self.ledger.epoch(sid),
            state=TaskState.EXECUTING, goal=str(goal or "单次动作")[:500], explicit=False,
        )
        self._tasks[task.task_id] = task
        self._latest[sid] = task.task_id
        return task

    def active_task(self, session: str | None) -> TaskRecord | None:
        """返回当前活动任务快照，供交互监控决定是否需要让任务失效。"""
        sid = _session_key(session)
        with self._lock, self._storage_locked():
            return self._active_for(sid)

    def active_windows(self, session: str | None) -> list[int]:
        """返回当前任务最近动作涉及的窗口，供前台窗口监控使用。"""
        sid = _session_key(session)
        with self._lock, self._storage_locked():
            task = self._active_for(sid)
            if task is None:
                return []
            windows: list[int] = []
            for (receipt_session, _), receipt in self._receipts.items():
                if (receipt_session == sid and receipt.task_id == task.task_id
                        and isinstance(receipt.window_id, int)
                        and receipt.window_id not in windows):
                    windows.append(receipt.window_id)
            for evidence in task.evidence:
                if (isinstance(evidence.window_id, int)
                        and evidence.window_id not in windows):
                    windows.append(evidence.window_id)
            return windows

    def active_window_pids(self, session: str | None) -> set[int]:
        """解析任务窗口所属进程；窗口已关闭时仅保留可验证的窗口编号。"""
        from . import windows as win_mod

        pids: set[int] = set()
        for window_id in self.active_windows(session):
            try:
                window = win_mod.get_window(window_id)
            except Exception:  # noqa: BLE001 - 枚举能力不可用时仍按窗口编号判断
                continue
            if window is not None:
                pids.add(int(window.pid))
        return pids

    # -- 证据 ---------------------------------------------------------------

    def current_action_seq(self, session: str | None) -> int:
        with self._lock, self._storage_locked():
            return self._action_seq.get(_session_key(session), 0)

    def _evict_evidence_locked(self, key: tuple[str, str], reason: str) -> None:
        record = self._evidence.pop(key, None)
        if record is None:
            return
        capture_keys = [
            capture_key for capture_key, evidence_id in self._capture_index.items()
            if capture_key[0] == record.session_id and evidence_id == record.evidence_id
        ]
        if record.capture_id:
            capture_keys.append((record.session_id, record.capture_id))
        for capture_key in set(capture_keys):
            if self._capture_index.get(capture_key) == record.evidence_id:
                self._capture_index.pop(capture_key, None)
            self._invalidated_captures[capture_key] = str(reason)[:40]
        for task in self._tasks.values():
            if task.session_id == record.session_id:
                task.evidence = [
                    item for item in task.evidence
                    if item.evidence_id != record.evidence_id
                ]
        if len(self._invalidated_captures) > 1000:
            for capture_key in list(self._invalidated_captures)[:250]:
                self._invalidated_captures.pop(capture_key, None)

    def _store_evidence(self, record: EvidenceRecord, *, attach_task: bool = True) -> None:
        key = (record.session_id, record.evidence_id)
        self._evidence[key] = record
        if record.capture_id:
            self._capture_index[(record.session_id, record.capture_id)] = record.evidence_id
        if attach_task:
            task = self._active_for(record.session_id)
            if (task is not None and task.epoch == record.epoch
                    and task.generation == barge_in.generation(record.session_id)):
                task.evidence.append(record)
                task.updated_at = time.time()
        if len(self._evidence) > 1000:
            oldest = sorted(
                self._evidence.items(), key=lambda item: item[1].observed_at,
            )[:250]
            for old_key, _ in oldest:
                self._evict_evidence_locked(old_key, "capacity")

    def record_observation(
        self, session: str | None, *, kind: str, pid: int | None, window_id: int | None,
        fingerprint: str, metadata: dict[str, Any] | None = None,
        capture_id: str | None = None, ttl: float = 30.0,
    ) -> EvidenceRecord:
        sid = _session_key(session)
        with self._lock:
            with self._mutation_locked():
                self.ledger.sync_voice_generation(sid, barge_in.generation(sid))
                now = time.time()
                record = EvidenceRecord(
                    evidence_id=self._new_id("ev"), kind=kind, session_id=sid,
                    epoch=self.ledger.epoch(sid), action_seq=self.current_action_seq(sid),
                    observed_at=now, expires_at=now + ttl, pid=pid, window_id=window_id,
                    capture_id=capture_id, fingerprint=fingerprint,
                    metadata=dict(metadata or {}),
                )
                self._store_evidence(record)
                self._persist_locked()
                return record

    @staticmethod
    def capture_fingerprint(capture: Any) -> str:
        digest = hashlib.sha256()
        path = getattr(capture, "path", None)
        try:
            if path is not None:
                with open(path, "rb") as handle:
                    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                        digest.update(chunk)
        except OSError:
            digest.update(repr(getattr(capture, "window", "")).encode("utf-8"))
        window = getattr(capture, "window", None)
        digest.update(repr((
            getattr(window, "pid", None), getattr(window, "window_id", None),
            getattr(window, "bounds", None), getattr(window, "title", None),
            getattr(capture, "pixel_width", None), getattr(capture, "pixel_height", None),
            getattr(capture, "scale", None),
        )).encode("utf-8"))
        return digest.hexdigest()

    def record_capture(
        self, session: str | None, capture_id: str, capture: Any, *, ttl: float = 30.0,
    ) -> EvidenceRecord:
        window = getattr(capture, "window", None)
        return self.record_observation(
            session, kind="screenshot", pid=getattr(window, "pid", None),
            window_id=getattr(window, "window_id", None),
            fingerprint=self.capture_fingerprint(capture), capture_id=capture_id,
            metadata={
                "pixel_width": getattr(capture, "pixel_width", 0),
                "pixel_height": getattr(capture, "pixel_height", 0),
                "scale": getattr(capture, "scale", 0.0),
                "bounds": getattr(window, "bounds", None).to_dict()
                if getattr(window, "bounds", None) is not None else None,
            },
            ttl=ttl,
        )

    @_transactional_mutation
    def validate_capture(
        self, session: str | None, capture_id: str, window: Any, *, ttl: float = 30.0,
    ) -> EvidenceRecord:
        sid = _session_key(session)
        with self._lock:
            if self.ledger.sync_voice_generation(sid, barge_in.generation(sid)):
                self._persist_locked()
            evidence_id = self._capture_index.get((sid, capture_id))
            record = self._evidence.get((sid, evidence_id)) if evidence_id else None
            if record is None:
                reason = self._invalidated_captures.get((sid, capture_id))
                message = {
                    "budget": "截图已因数量或字节预算被淘汰",
                    "capacity": "截图已因数量或字节预算被淘汰",
                    "ttl": "截图证据已超过有效期",
                    "action": "截图之后已经执行过动作",
                }.get(reason or "", "截图证据不存在或已过期")
                raise SayPilotError(
                    ErrorCode.STALE_EVIDENCE, message, "重新截图后再登记坐标",
                    details={"reason": reason} if reason else None,
                )
            if record.epoch != self.ledger.epoch(sid):
                raise SayPilotError(ErrorCode.SESSION_RESET, "截图属于旧会话 epoch",
                                    "重新观察并使用新的 capture_id")
            if time.time() > min(record.expires_at, record.observed_at + ttl):
                raise SayPilotError(ErrorCode.STALE_EVIDENCE, "截图证据已超过有效期",
                                    "重新截图后再登记坐标")
            if record.action_seq < self.current_action_seq(sid):
                raise SayPilotError(
                    ErrorCode.STALE_EVIDENCE, "截图之后已经执行过动作，旧图不能再定位",
                    "重新观察并截图后再登记坐标",
                )
            meta_window = (
                record.pid == getattr(window, "pid", None)
                and record.window_id == getattr(window, "window_id", None)
                and record.metadata.get("bounds") == (
                    window.bounds.to_dict() if getattr(window, "bounds", None) else None
                )
            )
            if not meta_window:
                raise SayPilotError(ErrorCode.STALE_EVIDENCE, "截图后窗口身份或 bounds 已变化",
                                    "旧坐标不能投影到新窗口，请重新截图和登记")
            return record

    def forget_capture(self, session: str | None, capture_id: str, reason: str) -> bool:
        """同步移除被预算淘汰的截图证据，并留下不含图像内容的失效原因。"""
        sid = _session_key(session)
        with self._lock:
            with self._mutation_locked():
                evidence_id = self._capture_index.get((sid, capture_id))
                if evidence_id is None:
                    return False
                self._evict_evidence_locked((sid, evidence_id), reason)
                self._invalidated_captures[(sid, capture_id)] = str(reason)[:40]
                self._persist_locked()
                return True

    @_transactional_mutation
    def validate_handle(
        self, session: str | None, handle_id: str, *, window: Any = None,
    ) -> HandleRecord | None:
        """校验句柄所属 epoch、窗口几何和来源证据；未登记句柄返回 None。"""
        sid = _session_key(session)
        with self._lock:
            if self.ledger.sync_voice_generation(sid, barge_in.generation(sid)):
                self._persist_locked()
            try:
                record = self.ledger.validate_if_bound(sid, handle_id)
            except SayPilotError:
                # validate 可能在过期时顺便把活动句柄移入墓碑。
                self._persist_locked()
                raise
            if record is None:
                return None
            if window is not None:
                current_bounds = (
                    window.bounds.to_dict() if getattr(window, "bounds", None) is not None else None
                )
                if (record.pid is not None and record.pid != getattr(window, "pid", None)) or (
                    record.window_id is not None
                    and record.window_id != getattr(window, "window_id", None)
                ):
                    raise SayPilotError(
                        ErrorCode.STALE_EVIDENCE, f"句柄 {handle_id} 属于另一个窗口",
                        "重新观察目标窗口并获取新的编号",
                    )
                expected = record.metadata.get("window_bounds")
                if expected is not None and expected != current_bounds:
                    raise SayPilotError(
                        ErrorCode.STALE_EVIDENCE, f"句柄 {handle_id} 采集后窗口位置或大小已变化",
                        "旧坐标不能投影到新窗口，请重新观察",
                    )
            if record.evidence_id:
                evidence = self._evidence.get((sid, record.evidence_id))
                if evidence is None or time.time() > evidence.expires_at:
                    raise SayPilotError(
                        ErrorCode.STALE_EVIDENCE, f"句柄 {handle_id} 的来源证据已过期",
                        "重新观察后再操作",
                    )
                if evidence.epoch != self.ledger.epoch(sid):
                    raise SayPilotError(
                        ErrorCode.SESSION_RESET, f"句柄 {handle_id} 的来源证据属于旧 epoch",
                        "重新观察并获取新的编号",
                    )
                if (record.channel in ("vision", "cdp")
                        and evidence.action_seq < self.current_action_seq(sid)):
                    raise SayPilotError(
                        ErrorCode.STALE_EVIDENCE,
                        f"句柄 {handle_id} 来自动作前的旧观察，不能继续定位",
                        "重新观察界面并获取新的编号",
                    )
            return record

    def evidence_for(self, session: str | None, evidence_id: str) -> EvidenceRecord | None:
        with self._lock, self._storage_locked():
            return self._evidence.get((_session_key(session), evidence_id))

    # -- 幂等回执 -----------------------------------------------------------

    def _replay_locked(
        self, sid: str, action_id: str | None, fingerprint: str,
        task_id: str | None = None,
    ) -> dict[str, Any] | None:
        if action_id is None:
            return None
        old = self._receipts.get((sid, action_id))
        if old is None:
            return None
        if (old.fingerprint != fingerprint
                or (task_id is not None and old.task_id != task_id)):
            raise SayPilotError(
                ErrorCode.IDEMPOTENCY_CONFLICT,
                f"action_id {action_id} 已绑定到另一个目标或参数",
                "每次新动作使用新的 action_id；重试同一动作才复用原 ID",
            )
        replay = copy.deepcopy(old.result or {})
        replay["receipt"] = old.to_dict()
        replay["task_id"] = old.task_id
        replay["action_id"] = old.action_id
        replay["idempotent_replay"] = True
        return replay

    def replay_action(
        self, session: str | None, *, action_id: str | None, fingerprint: str,
        task_id: str | None = None,
    ) -> dict[str, Any] | None:
        """只查询已有回执，不创建任务，也不推进动作序号。"""
        if action_id is not None and not _ACTION_ID_RE.fullmatch(action_id):
            raise SayPilotError(
                ErrorCode.UNRESOLVABLE, "action_id 只能包含字母、数字、_ . : -，长度 1-128",
                "使用调用方生成的稳定短 ID，例如 act-001",
            )
        with self._lock, self._storage_locked():
            return self._replay_locked(
                _session_key(session), action_id, fingerprint, task_id,
            )

    def _reject_unresolved_dangerous_receipt_locked(
        self, sid: str, target_fingerprint: str, action: str,
    ) -> None:
        """重启后仍以已发送回执阻止新的危险投递，即使最终账本没来得及落盘。"""
        for receipt in self._receipts.values():
            if (receipt.session_id == sid and receipt.dangerous
                    and receipt.target_fingerprint == target_fingerprint
                    and receipt.action == action
                    and receipt.stage in (ReceiptStage.DISPATCHED, ReceiptStage.UNCERTAIN)):
                raise SayPilotError(
                    ErrorCode.NEEDS_USER,
                    "同一危险目标已有未确认结果的动作回执",
                    "先重新观察界面，由用户确认结果后再决定继续、重试或取消",
                )

    def _begin_action_locked(
        self, sid: str, *, action_id: str | None, fingerprint: str,
        task_id: str | None = None, goal: str = "", window_id: int | None = None,
        element_id: str | None = None, action: str = "",
        target_fingerprint: str | None = None, before_fingerprint: str | None = None,
        dangerous: bool = False, authorized: bool = False,
    ) -> tuple[ActionExecution | None, dict[str, Any] | None]:
        aid = action_id or self._new_id("action")
        key = (sid, aid)
        replay = self._replay_locked(sid, aid, fingerprint, task_id)
        if replay is not None:
            return None, replay
        task = self._task_for_action(sid, task_id, goal)
        if dangerous and target_fingerprint:
            self._reject_unresolved_dangerous_receipt_locked(
                sid, target_fingerprint, action,
            )
            self.dangerous.reject_automatic_retry(
                sid, target_fingerprint, action, authorized=authorized,
            )
        self._action_seq[sid] = self.current_action_seq(sid) + 1
        task.last_action_seq = self._action_seq[sid]
        task.last_action_at = time.time()
        task.updated_at = task.last_action_at
        if task.state in (TaskState.ACCEPTED, TaskState.PLANNING, TaskState.BLOCKED, TaskState.WAITING_USER):
            task.state = TaskState.EXECUTING
            task.waiting_for = None
            task.hint = None
        receipt = ActionReceipt(
            action_id=aid, task_id=task.task_id, session_id=sid,
            generation=task.generation, epoch=task.epoch,
            fingerprint=fingerprint, window_id=window_id,
            element_id=element_id, action=str(action),
            before_fingerprint=before_fingerprint,
            target_fingerprint=target_fingerprint, dangerous=dangerous,
        )
        self._receipts[key] = receipt
        task.actions.append(aid)
        return ActionExecution(self, receipt), None

    def begin_action(
        self, session: str | None, *, action_id: str | None, fingerprint: str,
        task_id: str | None = None, goal: str = "", window_id: int | None = None,
        element_id: str | None = None, action: str = "",
        target_fingerprint: str | None = None, before_fingerprint: str | None = None,
        dangerous: bool = False,
        authorized: bool = False,
    ) -> tuple[ActionExecution | None, dict[str, Any] | None]:
        sid = _session_key(session)
        if action_id is not None and not _ACTION_ID_RE.fullmatch(action_id):
            raise SayPilotError(
                ErrorCode.UNRESOLVABLE, "action_id 只能包含字母、数字、_ . : -，长度 1-128",
                "使用调用方生成的稳定短 ID，例如 act-001",
            )
        with self._lock:
            with self._mutation_locked():
                execution, replay = self._begin_action_locked(
                    sid, action_id=action_id, fingerprint=fingerprint,
                    task_id=task_id, goal=goal, window_id=window_id,
                    element_id=element_id, action=action,
                    target_fingerprint=target_fingerprint,
                    before_fingerprint=before_fingerprint,
                    dangerous=dangerous, authorized=authorized,
                )
                if execution is not None:
                    self._persist_locked()
                return execution, replay

    def mark_dispatched(self, execution: ActionExecution) -> None:
        with self._lock:
            with self._mutation_locked():
                receipt = execution.receipt
                if receipt.stage is ReceiptStage.ACCEPTED:
                    previous_receipt = copy.deepcopy(receipt)
                    receipt.stage = ReceiptStage.DISPATCHED
                    receipt.irreversible = True
                    receipt.updated_at = time.time()
                    try:
                        self._persist_locked()
                    except Exception:
                        # 发送前落盘失败时调用方不会继续输入，因此恢复到可重试的回执状态。
                        receipt.stage = previous_receipt.stage
                        receipt.irreversible = previous_receipt.irreversible
                        receipt.updated_at = previous_receipt.updated_at
                        raise

    def checkpoint(self, execution: ActionExecution, stage: str) -> None:
        with self._lock:
            with self._mutation_locked():
                receipt = execution.receipt
                task = self._tasks[receipt.task_id]
                try:
                    self._check_task_epoch(task)
                except SayPilotError as exc:
                    if receipt.irreversible or receipt.stage is ReceiptStage.DISPATCHED:
                        receipt.stage = ReceiptStage.UNCERTAIN
                        receipt.irreversible = True
                        receipt.error = str(exc.code)
                        receipt.updated_at = time.time()
                        task.state = TaskState.UNCERTAIN
                        task.cancel_reason = "interrupted_after_dispatch"
                        task.waiting_for = "user_decision"
                        task.hint = "动作已发送但旧任务的最终回执被取消；请先重新观察结果"
                        exc.details.update(receipt=receipt.to_dict(), side_effect_possible=True,
                                           checkpoint=stage)
                    else:
                        receipt.stage = ReceiptStage.REJECTED
                        receipt.error = str(exc.code)
                        receipt.updated_at = time.time()
                    self._persist_locked()
                    raise

    @staticmethod
    def _result_uncertain(result: dict[str, Any]) -> bool:
        if result.get("uncertain"):
            return True
        nested = result.get("result")
        return isinstance(nested, dict) and bool(nested.get("uncertain"))

    def complete_action(self, execution: ActionExecution, result: dict[str, Any]) -> dict[str, Any]:
        self.checkpoint(execution, "before_commit")
        with self._lock:
            with self._mutation_locked():
                receipt = execution.receipt
                task = self._tasks[receipt.task_id]
                ok = bool(result.get("ok", True))
                uncertain = self._result_uncertain(result)
                if uncertain:
                    receipt.stage = ReceiptStage.UNCERTAIN
                    task.state = TaskState.UNCERTAIN
                    task.waiting_for = "user_decision"
                    task.hint = "动作可能已经生效；先重新观察界面，不要自动重试或降级"
                elif ok:
                    receipt.stage = ReceiptStage.COMPLETED
                else:
                    receipt.stage = ReceiptStage.REJECTED
                    receipt.error = str(result.get("error") or "ACTION_REJECTED")
                    task.state = TaskState.BLOCKED
                    task.waiting_for = "replan"
                    task.hint = "动作没有成功执行；先重新观察界面并修正目标或参数"
                receipt.updated_at = time.time()
                out = copy.deepcopy(result)
                out["task_id"] = task.task_id
                out["action_id"] = receipt.action_id
                out["receipt"] = receipt.to_dict()
                receipt.result = copy.deepcopy(out)
                if receipt.dangerous and receipt.target_fingerprint:
                    self.dangerous.record(
                        action_id=receipt.action_id, session_id=receipt.session_id,
                        task_id=receipt.task_id, window_id=receipt.window_id,
                        target_fingerprint=receipt.target_fingerprint, action=receipt.action,
                        before_fingerprint=receipt.before_fingerprint,
                        outcome="uncertain" if uncertain else ("completed" if ok else "rejected"),
                    )
                self._persist_locked()
                return out

    def fail_action(self, execution: ActionExecution, error: Exception) -> None:
        with self._lock:
            with self._mutation_locked():
                receipt = execution.receipt
                task = self._tasks[receipt.task_id]
                code = str(error.code) if isinstance(error, SayPilotError) else type(error).__name__
                receipt.error = code
                receipt.updated_at = time.time()
                if receipt.irreversible or receipt.stage is ReceiptStage.DISPATCHED:
                    receipt.stage = ReceiptStage.UNCERTAIN
                    receipt.irreversible = True
                    task.state = TaskState.UNCERTAIN
                    task.waiting_for = "user_decision"
                    task.hint = "动作已发送但返回异常；重新观察后由用户决定，不能自动重试"
                else:
                    receipt.stage = ReceiptStage.REJECTED
                    if isinstance(error, SayPilotError) and error.code is ErrorCode.RISKY_BLOCKED:
                        task.state = TaskState.WAITING_USER
                        task.waiting_for = "confirmation"
                        task.hint = "危险动作需要用户明确确认"
                result = {
                    **(error.to_dict() if isinstance(error, SayPilotError) else {
                        "error": code, "message": str(error),
                    }),
                    "receipt": receipt.to_dict(), "task_id": receipt.task_id,
                    "action_id": receipt.action_id,
                }
                receipt.result = copy.deepcopy(result)
                if receipt.dangerous and receipt.target_fingerprint:
                    self.dangerous.record(
                        action_id=receipt.action_id, session_id=receipt.session_id,
                        task_id=receipt.task_id, window_id=receipt.window_id,
                        target_fingerprint=receipt.target_fingerprint, action=receipt.action,
                        before_fingerprint=receipt.before_fingerprint,
                        outcome="uncertain" if receipt.stage is ReceiptStage.UNCERTAIN else "rejected",
                    )
                if isinstance(error, SayPilotError):
                    error.details.update(receipt=receipt.to_dict(), task_id=receipt.task_id,
                                         action_id=receipt.action_id)
                self._persist_locked()

    # -- 完成与验证 ---------------------------------------------------------

    def finish_task(self, session: str | None, task_id: str | None = None) -> TaskRecord:
        sid = _session_key(session)
        with self._lock:
            with self._mutation_locked():
                task = self._select_task(sid, task_id)
                self._check_task_epoch(task)
                if task.state is TaskState.UNCERTAIN:
                    raise SayPilotError(ErrorCode.NEEDS_USER, "任务结果不确定，不能标记完成",
                                        "先重新观察界面，再由用户决定继续、重试或取消")
                if task.state is TaskState.CANCELLED:
                    raise SayPilotError(ErrorCode.SESSION_RESET, "已取消任务不能重新提交",
                                        "开始新任务并重新观察")
                if task.state in (TaskState.WAITING_USER, TaskState.BLOCKED):
                    raise SayPilotError(
                        ErrorCode.NEEDS_USER, f"任务正在等待用户决定：{task.waiting_for or task.state}",
                        task.hint or "先处理等待中的确认、纠偏或风险决定",
                    )
                if task.state is not TaskState.VERIFIED:
                    task.state = TaskState.COMPLETED
                    task.waiting_for = None
                    task.hint = "动作链已结束；verified 仍需新的可复核证据"
                    task.updated_at = time.time()
                    self._persist_locked()
                return task

    def verify_task(
        self, session: str | None, task_id: str | None,
        evidence: EvidenceRecord, checks_passed: bool,
        checks: list[dict[str, Any]],
        *, review: dict[str, Any] | None = None,
    ) -> TaskRecord:
        sid = _session_key(session)
        with self._lock:
            with self._mutation_locked():
                task = self._select_task(sid, task_id)
                self._check_task_epoch(task)
                if task.state is TaskState.UNCERTAIN:
                    raise SayPilotError(ErrorCode.NEEDS_USER, "uncertain 结果不能自动进入 verified",
                                        "重新观察后由用户决定下一步，确认完成需要新的显式验证任务")
                if task.state is TaskState.CANCELLED:
                    raise SayPilotError(ErrorCode.SESSION_RESET, "已取消任务不能被旧证据验证",
                                        "开始新任务并重新观察")
                if evidence.session_id != sid or evidence.epoch != task.epoch:
                    raise SayPilotError(ErrorCode.SESSION_RESET, "验证证据不属于当前任务 epoch",
                                        "在最终提交前重新观察")
                if evidence.action_seq < task.last_action_seq:
                    raise SayPilotError(ErrorCode.STALE_EVIDENCE, "验证证据早于最后一次动作",
                                        "动作完成后再读取一次树、回读值或窗口状态")
                if time.time() > evidence.expires_at:
                    raise SayPilotError(ErrorCode.STALE_EVIDENCE, "验证证据已过期",
                                        "重新观察并再次验证")
                if all(item.evidence_id != evidence.evidence_id for item in task.evidence):
                    task.evidence.append(evidence)
                task.verification = {
                    "evidence_id": evidence.evidence_id, "checks": copy.deepcopy(checks),
                    "review": copy.deepcopy(review),
                }
                task.updated_at = time.time()
                if checks_passed:
                    task.state = TaskState.VERIFIED
                    task.waiting_for = None
                    task.hint = None
                else:
                    task.state = TaskState.BLOCKED
                    task.waiting_for = "replan"
                    task.hint = "新证据未满足目标条件：下一步应重新规划，不能把动作成功当作目标完成"
                self._persist_locked()
                return task

    def _select_task(self, sid: str, task_id: str | None) -> TaskRecord:
        if task_id:
            task = self._tasks.get(task_id)
            if task is None or task.session_id != sid:
                raise SayPilotError(ErrorCode.UNRESOLVABLE, f"任务 {task_id} 不存在于当前会话")
            return task
        latest = self._latest.get(sid)
        task = self._tasks.get(latest) if latest else None
        if task is None:
            raise SayPilotError(ErrorCode.UNRESOLVABLE, "当前会话还没有任务", "先调用 begin_task")
        return task

    def cancel_task(self, session: str | None, task_id: str | None, reason: str) -> TaskRecord:
        sid = _session_key(session)
        with self._lock:
            with self._mutation_locked():
                task = self._select_task(sid, task_id)
                self._cancel_locked(task, str(reason or "stop"), "用户已停止任务")
                self.arbiter.hold(sid, "stop", str(reason or "user_stop"))
                self.ledger.advance(sid, "stop")
                self._persist_locked()
                return task

    def issue_confirmation(
        self, session: str | None, task_id: str, *, window_id: int | None,
        target_fingerprint: str, action: str, uses: int = 1, ttl: float = 90.0,
    ) -> ConfirmationGrant:
        sid = _session_key(session)
        if not target_fingerprint or not action:
            raise SayPilotError(ErrorCode.UNRESOLVABLE, "确认票据需要目标指纹和动作")
        if type(uses) is not int or not 1 <= uses <= 5:
            raise SayPilotError(ErrorCode.UNRESOLVABLE, "确认票据 uses 必须是 1 到 5 的整数")
        if not isinstance(ttl, (int, float)) or not 1 <= float(ttl) <= 300:
            raise SayPilotError(ErrorCode.UNRESOLVABLE, "确认票据 ttl 必须在 1 到 300 秒之间")
        with self._lock:
            with self._mutation_locked():
                task = self._select_task(sid, task_id)
                self._check_task_epoch(task)
                grant = ConfirmationGrant(
                    grant_id=f"grant-{uuid.uuid4().hex}", task_id=task.task_id,
                    session_id=sid, epoch=task.epoch, window_id=window_id,
                    target_fingerprint=str(target_fingerprint), action=str(action),
                    remaining_uses=uses, expires_at=time.time() + float(ttl),
                )
                self._grants[(sid, grant.grant_id)] = grant
                self._persist_locked()
                return grant

    def consume_confirmation(
        self, session: str | None, confirmation_id: str, *, task_id: str,
        window_id: int | None, target_fingerprint: str, action: str,
    ) -> ConfirmationGrant:
        sid = _session_key(session)
        with self._lock:
            with self._mutation_locked():
                grant = self._validate_confirmation_locked(
                    sid, confirmation_id, task_id=task_id, window_id=window_id,
                    target_fingerprint=target_fingerprint, action=action,
                    persist_expired=True,
                )
                updated = self._consume_confirmation_locked(sid, confirmation_id, grant)
                self._persist_locked()
                return updated

    def _validate_confirmation_locked(
        self, sid: str, confirmation_id: str, *, task_id: str,
        window_id: int | None, target_fingerprint: str, action: str,
        persist_expired: bool = False,
    ) -> ConfirmationGrant:
        grant = self._grants.get((sid, confirmation_id))
        if grant is None:
            raise SayPilotError(
                ErrorCode.RISKY_BLOCKED, "确认票据不存在或不属于当前会话",
                "先为当前任务和目标重新确认",
            )
        if time.time() > grant.expires_at or grant.remaining_uses <= 0:
            self._grants.pop((sid, confirmation_id), None)
            if persist_expired:
                self._persist_locked()
            raise SayPilotError(
                ErrorCode.RISKY_BLOCKED, "确认票据已过期或已用尽",
                "重新观察目标并重新确认",
            )
        if (grant.task_id != task_id or grant.epoch != self.ledger.epoch(sid)
                or grant.window_id != window_id
                or grant.target_fingerprint != target_fingerprint
                or grant.action != str(action)):
            raise SayPilotError(
                ErrorCode.RISKY_BLOCKED, "确认票据与当前任务、窗口或目标不匹配",
                "确认只能用于原任务中的同一目标和动作",
            )
        return grant

    def _consume_confirmation_locked(
        self, sid: str, confirmation_id: str, grant: ConfirmationGrant,
    ) -> ConfirmationGrant:
        updated = ConfirmationGrant(
            grant_id=grant.grant_id, task_id=grant.task_id, session_id=grant.session_id,
            epoch=grant.epoch, window_id=grant.window_id,
            target_fingerprint=grant.target_fingerprint, action=grant.action,
            remaining_uses=grant.remaining_uses - 1, expires_at=grant.expires_at,
        )
        if updated.remaining_uses:
            self._grants[(sid, confirmation_id)] = updated
        else:
            self._grants.pop((sid, confirmation_id), None)
        return updated

    def begin_confirmed_action(
        self, session: str | None, *, action_id: str | None, fingerprint: str,
        task_id: str, confirmation_id: str, window_id: int | None,
        target_fingerprint: str, action: str, before_fingerprint: str | None = None,
        goal: str = "", element_id: str | None = None,
    ) -> tuple[ActionExecution | None, dict[str, Any] | None]:
        """把确认票据校验、动作受理和票据消耗放在同一事务里。"""
        sid = _session_key(session)
        if action_id is not None and not _ACTION_ID_RE.fullmatch(action_id):
            raise SayPilotError(
                ErrorCode.UNRESOLVABLE, "action_id 只能包含字母、数字、_ . : -，长度 1-128",
                "使用调用方生成的稳定短 ID，例如 act-001",
            )
        with self._lock:
            with self._mutation_locked():
                replay = self._replay_locked(sid, action_id, fingerprint, task_id)
                if replay is not None:
                    return None, replay
                grant = self._validate_confirmation_locked(
                    sid, confirmation_id, task_id=task_id, window_id=window_id,
                    target_fingerprint=target_fingerprint, action=action,
                    persist_expired=True,
                )
                ledger_target = self.fingerprint((target_fingerprint, grant.grant_id))
                execution, replay = self._begin_action_locked(
                    sid, action_id=action_id, fingerprint=fingerprint,
                    task_id=task_id, goal=goal, window_id=window_id,
                    element_id=element_id, action=action,
                    target_fingerprint=ledger_target,
                    before_fingerprint=before_fingerprint,
                    dangerous=True, authorized=True,
                )
                assert execution is not None
                self._consume_confirmation_locked(sid, confirmation_id, grant)
                self._persist_locked()
                return execution, None

    def status(self, session: str | None, task_id: str | None = None) -> dict[str, Any]:
        sid = _session_key(session)
        with self._lock, self._storage_locked():
            task_id = task_id or self._latest.get(sid)
            if not task_id:
                return {"task_id": None, "state": None, "epoch": self.ledger.epoch(sid),
                        "generation": barge_in.generation(sid),
                        "pauses": self.arbiter.snapshot(sid)}
            task = self._select_task(sid, task_id)
            out = task.to_dict()
            out["receipts"] = [
                receipt.to_dict() for (key_session, _), receipt in self._receipts.items()
                if key_session == sid and receipt.task_id == task.task_id
            ]
            out["epoch_state"] = self.ledger.summary(sid)
            out["pauses"] = self.arbiter.snapshot(sid)
            return out

    def release_voice_hold(self, session: str | None, generation: int) -> bool:
        with self._lock:
            with self._mutation_locked():
                if barge_in.release(session, generation=generation):
                    self.arbiter.release(session, "voice_pause")
                    self._persist_locked()
                    return True
                return False

    def release_hold(self, session: str | None, source: str) -> bool:
        with self._lock:
            with self._mutation_locked():
                released = self.arbiter.release(session, source)
                if released:
                    self._persist_locked()
                return released

    def pause(
        self, session: str | None, source: str, reason: str = "",
        *, invalidate: bool = False,
    ) -> dict[str, Any]:
        """增加暂停来源；必要时同时使当前会话中的任务与句柄失效。"""
        with self._lock:
            with self._mutation_locked():
                sid = _session_key(session)
                already_held = any(
                    item["source"] == source for item in self.arbiter.snapshot(sid)
                )
                hold = self.arbiter.hold(sid, source, reason)
                epoch = self.ledger.epoch(sid)
                cancelled = 0
                if invalidate and not already_held:
                    reset_reason = source if source in _EPOCH_RESET_REASONS else "pause"
                    epoch = self.ledger.advance(sid, reset_reason)
                    for task in self._tasks.values():
                        if task.session_id != sid or task.state not in _ACTIVE_STATES:
                            continue
                        self._cancel_locked(task, source, reason or "用户已暂停当前会话")
                        cancelled += 1
                self._persist_locked()
                return {
                    "source": hold.source, "reason": hold.reason,
                    "priority": hold.priority, "epoch": epoch,
                    "cancelled_tasks": cancelled,
                }

    def resume(self, session: str | None, up_to: str = "voice_pause") -> list[str]:
        """只释放不高于 up_to 的暂停来源，强暂停必须由对应来源解除。"""
        with self._lock:
            with self._mutation_locked():
                removed = self.arbiter.resume(session, up_to)
                if removed:
                    self._persist_locked()
                return removed


__all__ = [
    "ActionExecution", "ActionReceipt", "EvidenceRecord", "HandleRecord",
    "ConfirmationGrant", "DangerousActionLedger", "DangerousActionRecord",
    "PauseArbiter", "ReceiptStage", "SessionLedger", "TaskRecord",
    "TaskRuntime", "TaskState", "checkpoint", "execution_scope", "mark_dispatched",
]
