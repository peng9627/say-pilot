"""Android 模型驱动会话：预算、截图新鲜度、幂等步骤与重启恢复。"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from enum import StrEnum
import hashlib
import re
import threading
import time
from typing import Any, Callable
import uuid

from ..task_runtime import TaskRuntime
from ..types import ErrorCode, SayPilotError
from .device import AndroidDeviceManager, AndroidError, _validate_package, _validate_text


_NAMESPACE = "android.sessions"
_ACTION_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
_ACTIONS = frozenset({
    "phone_tap", "phone_swipe", "phone_input_text", "phone_nav", "phone_launch_app",
})
_MAX_RECORDS = 64
_MAX_STEP_CACHE = 64


class AndroidSessionState(StrEnum):
    PLANNING = "planning"
    READY = "ready"
    EXECUTING = "executing"
    BLOCKED = "blocked"
    UNCERTAIN = "uncertain"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


_ACTIVE_STATES = {
    AndroidSessionState.PLANNING, AndroidSessionState.READY,
    AndroidSessionState.EXECUTING, AndroidSessionState.BLOCKED,
}
_TERMINAL_STATES = {
    AndroidSessionState.UNCERTAIN, AndroidSessionState.COMPLETED,
    AndroidSessionState.CANCELLED, AndroidSessionState.EXPIRED,
}


@dataclass
class _SessionRecord:
    session_id: str
    session_key: str
    device_serial: str
    task_id: str
    epoch: int
    generation: int
    state: AndroidSessionState
    revision: int
    instruction_length: int
    instruction_sha256: str
    max_steps: int
    steps_used: int
    created_at: float
    updated_at: float
    expires_at: float
    reason: str | None = None
    last_error: str | None = None
    last_action_id: str | None = None
    last_action: str | None = None
    pending_action_id: str | None = None
    pending_action: str | None = None
    pending_fingerprint: str | None = None
    steps: list[dict[str, Any]] = field(default_factory=list)

    def to_payload(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "session_key": self.session_key,
            "device_serial": self.device_serial,
            "task_id": self.task_id,
            "epoch": self.epoch,
            "generation": self.generation,
            "state": str(self.state),
            "revision": self.revision,
            "instruction_length": self.instruction_length,
            "instruction_sha256": self.instruction_sha256,
            "max_steps": self.max_steps,
            "steps_used": self.steps_used,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "expires_at": self.expires_at,
            "reason": self.reason,
            "last_error": self.last_error,
            "last_action_id": self.last_action_id,
            "last_action": self.last_action,
            "pending_action_id": self.pending_action_id,
            "pending_action": self.pending_action,
            "pending_fingerprint": self.pending_fingerprint,
            "steps": copy.deepcopy(self.steps),
        }

    @classmethod
    def from_payload(cls, raw: Any) -> "_SessionRecord":
        if not isinstance(raw, dict):
            raise ValueError("session 不是对象")
        session_id = _required_text(raw.get("session_id"), "session_id")
        session_key = _required_text(raw.get("session_key"), "session_key")
        device_serial = _required_text(raw.get("device_serial"), "device_serial")
        task_id = _required_text(raw.get("task_id"), "task_id")
        state = AndroidSessionState(str(raw.get("state")))
        revision = _required_int(raw.get("revision"), "revision", minimum=0)
        instruction_length = _required_int(
            raw.get("instruction_length"), "instruction_length", minimum=0,
        )
        instruction_sha256 = _required_text(
            raw.get("instruction_sha256"), "instruction_sha256",
        )
        if not re.fullmatch(r"[0-9a-f]{64}", instruction_sha256):
            raise ValueError("instruction_sha256 不合法")
        max_steps = _required_int(raw.get("max_steps"), "max_steps", minimum=1)
        if max_steps > 20:
            raise ValueError("max_steps 超过上限")
        steps_used = _required_int(raw.get("steps_used"), "steps_used", minimum=0)
        if steps_used > max_steps:
            raise ValueError("steps_used 超过 max_steps")
        created_at = _required_float(raw.get("created_at"), "created_at")
        updated_at = _required_float(raw.get("updated_at"), "updated_at")
        expires_at = _required_float(raw.get("expires_at"), "expires_at")
        steps_raw = raw.get("steps", [])
        if not isinstance(steps_raw, list) or len(steps_raw) > _MAX_STEP_CACHE:
            raise ValueError("steps 不合法")
        steps: list[dict[str, Any]] = []
        for item in steps_raw:
            if not isinstance(item, dict):
                raise ValueError("step 不是对象")
            action_id = _required_text(item.get("action_id"), "step.action_id")
            if not _ACTION_ID_RE.fullmatch(action_id):
                raise ValueError("step.action_id 不合法")
            fingerprint = _required_text(item.get("fingerprint"), "step.fingerprint")
            result = item.get("result")
            if not isinstance(result, dict):
                raise ValueError("step.result 不是对象")
            steps.append({
                "action_id": action_id,
                "fingerprint": fingerprint,
                "result": copy.deepcopy(result),
            })
        return cls(
            session_id=session_id, session_key=session_key,
            device_serial=device_serial, task_id=task_id,
            epoch=_required_int(raw.get("epoch"), "epoch", minimum=0),
            generation=_required_int(raw.get("generation"), "generation", minimum=0),
            state=state, revision=revision,
            instruction_length=instruction_length,
            instruction_sha256=instruction_sha256, max_steps=max_steps,
            steps_used=steps_used, created_at=created_at, updated_at=updated_at,
            expires_at=expires_at, reason=_optional_text(raw.get("reason")),
            last_error=_optional_text(raw.get("last_error")),
            last_action_id=_optional_text(raw.get("last_action_id")),
            last_action=_optional_text(raw.get("last_action")),
            pending_action_id=_optional_text(raw.get("pending_action_id")),
            pending_action=_optional_text(raw.get("pending_action")),
            pending_fingerprint=_optional_text(raw.get("pending_fingerprint")),
            steps=steps,
        )


@dataclass(frozen=True)
class PreparedStep:
    session_id: str
    device_serial: str
    task_id: str
    action_id: str
    action: str
    fingerprint: str
    params: dict[str, Any]
    call_params: dict[str, Any]
    replay: dict[str, Any] | None = None


def _required_text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} 必须是非空字符串")
    return value


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("可选字段必须是字符串")
    return value


def _required_int(value: Any, label: str, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{label} 必须是不小于 {minimum} 的整数")
    return value


def _required_float(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} 必须是数字")
    number = float(value)
    if number != number or abs(number) == float("inf"):
        raise ValueError(f"{label} 必须是有限数字")
    return number


def _digest_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class AndroidSessionManager:
    """把模型指令拆成有预算、有证据且可恢复的手机操作步骤。"""

    def __init__(
        self,
        runtime: TaskRuntime,
        session: Callable[[], str] | str,
        device_manager: AndroidDeviceManager,
    ) -> None:
        self.runtime = runtime
        self._session = session
        self.device_manager = device_manager
        self._lock = threading.RLock()
        self._records: dict[str, _SessionRecord] = {}
        self._latest: dict[str, str] = {}
        self._fresh: dict[str, dict[str, Any]] = {}
        self._load_locked()

    def _sid(self) -> str:
        value = self._session() if callable(self._session) else self._session
        return str(value) if value else "default"

    def _load_locked(self) -> None:
        raw = self.runtime.get_module_state(_NAMESPACE)
        if not raw:
            return
        try:
            if raw.get("version") != 1:
                raise ValueError("不支持的 Android 会话状态版本")
            sessions = raw.get("sessions", [])
            latest = raw.get("latest", {})
            if not isinstance(sessions, list) or not isinstance(latest, dict):
                raise ValueError("Android 会话状态结构损坏")
            records: dict[str, _SessionRecord] = {}
            changed = False
            for item in sessions:
                record = _SessionRecord.from_payload(item)
                if record.session_id in records:
                    raise ValueError("Android 会话编号重复")
                if record.state is AndroidSessionState.EXECUTING:
                    record.state = AndroidSessionState.UNCERTAIN
                    record.reason = "restarted_during_execution"
                    record.last_error = str(ErrorCode.NEEDS_USER)
                    record.updated_at = time.time()
                    record.revision += 1
                    changed = True
                elif record.state is AndroidSessionState.READY:
                    record.state = AndroidSessionState.PLANNING
                    record.reason = "restart_requires_fresh_capture"
                    record.updated_at = time.time()
                    record.revision += 1
                    changed = True
                records[record.session_id] = record
            latest_clean = {
                str(key): str(value) for key, value in latest.items()
                if str(value) in records
            }
            if latest_clean != latest:
                changed = True
            self._records = records
            self._latest = latest_clean
            if changed:
                self._persist_locked(records, latest_clean)
        except SayPilotError:
            raise
        except (KeyError, TypeError, ValueError) as exc:
            raise SayPilotError(
                ErrorCode.INTERNAL,
                "Android 会话状态损坏，无法安全恢复",
                "保留状态文件用于排障，并避免在状态未知时继续手机动作",
                details={"reason": type(exc).__name__},
            ) from exc

    def _persist_locked(
        self, records: dict[str, _SessionRecord], latest: dict[str, str],
    ) -> None:
        payload = {
            "version": 1,
            "sessions": [record.to_payload() for record in records.values()],
            "latest": latest,
        }
        self.runtime.set_module_state(_NAMESPACE, payload)
        self._records = records
        self._latest = latest

    def _working_locked(self) -> tuple[dict[str, _SessionRecord], dict[str, str]]:
        return copy.deepcopy(self._records), dict(self._latest)

    def _find_locked(
        self, records: dict[str, _SessionRecord], session_id: str,
    ) -> _SessionRecord:
        if not isinstance(session_id, str) or not session_id:
            raise SayPilotError(
                ErrorCode.ANDROID_SESSION_NOT_FOUND, "必须提供有效的 session_id",
            )
        record = records.get(session_id)
        if record is None or record.session_key != self._sid():
            raise SayPilotError(
                ErrorCode.ANDROID_SESSION_NOT_FOUND,
                "Android 会话不存在或不属于当前会话",
                "调用 phone_session_status 查看当前会话，或重新开始一个会话",
            )
        return record

    def _touch(self, record: _SessionRecord, now: float) -> None:
        record.updated_at = now
        record.revision += 1

    def _cancel_task_safely(self, record: _SessionRecord, reason: str) -> None:
        try:
            self.runtime.cancel_task(record.session_key, record.task_id, reason)
        except SayPilotError as exc:
            if exc.code not in {ErrorCode.UNRESOLVABLE, ErrorCode.SESSION_RESET}:
                raise

    def _sync_locked(self, record: _SessionRecord, now: float) -> bool:
        if record.state in _TERMINAL_STATES:
            return False
        changed = False
        try:
            status = self.runtime.status(record.session_key, record.task_id)
        except SayPilotError as exc:
            if exc.code is not ErrorCode.UNRESOLVABLE:
                raise
            status = {"state": "cancelled"}
        task_state = status.get("state")
        if task_state == "uncertain":
            record.state = AndroidSessionState.UNCERTAIN
            record.reason = "task_uncertain"
            record.last_error = str(ErrorCode.NEEDS_USER)
            changed = True
        elif task_state == "cancelled":
            record.state = AndroidSessionState.CANCELLED
            record.reason = "task_cancelled"
            changed = True
        elif task_state in {"completed", "verified"}:
            record.state = AndroidSessionState.COMPLETED
            record.reason = "task_completed"
            changed = True
        elif (status.get("epoch") != record.epoch
              or status.get("generation") != record.generation):
            record.state = AndroidSessionState.CANCELLED
            record.reason = "task_context_changed"
            changed = True
        elif now >= record.expires_at:
            if task_state in {"accepted", "planning", "executing", "waiting_user", "blocked"}:
                self._cancel_task_safely(record, "android_session_expired")
            record.state = AndroidSessionState.EXPIRED
            record.reason = "ttl_expired"
            changed = True
        if changed:
            record.pending_action_id = None
            record.pending_action = None
            record.pending_fingerprint = None
            self._touch(record, now)
        return changed

    def _clear_fresh_after_commit(self, record: _SessionRecord) -> None:
        if record.state in _TERMINAL_STATES or record.reason == "fresh_capture_required":
            self._fresh.pop(record.session_id, None)
        if record.state in _TERMINAL_STATES:
            self.device_manager.invalidate_evidence(
                record.device_serial, session=record.session_key,
            )

    def _terminal_error(self, record: _SessionRecord) -> SayPilotError:
        if record.state is AndroidSessionState.UNCERTAIN:
            return SayPilotError(
                ErrorCode.NEEDS_USER,
                "Android 会话的上一步结果不确定，不能自动继续或重试",
                "重新截图并由用户决定下一步；如需结束请显式取消会话",
                details={"session_id": record.session_id, "state": str(record.state)},
            )
        if record.state is AndroidSessionState.EXPIRED:
            return SayPilotError(
                ErrorCode.ANDROID_SESSION_EXPIRED, "Android 会话已过期",
                "重新开始一个会话，并重新截图确认",
                details={"session_id": record.session_id, "state": str(record.state)},
            )
        return SayPilotError(
            ErrorCode.SESSION_RESET,
            f"Android 会话已结束：{record.state}",
            "重新开始一个会话，并重新截图确认",
            details={"session_id": record.session_id, "state": str(record.state)},
        )

    def _budget_error(self, record: _SessionRecord) -> SayPilotError:
        return SayPilotError(
            ErrorCode.ANDROID_SESSION_BUDGET_EXHAUSTED,
            "Android 会话的步骤预算已经用尽",
            "先截图核对结果；需要更多动作时由用户重新开始会话",
            details={
                "session_id": record.session_id, "steps_used": record.steps_used,
                "max_steps": record.max_steps,
            },
        )

    def _snapshot(
        self, record: _SessionRecord, *, now: float | None = None,
        replay: bool = False,
    ) -> dict[str, Any]:
        current = time.time() if now is None else now
        fresh = self._fresh.get(record.session_id)
        fresh_active = bool(fresh and current < float(fresh["expires_at"]))
        out = {
            "ok": True, "platform": "android",
            "session_id": record.session_id,
            "active": record.state in _ACTIVE_STATES,
            "state": str(record.state),
            "device_serial": record.device_serial,
            "task_id": record.task_id,
            "epoch": record.epoch,
            "generation": record.generation,
            "revision": record.revision,
            "instruction_length": record.instruction_length,
            "instruction_sha256": record.instruction_sha256,
            "max_steps": record.max_steps,
            "steps_used": record.steps_used,
            "steps_remaining": max(0, record.max_steps - record.steps_used),
            "created_at": record.created_at,
            "updated_at": record.updated_at,
            "expires_at": record.expires_at,
            "reason": record.reason,
            "last_error": record.last_error,
            "last_action_id": record.last_action_id,
            "last_action": record.last_action,
            "pending_action_id": record.pending_action_id,
            "fresh_capture": fresh_active,
            "fresh_capture_expires_at": (
                float(fresh["expires_at"]) if fresh_active and fresh else None
            ),
        }
        if replay:
            out["idempotent_replay"] = True
        return out

    def _validate_instruction(self, instruction: Any) -> tuple[int, str]:
        if not isinstance(instruction, str) or not instruction.strip():
            raise SayPilotError(
                ErrorCode.UNRESOLVABLE, "会话指令必须是非空字符串",
            )
        if len(instruction) > 4000:
            raise SayPilotError(
                ErrorCode.UNRESOLVABLE, "会话指令超过 4000 字符上限",
            )
        return len(instruction), _digest_text(instruction)

    def start_session(
        self, device_serial: str, instruction: str, *,
        max_steps: int = 8, ttl_s: float = 300.0,
    ) -> dict[str, Any]:
        if isinstance(max_steps, bool) or not isinstance(max_steps, int) or not 1 <= max_steps <= 20:
            raise SayPilotError(
                ErrorCode.UNRESOLVABLE, "max_steps 必须是 1 到 20 的整数",
            )
        if isinstance(ttl_s, bool) or not isinstance(ttl_s, (int, float)) or not 1 <= float(ttl_s) <= 3600:
            raise SayPilotError(
                ErrorCode.UNRESOLVABLE, "ttl_s 必须在 1 到 3600 秒之间",
            )
        length, digest = self._validate_instruction(instruction)
        target = self.device_manager.select(device_serial)
        with self._lock:
            sid = self._sid()
            latest_status = self.runtime.status(sid)
            if latest_status.get("state") == "uncertain":
                raise SayPilotError(
                    ErrorCode.NEEDS_USER,
                    "上一手机任务结果不确定，不能自动开始新会话",
                    "先重新截图确认结果；如需结束请显式取消原会话",
                )
            task = self.runtime.begin_task(sid, f"android-session:{digest[:16]}")
            records, latest = self._working_locked()
            now = time.time()
            for old in records.values():
                if old.session_key == sid and old.state in _ACTIVE_STATES:
                    old.state = AndroidSessionState.CANCELLED
                    old.reason = "superseded"
                    old.pending_action_id = None
                    old.pending_action = None
                    old.pending_fingerprint = None
                    self._touch(old, now)
                    self._fresh.pop(old.session_id, None)
            session_id = f"asess-{uuid.uuid4().hex}"
            record = _SessionRecord(
                session_id=session_id, session_key=sid,
                device_serial=target.serial, task_id=task.task_id,
                epoch=task.epoch, generation=task.generation,
                state=AndroidSessionState.PLANNING, revision=1,
                instruction_length=length, instruction_sha256=digest,
                max_steps=max_steps, steps_used=0,
                created_at=now, updated_at=now, expires_at=now + float(ttl_s),
                reason="awaiting_fresh_capture",
            )
            records[session_id] = record
            latest[sid] = session_id
            self._trim_locked(records, latest)
            self._persist_locked(records, latest)
            return self._snapshot(record, now=now)

    def _trim_locked(
        self, records: dict[str, _SessionRecord], latest: dict[str, str],
    ) -> None:
        if len(records) <= _MAX_RECORDS:
            return
        terminal = sorted(
            (record for record in records.values() if record.state in _TERMINAL_STATES),
            key=lambda item: item.updated_at,
        )
        for record in terminal:
            if len(records) <= _MAX_RECORDS:
                break
            records.pop(record.session_id, None)
            for key, value in list(latest.items()):
                if value == record.session_id:
                    latest.pop(key, None)

    def send_instruction(self, session_id: str, instruction: str) -> dict[str, Any]:
        length, digest = self._validate_instruction(instruction)
        with self._lock:
            records, latest = self._working_locked()
            record = self._find_locked(records, session_id)
            now = time.time()
            self._sync_locked(record, now)
            if record.state in _TERMINAL_STATES:
                self._persist_locked(records, latest)
                self._clear_fresh_after_commit(record)
                raise self._terminal_error(record)
            if record.state is AndroidSessionState.EXECUTING:
                raise SayPilotError(
                    ErrorCode.NEEDS_USER, "上一步仍在执行，不能切换指令",
                )
            if record.steps_used >= record.max_steps or record.reason == "budget_exhausted":
                record.state = AndroidSessionState.BLOCKED
                record.reason = "budget_exhausted"
                self._persist_locked(records, latest)
                raise self._budget_error(record)
            record.instruction_length = length
            record.instruction_sha256 = digest
            record.state = AndroidSessionState.PLANNING
            record.reason = "new_instruction"
            record.last_error = None
            self._touch(record, now)
            self._persist_locked(records, latest)
            self._fresh.pop(record.session_id, None)
            self.device_manager.invalidate_evidence(
                record.device_serial, session=record.session_key,
            )
            return self._snapshot(record, now=now)

    def status(self, session_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            records, latest = self._working_locked()
            sid = self._sid()
            selected = session_id or latest.get(sid)
            if not selected:
                return {
                    "ok": True, "platform": "android", "active": False,
                    "session_id": None, "state": None,
                }
            record = self._find_locked(records, selected)
            now = time.time()
            changed = self._sync_locked(record, now)
            if changed:
                self._persist_locked(records, latest)
                self._clear_fresh_after_commit(record)
            return self._snapshot(record, now=now)

    def prepare_screenshot(self, session_id: str, device_serial: str) -> dict[str, Any]:
        with self._lock:
            records, latest = self._working_locked()
            record = self._find_locked(records, session_id)
            now = time.time()
            changed = self._sync_locked(record, now)
            if record.state in _TERMINAL_STATES:
                if changed:
                    self._persist_locked(records, latest)
                    self._clear_fresh_after_commit(record)
                raise self._terminal_error(record)
            if record.device_serial != device_serial:
                raise SayPilotError(
                    ErrorCode.ANDROID_STALE_EVIDENCE,
                    "截图设备与 Android 会话绑定的设备不一致",
                    "使用会话创建时的 device_serial",
                    details={
                        "expected_device_serial": record.device_serial,
                        "device_serial": device_serial,
                    },
                )
            if changed:
                self._persist_locked(records, latest)
            return self._snapshot(record, now=now)

    def record_capture(
        self, session_id: str, device_serial: str, shot: dict[str, Any],
    ) -> dict[str, Any]:
        with self._lock:
            records, latest = self._working_locked()
            record = self._find_locked(records, session_id)
            now = time.time()
            self._sync_locked(record, now)
            if record.state in _TERMINAL_STATES:
                self._persist_locked(records, latest)
                self._clear_fresh_after_commit(record)
                raise self._terminal_error(record)
            if record.device_serial != device_serial:
                raise SayPilotError(
                    ErrorCode.ANDROID_STALE_EVIDENCE,
                    "截图设备与 Android 会话绑定的设备不一致",
                )
            if (shot.get("task_id") != record.task_id
                    or shot.get("generation") != record.generation):
                record.state = AndroidSessionState.PLANNING
                record.reason = "screenshot_task_mismatch"
                record.last_error = str(ErrorCode.ANDROID_STALE_EVIDENCE)
                self._touch(record, now)
                self._persist_locked(records, latest)
                self._fresh.pop(record.session_id, None)
                raise SayPilotError(
                    ErrorCode.ANDROID_STALE_EVIDENCE,
                    "截图不属于当前 Android 会话任务",
                    "在同一个会话中重新截图",
                )
            capture_id = shot.get("capture_id")
            sha256 = shot.get("sha256")
            expires_at = shot.get("expires_at")
            if (not isinstance(capture_id, str) or not capture_id
                    or not isinstance(sha256, str) or not sha256
                    or isinstance(expires_at, bool)
                    or not isinstance(expires_at, (int, float))):
                raise SayPilotError(
                    ErrorCode.ANDROID_SCREENSHOT_INVALID,
                    "截图返回了不完整的证据元数据",
                )
            fresh = {
                "capture_id": capture_id, "sha256": sha256,
                "observed_at": float(shot.get("observed_at", now)),
                "expires_at": float(expires_at),
            }
            if record.steps_used >= record.max_steps:
                record.state = AndroidSessionState.BLOCKED
                record.reason = "budget_exhausted"
            else:
                record.state = AndroidSessionState.READY
                record.reason = "capture_ready"
            record.last_error = None
            self._touch(record, now)
            self._persist_locked(records, latest)
            self._fresh[record.session_id] = fresh
            return self._snapshot(record, now=now)

    def mark_capture_failure(
        self, session_id: str, device_serial: str, error: Exception,
    ) -> None:
        with self._lock:
            records, latest = self._working_locked()
            record = self._find_locked(records, session_id)
            now = time.time()
            self._sync_locked(record, now)
            if record.state in _TERMINAL_STATES:
                self._persist_locked(records, latest)
                self._clear_fresh_after_commit(record)
                return
            if record.device_serial != device_serial:
                return
            code = str(getattr(error, "code", type(error).__name__))
            record.state = (
                AndroidSessionState.PLANNING
                if code == str(ErrorCode.ANDROID_STALE_EVIDENCE)
                else AndroidSessionState.BLOCKED
            )
            record.reason = "capture_failed"
            record.last_error = code
            self._touch(record, now)
            self._persist_locked(records, latest)
            self._fresh.pop(record.session_id, None)
            self.device_manager.invalidate_evidence(
                record.device_serial, session=record.session_key,
            )

    def _normalize_params(self, action: str, params: dict[str, Any]) -> dict[str, Any]:
        capture_id = params.get("capture_id")
        if action in {"phone_tap", "phone_swipe", "phone_input_text"}:
            if not isinstance(capture_id, str) or not capture_id:
                raise SayPilotError(
                    ErrorCode.ANDROID_STALE_EVIDENCE,
                    f"{action} 需要有效的 capture_id",
                )
        if action in {"phone_tap", "phone_swipe"}:
            for key in (("x", "y") if action == "phone_tap" else ("x", "y", "x2", "y2")):
                value = params.get(key)
                if isinstance(value, bool) or not isinstance(value, int):
                    raise SayPilotError(
                        ErrorCode.ANDROID_OUT_OF_BOUNDS,
                        f"{key} 必须是整数像素坐标",
                    )
            if action == "phone_swipe":
                duration = params.get("duration_ms", 300)
                if (isinstance(duration, bool) or not isinstance(duration, int)
                        or not 1 <= duration <= 10000):
                    raise SayPilotError(
                        ErrorCode.ANDROID_OUT_OF_BOUNDS,
                        "duration_ms 必须在 1 到 10000 之间",
                    )
        if action == "phone_input_text":
            text = params.get("text")
            _validate_text(text)
            return {
                "capture_id": capture_id, "text_length": len(text),
                "text_sha256": _digest_text(text),
            }
        if action == "phone_tap":
            return {"capture_id": capture_id, "x": params["x"], "y": params["y"]}
        if action == "phone_swipe":
            return {
                "capture_id": capture_id,
                "x": params["x"], "y": params["y"],
                "x2": params["x2"], "y2": params["y2"],
                "duration_ms": params.get("duration_ms", 300),
            }
        if action == "phone_nav":
            nav = params.get("nav")
            if not isinstance(nav, str) or not nav:
                raise SayPilotError(
                    ErrorCode.UNRESOLVABLE, "phone_nav 需要 nav 参数",
                )
            return {"nav": nav}
        package = params.get("package")
        package = _validate_package(package)
        if package not in self.device_manager.allowed_packages:
            raise AndroidError(
                ErrorCode.ANDROID_PACKAGE_NOT_ALLOWED,
                f"应用包名 {package} 不在白名单",
            )
        return {"package": package}

    def prepare_step(
        self, session_id: str, action_id: str, action: str,
        params: dict[str, Any],
    ) -> PreparedStep:
        if not isinstance(action_id, str) or not _ACTION_ID_RE.fullmatch(action_id):
            raise SayPilotError(
                ErrorCode.UNRESOLVABLE,
                "action_id 只能包含字母、数字、_ . : -，长度 1-128",
            )
        if action not in _ACTIONS:
            raise SayPilotError(
                ErrorCode.ACTION_UNSUPPORTED, f"不支持的手机会话动作：{action}",
            )
        normalized = self._normalize_params(action, params)
        call_params = dict(params)
        if action == "phone_input_text":
            call_params["text"] = params.get("text")
        with self._lock:
            records, latest = self._working_locked()
            record = self._find_locked(records, session_id)
            now = time.time()
            changed = self._sync_locked(record, now)
            fingerprint = TaskRuntime.fingerprint((
                "android-session-step", record.session_key, record.session_id,
                record.device_serial, action, normalized,
            ))
            for cached in reversed(record.steps):
                if cached.get("action_id") != action_id:
                    continue
                if cached.get("fingerprint") != fingerprint:
                    raise SayPilotError(
                        ErrorCode.IDEMPOTENCY_CONFLICT,
                        f"action_id {action_id} 已绑定到不同的手机动作或参数",
                    )
                replay = copy.deepcopy(cached.get("result") or {})
                replay["idempotent_replay"] = True
                replay["session_id"] = record.session_id
                replay["session_state"] = str(record.state)
                if changed:
                    self._persist_locked(records, latest)
                return PreparedStep(
                    session_id=record.session_id, device_serial=record.device_serial,
                    task_id=record.task_id, action_id=action_id,
                    action=action, fingerprint=fingerprint, params=normalized,
                    call_params=call_params,
                    replay=replay,
                )
            if record.state in _TERMINAL_STATES:
                if changed:
                    self._persist_locked(records, latest)
                    self._clear_fresh_after_commit(record)
                raise self._terminal_error(record)
            if record.state is AndroidSessionState.EXECUTING:
                raise SayPilotError(
                    ErrorCode.NEEDS_USER, "Android 会话正在执行上一步，不能并发提交新动作",
                )
            if record.steps_used >= record.max_steps or record.reason == "budget_exhausted":
                record.state = AndroidSessionState.BLOCKED
                record.reason = "budget_exhausted"
                if changed:
                    self._persist_locked(records, latest)
                raise self._budget_error(record)

            record.steps_used += 1
            fresh = self._fresh.get(record.session_id)
            if not fresh or now >= float(fresh["expires_at"]):
                error = SayPilotError(
                    ErrorCode.ANDROID_STALE_EVIDENCE,
                    "执行手机步骤前必须重新截图",
                    "调用 phone_screenshot 并传入 session_id",
                    details={"steps_used": record.steps_used, "max_steps": record.max_steps},
                )
                self._append_step(
                    record, action_id, fingerprint, self._error_payload(error),
                )
                if record.steps_used >= record.max_steps:
                    record.state = AndroidSessionState.BLOCKED
                    record.reason = "budget_exhausted"
                else:
                    record.state = AndroidSessionState.PLANNING
                    record.reason = "fresh_capture_required"
                record.last_error = str(ErrorCode.ANDROID_STALE_EVIDENCE)
                self._touch(record, now)
                self._persist_locked(records, latest)
                self._fresh.pop(record.session_id, None)
                self.device_manager.invalidate_evidence(
                    record.device_serial, session=record.session_key,
                )
                raise error
            if (action in {"phone_tap", "phone_swipe", "phone_input_text"}
                    and normalized.get("capture_id") != fresh.get("capture_id")):
                error = SayPilotError(
                    ErrorCode.ANDROID_STALE_EVIDENCE,
                    "步骤使用的 capture_id 不是会话最新截图",
                    details={"steps_used": record.steps_used, "max_steps": record.max_steps},
                )
                self._append_step(
                    record, action_id, fingerprint, self._error_payload(error),
                )
                if record.steps_used >= record.max_steps:
                    record.state = AndroidSessionState.BLOCKED
                    record.reason = "budget_exhausted"
                else:
                    record.state = AndroidSessionState.PLANNING
                    record.reason = "fresh_capture_required"
                record.last_error = str(ErrorCode.ANDROID_STALE_EVIDENCE)
                self._touch(record, now)
                self._persist_locked(records, latest)
                self._fresh.pop(record.session_id, None)
                self.device_manager.invalidate_evidence(
                    record.device_serial, session=record.session_key,
                )
                raise error
            try:
                self.device_manager.validate_evidence(
                    record.device_serial, str(fresh["capture_id"]),
                    session=record.session_key,
                )
            except AndroidError as exc:
                self._append_step(
                    record, action_id, fingerprint,
                    {**exc.to_dict(), "ok": False},
                )
                record.last_error = str(exc.code)
                record.reason = "evidence_invalid"
                if record.steps_used >= record.max_steps:
                    record.state = AndroidSessionState.BLOCKED
                    record.reason = "budget_exhausted"
                elif exc.code in {
                    ErrorCode.ANDROID_STALE_EVIDENCE, ErrorCode.ANDROID_STATE_CHANGED,
                }:
                    record.state = AndroidSessionState.PLANNING
                    self._fresh.pop(record.session_id, None)
                else:
                    record.state = AndroidSessionState.BLOCKED
                self._touch(record, now)
                self._persist_locked(records, latest)
                self._fresh.pop(record.session_id, None)
                self.device_manager.invalidate_evidence(
                    record.device_serial, session=record.session_key,
                )
                raise

            record.state = AndroidSessionState.EXECUTING
            record.reason = "step_executing"
            record.last_error = None
            record.last_action_id = action_id
            record.last_action = action
            record.pending_action_id = action_id
            record.pending_action = action
            record.pending_fingerprint = fingerprint
            self._touch(record, now)
            self._persist_locked(records, latest)
            return PreparedStep(
                session_id=record.session_id, device_serial=record.device_serial,
                task_id=record.task_id, action_id=action_id,
                action=action, fingerprint=fingerprint, params=normalized,
                call_params=call_params,
            )

    def _append_step(
        self, record: _SessionRecord, action_id: str, fingerprint: str,
        result: dict[str, Any],
    ) -> None:
        record.steps = [
            item for item in record.steps if item.get("action_id") != action_id
        ]
        record.steps.append({
            "action_id": action_id, "fingerprint": fingerprint,
            "result": copy.deepcopy(result),
        })
        if len(record.steps) > _MAX_STEP_CACHE:
            record.steps = record.steps[-_MAX_STEP_CACHE:]

    @staticmethod
    def _error_payload(error: Exception) -> dict[str, Any]:
        if isinstance(error, SayPilotError):
            payload = error.to_dict()
            payload.setdefault("ok", False)
            return payload
        return {"ok": False, "error": type(error).__name__}

    def complete_step(
        self, prepared: PreparedStep, result: dict[str, Any],
    ) -> dict[str, Any]:
        with self._lock:
            records, latest = self._working_locked()
            record = self._find_locked(records, prepared.session_id)
            now = time.time()
            self._sync_locked(record, now)
            stored = copy.deepcopy(result)
            self._append_step(record, prepared.action_id, prepared.fingerprint, stored)
            record.pending_action_id = None
            record.pending_action = None
            record.pending_fingerprint = None
            uncertain = bool(stored.get("uncertain"))
            nested = stored.get("result")
            if isinstance(nested, dict) and nested.get("uncertain"):
                uncertain = True
            was_terminal = record.state in _TERMINAL_STATES
            if uncertain:
                record.state = AndroidSessionState.UNCERTAIN
                record.reason = "action_result_uncertain"
                record.last_error = str(ErrorCode.ANDROID_RESULT_UNCERTAIN)
            elif was_terminal:
                if stored.get("error"):
                    record.last_error = str(stored["error"])
            elif record.steps_used >= record.max_steps:
                record.state = AndroidSessionState.BLOCKED
                record.reason = "budget_exhausted"
                record.last_error = None
            elif bool(stored.get("ok", True)):
                record.state = AndroidSessionState.PLANNING
                record.reason = "step_completed"
                record.last_error = None
            else:
                record.state = AndroidSessionState.PLANNING
                record.reason = "action_rejected"
                record.last_error = str(stored.get("error") or "ACTION_REJECTED")
            self._touch(record, now)
            self._persist_locked(records, latest)
            self._fresh.pop(record.session_id, None)
            out = copy.deepcopy(stored)
            out["session_id"] = record.session_id
            out["session_state"] = str(record.state)
            out["steps_used"] = record.steps_used
            out["steps_remaining"] = max(0, record.max_steps - record.steps_used)
            return out

    def complete_rejection(self, prepared: PreparedStep, error: Exception) -> None:
        with self._lock:
            records, latest = self._working_locked()
            record = self._find_locked(records, prepared.session_id)
            now = time.time()
            code = str(getattr(error, "code", type(error).__name__))
            payload = self._error_payload(error)
            self._append_step(record, prepared.action_id, prepared.fingerprint, payload)
            record.pending_action_id = None
            record.pending_action = None
            record.pending_fingerprint = None
            self._sync_locked(record, now)
            if record.state not in _TERMINAL_STATES:
                if record.steps_used >= record.max_steps:
                    record.state = AndroidSessionState.BLOCKED
                    record.reason = "budget_exhausted"
                elif code in {
                    str(ErrorCode.ANDROID_STALE_EVIDENCE), str(ErrorCode.ANDROID_STATE_CHANGED),
                }:
                    record.state = AndroidSessionState.PLANNING
                    record.reason = "evidence_invalid"
                    self._fresh.pop(record.session_id, None)
                elif code in {
                    str(ErrorCode.ANDROID_OFFLINE), str(ErrorCode.ANDROID_UNAUTHORIZED),
                    str(ErrorCode.ANDROID_DEVICE_NOT_FOUND), str(ErrorCode.ANDROID_LOCKED),
                    str(ErrorCode.ANDROID_SCREEN_OFF), str(ErrorCode.ANDROID_SCREEN_PROTECTED),
                    str(ErrorCode.ANDROID_STATE_UNAVAILABLE), str(ErrorCode.ANDROID_BACKEND_UNAVAILABLE),
                }:
                    record.state = AndroidSessionState.BLOCKED
                    record.reason = "device_unavailable"
                    self._fresh.pop(record.session_id, None)
                    self.device_manager.invalidate_evidence(
                        record.device_serial, session=record.session_key,
                    )
                else:
                    fresh = self._fresh.get(record.session_id)
                    record.state = (
                        AndroidSessionState.READY
                        if fresh and now < float(fresh["expires_at"])
                        else AndroidSessionState.PLANNING
                    )
                    record.reason = "step_rejected"
            record.last_error = code
            self._touch(record, now)
            self._persist_locked(records, latest)
            if record.state in _TERMINAL_STATES:
                self._fresh.pop(record.session_id, None)

    def cancel_session(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            records, latest = self._working_locked()
            record = self._find_locked(records, session_id)
            now = time.time()
            self._sync_locked(record, now)
            if record.state in {
                AndroidSessionState.COMPLETED, AndroidSessionState.CANCELLED,
                AndroidSessionState.EXPIRED,
            }:
                self._persist_locked(records, latest)
                self._clear_fresh_after_commit(record)
                out = self._snapshot(record, now=now, replay=True)
                return out
            self._cancel_task_safely(record, "android_session_cancelled")
            record.state = AndroidSessionState.CANCELLED
            record.reason = "user_cancelled"
            record.pending_action_id = None
            record.pending_action = None
            record.pending_fingerprint = None
            self._touch(record, now)
            self._persist_locked(records, latest)
            self._fresh.pop(record.session_id, None)
            self.device_manager.invalidate_evidence(
                record.device_serial, session=record.session_key,
            )
            return self._snapshot(record, now=now)


__all__ = [
    "AndroidSessionManager", "AndroidSessionState", "PreparedStep",
]
