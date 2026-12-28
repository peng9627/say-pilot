"""Windows 原生音频辅助程序：编译并启动 WinMM + AEC helper。"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

from ..plugin_config import user_config_dir

EXECUTABLE_NAME = "say-pilot-audio-helper.exe"


class AudioHelperError(RuntimeError):
    """原生音频辅助程序无法准备或启动。"""

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint

    def to_dict(self) -> dict[str, str]:
        out = {"error": "AUDIO_HELPER_ERROR", "message": str(self)}
        if self.hint:
            out["hint"] = self.hint
        return out


def _package_dir() -> Path:
    return Path(__file__).resolve().parent


def _source_path() -> Path:
    return _package_dir() / "windows_audio_helper.cs"


def helper_root() -> Path:
    override = os.environ.get("SAY_PILOT_AUDIO_HELPER_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return user_config_dir() / "windows-audio-helper"


def helper_executable_path() -> Path:
    return helper_root() / EXECUTABLE_NAME


def _find_csc() -> str | None:
    if sys.platform != "win32":
        return None
    found = shutil.which("csc")
    if found:
        return found
    system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    for framework in ("Framework64", "Framework"):
        candidate = (
            system_root / "Microsoft.NET" / framework / "v4.0.30319" / "csc.exe"
        )
        if candidate.is_file():
            return str(candidate)
    return None


def _source_fingerprint(source: Path) -> str:
    return hashlib.sha256(source.read_bytes()).hexdigest()[:16]


def _decode_output(raw: bytes) -> str:
    for encoding in ("utf-8", "mbcs"):
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def _compile_helper() -> Path:
    if sys.platform != "win32":
        raise AudioHelperError(
            "当前系统不支持 Windows 音频辅助程序",
            "Windows 全双工会使用该 helper；其他平台请使用对应平台的全双工链路",
        )
    source = _source_path()
    if not source.is_file():
        raise AudioHelperError(
            "安装包缺少 Windows 音频辅助程序源码",
            "重新安装 say-pilot 会恢复文件",
        )
    csc = _find_csc()
    if not csc:
        raise AudioHelperError(
            "找不到 .NET Framework 的 csc.exe，无法编译 Windows 音频辅助程序",
            "安装 .NET Framework 4.x；或把 SAY_PILOT_VOICE_FULL_DUPLEX 设为 off",
        )
    root = helper_root()
    executable = helper_executable_path()
    marker = root / ".helper-version"
    fingerprint = _source_fingerprint(source)
    try:
        if (
            executable.is_file()
            and marker.is_file()
            and marker.read_text(encoding="utf-8").strip() == fingerprint
        ):
            return executable
        root.mkdir(parents=True, exist_ok=True)
        tmp_executable = root / f".{EXECUTABLE_NAME}.{os.getpid()}.tmp"
        try:
            done = subprocess.run(
                [
                    csc,
                    "/nologo",
                    "/optimize+",
                    "/target:exe",
                    f"/out:{tmp_executable}",
                    str(source),
                ],
                capture_output=True,
                timeout=120,
            )
            if done.returncode != 0:
                detail = _decode_output(done.stderr or done.stdout or "").strip()
                lines = [line for line in detail.splitlines() if line.strip()]
                reason = lines[-1] if lines else f"退出码 {done.returncode}"
                raise AudioHelperError(
                    f"编译 Windows 音频辅助程序失败：{reason}",
                    "确认 .NET Framework 4.x 的 csc.exe 可用；"
                    "或把 SAY_PILOT_VOICE_FULL_DUPLEX 设为 off",
                )
            os.replace(tmp_executable, executable)
        finally:
            tmp_executable.unlink(missing_ok=True)
        marker.write_text(fingerprint + "\n", encoding="utf-8")
        return executable
    except AudioHelperError:
        raise
    except (OSError, subprocess.SubprocessError) as exc:
        raise AudioHelperError(
            f"准备 Windows 音频辅助程序失败：{exc}",
            "检查配置目录的写入权限；或把 SAY_PILOT_VOICE_FULL_DUPLEX 设为 off",
        ) from exc


_compile_lock = threading.Lock()


def ensure_helper() -> Path:
    if sys.platform != "win32":
        raise AudioHelperError(
            "当前系统不支持 Windows 音频辅助程序",
            "Windows 全双工会使用该 helper",
        )
    with _compile_lock:
        return _compile_helper()


def available() -> bool:
    if sys.platform != "win32":
        return False
    return _source_path().is_file() and _find_csc() is not None


def device_counts() -> dict[str, int]:
    if sys.platform != "win32":
        return {"wave_in": 0, "wave_out": 0}
    try:
        winmm = ctypes.windll.winmm
        return {
            "wave_in": int(winmm.waveInGetNumDevs()),
            "wave_out": int(winmm.waveOutGetNumDevs()),
        }
    except (AttributeError, OSError):
        return {"wave_in": 0, "wave_out": 0}


def selftest_aec() -> dict[str, Any]:
    executable = ensure_helper()
    try:
        done = subprocess.run(
            [str(executable), "--selftest-aec"],
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise AudioHelperError(f"无法运行 AEC 自检：{exc}") from exc
    output = _decode_output(done.stdout or "")
    for line in reversed(output.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            payload["returncode"] = done.returncode
            return payload
    detail = _decode_output(done.stderr or "").strip()
    raise AudioHelperError(
        f"AEC 自检没有返回结果：{detail or f'退出码 {done.returncode}'}"
    )


__all__ = [
    "AudioHelperError",
    "EXECUTABLE_NAME",
    "available",
    "device_counts",
    "ensure_helper",
    "helper_executable_path",
    "helper_root",
    "selftest_aec",
]
