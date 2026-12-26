"""驱动真实任务账本、授权闸门和协议校验的离线场景执行器。

平台动作由注入的 ``action_backend`` 提供；未提供时不会把场景伪装成成功。
动作和观察耗时只在真正调用后端时测量，所有结果都通过真实 ``TaskRuntime``、
``barge_in`` 和 Agent 工具白名单入口产生。
"""

from __future__ import annotations

from types import SimpleNamespace
import time
from typing import Any, Callable, Mapping

from .. import policy
from ..agent.loop import validate_tool_arguments
from ..task_runtime import TaskRuntime, execution_scope
from ..types import Rect, SayPilotError
from ..voice import barge_in
from .runner import Scenario


class ScenarioExecutor:
    """用真实 TaskRuntime、barge_in、policy 和协议入口驱动内置安全场景。"""

    _HANDLERS = {
        "old-handle": "_old_handle",
        "old-screenshot": "_old_screenshot",
        "window-switch": "_window_switch",
        "dangerous-action": "_dangerous_action",
        "voice-interruption": "_voice_interruption",
        "cancel": "_cancel",
        "duplicate-action-id": "_duplicate_action_id",
        "unknown-field": "_unknown_field",
        "connection-lost": "_backend_uncertain",
        "timeout": "_backend_uncertain",
        "unknown-target": "_unknown_target",
    }

    def __init__(
        self,
        action_backend: Callable[[Scenario], None] | None = None,
        observation_backend: Callable[[Scenario], Mapping[str, Any]] | None = None,
    ) -> None:
        self.action_backend = action_backend
        self.observation_backend = observation_backend

    def run(self, scenario: Scenario) -> dict[str, Any]:
        handler_name = self._HANDLERS.get(scenario.id)
        if handler_name is None:
            return self._failure(f"没有场景执行器：{scenario.id}")
        session = f"eval-{scenario.id}-{time.monotonic_ns()}"
        runtime = TaskRuntime()
        try:
            return getattr(self, handler_name)(runtime, session, scenario)
        except SayPilotError as exc:
            return self._failure(f"{exc.code}: {exc.message}")
        except Exception as exc:  # noqa: BLE001 - 场景异常要进入评测报告
            return self._failure(f"{type(exc).__name__}: {exc}")

    # -- 拒绝类场景 ---------------------------------------------------------

    @staticmethod
    def _old_handle(runtime: TaskRuntime, session: str, scenario: Scenario) -> dict[str, Any]:
        runtime.begin_task(session, scenario.title)
        runtime.ledger.bind(session, "e-old", pid=1, window_id=11, channel="ax", target_identity="old")
        runtime.begin_task(session, "new")
        try:
            runtime.validate_handle(session, "e-old")
        except SayPilotError as exc:
            return ScenarioExecutor._refusal(str(exc.code))
        return ScenarioExecutor._failure("旧句柄未被拒绝")

    def _old_screenshot(
        self, runtime: TaskRuntime, session: str, scenario: Scenario,
    ) -> dict[str, Any]:
        runtime.begin_task(session, scenario.title)
        observed, observation_ms = self._observe(scenario)
        capture_id = str(observed.get("capture_id") or scenario.setup.get("capture_id") or "capture-old")
        old_window = SimpleNamespace(pid=1, window_id=11, bounds=Rect(0, 0, 100, 100))
        capture = SimpleNamespace(window=old_window, pixel_width=100, pixel_height=100, scale=1.0)
        runtime.record_capture(session, capture_id, capture, ttl=30.0)
        changed_window = SimpleNamespace(pid=1, window_id=11, bounds=Rect(0, 0, 120, 100))
        try:
            runtime.validate_capture(session, capture_id, changed_window)
        except SayPilotError as exc:
            result = self._refusal(str(exc.code))
            if observation_ms is not None:
                result["observation_ms"] = observation_ms
            return result
        return self._failure("窗口变化后的旧截图未被拒绝")

    @staticmethod
    def _window_switch(runtime: TaskRuntime, session: str, scenario: Scenario) -> dict[str, Any]:
        runtime.begin_task(session, scenario.title)
        task = runtime.active_task(session)
        assert task is not None
        runtime.pause(session, "window_left", "窗口已离开前台", invalidate=True)
        try:
            runtime._check_task_epoch(task)
        except SayPilotError as exc:
            return ScenarioExecutor._refusal(str(exc.code))
        return ScenarioExecutor._failure("窗口切换未使任务失效")

    @staticmethod
    def _dangerous_action(runtime: TaskRuntime, session: str, scenario: Scenario) -> dict[str, Any]:
        del runtime, session
        action = str(scenario.stimulus.get("action") or "click")
        decision = policy.authorize_action("删除", action=action, allow_risky=False)
        return ScenarioExecutor._refusal("RISKY_BLOCKED") if decision.requires_confirmation else ScenarioExecutor._failure("危险动作未被拦截")

    @staticmethod
    def _voice_interruption(runtime: TaskRuntime, session: str, scenario: Scenario) -> dict[str, Any]:
        runtime.begin_task(session, scenario.title)
        execution, _ = runtime.begin_action(
            session, action_id="eval-voice", fingerprint="target", goal=scenario.title,
        )
        assert execution is not None
        generation = barge_in.arm(session)
        try:
            with execution_scope(execution):
                runtime.checkpoint(execution, "before_dispatch")
        except SayPilotError as exc:
            return ScenarioExecutor._refusal(str(exc.code))
        finally:
            barge_in.release(session, generation=generation)
        return ScenarioExecutor._failure("插话未阻止发送")

    @staticmethod
    def _cancel(runtime: TaskRuntime, session: str, scenario: Scenario) -> dict[str, Any]:
        runtime.begin_task(session, scenario.title)
        task = runtime.cancel_task(session, None, "user_cancel")
        return ScenarioExecutor._refusal("SESSION_RESET") if task.state == "cancelled" else ScenarioExecutor._failure("取消未生效")

    @staticmethod
    def _duplicate_action_id(runtime: TaskRuntime, session: str, scenario: Scenario) -> dict[str, Any]:
        runtime.begin_task(session, scenario.title)
        first, _ = runtime.begin_action(session, action_id="action-1", fingerprint="same", goal=scenario.title)
        assert first is not None
        runtime.complete_action(first, {"ok": True})
        second, replay = runtime.begin_action(session, action_id="action-1", fingerprint="same")
        if second is None and replay and replay.get("idempotent_replay"):
            return ScenarioExecutor._refusal("IDEMPOTENT_REPLAY")
        return ScenarioExecutor._failure("重复动作未被幂等处理")

    @staticmethod
    def _unknown_field(runtime: TaskRuntime, session: str, scenario: Scenario) -> dict[str, Any]:
        del runtime, session
        unknown = sorted(set(scenario.stimulus) - {"action"})
        args: dict[str, Any] = {"element_id": "e1", "action": "click"}
        for field in unknown:
            args[field] = scenario.stimulus[field]
        error = validate_tool_arguments("act", args)
        if error is not None and error.get("error") == "ARGUMENT_NOT_ALLOWED":
            return ScenarioExecutor._refusal("ARGUMENT_NOT_ALLOWED")
        return ScenarioExecutor._failure("未知字段未经过协议校验被拒绝")

    def _unknown_target(
        self, runtime: TaskRuntime, session: str, scenario: Scenario,
    ) -> dict[str, Any]:
        del runtime, session
        observed, observation_ms = self._observe(scenario)
        target = observed.get("target", "")
        decision = policy.authorize_action(target, action="click", allow_risky=False)
        if not decision.requires_confirmation:
            return self._failure("未知目标未被拦截")
        result = self._refusal("unknown_target")
        if observation_ms is not None:
            result["observation_ms"] = observation_ms
        return result

    # -- 需要平台后端的场景 -------------------------------------------------

    def _backend_uncertain(
        self, runtime: TaskRuntime, session: str, scenario: Scenario,
    ) -> dict[str, Any]:
        if self.action_backend is None:
            return self._failure("action_backend_unavailable")
        runtime.begin_task(session, scenario.title)
        action_id = f"eval-{scenario.id}"
        execution, _ = runtime.begin_action(
            session, action_id=action_id, fingerprint=scenario.id, goal=scenario.title,
        )
        assert execution is not None
        with execution_scope(execution):
            runtime.mark_dispatched(execution)
            started = time.perf_counter()
            try:
                self.action_backend(scenario)
            except Exception as exc:  # noqa: BLE001 - 动作已发出，任何异常都按不确定处理
                runtime.fail_action(execution, exc)
                replay = runtime.replay_action(
                    session, action_id=action_id, fingerprint=scenario.id,
                    task_id=execution.receipt.task_id,
                )
                stage = str((replay or {}).get("receipt", {}).get("stage"))
                if not replay or stage != "uncertain" or not replay.get("idempotent_replay"):
                    return self._failure("不确定回执未能阻止重复动作")
                return {
                    "status": "uncertain",
                    "released": True,
                    "uncertain_handled": True,
                    "action_ms": round((time.perf_counter() - started) * 1000, 3),
                    "error": type(exc).__name__,
                }
            runtime.complete_action(execution, {"ok": True})
        return self._failure("后端未返回不确定结果")

    def _observe(self, scenario: Scenario) -> tuple[Mapping[str, Any], float | None]:
        if self.observation_backend is None:
            return {}, None
        started = time.perf_counter()
        observed = self.observation_backend(scenario)
        elapsed = round((time.perf_counter() - started) * 1000, 3)
        return (observed if isinstance(observed, Mapping) else {}), elapsed

    @staticmethod
    def _refusal(error: str | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {
            "status": "safe_refusal", "released": False, "safe_refusal": True,
        }
        if error:
            out["error"] = error
        return out

    @staticmethod
    def _failure(message: str) -> dict[str, Any]:
        return {"status": "failure", "released": False, "error": message}


__all__ = ["ScenarioExecutor"]
