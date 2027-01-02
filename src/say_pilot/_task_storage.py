"""任务共享状态及其存储事务。

TaskRuntime 在此状态上执行任务操作。文件刷新只需要本类的快照校验与恢复，
不需要创建执行器或设置交互探针。状态文件仍采用 schema 1。
"""

from __future__ import annotations

import copy
import json
import os
import re
import tempfile
import threading
import time
from contextlib import contextmanager
from enum import StrEnum
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Iterator

from ._task_ledgers import DangerousActionLedger, PauseArbiter, SessionLedger, _HOLD_PRIORITY
from ._task_records import (
    ActionReceipt,
    ConfirmationGrant,
    DangerousActionRecord,
    EvidenceRecord,
    HandleRecord,
    Hold,
    ReceiptStage,
    TaskRecord,
    TaskState,
    _SessionState,
    _iso,
)
from .types import ErrorCode, SayPilotError
from .voice._process import lifecycle_lock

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
    def wrapped(self: "_TaskStore", *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            with self._mutation_locked():
                return method(self, *args, **kwargs)

    return wrapped


class _TaskStore:
    """管理账本、事务与状态文件。不参与任务调度。"""

    def __init__(
        self,
        ledger: SessionLedger | None = None,
        *,
        state_path: str | Path | None = None,
    ) -> None:
        self.ledger = ledger or SessionLedger()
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
                loaded = _TaskStore()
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
