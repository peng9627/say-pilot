"""hub 语音循环：录音 → 转写 → 大脑 → 可选朗读。"""

from __future__ import annotations

import queue
import re
import threading
import time
import inspect
from typing import Any, Callable

from ..voice.auto import is_stop_phrase
from ..voice.capture import read_wav, resample_pcm16
from ..voice import echo
from ..voice.endpoint import CONTINUOUS_MAX_SECONDS
from ..voice.pipeline import VoiceSession, listen_once
from ..voice.stt import SttConfig, TranscriptionClient
from ..voice import tts as tts_module
from ..voice.tts import speak

EventCallback = Callable[[dict[str, Any]], None]

_STREAM_TTS_MAX_CHARS = 120
_STREAM_TTS_BOUNDARIES = "。！？!?；;\n"


def _call_hub_ask(hub: Any, text: str, *, source: str, client_id: str) -> dict[str, Any]:
    """按 ask 的显式签名组装参数，避免把执行期 TypeError 当兼容性重试。"""
    asker = hub.ask
    kwargs: dict[str, Any] = {"source": source}
    try:
        parameters = inspect.signature(asker).parameters
    except (TypeError, ValueError):
        parameters = {}
    accepts_kwargs = any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values())
    if accepts_kwargs or "async_mode" in parameters:
        kwargs["async_mode"] = True
    if accepts_kwargs or "client_id" in parameters:
        kwargs["client_id"] = client_id
    result = asker(text, **kwargs)
    return result if isinstance(result, dict) else {"ok": bool(result)}


def _speech_chunks(value: str, *, final: bool = False) -> tuple[list[str], str]:
    """按句末或长度切分流式回复，保留尚不足以朗读的尾部。"""
    chunks: list[str] = []
    remaining = value
    while remaining:
        boundary = -1
        for index, char in enumerate(remaining[:_STREAM_TTS_MAX_CHARS]):
            if char in _STREAM_TTS_BOUNDARIES:
                boundary = index + 1
                break
        if boundary < 0:
            if len(remaining) < _STREAM_TTS_MAX_CHARS and not final:
                break
            boundary = min(len(remaining), _STREAM_TTS_MAX_CHARS)
        chunks.append(remaining[:boundary])
        remaining = remaining[boundary:]
    return chunks, remaining


