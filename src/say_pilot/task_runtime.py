"""任务生命周期、动作回执与会话级失效账本。

这一层不依赖任何平台 API。Dispatcher 在真正发送输入前调用 checkpoint，MCP
层负责创建任务并按 action_id 缓存回执，从而把“动作已发送”“动作完成”和
“用户目标已验证”分开表达。
"""

from __future__ import annotations

import copy
import hashlib
import re
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

from ._task_ledgers import (
    DangerousActionLedger,
    PauseArbiter,
    SessionLedger,
    _EPOCH_RESET_REASONS,
    _session_key,
)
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
    _iso,
)
from ._task_storage import _TaskStore, _transactional_mutation
from .types import ErrorCode, SayPilotError
from .voice import barge_in

_ACTIVE_STATES = {
    TaskState.ACCEPTED, TaskState.PLANNING, TaskState.EXECUTING,
    TaskState.WAITING_USER, TaskState.BLOCKED,
}
_ACTION_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")


@dataclass
class ActionExecution:
    manager: "TaskRuntime"
    receipt: ActionReceipt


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


class TaskRuntime(_TaskStore):
    """会话内任务、证据与幂等回执的进程内账本。"""

    def __init__(
        self,
        ledger: SessionLedger | None = None,
        *,
        interaction_probe: Callable[[], Any] | None = None,
        state_path: str | Path | None = None,
    ) -> None:
        self.interaction_probe = interaction_probe
        super().__init__(ledger, state_path=state_path)

    # -- 诊断与句柄 ---------------------------------------------------------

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
                hold: Hold = self.arbiter.hold(sid, source, reason)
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
