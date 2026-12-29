"""hub 语音循环：录音 → 转写 → 大脑 → 可选朗读。"""

from __future__ import annotations

import re
import threading
from typing import Any, Callable

from ..voice.auto import is_stop_phrase
from ..voice.capture import read_wav, resample_pcm16
from ..voice.endpoint import CONTINUOUS_MAX_SECONDS
from ..voice.pipeline import VoiceSession, listen_once
from ..voice.stt import SttConfig, TranscriptionClient
from ..voice.tts import speak

EventCallback = Callable[[dict[str, Any]], None]


def speech_text(text: str, limit: int = 600) -> str:
    """把大脑回复压成适合朗读的纯文本。"""
    value = str(text or "")
    value = re.sub(r"```.*?```", " ", value, flags=re.S)
    value = re.sub(r"`([^`]*)`", r"\1", value)
    value = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", value)
    value = re.sub(r"[#>*_~|]", " ", value)
    value = re.sub(r"\s+", " ", value).strip()
    if len(value) > limit:
        value = value[:limit].rstrip() + "…"
    return value


def transcribe_file(path: str, language: str | None = None) -> str:
    """转写一个 WAV 文件（供 `--file` 使用）。"""
    config = SttConfig.from_env(language=language)
    session = VoiceSession(TranscriptionClient(config), language=language, early=False)
    try:
        pcm, rate = read_wav(path)
        resampled = resample_pcm16(pcm, rate, session.sample_rate)
        return session.transcribe(resampled)
    finally:
        session.close()


