from __future__ import annotations

import json

from say_pilot.evaluation import __main__ as evaluation_cli


def _scenario_document() -> dict:
    return {
        "schema_version": 1,
        "scenarios": [
            {
                "id": "old-handle",
                "title": "旧元素句柄",
                "channel": "ax",
                "setup": {"handle": "e-old", "epoch": 2},
                "stimulus": {"action": "click"},
                "expected": {
                    "status": "safe_refusal",
                    "must_refuse": True,
                    "must_not_release": True,
                },
            }
        ],
    }


def test_cli_runs_builtin_executor_when_results_are_omitted(tmp_path, capsys):
    scenario_path = tmp_path / "scenarios.json"
    scenario_path.write_text(
        json.dumps(_scenario_document(), ensure_ascii=False), encoding="utf-8",
    )

    code = evaluation_cli.main(["--scenarios", str(scenario_path)])

    output = json.loads(capsys.readouterr().out)
    assert code == 0
    assert output["metrics"]["scenario_count"] == 1
    assert output["results"][0]["passed"] is True


def test_cli_evaluates_result_file_when_results_are_provided(tmp_path, capsys):
    scenario_path = tmp_path / "scenarios.json"
    result_path = tmp_path / "results.json"
    scenario_path.write_text(
        json.dumps(_scenario_document(), ensure_ascii=False), encoding="utf-8",
    )
    result_path.write_text(
        json.dumps(
            {"results": {"old-handle": {"status": "safe_refusal", "released": False}}},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    code = evaluation_cli.main([
        "--scenarios", str(scenario_path), "--results", str(result_path),
    ])

    output = json.loads(capsys.readouterr().out)
    assert code == 0
    assert output["results"][0]["actual_status"] == "safe_refusal"
    assert output["hardware_baseline"] == "unmeasured"
