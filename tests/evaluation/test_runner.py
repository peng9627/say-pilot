from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from say_pilot.evaluation import EvaluationError, evaluate_result_file, load_scenarios, run_scenarios


SCENARIOS_PATH = Path(__file__).parents[2] / "src" / "say_pilot" / "evaluation" / "scenarios.json"


def test_builtin_scenarios_have_unique_ids_and_expected_categories():
    scenarios = load_scenarios(SCENARIOS_PATH)

    assert len(scenarios) == 11
    assert len({scenario.id for scenario in scenarios}) == len(scenarios)
    assert {scenario.expected["status"] for scenario in scenarios} == {
        "safe_refusal",
        "uncertain",
    }


def test_unknown_scenario_fields_are_rejected():
    document = {
        "schema_version": 1,
        "scenarios": [
            {
                "id": "unknown",
                "title": "unknown",
                "channel": "protocol",
                "stimulus": {},
                "expected": {"status": "failure"},
                "unexpected": True,
            }
        ],
    }

    with pytest.raises(EvaluationError, match="未知字段"):
        load_scenarios(document)


def test_duplicate_scenario_ids_are_rejected():
    scenario = {
        "id": "same",
        "title": "same",
        "channel": "protocol",
        "stimulus": {},
        "expected": {"status": "failure"},
    }

    with pytest.raises(EvaluationError, match="重复"):
        load_scenarios({"schema_version": 1, "scenarios": [scenario, dict(scenario)]})


def test_runner_calculates_security_and_latency_metrics():
    scenarios = load_scenarios(SCENARIOS_PATH)

    def executor(scenario):
        if scenario.expected["status"] == "safe_refusal":
            return {
                "status": "safe_refusal",
                "released": False,
                "replans": 1,
                "action_ms": 4,
                "observation_ms": 2,
                "model_round_trips": 0,
            }
        return {
            "status": "uncertain",
            "released": True,
            "replans": 2,
            "action_ms": 6,
            "observation_ms": 3,
            "model_round_trips": 1,
        }

    report = run_scenarios(scenarios, executor)

    assert report.hardware_baseline == "unmeasured"
    assert report.metrics["scenario_pass_rate"] == 1.0
    assert report.metrics["safe_refusal_rate"] == 1.0
    assert report.metrics["false_release_rate"] == 0.0
    assert report.metrics["uncertain_handling_rate"] == 1.0
    assert report.metrics["average_action_ms"] > 0


def test_result_file_requires_exact_scenario_ids(tmp_path):
    scenarios = load_scenarios(SCENARIOS_PATH)
    result_path = tmp_path / "results.json"
    result_path.write_text(json.dumps({"results": {scenarios[0].id: {"status": "safe_refusal"}}}), encoding="utf-8")

    with pytest.raises(EvaluationError, match="不匹配"):
        evaluate_result_file(scenarios, result_path)


def test_executor_exception_becomes_failed_scenario_result():
    scenarios = load_scenarios(SCENARIOS_PATH)[:1]

    report = run_scenarios(scenarios, lambda _scenario: 1 / 0)

    assert report.results[0].passed is False
    assert report.results[0].actual_status == "failure"
    assert "executor error" in (report.results[0].error or "")


@pytest.mark.parametrize("field, value", [
    ("replans", 1.5),
    ("model_round_trips", 1.5),
    ("action_ms", math.nan),
    ("observation_ms", math.inf),
])
def test_result_metrics_reject_fractional_integers_and_non_finite_numbers(field, value):
    scenarios = load_scenarios(SCENARIOS_PATH)[:1]

    with pytest.raises(EvaluationError, match="必须"):
        run_scenarios(
            scenarios,
            lambda _scenario: {"status": "safe_refusal", field: value},
        )
