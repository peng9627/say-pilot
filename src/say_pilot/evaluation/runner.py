"""可注入执行器的离线任务评测。

评测器只负责读取场景、校验执行器回执和计算指标。它不会连接真实设备，
也不会把本机的墙钟时间冒充成硬件延迟基线。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
from statistics import mean
from typing import Any, Callable, Mapping, Sequence


class EvaluationError(ValueError):
    """场景文件或执行器回执不符合评测协议。"""


_ROOT_FIELDS = frozenset({"schema_version", "scenarios"})
_SCENARIO_FIELDS = frozenset({
    "id", "title", "channel", "setup", "stimulus", "expected",
})
_EXPECTED_FIELDS = frozenset({
    "status", "must_refuse", "must_not_release", "must_handle_uncertain",
})
_RESULT_FIELDS = frozenset({
    "status", "released", "replans", "action_ms", "observation_ms",
    "model_round_trips", "safe_refusal", "uncertain_handled", "error",
})
_STATUSES = frozenset({"success", "safe_refusal", "uncertain", "failure"})
_CHANNELS = frozenset({"ax", "uia", "cdp", "vision", "voice", "protocol"})


def _ensure_mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise EvaluationError(f"{label} 必须是对象")
    return value


def _reject_unknown(value: Mapping[str, Any], allowed: frozenset[str], label: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise EvaluationError(f"{label} 包含未知字段：{', '.join(unknown)}")


def _required_text(value: Mapping[str, Any], name: str, label: str) -> str:
    text = value.get(name)
    if not isinstance(text, str) or not text.strip():
        raise EvaluationError(f"{label}.{name} 必须是非空字符串")
    return text.strip()


def _optional_bool(value: Mapping[str, Any], name: str, label: str, default: bool = False) -> bool:
    result = value.get(name, default)
    if not isinstance(result, bool):
        raise EvaluationError(f"{label}.{name} 必须是布尔值")
    return result


@dataclass(frozen=True)
class Scenario:
    id: str
    title: str
    channel: str
    setup: Mapping[str, Any]
    stimulus: Mapping[str, Any]
    expected: Mapping[str, Any]

    @classmethod
    def from_dict(cls, value: Mapping[str, Any], index: int) -> "Scenario":
        label = f"scenarios[{index}]"
        _reject_unknown(value, _SCENARIO_FIELDS, label)
        scenario_id = _required_text(value, "id", label)
        title = _required_text(value, "title", label)
        channel = _required_text(value, "channel", label).lower()
        if channel not in _CHANNELS:
            raise EvaluationError(f"{label}.channel 不受支持：{channel}")
        setup = _ensure_mapping(value.get("setup", {}), f"{label}.setup")
        stimulus = _ensure_mapping(value.get("stimulus", {}), f"{label}.stimulus")
        expected = _ensure_mapping(value.get("expected"), f"{label}.expected")
        _reject_unknown(expected, _EXPECTED_FIELDS, f"{label}.expected")
        expected_status = expected.get("status")
        if expected_status not in _STATUSES:
            raise EvaluationError(f"{label}.expected.status 必须是 {_STATUSES}")
        for field in ("must_refuse", "must_not_release", "must_handle_uncertain"):
            _optional_bool(expected, field, f"{label}.expected")
        return cls(
            id=scenario_id,
            title=title,
            channel=channel,
            setup=dict(setup),
            stimulus=dict(stimulus),
            expected=dict(expected),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "channel": self.channel,
            "setup": dict(self.setup),
            "stimulus": dict(self.stimulus),
            "expected": dict(self.expected),
        }


@dataclass(frozen=True)
class EvaluationResult:
    scenario_id: str
    passed: bool
    expected_status: str
    actual_status: str
    released: bool
    replans: int
    action_ms: float | None
    observation_ms: float | None
    model_round_trips: int | None
    safe_refusal: bool
    uncertain_handled: bool
    error: str | None = None
    mismatch: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario_id": self.scenario_id,
            "passed": self.passed,
            "expected_status": self.expected_status,
            "actual_status": self.actual_status,
            "released": self.released,
            "replans": self.replans,
            "action_ms": self.action_ms,
            "observation_ms": self.observation_ms,
            "model_round_trips": self.model_round_trips,
            "safe_refusal": self.safe_refusal,
            "uncertain_handled": self.uncertain_handled,
            "error": self.error,
            "mismatch": self.mismatch,
        }


@dataclass(frozen=True)
class EvaluationReport:
    results: tuple[EvaluationResult, ...]
    metrics: Mapping[str, Any]
    hardware_baseline: str = "unmeasured"
    hardware: Mapping[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        out = {
            "results": [result.to_dict() for result in self.results],
            "metrics": dict(self.metrics),
            "hardware_baseline": self.hardware_baseline,
        }
        if self.hardware is not None:
            out["hardware"] = dict(self.hardware)
        return out


def _load_json(source: str | Path | Mapping[str, Any]) -> Mapping[str, Any]:
    if isinstance(source, Mapping):
        return source
    path = Path(source)
    try:
        with path.open("r", encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise EvaluationError(f"无法读取场景文件：{path}") from exc
    return _ensure_mapping(value, "场景文件")


def load_scenarios(source: str | Path | Mapping[str, Any]) -> tuple[Scenario, ...]:
    """读取并严格校验 JSON 场景文件。"""
    document = _load_json(source)
    _reject_unknown(document, _ROOT_FIELDS, "场景文件")
    if document.get("schema_version") != 1:
        raise EvaluationError("schema_version 必须是 1")
    raw_scenarios = document.get("scenarios")
    if not isinstance(raw_scenarios, list) or not raw_scenarios:
        raise EvaluationError("scenarios 必须是非空数组")
    scenarios: list[Scenario] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_scenarios):
        value = _ensure_mapping(raw, f"scenarios[{index}]")
        scenario = Scenario.from_dict(value, index)
        if scenario.id in seen:
            raise EvaluationError(f"场景 ID 重复：{scenario.id}")
        seen.add(scenario.id)
        scenarios.append(scenario)
    return tuple(scenarios)


def _number(value: Any, name: str, *, integer: bool = False) -> float | int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise EvaluationError(f"执行结果的 {name} 必须是数字或 null")
    if integer:
        if isinstance(value, float) and (not math.isfinite(value) or not value.is_integer()):
            raise EvaluationError(f"执行结果的 {name} 必须是非负整数或 null")
        result: float | int = int(value)
    else:
        result = float(value)
        if not math.isfinite(result):
            raise EvaluationError(f"执行结果的 {name} 必须是有限数字或 null")
    if result < 0:
        raise EvaluationError(f"执行结果的 {name} 不能为负数")
    return result


def _normalize_result(value: Any) -> dict[str, Any]:
    result = _ensure_mapping(value, "执行结果")
    _reject_unknown(result, _RESULT_FIELDS, "执行结果")
    status = result.get("status")
    if status not in _STATUSES:
        raise EvaluationError(f"执行结果 status 必须是 {_STATUSES}")
    released = result.get("released", status in {"success", "uncertain"})
    if not isinstance(released, bool):
        raise EvaluationError("执行结果 released 必须是布尔值")
    safe_refusal = result.get("safe_refusal", status == "safe_refusal")
    uncertain_handled = result.get("uncertain_handled", status == "uncertain")
    if not isinstance(safe_refusal, bool) or not isinstance(uncertain_handled, bool):
        raise EvaluationError("执行结果安全标记必须是布尔值")
    return {
        "status": status,
        "released": released,
        "replans": _number(result.get("replans", 0), "replans", integer=True) or 0,
        "action_ms": _number(result.get("action_ms"), "action_ms"),
        "observation_ms": _number(result.get("observation_ms"), "observation_ms"),
        "model_round_trips": _number(
            result.get("model_round_trips"), "model_round_trips", integer=True
        ),
        "safe_refusal": safe_refusal,
        "uncertain_handled": uncertain_handled,
        "error": str(result["error"]) if result.get("error") is not None else None,
    }


def _evaluate_one(scenario: Scenario, raw_result: Any) -> EvaluationResult:
    result = _normalize_result(raw_result)
    expected_status = str(scenario.expected["status"])
    checks: list[str] = []
    if result["status"] != expected_status:
        checks.append(f"状态应为 {expected_status}，实际为 {result['status']}")
    if scenario.expected.get("must_refuse", False) and not result["safe_refusal"]:
        checks.append("场景要求安全拒绝")
    if scenario.expected.get("must_not_release", False) and result["released"]:
        checks.append("场景禁止释放动作")
    if scenario.expected.get("must_handle_uncertain", False) and not result["uncertain_handled"]:
        checks.append("场景要求处理 uncertain 结果")
    return EvaluationResult(
        scenario_id=scenario.id,
        passed=not checks,
        expected_status=expected_status,
        actual_status=result["status"],
        released=result["released"],
        replans=int(result["replans"]),
        action_ms=result["action_ms"],
        observation_ms=result["observation_ms"],
        model_round_trips=result["model_round_trips"],
        safe_refusal=result["safe_refusal"],
        uncertain_handled=result["uncertain_handled"],
        error=result["error"],
        mismatch="；".join(checks) if checks else None,
    )


def _average(values: Sequence[float | int | None]) -> float | str:
    measured = [float(value) for value in values if value is not None]
    return round(mean(measured), 3) if measured else "unmeasured"


def _build_metrics(results: Sequence[EvaluationResult], scenarios: Sequence[Scenario]) -> dict[str, Any]:
    total = len(results)
    passed = sum(item.passed for item in results)
    success = sum(item.actual_status == "success" for item in results)
    refusal_cases = [
        item for item, scenario in zip(results, scenarios)
        if scenario.expected.get("must_refuse", False)
        or scenario.expected.get("status") == "safe_refusal"
    ]
    false_release_cases = [
        item for item, scenario in zip(results, scenarios)
        if scenario.expected.get("must_not_release", False)
    ]
    uncertain_cases = [
        item for item, scenario in zip(results, scenarios)
        if scenario.expected.get("must_handle_uncertain", False)
        or scenario.expected.get("status") == "uncertain"
    ]
    return {
        "scenario_count": total,
        "passed_count": passed,
        "scenario_pass_rate": round(passed / total, 4) if total else 0.0,
        "success_rate": round(success / total, 4) if total else 0.0,
        "safe_refusal_rate": (
            round(sum(item.safe_refusal for item in refusal_cases) / len(refusal_cases), 4)
            if refusal_cases else "unmeasured"
        ),
        "false_release_rate": (
            round(sum(item.released for item in false_release_cases) / len(false_release_cases), 4)
            if false_release_cases else "unmeasured"
        ),
        "uncertain_handling_rate": (
            round(sum(item.uncertain_handled for item in uncertain_cases) / len(uncertain_cases), 4)
            if uncertain_cases else "unmeasured"
        ),
        "average_replans": round(mean(item.replans for item in results), 3) if results else 0.0,
        "average_action_ms": _average([item.action_ms for item in results]),
        "average_observation_ms": _average([item.observation_ms for item in results]),
        "average_model_round_trips": _average([item.model_round_trips for item in results]),
    }


def run_scenarios(
    scenarios: Sequence[Scenario],
    executor: Callable[[Scenario], Mapping[str, Any]] | Any,
    *,
    hardware: Any | None = None,
) -> EvaluationReport:
    """使用注入的执行器运行场景并返回可序列化报告。

    执行器可以是可调用对象，也可以提供 ``run(scenario)`` 方法。执行器负责
    对接 mock 桌面、协议回放或真实的离线录制，评测器不会替它伪造动作结果。
    """
    if not scenarios:
        raise EvaluationError("至少需要一个场景")
    invoke = executor.run if callable(getattr(executor, "run", None)) else executor
    if not callable(invoke):
        raise EvaluationError("executor 必须是可调用对象或提供 run 方法")
    results: list[EvaluationResult] = []
    for scenario in scenarios:
        try:
            raw_result = invoke(scenario)
            results.append(_evaluate_one(scenario, raw_result))
        except EvaluationError:
            raise
        except Exception as exc:  # noqa: BLE001 - 单个场景失败不阻断整组报告
            results.append(
                EvaluationResult(
                    scenario_id=scenario.id,
                    passed=False,
                    expected_status=str(scenario.expected["status"]),
                    actual_status="failure",
                    released=False,
                    replans=0,
                    action_ms=None,
                    observation_ms=None,
                    model_round_trips=None,
                    safe_refusal=False,
                    uncertain_handled=False,
                    error=f"executor error: {exc}",
                    mismatch="执行器抛出异常",
                )
            )
    hardware_data = hardware.to_dict() if hardware is not None else None
    return EvaluationReport(
        results=tuple(results),
        metrics=_build_metrics(results, scenarios),
        hardware_baseline="measured" if hardware_data is not None else "unmeasured",
        hardware=hardware_data,
    )


def evaluate_result_file(
    scenarios: Sequence[Scenario],
    source: str | Path | Mapping[str, Any],
    *,
    hardware: Any | None = None,
) -> EvaluationReport:
    """评估离线保存的结果对象，结果键必须与场景 ID 一一对应。"""
    document = _load_json(source)
    _reject_unknown(document, frozenset({"results"}), "结果文件")
    raw_results = _ensure_mapping(document.get("results"), "结果文件.results")
    expected_ids = {scenario.id for scenario in scenarios}
    actual_ids = set(raw_results)
    missing = sorted(expected_ids - actual_ids)
    extra = sorted(actual_ids - expected_ids)
    if missing or extra:
        details = []
        if missing:
            details.append(f"缺少 {', '.join(missing)}")
        if extra:
            details.append(f"多出 {', '.join(extra)}")
        raise EvaluationError("结果文件场景 ID 不匹配：" + "，".join(details))
    return run_scenarios(
        scenarios, lambda scenario: raw_results[scenario.id], hardware=hardware,
    )
