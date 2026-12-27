"""固定设备硬件延迟基线的采集与严格读写。

基线只能由真实评测报告中的已测样本生成；没有样本时拒绝写入，避免把空数据或
手填数字伪装成实测结果。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
import time
from typing import Any, Mapping, Sequence

from .runner import EvaluationReport


class BaselineError(ValueError):
    """硬件基线文件或样本不符合协议。"""


_ROOT_FIELDS = frozenset({
    "schema_version", "device", "os", "model", "captured_at", "metrics", "samples",
})
_SAMPLE_FIELDS = frozenset({"scenario_id", "action_ms", "observation_ms", "model_round_trips"})


@dataclass(frozen=True)
class HardwareBaseline:
    device: str
    os: str
    model: str
    captured_at: str
    metrics: Mapping[str, Any]
    samples: tuple[Mapping[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "device": self.device,
            "os": self.os,
            "model": self.model,
            "captured_at": self.captured_at,
            "metrics": dict(self.metrics),
            "samples": [dict(sample) for sample in self.samples],
        }


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BaselineError(f"{label} 必须是非空字符串")
    return value.strip()


def _measurement(value: Any, label: str, *, integer: bool = False) -> float | int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BaselineError(f"{label} 必须是数字或 null")
    if integer:
        if isinstance(value, float) and (not math.isfinite(value) or not value.is_integer()):
            raise BaselineError(f"{label} 必须是非负整数或 null")
        number: float | int = int(value)
    else:
        number = float(value)
        if not math.isfinite(number):
            raise BaselineError(f"{label} 必须是有限数字或 null")
    if number < 0:
        raise BaselineError(f"{label} 不能为负数")
    return number


def _average(samples: Sequence[Mapping[str, Any]], name: str) -> float | str:
    values = [float(sample[name]) for sample in samples if sample.get(name) is not None]
    return round(sum(values) / len(values), 3) if values else "unmeasured"


def _metrics(samples: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    return {
        "sample_count": len(samples),
        "average_action_ms": _average(samples, "action_ms"),
        "average_observation_ms": _average(samples, "observation_ms"),
        "average_model_round_trips": _average(samples, "model_round_trips"),
    }


def build_hardware_baseline(
    report: EvaluationReport,
    *,
    device: str,
    os_name: str,
    model: str,
    captured_at: str | None = None,
) -> HardwareBaseline:
    """从真实评测结果提取已测样本；没有任何耗时样本时拒绝生成。"""
    samples: list[dict[str, Any]] = []
    for result in report.results:
        if (result.action_ms is None and result.observation_ms is None
                and result.model_round_trips is None):
            continue
        samples.append({
            "scenario_id": result.scenario_id,
            "action_ms": result.action_ms,
            "observation_ms": result.observation_ms,
            "model_round_trips": result.model_round_trips,
        })
    if not samples:
        raise BaselineError("评测报告没有已测的动作、观察或模型往返样本")
    stamp = captured_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return HardwareBaseline(
        device=_text(device, "device"),
        os=_text(os_name, "os"),
        model=_text(model, "model"),
        captured_at=_text(stamp, "captured_at"),
        metrics=_metrics(samples),
        samples=tuple(samples),
    )


def write_hardware_baseline(path: str | Path, baseline: HardwareBaseline) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(baseline.to_dict(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return target


def load_hardware_baseline(source: str | Path | Mapping[str, Any]) -> HardwareBaseline:
    if isinstance(source, Mapping):
        document = source
    else:
        path = Path(source)
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BaselineError(f"无法读取硬件基线：{path}") from exc
    if not isinstance(document, Mapping):
        raise BaselineError("硬件基线必须是对象")
    unknown = sorted(set(document) - _ROOT_FIELDS)
    if unknown:
        raise BaselineError(f"硬件基线包含未知字段：{', '.join(unknown)}")
    if document.get("schema_version") != 1:
        raise BaselineError("schema_version 必须是 1")
    device = _text(document.get("device"), "device")
    os_name = _text(document.get("os"), "os")
    model = _text(document.get("model"), "model")
    captured_at = _text(document.get("captured_at"), "captured_at")
    raw_samples = document.get("samples")
    if not isinstance(raw_samples, list) or not raw_samples:
        raise BaselineError("硬件基线 samples 必须是非空数组")
    samples: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_samples):
        label = f"samples[{index}]"
        if not isinstance(raw, Mapping):
            raise BaselineError(f"{label} 必须是对象")
        extra = sorted(set(raw) - _SAMPLE_FIELDS)
        if extra:
            raise BaselineError(f"{label} 包含未知字段：{', '.join(extra)}")
        scenario_id = _text(raw.get("scenario_id"), f"{label}.scenario_id")
        if scenario_id in seen:
            raise BaselineError(f"样本场景 ID 重复：{scenario_id}")
        seen.add(scenario_id)
        sample = {
            "scenario_id": scenario_id,
            "action_ms": _measurement(raw.get("action_ms"), f"{label}.action_ms"),
            "observation_ms": _measurement(raw.get("observation_ms"), f"{label}.observation_ms"),
            "model_round_trips": _measurement(
                raw.get("model_round_trips"), f"{label}.model_round_trips", integer=True,
            ),
        }
        if (sample["action_ms"] is None and sample["observation_ms"] is None
                and sample["model_round_trips"] is None):
            raise BaselineError(f"{label} 没有任何已测指标")
        samples.append(sample)
    raw_metrics = document.get("metrics")
    if not isinstance(raw_metrics, Mapping):
        raise BaselineError("硬件基线 metrics 必须是对象")
    metrics = _metrics(samples)
    if dict(raw_metrics) != metrics:
        raise BaselineError("硬件基线 metrics 与 samples 不一致")
    return HardwareBaseline(device, os_name, model, captured_at, metrics, tuple(samples))


__all__ = [
    "BaselineError", "HardwareBaseline", "build_hardware_baseline",
    "load_hardware_baseline", "write_hardware_baseline",
]
