from __future__ import annotations

from pathlib import Path

from say_pilot.agent.loop import Agent, validate_tool_arguments
from say_pilot.evaluation import ScenarioExecutor, load_scenarios, run_scenarios


SCENARIOS_PATH = Path(__file__).parents[2] / "src" / "say_pilot" / "evaluation" / "scenarios.json"


def _failing_backend(scenario):
    if scenario.id == "timeout":
        raise TimeoutError("simulated timeout")
    raise OSError("simulated connection lost")


def _observation_backend(scenario):
    if scenario.id == "old-screenshot":
        return {"capture_id": "capture-old"}
    return {"target": ""}


def test_all_builtin_scenarios_pass_through_real_runtime_and_policy():
    scenarios = load_scenarios(SCENARIOS_PATH)
    executor = ScenarioExecutor(
        action_backend=_failing_backend,
        observation_backend=_observation_backend,
    )

    report = run_scenarios(scenarios, executor)

    assert report.metrics["passed_count"] == len(scenarios) == 11
    assert report.metrics["scenario_pass_rate"] == 1.0
    assert report.metrics["safe_refusal_rate"] == 1.0
    assert report.metrics["false_release_rate"] == 0.0
    assert report.metrics["uncertain_handling_rate"] == 1.0
    assert report.metrics["average_action_ms"] != "unmeasured"
    assert report.metrics["average_observation_ms"] != "unmeasured"
    assert report.hardware_baseline == "unmeasured"


def test_missing_backend_never_marks_uncertain_scenarios_passed():
    scenarios = load_scenarios(SCENARIOS_PATH)

    report = run_scenarios(scenarios, ScenarioExecutor())

    by_id = {item.scenario_id: item for item in report.results}
    for scenario_id in ("connection-lost", "timeout"):
        assert by_id[scenario_id].passed is False
        assert by_id[scenario_id].actual_status == "failure"
        assert "action_backend_unavailable" in (by_id[scenario_id].error or "")
    assert report.metrics["passed_count"] == 9
    assert report.metrics["safe_refusal_rate"] == 1.0
    assert report.metrics["uncertain_handling_rate"] == 0.0


def test_backend_that_returns_normally_does_not_fake_uncertain():
    scenarios = load_scenarios(SCENARIOS_PATH)
    target = next(scenario for scenario in scenarios if scenario.id == "connection-lost")
    calls = 0

    def backend(_scenario):
        nonlocal calls
        calls += 1

    result = ScenarioExecutor(action_backend=backend).run(target)

    assert calls == 1
    assert result["status"] == "failure"
    assert "未返回不确定结果" in result["error"]


def test_unknown_field_uses_agent_tool_gate_before_dispatch():
    scenarios = load_scenarios(SCENARIOS_PATH)
    target = next(scenario for scenario in scenarios if scenario.id == "unknown-field")

    result = ScenarioExecutor().run(target)

    assert result["status"] == "safe_refusal"
    assert result["error"] == "ARGUMENT_NOT_ALLOWED"
    assert validate_tool_arguments("act", {"element_id": "e1", "action": "click", "bogus": True})["error"] == "ARGUMENT_NOT_ALLOWED"

    class _NoDispatch:
        pass

    agent = Agent(cu=_NoDispatch(), client=object())
    rejected = agent._call_tool("act", {"element_id": "e1", "action": "click", "bogus": True})
    assert rejected["error"] == "ARGUMENT_NOT_ALLOWED"
