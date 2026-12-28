"""Windows 系统语音识别：通过 System.Speech.Recognition 转写 WAV。"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

from .stt import SttError, clean_transcript, pcm16_to_wav

_LANGUAGE_ALIASES = {
    "zh": "zh-CN",
    "zh-cn": "zh-CN",
    "zh-hans": "zh-CN",
    "zh-tw": "zh-TW",
    "zh-hant": "zh-TW",
    "en": "en-US",
    "en-us": "en-US",
    "en-gb": "en-GB",
    "ja": "ja-JP",
    "ko": "ko-KR",
}

_PS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
function Write-Result($value) {
    [Console]::Out.WriteLine(($value | ConvertTo-Json -Compress -Depth 6))
}
try {
    Add-Type -AssemblyName System.Speech
    $recognizers = [System.Speech.Recognition.SpeechRecognitionEngine]::InstalledRecognizers()
    $items = @()
    foreach ($recognizer in $recognizers) {
        $items += @{
            id = $recognizer.Id
            culture = $recognizer.Culture.Name
            description = $recognizer.Description
        }
    }
    $mode = [Environment]::GetEnvironmentVariable('SAY_PILOT_WINSPEECH_MODE')
    $requested = [Environment]::GetEnvironmentVariable('SAY_PILOT_WINSPEECH_LANGUAGE')
    if ($requested) { $requested = $requested.Trim() }
    $selected = $null
    if ($requested) {
        foreach ($recognizer in $recognizers) {
            if ($recognizer.Culture.Name -ieq $requested) {
                $selected = $recognizer
                break
            }
        }
        if ($null -eq $selected) {
            Write-Result @{
                ok = $false
                error = 'LANGUAGE_NOT_SUPPORTED'
                message = ('Windows 没有安装 {0} 的语音识别器' -f $requested)
                recognizers = $items
            }
            exit 0
        }
    } elseif ($recognizers.Count -gt 0) {
        $selected = $recognizers[0]
    }
    if ($null -eq $selected) {
        Write-Result @{
            ok = $false
            error = 'RECOGNIZER_UNAVAILABLE'
            message = 'Windows 没有安装可用的语音识别器'
            recognizers = $items
        }
        exit 0
    }
    if ($mode -eq 'status') {
        Write-Result @{
            ok = $true
            engine = 'System.Speech.Recognition'
            locale = $selected.Culture.Name
            selected = $selected.Description
            recognizers = $items
        }
        exit 0
    }
    $wav = [Environment]::GetEnvironmentVariable('SAY_PILOT_WINSPEECH_WAV')
    if (-not $wav -or -not (Test-Path -LiteralPath $wav)) {
        Write-Result @{
            ok = $false
            error = 'AUDIO_NOT_FOUND'
            message = '找不到待识别的 WAV 文件'
        }
        exit 0
    }
    $engine = [System.Speech.Recognition.SpeechRecognitionEngine]::new($selected)
    try {
        $engine.LoadGrammar([System.Speech.Recognition.DictationGrammar]::new())
        $engine.SetInputToWaveFile($wav)
        $texts = @()
        $confidence = 0.0
        for ($index = 0; $index -lt 32; $index++) {
            try {
                $result = $engine.Recognize()
            } catch {
                if ($texts.Count -gt 0) { break }
                throw
            }
            if ($null -eq $result) { break }
            if ($result.Text) {
                $texts += $result.Text
                if ($result.Confidence -gt $confidence) {
                    $confidence = $result.Confidence
                }
            }
        }
        Write-Result @{
            ok = $true
            text = ($texts -join ' ')
            confidence = $confidence
            culture = $selected.Culture.Name
        }
    } finally {
        $engine.Dispose()
    }
} catch {
    Write-Result @{
        ok = $false
        error = 'RECOGNITION_FAILED'
        message = $_.Exception.Message
    }
}
"""

_status_lock = threading.Lock()
_status_cache: dict[str, dict[str, Any]] = {}


def _locale_identifier(language: str) -> str:
    raw = (language or "").strip().replace("_", "-")
    if not raw:
        return ""
    return _LANGUAGE_ALIASES.get(raw.lower(), raw)


def _powershell_path() -> str | None:
    if sys.platform != "win32":
        return None
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    candidate = (
        Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    )
    if candidate.is_file():
        return str(candidate)
    return shutil.which("powershell") or shutil.which("pwsh")


def clear_status_cache() -> None:
    with _status_lock:
        _status_cache.clear()


