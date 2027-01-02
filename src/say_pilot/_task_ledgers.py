"""独立维护会话句柄的有效期、暂停优先级以及动作记录。"""

from __future__ import annotations

import math
import re
import threading
import time
from typing import Any

from ._task_records import DangerousActionRecord, HandleRecord, Hold, _SessionState, _iso
from .types import ErrorCode, SayPilotError
from .voice import barge_in


def _session_key(session: str | None) -> str:
    return str(session or barge_in.DEFAULT_SESSION_KEY)


_EPOCH_RESET_REASONS = {
    "new_instruction", "stop", "pause", "user_input", "worker_reset",
    "connection_reset", "reconnect", "handoff", "window_switch", "voice_interrupt",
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
