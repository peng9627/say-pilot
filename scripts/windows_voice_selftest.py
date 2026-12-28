#!/usr/bin/env python3
"""Windows 语音真机自检。

在隔离的临时配置目录中验证：

- Windows PowerShell + System.Speech：已安装语音、合成 WAV、产品 TTS 朗读；
- Windows 原生语音识别：用 System.Speech.Recognition 转写刚合成的 WAV；
- WinMM 音频辅助程序：NLMS AEC 自检，以及有输入设备时的真实全双工监听；
- 真实 Tk 悬浮窗：创建与可见性、启动 VoiceLoop、麦克风缺失时的失败状态、
  双击 Esc 暂停、transcript 事件写入剪贴板、关闭清理；
- 当前环境是否可做 WASAPI 真实麦克风采集（缺依赖或缺设备时记为 SKIP）。

脚本只输出布尔能力和检查结果，不读取或打印任何凭据；所有状态写入临时目录。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import wave

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))


RESULTS: list[tuple[str, str, str]] = []


class SkipCheck(Exception):
    """当前环境缺少硬件、设备或可选依赖，无法执行该项检查。"""


def check(name: str, fn) -> None:
    try:
        detail = str(fn())
    except SkipCheck as exc:
        RESULTS.append((name, "SKIP", str(exc)))
        print(f"SKIP  {name}: {exc}", flush=True)
    except Exception as exc:  # noqa: BLE001 - 一条失败后继续收集其余真机证据
        RESULTS.append((name, "FAIL", f"{type(exc).__name__}: {exc}"))
        print(f"FAIL  {name}: {type(exc).__name__}: {exc}", flush=True)
        if os.environ.get("CU_SELFTEST_VERBOSE"):
            traceback.print_exc()
    else:
        RESULTS.append((name, "PASS", detail))
        print(f"PASS  {name}: {detail}", flush=True)


def _powershell() -> str:
    ps = shutil.which("powershell") or shutil.which("pwsh")
    if not ps:
        raise SkipCheck("找不到 PowerShell，无法调用 System.Speech")
    return ps


def _run_ps(script: str, *, env: dict[str, str] | None = None, timeout: float = 60.0):
    return subprocess.run(
        [_powershell(), "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=timeout,
    )


_VOICE_LIST_PS = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
  $voices = @($s.GetInstalledVoices() | Where-Object { $_.Enabled })
  foreach ($v in $voices) {
    Write-Output ($v.VoiceInfo.Name + '|' + $v.VoiceInfo.Culture.Name)
  }
} finally {
  $s.Dispose()
}
"""


def _voice_list_check(ctx: dict) -> str:
    proc = _run_ps(_VOICE_LIST_PS, timeout=60)
    if proc.returncode != 0:
        raise AssertionError(
            f"PowerShell 退出码 {proc.returncode}：{(proc.stderr or proc.stdout).strip()[:300]}"
        )
    voices = [line.strip() for line in proc.stdout.splitlines() if "|" in line]
    if not voices:
        raise AssertionError("System.Speech 未报告任何已启用语音")
    names = [item.split("|", 1)[0] for item in voices]
    zh = next((item.split("|", 1)[0] for item in voices if "zh-CN" in item), "")
    ctx["voice"] = zh or names[0]
    return f"{len(voices)} 个已启用语音，选用 {ctx['voice']}；列表：" + "、".join(names)


