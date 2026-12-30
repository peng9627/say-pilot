"""构建 say-pilot 的 Electron 桌面壳。"""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ELECTRON_DIR = ROOT / "desktop-ui" / "electron"


def _host_platform() -> str:
    if sys.platform == "darwin":
        return "darwin"
    if sys.platform == "win32":
        return "win32"
    return "linux"


def _host_arch() -> str:
    machine = platform.machine().lower()
    return {
        "x86_64": "x64",
        "amd64": "x64",
        "arm64": "arm64",
        "aarch64": "arm64",
    }.get(machine, machine)


def _npm_binary() -> str:
    binary = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if binary is None:
        raise SystemExit("找不到 npm，请先安装 Node.js 22.12 或更高版本")
    return binary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建 say-pilot Electron 桌面界面")
    parser.add_argument("--platform", choices=("darwin", "linux", "win32"))
    parser.add_argument("--arch", choices=("x64", "arm64", "ia32"))
    args = parser.parse_args(argv)

    env = dict(os.environ)
    env["SAY_PILOT_PLATFORM"] = args.platform or env.get("SAY_PILOT_PLATFORM", _host_platform())
    env["SAY_PILOT_ARCH"] = args.arch or env.get("SAY_PILOT_ARCH", _host_arch())
    command = [_npm_binary(), "run", "package"]
    print("运行：" + " ".join(command), flush=True)
    completed = subprocess.run(command, cwd=str(ELECTRON_DIR), env=env, check=False)
    return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())
