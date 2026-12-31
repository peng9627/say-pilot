# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 配置：Electron 使用的独立 Python bridge。"""

from pathlib import Path
import os

from PyInstaller.utils.hooks import collect_all, collect_data_files

ROOT = Path(SPECPATH).resolve().parent
target_arch = os.environ.get("SAY_PILOT_BRIDGE_TARGET_ARCH") or None
datas = []
binaries = []
hiddenimports = [
    "say_pilot.voice.ui_bridge",
    "say_pilot.voice.auto",
    "say_pilot.voice.full_duplex",
    "say_pilot.voice.pipeline",
    "say_pilot.voice.capture",
    "say_pilot.voice.stt",
    "say_pilot.voice.macos_speech",
    "say_pilot.voice.macos_audio",
    "say_pilot.voice.windows_audio",
    "say_pilot.voice.windows_speech",
    "say_pilot.hub.appserver",
    "say_pilot.hub.attachments",
    "say_pilot.hub.backends",
    "say_pilot.hub.brain",
    "say_pilot.hub.brain_mcp",
    "say_pilot.hub.cloud",
    "say_pilot.hub.claude_appserver",
    "say_pilot.hub.config",
    "say_pilot.hub.conversations",
    "say_pilot.hub.mcp_server",
    "say_pilot.hub.runner",
    "say_pilot.hub.state",
    "say_pilot.hub.tasks",
    "say_pilot.hub.voice",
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

for package in ("say_pilot.voice", "say_pilot.hub"):
    try:
        datas += collect_data_files(package)
    except Exception:
        continue

a = Analysis(
    [str(ROOT / "packaging" / "voice_ui_entry.py")],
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
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="say-pilot-ui-bridge",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=target_arch,
    codesign_identity=None,
    entitlements_file=None,
)
COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="say-pilot-ui-bridge",
)
