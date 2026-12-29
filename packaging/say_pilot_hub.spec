# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 配置：macOS 生成 .app（随后由 scripts/build_app.py 打成 DMG），Windows 生成单文件 exe。"""

import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_data_files

ROOT = Path(SPECPATH).resolve().parent

datas = []
binaries = []
hiddenimports = [
    "say_pilot.hub.__main__",
    "say_pilot.hub.backends",
    "say_pilot.hub.brain",
    "say_pilot.hub.brain_mcp",
    "say_pilot.hub.cloud",
    "say_pilot.hub.config",
    "say_pilot.hub.local_web",
    "say_pilot.hub.mcp_server",
    "say_pilot.hub.runner",
    "say_pilot.hub.state",
    "say_pilot.hub.tasks",
    "say_pilot.hub.telegram",
    "say_pilot.hub.voice",
    "say_pilot.hub.web",
    "say_pilot.hub.web_ui",
    "say_pilot.hub.widget",
    "say_pilot.mcp_server",
]

for package in (
    "mcp",
    "mcp_types",
    "sounddevice",
    "webrtcvad",
    "anyio",
    "pydantic",
    "starlette",
    "uvicorn",
    "sse_starlette",
    "httpx2",
    "httpx",
):
    try:
        package_datas, package_binaries, package_hidden = collect_all(package)
    except Exception:
        continue
    datas += package_datas
    binaries += package_binaries
    hiddenimports += package_hidden

for package in ("say_pilot.voice", "say_pilot.evaluation"):
    try:
        datas += collect_data_files(package)
    except Exception:
        pass

a = Analysis(
    [str(ROOT / "packaging" / "entry.py")],
    pathex=[str(ROOT / "src")],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)

if sys.platform == "darwin":
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="say-pilot-hub",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.datas,
        strip=False,
        upx=False,
        upx_exclude=[],
        name="say-pilot-hub",
    )
    app = BUNDLE(
        coll,
        name="say-pilot-hub.app",
        icon=None,
        bundle_identifier="com.saypilot.hub",
        info_plist={
            "CFBundleDisplayName": "say-pilot hub",
            "CFBundleShortVersionString": "0.1.0",
            "NSMicrophoneUsageDescription": "say-pilot hub 需要使用麦克风接收语音指令。",
            "NSAppleEventsUsageDescription": "say-pilot hub 需要控制系统语音朗读回复。",
            "LSUIElement": False,
        },
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        name="say-pilot-hub",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=True,
        disable_windowed_traceback=False,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
    )
