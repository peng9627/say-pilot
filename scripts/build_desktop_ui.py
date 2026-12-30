"""构建 say-pilot 的 Electron 桌面壳与 Python 语音桥接。"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from build_app import (  # noqa: E402
    LOCAL_SIGN_IDENTITY,
    LOCAL_SIGN_KEYCHAIN,
    LOCAL_SIGN_PASSWORD_FILE,
    SigningError,
    _keychain_search_list,
    _local_certificate_sha1,
    _run_signing_command,
    _set_keychain_search_list,
    _sign_macos_app,
)

ELECTRON_DIR = ROOT / "desktop-ui" / "electron"
STAGING_DIR = ROOT / "build" / "desktop-ui-electron"
PACKAGE_OUT_DIR = ROOT / "dist" / "electron"
BRIDGE_DIR = ROOT / "dist" / "say-pilot-ui-bridge"
APP_NAME = "say-pilot"
VERSION = "0.1.0"
ELECTRON_VERSION = "44.3.0"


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


def _run(command: list[str], *, cwd: Path = ROOT, env: dict[str, str] | None = None) -> None:
    print("运行：" + " ".join(command), flush=True)
    subprocess.run(command, cwd=str(cwd), env=env, check=True)


def _node_binary() -> str:
    found = shutil.which("node")
    if not found:
        raise SystemExit("找不到 Node.js，请先安装 Node.js 22.12 或更高版本")
    return found


def _npm_binary() -> str:
    found = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if not found:
        raise SystemExit("找不到 npm，请先安装 Node.js 与 npm")
    return found


def _ensure_node_dependencies() -> None:
    packager_dir = ELECTRON_DIR / "node_modules" / "@electron" / "packager"
    electron_dir = ELECTRON_DIR / "node_modules" / "electron"
    dist_dir = electron_dir / "dist"
    if not packager_dir.is_dir() or not electron_dir.is_dir():
        _run([_npm_binary(), "install", "--no-audit", "--no-fund"], cwd=ELECTRON_DIR)
    install_script = electron_dir / "install.js"
    if not (dist_dir / "version").is_file():
        _run([_node_binary(), str(install_script)], cwd=ELECTRON_DIR)
    if not (dist_dir / "version").is_file() or not packager_dir.is_dir():
        raise SystemExit("Electron 运行时或打包工具安装失败")


def _python_with_pyinstaller() -> str:
    candidates = [
        sys.executable,
        str(ROOT / ".venv" / "bin" / "python"),
        str(ROOT / ".venv" / "Scripts" / "python.exe"),
    ]
    seen: set[str] = set()
    for candidate in candidates:
        path = Path(candidate)
        if not path.is_file() or str(path) in seen:
            continue
        seen.add(str(path))
        probe = subprocess.run(
            [str(path), "-c", "import PyInstaller"],
            capture_output=True,
            check=False,
        )
        if probe.returncode == 0:
            return str(path)
    raise SystemExit("缺少 PyInstaller，请运行：pip install 'say-pilot[package]'")


def _build_bridge() -> Path:
    python = _python_with_pyinstaller()
    spec = ROOT / "packaging" / "say_pilot_ui_bridge.spec"
    _run(
        [python, "-m", "PyInstaller", "--noconfirm", str(spec)],
        cwd=ROOT,
    )
    binary = BRIDGE_DIR / ("say-pilot-ui-bridge.exe" if os.name == "nt" else "say-pilot-ui-bridge")
    if not binary.is_file():
        raise SystemExit(f"找不到语音桥接产物：{binary}")
    return BRIDGE_DIR


def _stage_app() -> None:
    if STAGING_DIR.exists():
        shutil.rmtree(STAGING_DIR)
    STAGING_DIR.mkdir(parents=True)
    for name in ("index.html", "styles.css", "app.js", "tray-icon.svg"):
        shutil.copy2(ROOT / "desktop-ui" / name, STAGING_DIR / name)
    sips = shutil.which("sips")
    if sips:
        _run(
            [
                sips,
                "-s",
                "format",
                "png",
                str(STAGING_DIR / "tray-icon.svg"),
                "--out",
                str(STAGING_DIR / "tray-icon.png"),
            ],
            cwd=ROOT,
        )
    for name in ("main.js", "preload.js"):
        shutil.copy2(ELECTRON_DIR / name, STAGING_DIR / name)
    runtime_package = {
        "name": APP_NAME,
        "version": VERSION,
        "private": True,
        "main": "main.js",
    }
    (STAGING_DIR / "package.json").write_text(
        json.dumps(runtime_package, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _ad_hoc_sign(app_path: Path) -> None:
    codesign = shutil.which("codesign")
    if not codesign:
        print("提示：找不到 codesign，跳过本地签名", flush=True)
        return
    _run([codesign, "--force", "--deep", "--sign", "-", str(app_path)])
    _run([codesign, "--verify", "--deep", "--strict", str(app_path)])


def _sign_app(app_path: Path, *, prefer_ad_hoc: bool = False) -> None:
    if prefer_ad_hoc or not LOCAL_SIGN_KEYCHAIN.exists():
        if not prefer_ad_hoc:
            print(
                "未找到本机固定签名证书，本次使用临时签名；"
                "可运行 scripts/setup_local_codesign.py 创建。",
                flush=True,
            )
        _ad_hoc_sign(app_path)
        return
    print(f"使用本机固定证书签名：{LOCAL_SIGN_IDENTITY}", flush=True)
    try:
        _sign_bridge_executable(app_path)
        _sign_macos_app(app_path)
    except SigningError as exc:
        raise SystemExit(f"固定签名失败：{exc}")


def _sign_bridge_executable(app_path: Path) -> None:
    bridge = (
        app_path
        / "Contents"
        / "Resources"
        / "say-pilot-ui-bridge"
        / "say-pilot-ui-bridge"
    )
    if not bridge.is_file():
        return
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
    requirement = (
        '=designated => identifier "say-pilot-ui-bridge" '
        f'and certificate leaf = H"{certificate_sha1}"'
    )
    original_keychains = _keychain_search_list()
    keychain = str(LOCAL_SIGN_KEYCHAIN)
    changed_search_list = keychain not in original_keychains
    if changed_search_list:
        _set_keychain_search_list([keychain, *original_keychains])
    try:
        _run_signing_command(
            [
                "codesign",
                "--force",
                "--sign",
                certificate_sha1,
                "--identifier",
                "say-pilot-ui-bridge",
                "--requirements",
                requirement,
                str(bridge),
            ]
        )
    finally:
        if changed_search_list:
            _set_keychain_search_list(original_keychains)


def _relativize_bridge_symlinks(app_path: Path) -> None:
    """Electron Packager 会把符号链接展开成绝对路径，需改回包内相对链接。"""
    bridge_dir = app_path / "Contents" / "Resources" / "say-pilot-ui-bridge"
    if not bridge_dir.is_dir():
        return
    root = bridge_dir.resolve()
    source_root = BRIDGE_DIR.resolve()
    for link in bridge_dir.rglob("*"):
        if not link.is_symlink():
            continue
        raw_target = Path(os.readlink(link))
        if raw_target.is_absolute():
            for base in (source_root, root):
                try:
                    target = root / raw_target.relative_to(base)
                    break
                except ValueError:
                    continue
            else:
                raise SystemExit(f"语音桥接包含指向包外的符号链接：{link} -> {raw_target}")
        else:
            target = (link.parent / raw_target).resolve()
            try:
                target = root / target.relative_to(root)
            except ValueError:
                raise SystemExit(f"语音桥接包含指向包外的符号链接：{link} -> {raw_target}")
        if not target.exists():
            raise SystemExit(f"语音桥接符号链接目标不存在：{link} -> {target}")
        link.unlink()
        link.symlink_to(os.path.relpath(target, start=link.parent.resolve()))


def _package_app(
    platform_name: str,
    arch: str,
    bridge_dir: Path,
    *,
    prefer_ad_hoc: bool = False,
) -> tuple[Path, Path]:
    _stage_app()
    PACKAGE_OUT_DIR.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update(
        {
            "SAY_PILOT_STAGING": str(STAGING_DIR),
            "SAY_PILOT_OUT": str(PACKAGE_OUT_DIR),
            "SAY_PILOT_PLATFORM": platform_name,
            "SAY_PILOT_ARCH": arch,
            "SAY_PILOT_EXTRA_RESOURCE": str(bridge_dir),
            "SAY_PILOT_ELECTRON_VERSION": ELECTRON_VERSION,
        }
    )
    _run([_node_binary(), str(ELECTRON_DIR / "package.mjs")], cwd=ROOT, env=env)
    generated_dir = PACKAGE_OUT_DIR / f"{APP_NAME}-{platform_name}-{arch}"
    if not generated_dir.is_dir():
        raise SystemExit(f"Electron 打包命令结束但找不到产物目录：{generated_dir}")

    if platform_name == "darwin":
        generated_app = generated_dir / f"{APP_NAME}.app"
        target_app = ROOT / "dist" / f"{APP_NAME}.app"
        if not generated_app.is_dir():
            raise SystemExit(f"找不到 macOS 应用：{generated_app}")
        if target_app.exists():
            shutil.rmtree(target_app)
        shutil.move(str(generated_app), str(target_app))
        _relativize_bridge_symlinks(target_app)
        _sign_app(target_app, prefer_ad_hoc=prefer_ad_hoc)
        archive = ROOT / "dist" / f"{APP_NAME}-macos-{arch}.zip"
        if archive.exists():
            archive.unlink()
        ditto = shutil.which("ditto")
        if not ditto:
            raise SystemExit("找不到 ditto，无法生成 zip 压缩包")
        _run([ditto, "-c", "-k", "--sequesterRsrc", "--keepParent", str(target_app), str(archive)])
        return target_app, archive

    target_dir = ROOT / "dist" / f"{APP_NAME}-{platform_name}-{arch}"
    if target_dir.exists():
        shutil.rmtree(target_dir)
    shutil.move(str(generated_dir), str(target_dir))
    archive = shutil.make_archive(
        str(ROOT / "dist" / f"{APP_NAME}-{platform_name}-{arch}"),
        "zip",
        root_dir=str(target_dir.parent),
        base_dir=target_dir.name,
    )
    return target_dir, Path(archive)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建 say-pilot Electron 桌面界面")
    parser.add_argument("--skip-backend", action="store_true", help="复用已有语音桥接产物")
    parser.add_argument("--bridge-only", action="store_true", help="只构建语音桥接可执行文件")
    parser.add_argument(
        "--ad-hoc",
        action="store_true",
        help="macOS 使用临时签名，不写入本机固定证书",
    )
    args = parser.parse_args(argv)

    bridge_dir = BRIDGE_DIR
    if not args.skip_backend:
        bridge_dir = _build_bridge()
    elif not bridge_dir.is_dir():
        raise SystemExit(f"找不到已有语音桥接产物：{bridge_dir}")
    if args.bridge_only:
        print(f"已生成语音桥接：{bridge_dir}")
        return 0

    _ensure_node_dependencies()
    app_or_dir, archive = _package_app(
        _host_platform(),
        _host_arch(),
        bridge_dir,
        prefer_ad_hoc=args.ad_hoc,
    )
    print(f"已生成应用：{app_or_dir}")
    print(f"已生成压缩包：{archive}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
