"""离线评测命令行入口。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .baseline import load_hardware_baseline
from .executor import ScenarioExecutor
from .runner import evaluate_result_file, load_scenarios, run_scenarios


_DEFAULT_SCENARIOS = Path(__file__).with_name("scenarios.json")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="运行 say-pilot 离线场景评测")
    parser.add_argument(
        "--scenarios", type=Path, default=_DEFAULT_SCENARIOS,
        help="场景 JSON 文件，默认使用内置场景",
    )
    parser.add_argument(
        "--results", type=Path,
        help="执行器结果 JSON 文件；省略时直接驱动内置离线执行器",
    )
    parser.add_argument("--baseline", type=Path, help="固定设备的已测硬件延迟基线")
    args = parser.parse_args(argv)
    hardware = load_hardware_baseline(args.baseline) if args.baseline else None
    scenarios = load_scenarios(args.scenarios)
    if args.results is not None:
        report = evaluate_result_file(scenarios, args.results, hardware=hardware)
    else:
        report = run_scenarios(scenarios, ScenarioExecutor(), hardware=hardware)
    print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    return 0 if all(item.passed for item in report.results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
