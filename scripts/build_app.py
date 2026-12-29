"""打包 say-pilot hub：macOS 生成 DMG，Windows 生成单文件 exe。

用法：
    .venv/bin/python scripts/build_app.py

需要先安装打包依赖：pip install 'say-pilot[package]'。
"""

from __future__ import annotations

import argparse
import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOCAL_SIGN_IDENTITY = "say-pilot hub local signing"
LOCAL_SIGNING_DIR = (
    Path.home() / "Library" / "Application Support" / "say-pilot-hub" / "signing"
)
LOCAL_SIGN_KEYCHAIN = LOCAL_SIGNING_DIR / "local-signing.keychain-db"
LOCAL_SIGN_PASSWORD_FILE = LOCAL_SIGNING_DIR / "keychain-password"


class SigningError(RuntimeError):
    pass


def _run_signing_command(command: list[str]) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(command, text=True, capture_output=True)
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise SigningError(detail or f"命令执行失败（退出码 {completed.returncode}）")
    return completed


def _keychain_search_list() -> list[str]:
    completed = _run_signing_command(["security", "list-keychains", "-d", "user"])
    return [line.strip().strip('"') for line in completed.stdout.splitlines() if line.strip()]


def _set_keychain_search_list(keychains: list[str]) -> None:
    _run_signing_command(["security", "list-keychains", "-d", "user", "-s", *keychains])


def _local_certificate_sha1() -> str:
    completed = _run_signing_command(
        ["security", "find-identity", "-p", "codesigning", str(LOCAL_SIGN_KEYCHAIN)]
    )
    pattern = rf'\)\s+([0-9A-Fa-f]{{40}})\s+"{re.escape(LOCAL_SIGN_IDENTITY)}"'
    matches = re.findall(pattern, completed.stdout)
    if not matches:
        raise SigningError("本机钥匙串中找不到固定代码签名证书")
    return matches[0].upper()


def _sign_macos_app(app_path: Path) -> None:
    try:
        password = LOCAL_SIGN_PASSWORD_FILE.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise SigningError(f"无法读取签名钥匙串口令：{exc}") from exc
    if not password:
        raise SigningError("签名钥匙串口令文件为空")

    _run_signing_command(
        ["security", "unlock-keychain", "-p", password, str(LOCAL_SIGN_KEYCHAIN)]
    )
    certificate_sha1 = _local_certificate_sha1()
    info = plistlib.loads((app_path / "Contents" / "Info.plist").read_bytes())
    bundle_identifier = str(info.get("CFBundleIdentifier") or "com.saypilot.hub")

    original_keychains = _keychain_search_list()
    keychain = str(LOCAL_SIGN_KEYCHAIN)
    changed_search_list = keychain not in original_keychains
    if changed_search_list:
        _set_keychain_search_list([keychain, *original_keychains])
    try:
        _run_signing_command(
            ["codesign", "--force", "--deep", "--sign", certificate_sha1, str(app_path)]
        )
        requirement = (
            f'=designated => identifier "{bundle_identifier}" '
            f'and certificate leaf = H"{certificate_sha1}"'
        )
        _run_signing_command(
            [
                "codesign",
                "--force",
                "--sign",
                certificate_sha1,
                "--identifier",
                bundle_identifier,
                "--requirements",
                requirement,
                str(app_path),
            ]
        )
        shown = _run_signing_command(["codesign", "-d", "-r-", str(app_path)])
        requirement_output = (shown.stdout + shown.stderr).lower()
        if (
            "certificate leaf" not in requirement_output
            or certificate_sha1.lower() not in requirement_output
        ):
            raise SigningError("签名中未写入固定的证书要求")
        _run_signing_command(
            ["codesign", "--verify", "--deep", "--strict", str(app_path)]
        )
    finally:
        if changed_search_list:
            _set_keychain_search_list(original_keychains)


def _version() -> str:
    sys.path.insert(0, str(ROOT / "src"))
    from say_pilot import __version__

    return __version__


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="打包 say-pilot hub")
    parser.add_argument("--skip-build", action="store_true", help="跳过 PyInstaller，仅打包已有产物")
    parser.add_argument(
        "--ad-hoc",
        action="store_true",
        help="macOS 跳过本机固定证书，使用临时签名",
    )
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
        if not args.ad_hoc:
            if not LOCAL_SIGN_KEYCHAIN.exists():
                print(
                    "未找到本机固定签名证书，本次使用临时签名；"
                    "可运行 scripts/setup_local_codesign.py 创建。",
                    flush=True,
                )
            else:
                print(f"使用本机固定证书签名：{LOCAL_SIGN_IDENTITY}", flush=True)
                try:
                    _sign_macos_app(app_path)
                except SigningError as exc:
                    print(f"固定签名失败：{exc}", file=sys.stderr)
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