def _parse_wav(data: bytes) -> dict[str, int]:
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise AssertionError("输出不是 RIFF/WAVE 文件")
    position = 12
    fmt: bytes | None = None
    pcm = b""
    while position + 8 <= len(data):
        chunk_id = data[position : position + 4]
        size = int.from_bytes(data[position + 4 : position + 8], "little")
        body = data[position + 8 : position + 8 + size]
        if chunk_id == b"fmt ":
            fmt = body
        elif chunk_id == b"data":
            pcm = body
        position += 8 + size + (size & 1)
    if fmt is None or len(fmt) < 16:
        raise AssertionError("WAV 缺少 fmt 块")
    if not pcm:
        raise AssertionError("WAV 的 data 块为空")
    audio_format = int.from_bytes(fmt[0:2], "little")
    channels = int.from_bytes(fmt[2:4], "little")
    sample_rate = int.from_bytes(fmt[4:8], "little")
    bits = int.from_bytes(fmt[14:16], "little")
    if audio_format != 1:
        raise AssertionError(f"不是 PCM 格式（format={audio_format}）")
    if channels < 1 or sample_rate <= 0 or bits <= 0:
        raise AssertionError(
            f"WAV 格式字段无效：channels={channels}, rate={sample_rate}, bits={bits}"
        )
    frame_bytes = channels * bits // 8
    duration_ms = round(len(pcm) / (sample_rate * frame_bytes) * 1000)
    return {
        "pcm_bytes": len(pcm),
        "sample_rate": sample_rate,
        "channels": channels,
        "bits": bits,
        "duration_ms": duration_ms,
    }


