"""Windows 原生语音识别：provider 选择、PowerShell 协议与错误映射。"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from say_pilot.voice import windows_speech
from say_pilot.voice.stt import SttConfig, SttError, TranscriptionClient


@pytest.fixture(autouse=True)
def clear_status_cache():
    windows_speech.clear_status_cache()
    yield
    windows_speech.clear_status_cache()


def test_non_windows_platform_reports_unavailable(monkeypatch):
    monkeypatch.setattr(windows_speech.sys, "platform", "linux")
    assert windows_speech.available() is False
    assert windows_speech.native_status("zh") == {
        "available": False,
        "authorization": "unavailable",
    }
    with pytest.raises(SttError, match="不支持 Windows"):
        windows_speech.WindowsSpeechClient().transcribe(b"\x00\x01")


def test_status_uses_requested_locale_and_reports_recognizers(monkeypatch):
    calls = []

    def fake_run(mode, **kwargs):
        calls.append((mode, kwargs))
        return {
            "ok": True,
            "engine": "System.Speech.Recognition",
            "locale": "zh-CN",
            "selected": "MS-2052-80-DESK",
            "recognizers": [{"culture": "zh-CN", "description": "MS-2052-80-DESK"}],
        }

    monkeypatch.setattr(windows_speech.sys, "platform", "win32")
    monkeypatch.setattr(windows_speech, "_run_powershell", fake_run)
    assert windows_speech.available() is True
    info = windows_speech.native_status("zh")
    assert info["available"] is True
    assert info["engine"] == "System.Speech.Recognition"
    assert info["locale"] == "zh-CN"
    assert info["language_supported"] is True
    assert info["recognizers"][0]["culture"] == "zh-CN"
    assert calls[0][0] == "status" and calls[0][1]["language"] == ""
    assert calls[1][0] == "status" and calls[1][1]["language"] == "zh-CN"


def test_transcribe_passes_wav_language_and_cleans_transcript(monkeypatch):
    seen = {}

    def fake_run(mode, **kwargs):
        seen.update(mode=mode, **kwargs)
        wav_path = Path(kwargs["wav"])
        seen["header"] = wav_path.read_bytes()[:12]
        return {"ok": True, "text": "<|speaker:0|> [noise] 请打开系统设置"}

    monkeypatch.setattr(windows_speech.sys, "platform", "win32")
    monkeypatch.setattr(windows_speech, "_run_powershell", fake_run)
    text = windows_speech.WindowsSpeechClient().transcribe(
        b"\x00\x00" * 160, sample_rate=16000, language="zh",
    )
    assert text == "请打开系统设置"
    assert seen["mode"] == "transcribe"
    assert seen["language"] == "zh"
    assert seen["header"][:4] == b"RIFF" and seen["header"][8:12] == b"WAVE"
    assert not Path(seen["wav"]).exists()


@pytest.mark.parametrize(
    "code, hint",
    [
        ("LANGUAGE_NOT_SUPPORTED", "语言"),
        ("RECOGNIZER_UNAVAILABLE", "识别"),
        ("AUDIO_NOT_FOUND", "WAV"),
        ("RECOGNITION_FAILED", "PCM"),
    ],
)
def test_native_error_payloads_have_actionable_hints(code, hint):
    error = windows_speech._error_from_payload({
        "ok": False, "error": code, "message": "识别失败",
    })
    assert isinstance(error, SttError)
    assert "识别失败" in str(error)
    assert hint in (error.hint or "")


def test_powershell_runner_parses_json_and_uses_utf8_environment(monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["env"] = kwargs["env"]
        return SimpleNamespace(
            stdout='noise\n{"ok":true,"text":"你好","locale":"zh-CN"}\n'.encode("utf-8"),
            stderr=b"",
            returncode=0,
        )

    monkeypatch.setattr(windows_speech, "_powershell_path", lambda: "powershell.exe")
    monkeypatch.setattr(windows_speech.subprocess, "run", fake_run)
    payload = windows_speech._run_powershell(
        "transcribe", wav="C:\\tmp\\speech.wav", language="zh",
    )
    assert payload == {"ok": True, "text": "你好", "locale": "zh-CN"}
    assert seen["cmd"][0] == "powershell.exe"
    assert "-EncodedCommand" in seen["cmd"]
    assert seen["env"]["SAY_PILOT_WINSPEECH_MODE"] == "transcribe"
    assert seen["env"]["SAY_PILOT_WINSPEECH_LANGUAGE"] == "zh-CN"
    assert seen["env"]["SAY_PILOT_WINSPEECH_WAV"] == "C:\\tmp\\speech.wav"


def test_powershell_timeout_becomes_stt_error(monkeypatch):
    monkeypatch.setattr(windows_speech, "_powershell_path", lambda: "powershell.exe")

    def timeout(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(windows_speech.subprocess, "run", timeout)
    with pytest.raises(SttError, match="超时") as exc_info:
        windows_speech._run_powershell("status", timeout_s=1.0)
    assert "重试" in (exc_info.value.hint or "")


def test_default_provider_and_windows_auto_prefer_native(monkeypatch):
    assert SttConfig().provider == "auto"
    monkeypatch.setattr(windows_speech.sys, "platform", "win32")
    monkeypatch.setattr(windows_speech, "available", lambda: True)
    client = TranscriptionClient(SttConfig())
    assert client.effective_provider() == "windows_native"


def test_windows_auto_falls_back_to_api_when_native_fails(monkeypatch):
    monkeypatch.setattr(windows_speech.sys, "platform", "win32")
    monkeypatch.setattr(windows_speech, "available", lambda: True)
    client = TranscriptionClient(SttConfig())

    class BrokenNative:
        def transcribe(self, *args, **kwargs):
            raise SttError("native failed")

    monkeypatch.setattr(client, "_native_client", lambda: BrokenNative())
    monkeypatch.setattr(
        client, "_transcribe_api",
        lambda *args, **kwargs: "api fallback",
    )
    assert client.transcribe(b"\x00\x01") == "api fallback"
    assert client.last_provider == "api_fallback"


def test_windows_native_failure_reports_both_engines(monkeypatch):
    client = TranscriptionClient(SttConfig(provider="windows_native"))

    class BrokenNative:
        def transcribe(self, *args, **kwargs):
            raise SttError("native failed", "native hint")

    monkeypatch.setattr(client, "_native_client", lambda: BrokenNative())
    monkeypatch.setattr(
        client, "_transcribe_api",
        lambda *args, **kwargs: (_ for _ in ()).throw(SttError("api failed")),
    )
    with pytest.raises(SttError) as exc_info:
        client.transcribe(b"\x00\x01")
    assert "Windows 系统语音识别" in str(exc_info.value)
    assert "api failed" in str(exc_info.value)
    assert exc_info.value.hint == "native hint"


def test_script_is_embedded_as_valid_utf16_powershell():
    assert "System.Speech.Recognition" in windows_speech._PS_SCRIPT
    assert "DictationGrammar" in windows_speech._PS_SCRIPT
    assert "SetInputToWaveFile" in windows_speech._PS_SCRIPT
