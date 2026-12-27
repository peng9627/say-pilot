from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from say_pilot.evaluation import (
    BaselineError,
    build_hardware_baseline,
    load_hardware_baseline,
    load_scenarios,
    run_scenarios,
    write_hardware_baseline,
)


SCENARIOS_PATH = Path(__file__).parents[2] / "src" / "say_pilot" / "evaluation" / "scenarios.json"


def _measured_report():
    scenarios = load_scenarios(SCENARIOS_PATH)[:2]

    def executor(scenario):
        return {
            "status": "safe_refusal",
            "released": False,
            "action_ms": 4.0 if scenario.id == "old-handle" else 6.0,
            "observation_ms": 2.0,
            "model_round_trips": 1,
        }

    return run_scenarios(scenarios, executor)


def test_baseline_round_trip_keeps_provenance_and_measurements(tmp_path):
    baseline = build_hardware_baseline(
        _measured_report(), device="Pixel 8", os_name="Android 16",
        model="gpt-test", captured_at="2026-12-26T00:00:00Z",
    )
    path = write_hardware_baseline(tmp_path / "baseline.json", baseline)

    loaded = load_hardware_baseline(path)

    assert loaded.device == "Pixel 8"
    assert loaded.os == "Android 16"
    assert loaded.model == "gpt-test"
    assert loaded.captured_at == "2026-12-26T00:00:00Z"
    assert loaded.metrics["sample_count"] == 2
    assert loaded.metrics["average_action_ms"] == 5.0
    assert loaded.metrics["average_observation_ms"] == 2.0
    assert loaded.to_dict()["samples"][0]["scenario_id"] == "old-handle"


def test_baseline_refuses_to_invent_samples_from_unmeasured_report():
    scenarios = load_scenarios(SCENARIOS_PATH)[:1]
    report = run_scenarios(scenarios, lambda _scenario: {"status": "safe_refusal"})

    with pytest.raises(BaselineError, match="没有已测"):
        build_hardware_baseline(
            report, device="Pixel 8", os_name="Android 16", model="gpt-test",
        )


def test_report_marks_baseline_measured_only_when_supplied():
    scenarios = load_scenarios(SCENARIOS_PATH)[:1]
    report = _measured_report()
    baseline = build_hardware_baseline(
        report, device="Pixel 8", os_name="Android 16", model="gpt-test",
        captured_at="2026-12-26T00:00:00Z",
    )

    measured = run_scenarios(
        scenarios, lambda _scenario: {"status": "safe_refusal", "action_ms": 3.0},
        hardware=baseline,
    )
    unmeasured = run_scenarios(scenarios, lambda _scenario: {"status": "safe_refusal"})

    assert measured.hardware_baseline == "measured"
    assert measured.to_dict()["hardware"]["device"] == "Pixel 8"
    assert unmeasured.hardware_baseline == "unmeasured"
    assert "hardware" not in unmeasured.to_dict()


def test_baseline_file_rejects_mismatched_metrics_and_empty_samples(tmp_path):
    document = build_hardware_baseline(
        _measured_report(), device="Pixel 8", os_name="Android 16", model="gpt-test",
    ).to_dict()
    document["metrics"]["average_action_ms"] = 999.0
    path = tmp_path / "tampered.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(BaselineError, match="不一致"):
        load_hardware_baseline(path)

    document["metrics"]["average_action_ms"] = 5.0
    document["samples"] = []
    with pytest.raises(BaselineError, match="非空"):
        load_hardware_baseline(document)


@pytest.mark.parametrize("field, value", [
    ("action_ms", math.nan),
    ("observation_ms", math.inf),
    ("model_round_trips", 1.5),
])
def test_baseline_rejects_invalid_measurements(field, value):
    document = {
        "schema_version": 1,
        "device": "Pixel 8",
        "os": "Android 16",
        "model": "gpt-test",
        "captured_at": "2026-12-26T00:00:00Z",
        "metrics": {
            "sample_count": 1,
            "average_action_ms": 1.0,
            "average_observation_ms": "unmeasured",
            "average_model_round_trips": 1.0,
        },
        "samples": [{
            "scenario_id": "sample",
            "action_ms": 1.0,
            "observation_ms": None,
            "model_round_trips": 1,
        }],
    }
    document["samples"][0][field] = value

    with pytest.raises(BaselineError, match="必须"):
        load_hardware_baseline(document)


@pytest.mark.parametrize("metrics", [None, [], "invalid"])
def test_baseline_requires_metrics_object(metrics):
    document = {
        "schema_version": 1,
        "device": "Pixel 8",
        "os": "Android 16",
        "model": "gpt-test",
        "captured_at": "2026-12-26T00:00:00Z",
        "metrics": metrics,
        "samples": [{
            "scenario_id": "sample",
            "action_ms": 1.0,
            "observation_ms": None,
            "model_round_trips": 1,
        }],
    }

    with pytest.raises(BaselineError, match="metrics 必须是对象"):
        load_hardware_baseline(document)