class _StreamingSpeech:
    """把大脑增量文本按序送入单一 TTS 队列，避免重叠和重复朗读。"""

    def __init__(self, session_key: str, on_error: Callable[[str, str], None] | None = None) -> None:
        self.session_key = session_key
        self._on_error = on_error
        self._queue: queue.Queue[tuple[str, str | None] | None] = queue.Queue(maxsize=256)
        self._lock = threading.RLock()
        self._states: dict[str, dict[str, Any]] = {}
        self._cancelled: set[str] = set()
        self._worker = threading.Thread(
            target=self._run,
            daemon=True,
            name="say-pilot-hub-voice-stream-tts",
        )
        self._worker.start()

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                turn_id, spoken = item
                if spoken is None:
                    with self._lock:
                        self._cancelled.discard(turn_id)
                    continue
                with self._lock:
                    if turn_id in self._cancelled:
                        continue
                try:
                    spoken_ok = speak(spoken, session_key=self.session_key)
                except Exception as exc:  # noqa: BLE001 - TTS 线程必须报告异常而不是静默退出
                    if self._on_error:
                        self._on_error(str(exc) or type(exc).__name__, "语音朗读线程发生异常")
                    continue
                if not spoken_ok:
                    message = str(getattr(tts_module, "last_error", "") or "")
                    hint = str(getattr(tts_module, "last_error_hint", "") or "")
                    if message and self._on_error:
                        self._on_error(message, hint)
            finally:
                self._queue.task_done()

    def _enqueue(self, turn_id: str, chunks: list[str]) -> None:
        for chunk in chunks:
            spoken = speech_text(chunk)
            if spoken:
                try:
                    self._queue.put_nowait((turn_id, spoken))
                except queue.Full:
                    if self._on_error:
                        self._on_error("流式语音队列已满", "已跳过部分排队语音")

    def feed(self, turn_id: str, text: str) -> None:
        if not text:
            return
        with self._lock:
            state = self._states.setdefault(turn_id, {"buffer": "", "spoken": "", "finished": False})
            if state["finished"]:
                return
            state["buffer"] += text
            chunks, state["buffer"] = _speech_chunks(state["buffer"])
            state["spoken"] += "".join(chunks)
            self._enqueue(turn_id, chunks)

    def finish(self, turn_id: str, answer: str) -> None:
        with self._lock:
            state = self._states.setdefault(turn_id, {"buffer": "", "spoken": "", "finished": False})
            if state["finished"]:
                return
            spoken = str(state["spoken"])
            if answer:
                if spoken and answer.startswith(spoken):
                    state["buffer"] = answer[len(spoken):]
                elif not spoken:
                    state["buffer"] = answer
                elif state["buffer"] and answer.endswith(state["buffer"]):
                    pass
                elif answer != spoken:
                    state["buffer"] = ""
            chunks, state["buffer"] = _speech_chunks(state["buffer"], final=True)
            state["spoken"] += "".join(chunks)
            state["finished"] = True
            self._enqueue(turn_id, chunks)
            self._states.pop(turn_id, None)

    def cancel(self, turn_id: str) -> None:
        if not turn_id:
            return
        with self._lock:
            self._states.pop(turn_id, None)
            self._cancelled.add(turn_id)
            try:
                self._queue.put_nowait((turn_id, None))
            except queue.Full:
                pass
        try:
            echo.interrupt(self.session_key)
        except OSError:
            pass

    def close(self, timeout: float = 1.0) -> None:
        with self._lock:
            self._states.clear()
            self._cancelled.clear()
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                while True:
                    try:
                        self._queue.get_nowait()
                    except queue.Empty:
                        break
                    else:
                        self._queue.task_done()
                self._queue.put_nowait(None)
        try:
            echo.interrupt(self.session_key)
        except OSError:
            pass
        self._worker.join(timeout=max(0.0, timeout))

    def wait_idle(self, timeout: float | None = None) -> None:
        deadline = None if timeout is None else time.monotonic() + timeout
        while self._queue.unfinished_tasks:
            if deadline is not None and time.monotonic() >= deadline:
                return
            time.sleep(0.01)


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
        self._stream_speech = _StreamingSpeech(session_key, self._on_tts_error) if speak_reply else None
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
            turn_ids = list(self._brain_turn_ids)
            self._brain_turn_ids.clear()
        if self._stream_speech:
            for turn_id in turn_ids:
                self._stream_speech.cancel(turn_id)

    def close(self) -> None:
        self.stop()
        remove_listener = getattr(self.hub, "remove_listener", None)
        if callable(remove_listener):
            remove_listener(self._on_hub_event)
        if self._stream_speech:
            self._stream_speech.close()

    def wait(self, timeout: float | None = None) -> None:
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
        if self._stream_speech:
            self._stream_speech.wait_idle(timeout=timeout)

    def _emit(self, event: dict[str, Any]) -> None:
        if self.on_event is not None:
            self.on_event(event)

    def _on_tts_error(self, message: str, hint: str) -> None:
        self._emit({
            "type": "error",
            "error": "TTS_FAILED",
            "message": message,
            "hint": hint,
        })

    def _on_hub_event(self, event: dict[str, Any]) -> None:
        kind = str(event.get("type") or "")
        if kind not in {
            "brain.turn.started",
            "brain.text.delta",
            "brain.activity",
            "brain.turn.completed",
            "brain.stopped",
        }:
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
            if self._stream_speech and turn_id:
                self._stream_speech.feed(turn_id, str(event.get("text") or ""))
            if self.forward_brain_events:
                self._emit({"type": "brain.text.delta", "turn_id": turn_id, "text": event.get("text", "")})
            return
        if kind == "brain.activity":
            if self.forward_brain_events:
                forwarded = dict(event)
                forwarded["turn_id"] = turn_id
                self._emit(forwarded)
            return
        if kind == "brain.stopped":
            if self._stream_speech and turn_id:
                self._stream_speech.cancel(turn_id)
            if self.forward_brain_events:
                self._emit({"type": "brain.stopped", "turn_id": turn_id})
            return
        self._brain_turn_ids.discard(turn_id)
        if event.get("ok"):
            answer = str(event.get("answer") or "")
            if self._stream_speech and turn_id:
                self._stream_speech.finish(turn_id, answer)
            self._emit({"type": "answer", "text": answer, "elapsed_ms": 0})
            if self.speak_reply and not self._stream_speech:
                spoken = speech_text(answer)
                if spoken:
                    threading.Thread(
                        target=speak,
                        args=(spoken,),
                        kwargs={"session_key": self.session_key},
                        daemon=True,
                        name="say-pilot-hub-voice-tts",
                    ).start()
        elif str(event.get("error") or "") == "已停止当前大脑轮次":
            if self._stream_speech and turn_id:
                self._stream_speech.cancel(turn_id)
        else:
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
                answer = _call_hub_ask(
                    self.hub,
                    text,
                    source=self.source,
                    client_id=self._brain_client_id,
                )
                if stop_event.is_set():
                    break
                if answer.get("queued") and answer.get("turn_id"):
                    self._brain_turn_ids.add(str(answer.get("turn_id")))
                    continue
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
