"""打包 say-pilot hub：macOS 生成 DMG，Windows 生成单文件 exe。

用法：
    .venv/bin/python scripts/build_app.py

需要先安装打包依赖：pip install 'say-pilot[package]'。
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _version() -> str:
    sys.path.insert(0, str(ROOT / "src"))
    from say_pilot import __version__

    return __version__


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="打包 say-pilot hub")
    parser.add_argument("--skip-build", action="store_true", help="跳过 PyInstaller，仅打包已有产物")
    args = parser.parse_args(argv)

    dist = ROOT / "dist"
    if not args.skip_build:
        try:
            import PyInstaller  # noqa: F401
        except ModuleNotFoundError:
            print(
                "缺少 PyInstaller，请先运行：pip install 'say-pilot[package]'",
                file=sys.stderr,
            )
            return 1
        command = [
            sys.executable,
            "-m",
            "PyInstaller",
            "--noconfirm",
            "--clean",
            str(ROOT / "packaging" / "say_pilot_hub.spec"),
        ]
        print("运行：" + " ".join(command), flush=True)
        completed = subprocess.run(command, cwd=str(ROOT))
        if completed.returncode != 0:
            return completed.returncode

    version = _version()
    if sys.platform == "darwin":
        app_path = dist / "say-pilot-hub.app"
        if not app_path.is_dir():
            print(f"找不到打包产物：{app_path}", file=sys.stderr)
            return 1
        if shutil.which("hdiutil") is None:
            print("找不到 hdiutil，无法生成 DMG", file=sys.stderr)
            return 1
        dmg_path = dist / f"say-pilot-hub-{version}.dmg"
        if dmg_path.exists():
            dmg_path.unlink()
        command = [
            "hdiutil",
            "create",
            "-volname",
            "say-pilot hub",
            "-srcfolder",
            str(app_path),
            "-ov",
            "-format",
            "UDZO",
            str(dmg_path),
        ]
        completed = subprocess.run(command)
        if completed.returncode != 0:
            return completed.returncode
        print(f"已生成：{dmg_path}")
        return 0

    exe_path = dist / ("say-pilot-hub.exe" if sys.platform == "win32" else "say-pilot-hub")
    if not exe_path.exists():
        print(f"找不到打包产物：{exe_path}", file=sys.stderr)
        return 1
    print(f"已生成：{exe_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