_SYNTH_PS = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
try {
  if ($env:SAY_PILOT_SELFTEST_VOICE) { $s.SelectVoice($env:SAY_PILOT_SELFTEST_VOICE) }
  $s.SetOutputToWaveFile($env:SAY_PILOT_SELFTEST_WAV)
  $s.Speak($env:SAY_PILOT_SELFTEST_TEXT)
  $s.SetOutputToNull()
} finally {
  $s.Dispose()
}
"""


def _synth_check(ctx: dict) -> str:
    wav_path = Path(ctx["tmp"]) / "system-speech.wav"
    env = dict(os.environ)
    env["SAY_PILOT_SELFTEST_WAV"] = str(wav_path)
    env["SAY_PILOT_SELFTEST_TEXT"] = "Windows 语音自检完成"
    env["SAY_PILOT_SELFTEST_VOICE"] = str(ctx.get("voice") or "")
    proc = _run_ps(_SYNTH_PS, env=env, timeout=120)
    if proc.returncode != 0:
        raise AssertionError(
            f"SetOutputToWaveFile 失败（退出码 {proc.returncode}）："
            f"{(proc.stderr or proc.stdout).strip()[:300]}"
        )
    if not wav_path.exists():
        raise AssertionError("System.Speech 未生成 WAV 文件")
    info = _parse_wav(wav_path.read_bytes())
    ctx["wav"] = str(wav_path)
    ctx["wav_info"] = info
    return (
        f"{info['pcm_bytes']} 字节 PCM，{info['sample_rate']} Hz / {info['channels']} 声道 / "
        f"{info['bits']} bit，约 {info['duration_ms']} ms"
    )


def _native_stt_check(ctx: dict) -> str:
    from say_pilot.voice import windows_speech

    wav_path = ctx.get("wav")
    if not wav_path or not Path(wav_path).is_file():
        raise SkipCheck("前置 System.Speech 合成 WAV 失败，无法验证原生识别")
    status = windows_speech.native_status("zh")
    if not status.get("available"):
        raise AssertionError(
            f"Windows 原生语音识别不可用：{status.get('error') or status}"
        )
    with wave.open(str(wav_path), "rb") as handle:
        params = handle.getparams()
        pcm = handle.readframes(handle.getnframes())
    text = windows_speech.WindowsSpeechClient(timeout_s=60.0).transcribe(
        pcm, sample_rate=params.framerate, language="zh"
    )
    if not any(token in text for token in ("语音", "自检", "完成", "Windows")):
        raise AssertionError(f"Windows 原生语音识别结果不含预期词：{text!r}")
    return (
        f"{status.get('engine')} / {status.get('locale')}（{status.get('selected')}）"
        f"识别为 {text!r}"
    )


def _aec_check(ctx: dict) -> str:
    from say_pilot.voice import windows_audio

    result = windows_audio.selftest_aec()
    if not (result.get("ok") and result.get("passed")):
        raise AssertionError(
            f"WinMM AEC 自检未通过：{json.dumps(result, ensure_ascii=False)}"
        )
    erle = float(result.get("erle_db") or 0.0)
    if erle < 8.0:
        raise AssertionError(f"WinMM AEC 自检 ERLE 过低：{erle} dB")
    return f"passed=true，ERLE {erle:.1f} dB；16 kHz 单声道 NLMS 回声消除"


def _full_duplex_check(ctx: dict) -> str:
    from say_pilot.voice import full_duplex, windows_audio

    counts = windows_audio.device_counts()
    if int(counts.get("wave_in") or 0) <= 0:
        raise SkipCheck(
            "本机没有 WinMM 输入设备（waveIn=0），无法启动真实全双工监听"
        )
    listener = full_duplex.FullDuplexListener(
        session_key=f"windows-selftest-fd-{os.getpid()}"
    )
    path = full_duplex.socket_path(listener.session_key)
    detail = ""
    try:
        listener.start()
        if not listener.running:
            raise AssertionError("FullDuplexListener 启动后 running 为 False")
        if not path.exists() or path.suffix != ".port":
            raise AssertionError(f"未写出 Windows TCP 端点文件：{path}")
        endpoint = json.loads(path.read_text(encoding="utf-8"))
        if int(endpoint.get("port") or 0) <= 0 or not endpoint.get("token"):
            raise AssertionError("端点文件缺少端口或访问令牌")
        if full_duplex.listener_available(listener.session_key) is not True:
            raise AssertionError("listener_available 未确认刚启动的监听")
        detail = (
            f"助手就绪，TCP 127.0.0.1:{endpoint['port']}，"
            f"输入设备 {counts.get('wave_in')} 个 / 输出设备 {counts.get('wave_out')} 个"
        )
    finally:
        listener.stop()
    if path.exists():
        raise AssertionError(f"停止后端点文件未清理：{path}")
    if full_duplex.listener_available(listener.session_key):
        raise AssertionError("停止后 listener_available 仍为 True")
    return detail


def _speak_check(ctx: dict) -> str:
    from say_pilot.voice import tts
    from say_pilot.voice.tts import TtsConfig

    voice = str(ctx.get("voice") or "")
    config = TtsConfig(provider="system", voice=voice)
    began = time.monotonic()
    ok = tts.speak(
        "Windows 语音自检完成",
        config=config,
        session_key=f"windows-selftest-tts-{os.getpid()}",
    )
    elapsed_ms = (time.monotonic() - began) * 1000
    error = str(getattr(tts, "last_error", "") or "")
    hint = str(getattr(tts, "last_error_hint", "") or "")
    if not ok:
        raise AssertionError(
            f"tts.speak 返回 False（{elapsed_ms:.0f} ms）；"
            f"last_error={error!r}；last_error_hint={hint!r}"
        )
    if error:
        raise AssertionError(f"tts.speak 返回 True 但 last_error={error!r}")
    return f"provider=system，voice={voice or '系统默认'}，朗读完成，耗时 {elapsed_ms:.0f} ms"


_SAFE_CLIPBOARD_FORMATS = {1, 7, 13, 16}  # CF_TEXT / CF_OEMTEXT / CF_UNICODETEXT / CF_LOCALE


def _configure_clipboard_ctypes() -> tuple:
    user32 = ctypes.windll.user32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    user32.EnumClipboardFormats.argtypes = [wintypes.UINT]
    user32.EnumClipboardFormats.restype = wintypes.UINT
    user32.GetClipboardFormatNameW.argtypes = [wintypes.UINT, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClipboardFormatNameW.restype = ctypes.c_int
    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    return user32, kernel32


def _clipboard_formats() -> list[tuple[int, str]]:
    user32, _ = _configure_clipboard_ctypes()
    if not user32.OpenClipboard(None):
        raise OSError("OpenClipboard 失败，无法检查剪贴板格式")
    try:
        formats: list[tuple[int, str]] = []
        current = 0
        while True:
            current = int(user32.EnumClipboardFormats(current))
            if not current:
                break
            buf = ctypes.create_unicode_buffer(128)
            length = int(user32.GetClipboardFormatNameW(current, buf, 128))
            formats.append((current, buf.value if length else "<standard>"))
        return formats
    finally:
        user32.CloseClipboard()


def _clipboard_read() -> str | None:
    user32, kernel32 = _configure_clipboard_ctypes()
    if not user32.OpenClipboard(None):
        return None
    try:
        if not user32.IsClipboardFormatAvailable(13):
            return None
        handle = user32.GetClipboardData(13)
        if not handle:
            return None
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            return None
        try:
            return ctypes.wstring_at(pointer)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def _clipboard_write(text: str) -> bool:
    user32, kernel32 = _configure_clipboard_ctypes()
    buf = ctypes.create_unicode_buffer(text)
    size = ctypes.sizeof(buf)
    handle = kernel32.GlobalAlloc(0x0002, size)
    if not handle:
        return False
    pointer = kernel32.GlobalLock(handle)
    if not pointer:
        kernel32.GlobalFree(handle)
        return False
    ctypes.memmove(pointer, buf, size)
    kernel32.GlobalUnlock(handle)
    if not user32.OpenClipboard(None):
        kernel32.GlobalFree(handle)
        return False
    try:
        if not user32.EmptyClipboard():
            kernel32.GlobalFree(handle)
            return False
        return bool(user32.SetClipboardData(13, handle))
    finally:
        user32.CloseClipboard()


def _clipboard_clear() -> bool:
    user32, _ = _configure_clipboard_ctypes()
    if not user32.OpenClipboard(None):
        return False
    try:
        return bool(user32.EmptyClipboard())
    finally:
        user32.CloseClipboard()


def _run_widget_checks() -> None:
    state: dict = {}

    def widget():
        current = state.get("widget")
        if current is None:
            raise SkipCheck("前置悬浮窗创建检查失败，无法继续")
        return current

    def create_check() -> str:
        from say_pilot.voice.widget import FloatingVoiceWidget

        instance = FloatingVoiceWidget(
            cu=None,
            managed=False,
            session_key=f"windows-selftest-widget-{os.getpid()}",
            session_label="自检",
        )
        state["widget"] = instance
        root = instance.root
        root.update()
        root.focus_force()
        root.update()
        if not root.winfo_viewable():
            raise AssertionError("Tk 窗口未进入可见状态")
        width, height = root.winfo_width(), root.winfo_height()
        x, y = root.winfo_x(), root.winfo_y()
        screen_w, screen_h = root.winfo_screenwidth(), root.winfo_screenheight()
        if width < 380 or height < 76:
            raise AssertionError(f"窗口尺寸异常：{width}x{height}")
        if not (0 <= x < screen_w and 0 <= y < screen_h):
            raise AssertionError(f"窗口位置在屏幕外：({x},{y}) / {screen_w}x{screen_h}")
        if not bool(int(root.attributes("-topmost"))):
            raise AssertionError("窗口未设置 -topmost")
        status = instance.status_var.get()
        if "已暂停" not in status:
            raise AssertionError(f"初始状态异常：{status!r}")
        return (
            f"可见 {width}x{height}+{x}+{y}（屏幕 {screen_w}x{screen_h}），"
            f"topmost=true，初始状态 {status!r}"
        )

    def start_check() -> str:
        instance = widget()
        root = instance.root
        instance.button.event_generate("<Button-1>", x=6, y=6)
        root.update()
        if not instance._listening:
            raise AssertionError(
                f"点击开始按钮后未监听：{instance.status_var.get()!r}"
            )
        if instance.button_var.get() != "暂停监听":
            raise AssertionError(f"按钮文案未切换：{instance.button_var.get()!r}")
        deadline = time.monotonic() + 8.0
        steady_mark = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            root.update()
            if not instance._listening:
                break
            if time.monotonic() >= steady_mark:
                # 连续 2 秒保持监听，视为启动成功（正常路径）。
                break
            time.sleep(0.05)
        if instance._listening:
            # 本机有可用麦克风：VoiceLoop 正常启动并保持监听，这是期望结果。
            return (
                "真实 Tk <Button-1> 触发 toggle 并启动 VoiceLoop；"
                f"当前保持监听，状态 {instance.status_var.get()!r}"
            )
        if not instance.status_var.get().startswith("失败："):
            raise AssertionError(
                f"既未保持监听也未报失败：listening={instance._listening}, "
                f"status={instance.status_var.get()!r}"
            )
        instance.loop.wait(timeout=3.0)
        if instance.loop.running:
            raise AssertionError("VoiceLoop 出错后仍在运行")
        state["loop_error_status"] = instance.status_var.get()
        return (
            "真实 Tk <Button-1> 触发 toggle 并启动 VoiceLoop；"
            f"缺少 sounddevice 时自动暂停，状态 {instance.status_var.get()!r}"
        )

    def escape_check() -> str:
        instance = widget()
        root = instance.root
        root.focus_force()
        root.update()
        if not instance._listening:
            # 上一项若走的是「缺设备 → 失败」分支，这里重新点击开始。
            instance.button.event_generate("<Button-1>", x=6, y=6)
            root.update()
        if not instance._listening:
            raise AssertionError("双击 Esc 前未能开始监听")
        root.event_generate("<Escape>", when="now")
        time.sleep(0.06)
        root.event_generate("<Escape>", when="now")
        status = instance.status_var.get()
        if status != "双击 Esc 已暂停":
            raise AssertionError(f"双击 Esc 后状态为 {status!r}")
        if instance._listening:
            raise AssertionError("双击 Esc 后仍在监听")
        if instance._closed or not root.winfo_exists():
            raise AssertionError("双击 Esc 错误关闭了悬浮窗")
        deadline = time.monotonic() + 0.55
        while time.monotonic() < deadline:
            root.update()
            time.sleep(0.03)
        if instance._closed or not root.winfo_exists():
            raise AssertionError("双击 Esc 后窗口在 350ms 判定窗口内被关闭")
        instance.loop.wait(timeout=2.0)
        settled = instance.status_var.get()
        return (
            f"两次 Tk <Escape> 事件触发暂停：{status!r}；等待 550ms 后窗口仍存活，"
            f"稳定状态 {settled!r}"
        )

    def transcript_check() -> str:
        instance = widget()
        root = instance.root
        formats = _clipboard_formats()
        if any(fmt not in _SAFE_CLIPBOARD_FORMATS for fmt, _ in formats):
            names = "、".join(
                name if name != "<standard>" else f"format#{fmt}" for fmt, name in formats
            )
            raise SkipCheck(f"剪贴板含非纯文本格式（{names}），跳过覆盖以保护原内容")
        snapshot = _clipboard_read() if formats else None
        if formats and snapshot is None:
            raise SkipCheck("剪贴板仅有无法无损读回的文本格式，跳过覆盖")
        marker = f"Windows 语音自检 {os.getpid()} {time.time_ns()}"
        failed: Exception | None = None
        detail = ""
        try:
            instance.events.put(
                {"type": "transcript", "result": {"ok": True, "transcript": marker}}
            )
            deadline = time.monotonic() + 4.0
            got = ""
            while time.monotonic() < deadline:
                root.update()
                got = _clipboard_read() or ""
                if got == marker and instance.status_var.get().startswith("已复制："):
                    break
                time.sleep(0.04)
            else:
                raise AssertionError(
                    f"剪贴板={got!r}，期望 {marker!r}；状态={instance.status_var.get()!r}"
                )
            detail = f"transcript 事件写入真实剪贴板并显示 {instance.status_var.get()!r}"
        except Exception as exc:  # noqa: BLE001 - 恢复剪贴板后再抛出
            failed = exc
        if snapshot is not None:
            restored = _clipboard_write(snapshot) and _clipboard_read() == snapshot
        else:
            restored = _clipboard_clear() and not _clipboard_formats()
        if failed is not None:
            raise failed
        if not restored:
            raise AssertionError("剪贴板原内容恢复失败")
        return detail + "；原剪贴板文本已恢复"

    def close_check() -> str:
        instance = widget()
        root = instance.root
        slot_file = getattr(instance, "_slot_file", None)
        instance.close()
        if not instance._closed:
            raise AssertionError("_closed 未置位")
        try:
            alive = bool(root.winfo_exists())
        except instance.tk.TclError:
            alive = False
        if alive:
            raise AssertionError("close 后 root 仍存在")
        if slot_file is not None and Path(slot_file).exists():
            raise AssertionError(f"槽位登记未删除：{slot_file}")
        instance.loop.wait(timeout=3.0)
        if instance.loop.running:
            raise AssertionError("close 后 VoiceLoop 仍在运行")
        return "root 已销毁，槽位登记已删除，VoiceLoop 已停止"

    try:
        check("真实 Tk 悬浮窗创建与可见性", create_check)
        check("悬浮窗开始按钮启动 VoiceLoop 并处理失败", start_check)
        check("悬浮窗双击 Esc 暂停绑定", escape_check)
        check("transcript 事件复制到真实剪贴板", transcript_check)
        check("悬浮窗关闭清理", close_check)
    finally:
        instance = state.get("widget")
        if instance is not None and not instance._closed:
            try:
                instance.close()
            except Exception:  # noqa: BLE001 - 清理失败不覆盖主检查结果
                pass
            try:
                instance.loop.wait(timeout=2.0)
            except Exception:  # noqa: BLE001
                pass


def _mic_check() -> str:
    from say_pilot.voice import capture

    if not capture.sounddevice_available():
        raise SkipCheck("sounddevice 可选依赖未安装，WASAPI 真实麦克风采集无法验证")
    devices = capture.list_input_devices()
    if not devices:
        raise SkipCheck("sounddevice 可用但未发现输入设备，无法验证真实采集")
    names = "、".join(str(item.get("name") or item.get("index")) for item in devices[:5])
    return f"sounddevice 可用，发现 {len(devices)} 个输入设备：{names}（真实录音需人工说一句话）"


def main() -> int:
    if not sys.platform.startswith("win"):
        print(f"这不是 Windows（platform={sys.platform}），脚本无事可做。")
        return 2
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass

    tmp_dir = Path(tempfile.mkdtemp(prefix="say-pilot-voice-selftest-"))
    for sub in ("home", "AppData/Roaming", "AppData/Local"):
        (tmp_dir / sub).mkdir(parents=True, exist_ok=True)
    isolation = {
        "SAY_PILOT_CONFIG": str(tmp_dir / "say-pilot.conf"),
        "SAY_PILOT_HOME": str(tmp_dir / "home"),
        "APPDATA": str(tmp_dir / "AppData" / "Roaming"),
        "LOCALAPPDATA": str(tmp_dir / "AppData" / "Local"),
        "SAY_PILOT_STATE_FILE": "off",
    }
    originals = {key: os.environ.get(key) for key in isolation}
    for key, value in isolation.items():
        os.environ[key] = value
    ctx: dict = {"tmp": tmp_dir, "voice": ""}
    try:
        check("System.Speech 已安装语音", lambda: _voice_list_check(ctx))
        check("System.Speech 合成 WAV", lambda: _synth_check(ctx))
        check("Windows 原生语音识别转写合成语音", lambda: _native_stt_check(ctx))
        check("产品 tts.speak 真实朗读（provider=system）", lambda: _speak_check(ctx))
        check("WinMM + NLMS AEC 自检", lambda: _aec_check(ctx))
        check("真实全双工监听启动", lambda: _full_duplex_check(ctx))
        _run_widget_checks()
        check("WASAPI 真实麦克风采集", _mic_check)
    except Exception as exc:  # noqa: BLE001
        RESULTS.append(("语音自检运行", "FAIL", f"{type(exc).__name__}: {exc}"))
        print(f"FAIL  [语音自检运行]: {type(exc).__name__}: {exc}", flush=True)
        if os.environ.get("CU_SELFTEST_VERBOSE"):
            traceback.print_exc()
    finally:
        for key, old in originals.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old
        shutil.rmtree(tmp_dir, ignore_errors=True)

    passed = sum(1 for _, status, _ in RESULTS if status == "PASS")
    skipped = sum(1 for _, status, _ in RESULTS if status == "SKIP")
    failed = [name for name, status, _ in RESULTS if status == "FAIL"]
    print(f"\n合计：{passed} PASS，{skipped} SKIP，{len(failed)} FAIL（共 {len(RESULTS)} 项）")
    if failed:
        print("失败项：" + "、".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