def _run_powershell(
    mode: str,
    *,
    wav: str = "",
    language: str = "",
    timeout_s: float = 60.0,
) -> dict[str, Any]:
    ps = _powershell_path()
    if not ps:
        raise SttError(
            "找不到 Windows PowerShell，无法调用 System.Speech",
            "确认 Windows PowerShell 5.1 可用；也可以把 SAY_PILOT_STT_PROVIDER 设为 api",
        )
    env = dict(os.environ)
    env["SAY_PILOT_WINSPEECH_MODE"] = mode
    env["SAY_PILOT_WINSPEECH_LANGUAGE"] = _locale_identifier(language)
    if wav:
        env["SAY_PILOT_WINSPEECH_WAV"] = wav
    else:
        env.pop("SAY_PILOT_WINSPEECH_WAV", None)
    encoded = base64.b64encode(_PS_SCRIPT.encode("utf-16le")).decode("ascii")
    cmd = [
        ps,
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-EncodedCommand",
        encoded,
    ]
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "timeout": max(1.0, float(timeout_s)),
        "env": env,
    }
    if sys.platform == "win32" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        done = subprocess.run(cmd, **kwargs)
    except subprocess.TimeoutExpired as exc:
        raise SttError(
            "等待 Windows 原生语音识别超时",
            "首次加载系统语言模型可能较慢，请重试；也可以使用 api 回退",
        ) from exc
    except OSError as exc:
        raise SttError(
            f"无法启动 Windows PowerShell：{exc}",
            "确认 Windows PowerShell 5.1 可用；也可以把 SAY_PILOT_STT_PROVIDER 设为 api",
        ) from exc
    stdout = (done.stdout or b"").decode("utf-8", "replace")
    stderr = (done.stderr or b"").decode("utf-8", "replace").strip()
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            payload.setdefault("ok", False)
            return payload
    detail = stderr.splitlines()[-1] if stderr else f"PowerShell 退出码 {done.returncode}"
    raise SttError(
        f"Windows 原生语音识别没有返回结果：{detail}",
        "确认 Windows PowerShell 5.1 与 System.Speech 可用；也可以使用 api 回退",
    )


def _probe(language: str) -> dict[str, Any]:
    locale = _locale_identifier(language)
    with _status_lock:
        cached = _status_cache.get(locale)
        if cached is not None:
            return dict(cached)
    payload = _run_powershell("status", language=locale, timeout_s=25.0)
    if payload.get("ok"):
        with _status_lock:
            _status_cache[locale] = dict(payload)
    return payload


def available() -> bool:
    if sys.platform != "win32":
        return False
    try:
        payload = _probe("")
    except SttError:
        return False
    return bool(payload.get("ok")) and bool(payload.get("recognizers"))


def native_status(language: str = "") -> dict[str, object]:
    if sys.platform != "win32":
        return {"available": False, "authorization": "unavailable"}
    try:
        payload = _probe(language)
    except SttError as exc:
        return {
            "available": False,
            "authorization": "unavailable",
            "error": str(exc),
            "hint": exc.hint,
        }
    if not payload.get("ok"):
        return {
            "available": False,
            "authorization": "unavailable",
            "language_supported": False,
            "error": payload.get("message"),
            "hint": _error_from_payload(payload).hint,
            "recognizers": payload.get("recognizers") or [],
        }
    return {
        "available": True,
        "authorization": "not_required",
        "engine": "System.Speech.Recognition",
        "locale": payload.get("locale"),
        "selected": payload.get("selected"),
        "language_supported": True,
        "recognizers": payload.get("recognizers") or [],
    }


def _error_from_payload(payload: dict[str, Any]) -> SttError:
    code = str(payload.get("error") or "RECOGNITION_FAILED")
    message = str(payload.get("message") or code)
    hint = payload.get("hint")
    if code == "LANGUAGE_NOT_SUPPORTED":
        hint = hint or (
            "在 Windows 设置 → 时间和语言 → 语言 中添加对应语言的语音识别；"
            "也可以改用已安装的语言（如 zh-CN / en-US）或 api 回退"
        )
    elif code == "RECOGNIZER_UNAVAILABLE":
        hint = hint or (
            "在 Windows 设置 → 时间和语言 → 语音 中启用语音识别并安装语言包；"
            "也可以使用 api 回退"
        )
    elif code == "AUDIO_NOT_FOUND":
        hint = hint or "确认临时 WAV 文件存在且可读"
    elif code == "RECOGNITION_FAILED":
        hint = hint or (
            "确认音频清晰且为 16-bit PCM；检查 Windows 语音语言包后重试；"
            "也可以把 SAY_PILOT_STT_PROVIDER 设为 api 回退"
        )
    return SttError(message, str(hint) if hint else None)


class WindowsSpeechClient:
    """用 System.Speech.Recognition 把 PCM16 单声道音频转成文本。"""

    def __init__(self, timeout_s: float = 30.0) -> None:
        self.timeout_s = max(1.0, min(float(timeout_s or 30.0), 120.0))
        self._lock = threading.Lock()
        self._warm_started = False

    def warm_up(self) -> None:
        if sys.platform != "win32":
            return
        with self._lock:
            if self._warm_started:
                return
            self._warm_started = True

        def run() -> None:
            try:
                _probe("")
            except SttError:
                pass

        threading.Thread(
            target=run, daemon=True, name="say-pilot-winspeech-warmup"
        ).start()

    def transcribe(
        self,
        pcm: bytes,
        sample_rate: int = 16000,
        language: str | None = None,
    ) -> str:
        if not pcm:
            return ""
        if sys.platform != "win32":
            raise SttError(
                "当前系统不支持 Windows 系统语音识别",
                "Windows 使用 windows_native 或 auto；其他平台请使用 macos_native 或 api",
            )
        path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as handle:
                handle.write(pcm16_to_wav(pcm, sample_rate))
                path = Path(handle.name)
            payload = _run_powershell(
                "transcribe",
                wav=str(path),
                language=language or "",
                timeout_s=max(self.timeout_s, 60.0) + 15.0,
            )
            if not payload.get("ok"):
                raise _error_from_payload(payload)
            text = payload.get("text")
            if not isinstance(text, str):
                raise SttError(
                    "Windows 语音识别返回缺少 text",
                    "检查 Windows PowerShell 5.1 与 System.Speech；也可以使用 api 回退",
                )
            return clean_transcript(text)
        finally:
            if path is not None:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass


__all__ = [
    "WindowsSpeechClient",
    "available",
    "clear_status_cache",
    "native_status",
]