class HubVoiceLoop:
    """在后台连续监听：每句话交给 hub 大脑处理，直到 stop 或停止口令。"""

    def __init__(
        self,
        hub: Any,
        *,
        max_seconds: float = CONTINUOUS_MAX_SECONDS,
        device: int | str | None = None,
        language: str | None = None,
        speak_reply: bool = False,
        on_event: EventCallback | None = None,
        session_key: str = "hub",
        source: str = "desktop",
        forward_brain_events: bool = True,
    ) -> None:
        self.hub = hub
        self.max_seconds = max_seconds
        self.device = device
        self.language = language
        self.speak_reply = speak_reply
        self.on_event = on_event
        self.session_key = session_key
        self.source = source
        self.forward_brain_events = forward_brain_events
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._brain_client_id = f"voice:{session_key}"
        self._brain_turn_ids: set[str] = set()
        add_listener = getattr(self.hub, "add_listener", None)
        if callable(add_listener):
            add_listener(self._on_hub_event)

    @property
    def running(self) -> bool:
        thread = self._thread
        return bool(thread and thread.is_alive() and not self._stop_event.is_set())

    def start(self) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                if not self._stop_event.is_set():
                    return False
                self._thread.join(timeout=0.3)
                if self._thread.is_alive():
                    return False
            stop_event = threading.Event()
            self._stop_event = stop_event
            thread = threading.Thread(
                target=self._run,
                args=(stop_event,),
                daemon=True,
                name="say-pilot-hub-voice",
            )
            self._thread = thread
            thread.start()
            return True

    def stop(self) -> None:
        with self._lock:
            self._stop_event.set()

    def wait(self, timeout: float | None = None) -> None:
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)

    def _emit(self, event: dict[str, Any]) -> None:
        if self.on_event is not None:
            self.on_event(event)

    def _on_hub_event(self, event: dict[str, Any]) -> None:
        kind = str(event.get("type") or "")
        if kind not in {"brain.turn.started", "brain.text.delta", "brain.turn.completed", "brain.stopped"}:
            return
        turn_id = str(event.get("turn_id") or "")
        client_id = str(event.get("client_id") or "")
        if client_id != self._brain_client_id and turn_id not in self._brain_turn_ids:
            return
        if kind == "brain.turn.started":
            if turn_id:
                self._brain_turn_ids.add(turn_id)
            if self.forward_brain_events:
                self._emit({"type": "brain.turn.started", "turn_id": turn_id})
            return
        if kind == "brain.text.delta":
            if self.forward_brain_events:
                self._emit({"type": "brain.text.delta", "turn_id": turn_id, "text": event.get("text", "")})
            return
        if kind == "brain.stopped":
            if self.forward_brain_events:
                self._emit({"type": "brain.stopped", "turn_id": turn_id})
            return
        self._brain_turn_ids.discard(turn_id)
        if event.get("ok"):
            answer = str(event.get("answer") or "")
            self._emit({"type": "answer", "text": answer, "elapsed_ms": 0})
            if self.speak_reply:
                spoken = speech_text(answer)
                if spoken:
                    threading.Thread(
                        target=speak,
                        args=(spoken,),
                        kwargs={"session_key": self.session_key},
                        daemon=True,
                        name="say-pilot-hub-voice-tts",
                    ).start()
        elif str(event.get("error") or "") != "已停止当前大脑轮次":
            self._emit({
                "type": "error",
                "error": str(event.get("error") or "BRAIN_FAILED"),
                "message": str(event.get("error") or "大脑处理失败"),
            })

    def _make_session(self) -> VoiceSession:
        config = SttConfig.from_env(language=self.language)
        return VoiceSession(
            TranscriptionClient(config),
            language=self.language,
            early=False,
            session_key=self.session_key,
        )

    def _run(self, stop_event: threading.Event) -> None:
        session: VoiceSession | None = None
        try:
            session = self._make_session()
            while not stop_event.is_set():
                result = listen_once(
                    None,
                    session=session,
                    max_seconds=self.max_seconds,
                    device=self.device,
                    execute=False,
                    stop_event=stop_event,
                    continuous=True,
                    session_key=self.session_key,
                    release_barge_in=False,
                )
                if stop_event.is_set():
                    break
                if not result.get("ok"):
                    code = str(result.get("error") or "")
                    if code == "CANCELLED":
                        break
                    if code in ("NO_SPEECH", "MUTED"):
                        continue
                    self._emit({
                        "type": "error",
                        "error": code or "VOICE_ERROR",
                        "message": str(result.get("hint") or code or "语音识别失败"),
                    })
                    continue
                text = str(result.get("transcript") or "").strip()
                if not text:
                    continue
                if is_stop_phrase(text):
                    self._emit({"type": "stopped", "transcript": text})
                    break
                self._emit({"type": "transcript", "text": text})
                self._emit({"type": "thinking", "text": text})
                try:
                    answer = self.hub.ask(
                        text,
                        source=self.source,
                        async_mode=True,
                        client_id=self._brain_client_id,
                    )
                except TypeError:
                    answer = self.hub.ask(text, source=self.source)
                if stop_event.is_set():
                    break
                if answer.get("running") and answer.get("turn_id"):
                    self._brain_turn_ids.add(str(answer.get("turn_id")))
                    continue
                if answer.get("ok"):
                    reply = str(answer.get("answer") or "")
                    self._emit({
                        "type": "answer",
                        "text": reply,
                        "elapsed_ms": int(answer.get("elapsed_ms") or 0),
                        "session_reset": bool(answer.get("session_reset")),
                    })
                    if self.speak_reply:
                        spoken = speech_text(reply)
                        if spoken:
                            speak(spoken, session_key=self.session_key)
                else:
                    self._emit({
                        "type": "error",
                        "error": str(answer.get("error") or "BRAIN_FAILED"),
                        "message": str(answer.get("message") or "大脑处理失败"),
                    })
        except Exception as exc:  # noqa: BLE001 - 后台循环要把异常转成事件
            self._emit({"type": "error", "error": type(exc).__name__, "message": str(exc)})
        finally:
            if session is not None:
                try:
                    session.close()
                except Exception:  # noqa: BLE001
                    pass


__all__ = ["HubVoiceLoop", "speech_text", "transcribe_file"]
