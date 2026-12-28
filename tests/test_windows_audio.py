"""Windows WinMM/AEC helper：编译缓存、错误处理与真实 AEC 自检。"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from say_pilot.voice import windows_audio


@pytest.fixture(autouse=True)
def isolated_helper_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("SAY_PILOT_AUDIO_HELPER_DIR", str(tmp_path / "helper"))
    return tmp_path


def test_non_windows_platform_is_unavailable(monkeypatch):
    monkeypatch.setattr(windows_audio.sys, "platform", "linux")
    assert windows_audio.available() is False
    assert windows_audio.device_counts() == {"wave_in": 0, "wave_out": 0}
    with pytest.raises(windows_audio.AudioHelperError, match="不支持 Windows"):
        windows_audio.ensure_helper()


def test_find_csc_uses_framework_fallback(monkeypatch, tmp_path):
    monkeypatch.setattr(windows_audio.sys, "platform", "win32")
    monkeypatch.setattr(windows_audio.shutil, "which", lambda name: None)
    framework = tmp_path / "Microsoft.NET" / "Framework64" / "v4.0.30319"
    framework.mkdir(parents=True)
    csc = framework / "csc.exe"
    csc.write_bytes(b"MZ")
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    assert windows_audio._find_csc() == str(csc)


def test_compile_helper_is_cached_by_source_fingerprint(monkeypatch):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        output = next(item[5:] for item in cmd if item.startswith("/out:"))
        Path(output).write_bytes(b"MZ")
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(windows_audio.sys, "platform", "win32")
    monkeypatch.setattr(windows_audio, "_find_csc", lambda: "csc.exe")
    monkeypatch.setattr(windows_audio.subprocess, "run", fake_run)
    first = windows_audio.ensure_helper()
    second = windows_audio.ensure_helper()
    assert first == second and first.is_file()
    assert len(calls) == 1
    assert calls[0][1] == "/nologo" and calls[0][2] == "/optimize+"
    marker = windows_audio.helper_root() / ".helper-version"
    assert marker.read_text(encoding="utf-8").strip()


def test_compile_failure_reports_compiler_error(monkeypatch):
    monkeypatch.setattr(windows_audio.sys, "platform", "win32")
    monkeypatch.setattr(windows_audio, "_find_csc", lambda: "csc.exe")
    monkeypatch.setattr(
        windows_audio.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=1, stdout=b"", stderr=b"error CS1002: ; expected",
        ),
    )
    with pytest.raises(windows_audio.AudioHelperError, match="CS1002") as exc_info:
        windows_audio.ensure_helper()
    assert "csc.exe" in (exc_info.value.hint or "")


def test_available_checks_source_and_compiler(monkeypatch):
    monkeypatch.setattr(windows_audio.sys, "platform", "win32")
    assert windows_audio._source_path().is_file()
    monkeypatch.setattr(windows_audio, "_find_csc", lambda: None)
    assert windows_audio.available() is False
    monkeypatch.setattr(windows_audio, "_find_csc", lambda: "csc.exe")
    assert windows_audio.available() is True


@pytest.mark.skipif(
    sys.platform != "win32" or not windows_audio.available(),
    reason="需要 Windows 与 .NET Framework csc.exe",
)
def test_real_aec_helper_selftest_passes():
    result = windows_audio.selftest_aec()
    assert result["ok"] is True
    assert result["passed"] is True
    assert result["returncode"] == 0
    assert float(result["erle_db"]) >= 8.0
