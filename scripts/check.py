"""统一运行 Python、Worker、Electron 检查并汇总各项结果。"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
DESKTOP = ROOT / "desktop-ui" / "electron"
NPM = "npm.cmd" if os.name == "nt" else "npm"
CHECKS = {
    "python": ("Python", ROOT, [sys.executable, "-m", "pytest", "-q", "-ra"]),
    "worker": ("Cloudflare Worker", ROOT / "cloudflare", [NPM, "test"]),
    "lint": ("Electron 静态检查", DESKTOP, [NPM, "run", "lint"]),
    "types": ("Electron 类型检查", DESKTOP, [NPM, "run", "typecheck"]),
    "ui": ("Electron 真实窗口", DESKTOP, [NPM, "run", "test:ui"]),
}


def test_environment(home: Path) -> dict[str, str]:
    # 测试中有独立启动的 CLI 和 Electron 进程，它们不会继承 pytest 的补丁。
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("SAY_PILOT_", "OPENAI_", "ANTHROPIC_", "TELEGRAM_", "CLOUDFLARE_"))
        and key not in {
            "CODEX_HOME", "CLAUDE_PROJECTS_DIR", "CLAUDE_CONFIG_DIR",
            "PYTHONPATH", "PYTEST_ADDOPTS", "ELECTRON_RUN_AS_NODE",
            "XDG_CONFIG_HOME", "XDG_CACHE_HOME",
        }
    }
    env.update(HOME=str(home), USERPROFILE=str(home), PYTHONUTF8="1", npm_config_update_notifier="false")
    if os.name == "nt":
        for key in ("APPDATA", "LOCALAPPDATA"):
            directory = home / key
            directory.mkdir()
            env[key] = str(directory)
    return env


def write_summary(results: list[str], report: Path) -> None:
    title = f"say-pilot · {platform.system()} · Python {platform.python_version()}"
    print(f"\n{title}", *results, sep="\n")
    output = os.environ.get("GITHUB_STEP_SUMMARY")
    if not output:
        return
    with Path(output).open("a", encoding="utf-8") as stream:
        print(f"## {title}", *results, sep="\n", file=stream)
        if report.is_file():
            for case in ElementTree.parse(report).iter("testcase"):
                skipped = case.find("skipped")
                if skipped is not None:
                    name = f"{case.get('classname')}.{case.get('name')}"
                    print(f"- 跳过 `{name}`　{skipped.get('message', '')}", file=stream)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", nargs="+", choices=CHECKS, help="只运行指定项目，默认全部运行")
    selected = parser.parse_args().only or CHECKS
    failed = False
    results = []
    with TemporaryDirectory(prefix="say-pilot-check-") as directory:
        home = Path(directory)
        report = home / "pytest.xml"
        env = test_environment(home)
        for key, (label, cwd, command) in CHECKS.items():
            if key not in selected:
                continue
            print(f"\n== {label} ==", flush=True)
            if key == "python" and os.environ.get("GITHUB_STEP_SUMMARY"):
                command = [*command, f"--junitxml={report}"]
            if command[0] == NPM:
                command = [shutil.which(NPM) or NPM, *command[1:]]
            child_env = env.copy()
            if key == "ui":
                child_env["SAY_PILOT_RUN_ELECTRON_UI"] = "1"
            start = time.monotonic()
            try:
                code = subprocess.run(command, cwd=cwd, env=child_env, check=False).returncode
            except OSError as exc:
                print(f"{label} 无法启动，{exc}", file=sys.stderr)
                code = 1
            failed |= code != 0
            status = f"失败（退出码 {code}）" if code else "通过"
            results.append(f"- {label}　{status}　{time.monotonic() - start:.1f}s")
        write_summary(results, report)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
