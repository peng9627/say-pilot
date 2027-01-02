"""Android 手机控制服务：确认票据、任务回执、幂等重放与审计。

手机 action 不沿用桌面窗口语义：确认目标绑定设备、截图证据（或设备状态指纹）和
具体参数；每次执行都要求 confirmation_id，不接受任何布尔授权参数。
"""

from __future__ import annotations

import hashlib
import threading
import time
from typing import Any, Callable

from .. import audit
from ..task_runtime import ActionExecution, TaskRuntime, execution_scope
from ..types import ErrorCode, SayPilotError
from . import device as android_device
from .device import AndroidDeviceManager, AndroidDeviceState, AndroidError
from .session import AndroidSessionManager, PreparedStep


PHONE_TAP = "phone_tap"
PHONE_SWIPE = "phone_swipe"
PHONE_INPUT_TEXT = "phone_input_text"
PHONE_NAV = "phone_nav"
PHONE_LAUNCH_APP = "phone_launch_app"
PHONE_ACTIONS = frozenset({
    PHONE_TAP, PHONE_SWIPE, PHONE_INPUT_TEXT, PHONE_NAV, PHONE_LAUNCH_APP,
})


def _text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class PhoneService:
    """Android 手机动作的统一入口：证据校验、确认票据、回执与审计。"""

    def __init__(
        self, runtime: TaskRuntime, session: Callable[[], str] | str,
        manager: AndroidDeviceManager | None = None,
    ) -> None:
        self.runtime = runtime
        self._session = session
        if manager is None:
            manager = AndroidDeviceManager.from_env(runtime=runtime)
        elif manager.runtime is None:
            manager.runtime = runtime
        self.manager = manager
        self._lock = threading.RLock()
        self.sessions = AndroidSessionManager(runtime, session, self.manager)

    # -- 基础 ---------------------------------------------------------------

    def _sid(self) -> str:
        value = self._session() if callable(self._session) else self._session
        return str(value) if value else "default"

    @staticmethod
    def _audit(event: str, **fields: Any) -> None:
        audit.record(event, platform="android", **fields)

    def _require_task_id(self, sid: str, task_id: str | None) -> str:
        status = self.runtime.status(sid, task_id)
        selected = task_id or status.get("task_id")
        if not selected:
            raise SayPilotError(
                ErrorCode.UNRESOLVABLE,
                "手机操作前必须先调用 begin_task 建立任务",
                "begin_task → phone_screenshot → 用户确认 → phone_* 动作",
            )
        return str(selected)

    @staticmethod
    def _coordinate(value: Any, label: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise AndroidError(
                ErrorCode.ANDROID_OUT_OF_BOUNDS, f"{label} 必须是整数像素坐标",
            )
        return value

    @staticmethod
    def _duration(value: Any) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 10000:
            raise AndroidError(
                ErrorCode.ANDROID_OUT_OF_BOUNDS, "duration_ms 必须在 1 到 10000 之间",
            )
        return value

    @staticmethod
    def _inside(evidence: dict[str, Any], points: tuple[tuple[str, int, int], ...]) -> None:
        width, height = evidence["width"], evidence["height"]
        for label, x, y in points:
            if not (0 <= x < width and 0 <= y < height):
                raise AndroidError(
                    ErrorCode.ANDROID_OUT_OF_BOUNDS, f"{label}超出当前截图边界",
                    details={"width": width, "height": height},
                )

    @staticmethod
    def _require_capture_id(capture_id: Any, action: str) -> str:
        if not isinstance(capture_id, str) or not capture_id:
            raise AndroidError(
                ErrorCode.ANDROID_STALE_EVIDENCE, f"{action} 需要有效的 capture_id",
                "先调用 phone_screenshot 获取截图证据",
            )
        return capture_id

    # -- 目标指纹 -----------------------------------------------------------

    @staticmethod
    def _evidence_binding(evidence: dict[str, Any]) -> tuple[Any, ...]:
        return (
            "android-evidence", evidence.get("device_serial"), evidence.get("capture_id"),
            evidence.get("sha256"), evidence.get("width"), evidence.get("height"),
            evidence.get("state_width"), evidence.get("state_height"),
            evidence.get("rotation"), evidence.get("foreground_package"),
            evidence.get("observed_at"),
        )

    @staticmethod
    def _state_binding(serial: str, state: AndroidDeviceState) -> tuple[Any, ...]:
        return (
            "android-state", serial, state.width, state.height, state.rotation,
            state.foreground_package, state.screen_on, state.locked, state.secure,
        )

    @classmethod
    def _tap_target(cls, evidence: dict[str, Any], x: int, y: int) -> str:
        return TaskRuntime.fingerprint((*cls._evidence_binding(evidence), "tap", x, y))

    @classmethod
    def _swipe_target(
        cls, evidence: dict[str, Any], x: int, y: int, x2: int, y2: int, duration_ms: int,
    ) -> str:
        return TaskRuntime.fingerprint((
            *cls._evidence_binding(evidence), "swipe", x, y, x2, y2, duration_ms,
        ))

    @classmethod
    def _input_target(cls, evidence: dict[str, Any], text: str) -> str:
        return TaskRuntime.fingerprint((
            *cls._evidence_binding(evidence), "input_text", len(text), _text_digest(text),
        ))

    @classmethod
    def _nav_target(cls, serial: str, state: AndroidDeviceState, nav: str) -> str:
        return TaskRuntime.fingerprint((*cls._state_binding(serial, state), "nav", nav))

    @classmethod
    def _launch_target(cls, serial: str, state: AndroidDeviceState, package: str) -> str:
        return TaskRuntime.fingerprint((
            *cls._state_binding(serial, state), "launch_app", package,
        ))

    # -- 准备与校验 ---------------------------------------------------------

    def _tap_evidence(
        self, sid: str, serial: str, capture_id: Any, x: Any, y: Any,
    ) -> tuple[dict[str, Any], int, int]:
        capture_id = self._require_capture_id(capture_id, PHONE_TAP)
        x, y = self._coordinate(x, "x"), self._coordinate(y, "y")
        evidence = self.manager.validate_evidence(serial, capture_id, session=sid)
        self._inside(evidence, (("点击坐标", x, y),))
        return evidence, x, y

    def _swipe_evidence(
        self, sid: str, serial: str, capture_id: Any, x: Any, y: Any,
        x2: Any, y2: Any, duration_ms: Any,
    ) -> tuple[dict[str, Any], int, int, int, int, int]:
        capture_id = self._require_capture_id(capture_id, PHONE_SWIPE)
        x, y = self._coordinate(x, "x"), self._coordinate(y, "y")
        x2, y2 = self._coordinate(x2, "x2"), self._coordinate(y2, "y2")
        duration_ms = self._duration(duration_ms)
        evidence = self.manager.validate_evidence(serial, capture_id, session=sid)
        self._inside(evidence, (("滑动起点", x, y), ("滑动终点", x2, y2)))
        return evidence, x, y, x2, y2, duration_ms

    def _input_evidence(
        self, sid: str, serial: str, capture_id: Any, text: Any,
    ) -> tuple[dict[str, Any], str]:
        text = android_device._validate_text(text)
        capture_id = self._require_capture_id(capture_id, PHONE_INPUT_TEXT)
        evidence = self.manager.validate_evidence(serial, capture_id, session=sid)
        return evidence, text

    def _nav_state(self, serial: str, nav: Any) -> tuple[AndroidDeviceState, str]:
        if nav not in android_device._NAV_KEYS:
            raise AndroidError(
                ErrorCode.ANDROID_COMMAND_FAILED, f"不支持的导航动作：{nav}",
                "可选 back / home / recents / notification",
            )
        return self.manager.ready_state(serial), str(nav)

    def _launch_state(self, serial: str, package: Any) -> tuple[AndroidDeviceState, str]:
        package = android_device._validate_package(package)
        if package not in self.manager.allowed_packages:
            raise AndroidError(
                ErrorCode.ANDROID_PACKAGE_NOT_ALLOWED, f"应用包名 {package} 不在白名单",
                "通过 SAY_PILOT_ANDROID_ALLOWED_PACKAGES 配置逗号分隔的允许包名",
            )
        return self.manager.ready_state(serial), package

    # -- 只读 ---------------------------------------------------------------

    def list_devices(self) -> dict[str, Any]:
        targets = [item.to_dict() for item in self.manager.list_devices()]
        return {
            "ok": True, "platform": "android", "devices": targets, "count": len(targets),
        }

    def screenshot(
        self, device_serial: str, session_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if session_id is None:
                return self.manager.screenshot(device_serial, session=self._sid())
            self.sessions.prepare_screenshot(session_id, device_serial)
            try:
                shot = self.manager.screenshot(device_serial, session=self._sid())
            except Exception as exc:
                self.sessions.mark_capture_failure(session_id, device_serial, exc)
                raise
            state = self.sessions.record_capture(session_id, device_serial, shot)
            shot["session_id"] = session_id
            shot["session_state"] = state["state"]
            shot["session_revision"] = state["revision"]
            return shot

    # -- 模型驱动会话 -------------------------------------------------------

    def start_session(
        self, device_serial: str, instruction: str, *,
        max_steps: int = 8, ttl_s: float = 300.0,
    ) -> dict[str, Any]:
        with self._lock:
            result = self.sessions.start_session(
                device_serial, instruction, max_steps=max_steps, ttl_s=ttl_s,
            )
            self._audit(
                "session_started", session_id=result["session_id"],
                device_serial=device_serial, task_id=result["task_id"],
                max_steps=max_steps, ttl_s=float(ttl_s),
            )
            return result

    def send_instruction(self, session_id: str, instruction: str) -> dict[str, Any]:
        with self._lock:
            result = self.sessions.send_instruction(session_id, instruction)
            self._audit(
                "session_instruction", session_id=session_id,
                revision=result["revision"],
            )
            return result

    def session_status(self, session_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            return self.sessions.status(session_id)

    def session_step(
        self, session_id: str, action_id: str, action: str, *,
        capture_id: str | None = None, x: Any = None, y: Any = None,
        x2: Any = None, y2: Any = None, duration_ms: Any = 300,
        text: str | None = None, nav: str | None = None,
        package: str | None = None, confirmation_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            prepared = self.sessions.prepare_step(
                session_id, action_id, action, {
                    "capture_id": capture_id, "x": x, "y": y,
                    "x2": x2, "y2": y2, "duration_ms": duration_ms,
                    "text": text, "nav": nav, "package": package,
                },
            )
            if prepared.replay is not None:
                self._audit(
                    "session_step_replay", session_id=session_id,
                    action_id=action_id, action=action,
                )
                return prepared.replay
            try:
                result = self._dispatch_session_step(prepared, confirmation_id)
            except Exception as exc:
                self.sessions.complete_rejection(prepared, exc)
                self._audit(
                    "session_step_rejected", session_id=session_id,
                    action_id=action_id, action=action,
                    error=str(getattr(exc, "code", type(exc).__name__)),
                )
                raise
            out = self.sessions.complete_step(prepared, result)
            self._audit(
                "session_step_done", session_id=session_id,
                action_id=action_id, action=action,
                state=out.get("session_state"), uncertain=bool(out.get("uncertain")),
            )
            return out

    def _dispatch_session_step(
        self, prepared: PreparedStep, confirmation_id: str | None,
    ) -> dict[str, Any]:
        params = prepared.params
        common = {
            "task_id": prepared.task_id,
            "action_id": prepared.action_id,
            "confirmation_id": confirmation_id,
        }
        if prepared.action == PHONE_TAP:
            return self.tap(
                prepared.device_serial, params["capture_id"], params["x"], params["y"],
                **common,
            )
        if prepared.action == PHONE_SWIPE:
            return self.swipe(
                prepared.device_serial, params["capture_id"],
                params["x"], params["y"], params["x2"], params["y2"],
                params["duration_ms"], **common,
            )
        if prepared.action == PHONE_INPUT_TEXT:
            return self.input_text(
                prepared.device_serial, params["capture_id"],
                prepared.call_params.get("text"), **common,
            )
        if prepared.action == PHONE_NAV:
            return self.nav(prepared.device_serial, params["nav"], **common)
        return self.launch_app(prepared.device_serial, params["package"], **common)

    def cancel_session(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            result = self.sessions.cancel_session(session_id)
            self._audit(
                "session_cancelled", session_id=session_id,
                idempotent_replay=bool(result.get("idempotent_replay")),
            )
            return result

    # -- 确认票据 -----------------------------------------------------------

    def confirm(
        self, device_serial: str, action: str, *,
        capture_id: str | None = None, x: Any = None, y: Any = None,
        x2: Any = None, y2: Any = None, duration_ms: Any = 300,
        package: str | None = None, text: str | None = None, nav: str | None = None,
        task_id: str | None = None, uses: int = 1, ttl: float = 90.0,
    ) -> dict[str, Any]:
        with self._lock:
            sid = self._sid()
            selected = self._require_task_id(sid, task_id)
            if action not in PHONE_ACTIONS:
                raise SayPilotError(
                    ErrorCode.UNRESOLVABLE,
                    "phone_confirm 的 action 必须是 phone_tap / phone_swipe / "
                    "phone_input_text / phone_nav / phone_launch_app",
                    "先选定本次要确认的手机动作",
                )
            extra: dict[str, Any] = {}
            if action == PHONE_TAP:
                evidence, x, y = self._tap_evidence(sid, device_serial, capture_id, x, y)
                target = self._tap_target(evidence, x, y)
                extra["capture_id"] = capture_id
            elif action == PHONE_SWIPE:
                evidence, x, y, x2, y2, duration_ms = self._swipe_evidence(
                    sid, device_serial, capture_id, x, y, x2, y2, duration_ms,
                )
                target = self._swipe_target(evidence, x, y, x2, y2, duration_ms)
                extra["capture_id"] = capture_id
            elif action == PHONE_INPUT_TEXT:
                evidence, text = self._input_evidence(sid, device_serial, capture_id, text)
                target = self._input_target(evidence, text)
                extra["capture_id"] = capture_id
                extra["text_length"] = len(text)
                extra["text_sha256"] = _text_digest(text)
            elif action == PHONE_NAV:
                state, nav = self._nav_state(device_serial, nav)
                target = self._nav_target(device_serial, state, nav)
                extra["nav"] = nav
                extra["foreground_package"] = state.foreground_package
            else:
                state, package = self._launch_state(device_serial, package)
                target = self._launch_target(device_serial, state, package)
                extra["package"] = package
                extra["foreground_package"] = state.foreground_package
            grant = self.runtime.issue_confirmation(
                sid, selected, window_id=None, target_fingerprint=target,
                action=action, uses=uses, ttl=ttl,
            )
            return {
                "ok": True, "platform": "android", "device_serial": device_serial,
                **grant.to_dict(), **extra,
            }

    # -- 写动作 -------------------------------------------------------------

    def tap(
        self, device_serial: str, capture_id: str, x: Any, y: Any, *,
        task_id: str | None = None, action_id: str | None = None,
        confirmation_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            sid = self._sid()
            selected = self._require_task_id(sid, task_id)
            fingerprint = TaskRuntime.fingerprint((
                "android-action", sid, device_serial, PHONE_TAP, capture_id, x, y,
            ))
            replay = self.runtime.replay_action(
                sid, action_id=action_id, fingerprint=fingerprint, task_id=selected,
            )
            if replay is not None:
                return replay
            try:
                evidence, x, y = self._tap_evidence(sid, device_serial, capture_id, x, y)
            except AndroidError as exc:
                self._audit(
                    "blocked", device_serial=device_serial, action=PHONE_TAP,
                    task_id=selected, action_id=action_id, capture_id=capture_id,
                    error=str(exc.code),
                )
                raise
            return self._execute(
                sid=sid, selected=selected, action=PHONE_TAP, action_id=action_id,
                confirmation_id=confirmation_id, fingerprint=fingerprint,
                target_fingerprint=self._tap_target(evidence, x, y),
                before_fingerprint=TaskRuntime.fingerprint(self._evidence_binding(evidence)),
                device_serial=device_serial, capture_id=capture_id,
                call=lambda: self.manager.tap(device_serial, capture_id, x, y, session=sid),
            )

    def swipe(
        self, device_serial: str, capture_id: str, x: Any, y: Any, x2: Any, y2: Any,
        duration_ms: Any = 300, *, task_id: str | None = None,
        action_id: str | None = None, confirmation_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            sid = self._sid()
            selected = self._require_task_id(sid, task_id)
            fingerprint = TaskRuntime.fingerprint((
                "android-action", sid, device_serial, PHONE_SWIPE, capture_id,
                x, y, x2, y2, duration_ms,
            ))
            replay = self.runtime.replay_action(
                sid, action_id=action_id, fingerprint=fingerprint, task_id=selected,
            )
            if replay is not None:
                return replay
            try:
                evidence, x, y, x2, y2, duration_ms = self._swipe_evidence(
                    sid, device_serial, capture_id, x, y, x2, y2, duration_ms,
                )
            except AndroidError as exc:
                self._audit(
                    "blocked", device_serial=device_serial, action=PHONE_SWIPE,
                    task_id=selected, action_id=action_id, capture_id=capture_id,
                    error=str(exc.code),
                )
                raise
            return self._execute(
                sid=sid, selected=selected, action=PHONE_SWIPE, action_id=action_id,
                confirmation_id=confirmation_id, fingerprint=fingerprint,
                target_fingerprint=self._swipe_target(evidence, x, y, x2, y2, duration_ms),
                before_fingerprint=TaskRuntime.fingerprint(self._evidence_binding(evidence)),
                device_serial=device_serial, capture_id=capture_id,
                call=lambda: self.manager.swipe(
                    device_serial, capture_id, x, y, x2, y2, duration_ms, session=sid,
                ),
            )

    def input_text(
        self, device_serial: str, capture_id: str, text: Any, *,
        task_id: str | None = None, action_id: str | None = None,
        confirmation_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            sid = self._sid()
            selected = self._require_task_id(sid, task_id)
            try:
                text = android_device._validate_text(text)
            except AndroidError as exc:
                self._audit(
                    "blocked", device_serial=device_serial, action=PHONE_INPUT_TEXT,
                    task_id=selected, action_id=action_id, capture_id=capture_id,
                    error=str(exc.code), text_length=len(text) if isinstance(text, str) else None,
                )
                raise
            fingerprint = TaskRuntime.fingerprint((
                "android-action", sid, device_serial, PHONE_INPUT_TEXT, capture_id,
                len(text), _text_digest(text),
            ))
            replay = self.runtime.replay_action(
                sid, action_id=action_id, fingerprint=fingerprint, task_id=selected,
            )
            if replay is not None:
                return replay
            try:
                evidence, text = self._input_evidence(sid, device_serial, capture_id, text)
            except AndroidError as exc:
                self._audit(
                    "blocked", device_serial=device_serial, action=PHONE_INPUT_TEXT,
                    task_id=selected, action_id=action_id, capture_id=capture_id,
                    error=str(exc.code), text_length=len(text),
                )
                raise
            return self._execute(
                sid=sid, selected=selected, action=PHONE_INPUT_TEXT, action_id=action_id,
                confirmation_id=confirmation_id, fingerprint=fingerprint,
                target_fingerprint=self._input_target(evidence, text),
                before_fingerprint=TaskRuntime.fingerprint(self._evidence_binding(evidence)),
                device_serial=device_serial, capture_id=capture_id,
                extra_audit={"text_length": len(text)},
                call=lambda: self.manager.input_text(
                    device_serial, capture_id, text, session=sid,
                ),
            )

    def nav(
        self, device_serial: str, nav: Any, *, task_id: str | None = None,
        action_id: str | None = None, confirmation_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            sid = self._sid()
            selected = self._require_task_id(sid, task_id)
            try:
                state, nav = self._nav_state(device_serial, nav)
            except AndroidError as exc:
                self._audit(
                    "blocked", device_serial=device_serial, action=PHONE_NAV,
                    task_id=selected, action_id=action_id, error=str(exc.code),
                )
                raise
            fingerprint = TaskRuntime.fingerprint((
                "android-action", sid, device_serial, PHONE_NAV, nav,
            ))
            replay = self.runtime.replay_action(
                sid, action_id=action_id, fingerprint=fingerprint, task_id=selected,
            )
            if replay is not None:
                return replay
            return self._execute(
                sid=sid, selected=selected, action=PHONE_NAV, action_id=action_id,
                confirmation_id=confirmation_id, fingerprint=fingerprint,
                target_fingerprint=self._nav_target(device_serial, state, nav),
                before_fingerprint=TaskRuntime.fingerprint(self._state_binding(device_serial, state)),
                device_serial=device_serial,
                extra_audit={"nav": nav},
                call=lambda: self.manager.nav(device_serial, nav, session=sid, expected_state=state),
            )

    def launch_app(
        self, device_serial: str, package: Any, *, task_id: str | None = None,
        action_id: str | None = None, confirmation_id: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            sid = self._sid()
            selected = self._require_task_id(sid, task_id)
            try:
                state, package = self._launch_state(device_serial, package)
            except AndroidError as exc:
                self._audit(
                    "blocked", device_serial=device_serial, action=PHONE_LAUNCH_APP,
                    task_id=selected, action_id=action_id, error=str(exc.code),
                )
                raise
            fingerprint = TaskRuntime.fingerprint((
                "android-action", sid, device_serial, PHONE_LAUNCH_APP, package,
            ))
            replay = self.runtime.replay_action(
                sid, action_id=action_id, fingerprint=fingerprint, task_id=selected,
            )
            if replay is not None:
                return replay
            return self._execute(
                sid=sid, selected=selected, action=PHONE_LAUNCH_APP, action_id=action_id,
                confirmation_id=confirmation_id, fingerprint=fingerprint,
                target_fingerprint=self._launch_target(device_serial, state, package),
                before_fingerprint=TaskRuntime.fingerprint(self._state_binding(device_serial, state)),
                device_serial=device_serial,
                extra_audit={"package": package},
                call=lambda: self.manager.launch_app(
                    device_serial, package, session=sid, expected_state=state,
                ),
            )

    # -- 执行 ---------------------------------------------------------------

    def _execute(
        self, *, sid: str, selected: str, action: str, action_id: str | None,
        confirmation_id: str | None, fingerprint: str, target_fingerprint: str,
        before_fingerprint: str | None, device_serial: str,
        capture_id: str | None = None, extra_audit: dict[str, Any] | None = None,
        call: Callable[[], dict[str, Any]],
    ) -> dict[str, Any]:
        base: dict[str, Any] = {
            "device_serial": device_serial, "capture_id": capture_id, **(extra_audit or {}),
            "action": action, "task_id": selected, "action_id": action_id,
        }
        if not isinstance(confirmation_id, str) or not confirmation_id.strip():
            self._audit("blocked", **base, error=str(ErrorCode.ANDROID_CONFIRM_REQUIRED))
            raise AndroidError(
                ErrorCode.ANDROID_CONFIRM_REQUIRED,
                "手机动作必须提供 confirmation_id",
                "由用户明确确认后调用 phone_confirm，再把票据用于同一设备、证据和参数",
            )
        try:
            execution, replay = self.runtime.begin_confirmed_action(
                sid, action_id=action_id, fingerprint=fingerprint, task_id=selected,
                confirmation_id=confirmation_id, window_id=None,
                target_fingerprint=target_fingerprint, action=action,
                goal=f"android:{action}", before_fingerprint=before_fingerprint,
            )
        except SayPilotError as exc:
            self._audit("blocked", **base, error=str(exc.code))
            raise
        if replay is not None:
            return replay
        assert execution is not None
        receipt = execution.receipt
        base["task_id"] = receipt.task_id
        base["action_id"] = receipt.action_id
        self._audit("attempt", **base)
        started = time.perf_counter()
        try:
            with execution_scope(execution):
                result = call()
        except Exception as exc:  # noqa: BLE001 - 仅实际投递后的异常才是 uncertain
            if not receipt.irreversible:
                try:
                    self.runtime.fail_action(execution, exc)
                except Exception:
                    pass
                self._audit(
                    "blocked", **base, ok=False,
                    error=str(getattr(exc, "code", type(exc).__name__)),
                    elapsed_ms=round((time.perf_counter() - started) * 1000, 1),
                )
                raise
            out = self._uncertain(execution, exc)
            self._audit(
                "done", **base, ok=False, uncertain=True,
                error=str(ErrorCode.ANDROID_RESULT_UNCERTAIN),
                cause=str(getattr(exc, "code", type(exc).__name__)),
                elapsed_ms=round((time.perf_counter() - started) * 1000, 1),
            )
            return out
        try:
            out = self.runtime.complete_action(execution, result)
        except Exception as exc:  # noqa: BLE001 - 回执落盘失败也只能安全返回 uncertain
            out = self._uncertain_result(execution, exc)
            self._audit(
                "done", **base, ok=False, uncertain=True,
                error=str(ErrorCode.ANDROID_RESULT_UNCERTAIN),
                cause=type(exc).__name__,
                elapsed_ms=round((time.perf_counter() - started) * 1000, 1),
            )
            return out
        self._audit(
            "done", **base, ok=bool(out.get("ok", True)), uncertain=False,
            elapsed_ms=round((time.perf_counter() - started) * 1000, 1),
        )
        return out

    def _uncertain(self, execution: ActionExecution, exc: Exception) -> dict[str, Any]:
        result = self._uncertain_result(execution, exc)
        try:
            return self.runtime.complete_action(execution, result)
        except Exception:  # noqa: BLE001 - 只返回安全兜底，不重复收尾同一执行对象
            return result

    @staticmethod
    def _uncertain_result(execution: ActionExecution, exc: Exception) -> dict[str, Any]:
        receipt = execution.receipt
        receipt_payload = receipt.to_dict()
        receipt_payload["stage"] = "uncertain"
        receipt_payload["irreversible"] = True
        return {
            "ok": False, "uncertain": True, "error": str(ErrorCode.ANDROID_RESULT_UNCERTAIN),
            "message": "手机动作已经发送，但后端没有返回确定结果；不要自动重试",
            "hint": "重新调用 phone_screenshot 观察设备，由用户决定下一步",
            "platform": "android", "action": receipt.action,
            "cause": str(getattr(exc, "code", type(exc).__name__)),
            "task_id": receipt.task_id,
            "action_id": receipt.action_id,
            "receipt": receipt_payload,
        }


__all__ = [
    "PHONE_ACTIONS", "PHONE_INPUT_TEXT", "PHONE_LAUNCH_APP", "PHONE_NAV",
    "PHONE_SWIPE", "PHONE_TAP", "PhoneService",
]
