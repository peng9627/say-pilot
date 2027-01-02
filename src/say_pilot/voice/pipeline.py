"""语音会话：停顿处提前转写，说完若没有新语音就复用那份结果。

这是 freefall ``audio/early.py`` 的核心思路：用户「说完」比「松开按键 / 端点静音
到点」早几百毫秒，这段等待不该再叠加一次转写。说话中途停顿触发一次后台转写；
全双工由采集端把结果绑定到本句，停顿后只有静音才复用。
"""

from __future__ import annotations

from concurrent.futures import CancelledError, Future, ThreadPoolExecutor, TimeoutError
from threading import Event, Lock, Timer
import os

from . import barge_in, echo
from .capture import ContinuousRecorder
from .endpoint import EndpointDetector, EndpointEvent
from .stt import TranscriptionClient, clean_transcript


class VoiceSession:
    def __init__(
        self,
        stt: TranscriptionClient,
        *,
        sample_rate: int = 16000,
        language: str | None = None,
        early: bool = True,
        session_key: str | None = None,
        watchdog_seconds: float | None = None,
    ) -> None:
        self.stt = stt
        self.sample_rate = sample_rate
        self.language = language
        self.early = early
        self.session_key = session_key
        self.watchdog_seconds = self._read_watchdog_seconds(watchdog_seconds)
        self._pool_lock = Lock()
        self._state_lock = Lock()
        self._pool = self._new_pool()
        self._worker_generation = 0
        self._generation = barge_in.generation(session_key) if session_key else 0
        self._early_future: Future[str] | None = None
        self._partial_future: Future[str] | None = None
        self._early: tuple[bytes, Future[str]] | None = None
        self._recorder: ContinuousRecorder | None = None
        self._closed = False
        warm_up = getattr(self.stt, "warm_up", None)
        if callable(warm_up):
            warm_up()

    @staticmethod
    def _read_watchdog_seconds(value: float | None) -> float:
        if value is None:
            raw = os.environ.get("SAY_PILOT_STT_WORKER_TIMEOUT", "8")
            try:
                value = float(raw)
            except (TypeError, ValueError):
                value = 8.0
        return max(0.1, min(float(value), 120.0))

    @staticmethod
    def _new_pool() -> ThreadPoolExecutor:
        return ThreadPoolExecutor(max_workers=1, thread_name_prefix="say-pilot-stt")

    @staticmethod
    def _pcm_token(pcm: bytes) -> tuple[int, int]:
        return len(pcm), hash(pcm)

    def _current_generation(self) -> int:
        current = barge_in.generation(self.session_key) if self.session_key else self._generation
        if current != self._generation:
            self._generation = current
            self._invalidate_jobs()
        return current

    def _invalidate_jobs(self) -> None:
        with self._state_lock:
            early = self._early_future
            partial = self._partial_future
            self._early_future = None
            self._partial_future = None
            self._early = None
        for future in (early, partial):
            if future is not None:
                future.cancel()

    def invalidate_generation(self) -> int:
        """丢弃当前会话的转写结果，供暂停或本地重置路径使用。"""
        self._generation += 1
        self._invalidate_jobs()
        return self._generation

    def _submit(self, pcm: bytes, generation: int, purpose: str) -> Future[str] | None:
        if self._closed or not pcm or generation != self._current_generation():
            return None
        with self._pool_lock:
            pool = self._pool
            worker_generation = self._worker_generation
            try:
                future = pool.submit(
                    self.stt.transcribe, pcm, self.sample_rate, self.language
                )
            except RuntimeError:
                return None
        future._say_pilot_generation = generation
        future._say_pilot_worker_generation = worker_generation
        future._say_pilot_purpose = purpose
        future._say_pilot_pcm_token = self._pcm_token(pcm)
        future._say_pilot_pcm_prefix = pcm
        timer = Timer(
            self.watchdog_seconds,
            self._watch_future,
            args=(future, worker_generation),
        )
        timer.daemon = True

        def finish(_future: Future[str]) -> None:
            timer.cancel()
            with self._state_lock:
                if self._early_future is _future:
                    self._early_future = None
                if self._partial_future is _future:
                    self._partial_future = None

        future.add_done_callback(finish)
        timer.start()
        return future

    def _watch_future(self, future: Future[str], worker_generation: int) -> None:
        if future.done():
            return
        with self._pool_lock:
            if self._closed or future.done() or worker_generation != self._worker_generation:
                return
            old_pool = self._pool
            self._worker_generation += 1
            self._pool = self._new_pool()
        # 先切换 worker，再取消排队任务。取消回调会同步执行，不能持锁调用。
        future.cancel()
        with self._state_lock:
            if self._early_future is future:
                self._early_future = None
            if self._partial_future is future:
                self._partial_future = None
        old_pool.shutdown(wait=False, cancel_futures=True)

    def _valid_future(self, future: Future[str], pcm: bytes, generation: int) -> bool:
        prefix = getattr(future, "_say_pilot_pcm_prefix", b"")
        pcm_matches = self._pcm_token(pcm) == getattr(
            future, "_say_pilot_pcm_token", None
        ) or (bool(prefix) and pcm.startswith(prefix))
        return (
            not self._closed
            and generation == self._current_generation()
            and getattr(future, "_say_pilot_generation", None) == generation
            and getattr(future, "_say_pilot_worker_generation", None) == self._worker_generation
            and pcm_matches
        )

    def _wait_future(self, future: Future[str]) -> str:
        try:
            return future.result(timeout=self.watchdog_seconds)
        except TimeoutError:
            self._watch_future(
                future, getattr(future, "_say_pilot_worker_generation", self._worker_generation)
            )
            raise
        except CancelledError:
            raise

    def new_detector(self, *, max_ms: int = 15000) -> EndpointDetector:
        self._current_generation()
        self._early = None
        return EndpointDetector(self.sample_rate, max_ms=max_ms, on_end=self._finish_recording)

    def next_recording(
        self, *, max_seconds: float, device: int | str | None, stop_event: Event,
    ) -> tuple[bytes, str] | None:
        """普通录音回退时复用输入流，直到当前连续监听会话关闭。"""
        if self._recorder is None:
            self._recorder = ContinuousRecorder(
                max_ms=int(max_seconds * 1000), sample_rate=self.sample_rate,
                device=device, stop_event=stop_event, should_pause=echo.is_speaking,
            )
        return self._recorder.next_utterance()

    def _finish_recording(self, event: EndpointEvent) -> None:
        # 同步录音返回完整音频。仅在停顿后没有续说时，把缓存绑定到含尾部静音的本句。
        cached = self._early
        self._early = None
        if cached and event.reuse_pause and event.pcm and event.pcm.startswith(cached[0]):
            self._early = (event.pcm, cached[1])

    def prepare(self, pcm: bytes, generation: int | None = None) -> Future[str] | None:
        if not self.early or not pcm:
            return None
        current = self._current_generation()
        generation = current if generation is None else generation
        if generation != current:
            return None
        # 串行识别器上一个提前任务未结束时不再排队，避免最终一句等一串过期结果。
        with self._state_lock:
            if self._early_future is not None and not self._early_future.done():
                return None
        future = self._submit(pcm, generation, "early")
        if future is not None:
            with self._state_lock:
                self._early_future = future
        return future

    def prepare_partial(self, pcm: bytes, generation: int | None = None) -> Future[str] | None:
        """异步产生可取消的停顿中转写，不得直接作为最终动作输入。"""
        if not pcm:
            return None
        current = self._current_generation()
        generation = current if generation is None else generation
        if generation != current:
            return None
        with self._state_lock:
            previous = self._partial_future
        # 排队中的 Future 被取消时会同步运行 finish，后者也要拿 _state_lock。
        if previous is not None and not previous.done():
            previous.cancel()
        future = self._submit(pcm, generation, "partial")
        if future is not None:
            with self._state_lock:
                self._partial_future = future
        return future

    def on_pause(self, pcm: bytes, generation: int | None = None) -> None:
        """单次同步录音沿用本地缓存，严格比对完整音频。"""
        if self._early is not None:
            self._early[1].cancel()
        future = self.prepare(pcm, generation=generation)
        self._early = (pcm, future) if future is not None else None

    def transcribe(self, pcm: bytes, *, early: Future[str] | None = None) -> str:
        current = self._current_generation()
        cached = self._early
        self._early = None
        if early is None and cached is not None and cached[0] == pcm:
            early = cached[1]
        if early is not None:
            future_generation = getattr(early, "_say_pilot_generation", current)
            if future_generation != current:
                return ""
            if self._valid_future(early, pcm, current):
                try:
                    # 句子已经进入 STT 后，即使随后出现插话，也保留这句的
                    # 完整结果。调用方仍需用自己的 generation 闸门决定是否执行动作。
                    return clean_transcript(self._wait_future(early))
                except CancelledError:
                    if current != self._current_generation():
                        return ""
                except TimeoutError:
                    # watchdog 已废弃旧 worker，下面用新 worker 重试完整转写。
                    pass
                except Exception:  # noqa: BLE001 - 提前转写失败要回退到完整转写
                    if current != self._current_generation():
                        return ""
        for _ in range(2):
            future = self._submit(pcm, current, "final")
            if future is None:
                return ""
            try:
                return clean_transcript(self._wait_future(future))
            except (CancelledError, TimeoutError):
                # 停顿预览卡住时，watchdog 会连带取消尚未开始的整句。
                # 仅将未执行过的整句转交新 worker 一次，_submit 会复查会话代号。
                if (not future.cancelled()
                        or future._say_pilot_worker_generation == self._worker_generation):
                    break
        return ""

    def close(self) -> None:
        self._closed = True
        if self._recorder is not None:
            self._recorder.stop()
        self._invalidate_jobs()
        with self._pool_lock:
            pool = self._pool
        pool.shutdown(wait=False, cancel_futures=True)


def dispatch_transcript(cu, text: str, *, allow_risky: bool = False) -> dict:
    """把一句话交给本地快命令；未命中时标记 ``needs_model`` 让调用方交给模型。"""
    from ..types import SayPilotError

    text = clean_transcript(text)
    if not text:
        return {"transcript": text, "matched": False, "needs_model": False, "ok": False,
                "hint": "没有识别到语音内容"}
    try:
        out = cu.quick(text, allow_risky=allow_risky)
    except SayPilotError as e:
        return {"transcript": text, "matched": True, "ok": False, "error": str(e.code),
                "message": e.message, "hint": e.hint}
    result = dict(out)
    result["transcript"] = text
    if not out.get("matched"):
        result["needs_model"] = True
    return result


def process_pcm(
    cu,
    session: VoiceSession,
    pcm: bytes,
    *,
    reason: str = "silence",
    execute: bool = True,
    allow_risky: bool = False,
    session_key: str | None = None,
    release_barge_in: bool = True,
    generation: int | None = None,
    stop_event: Event | None = None,
    early=None,
) -> dict:
    """把已经采到的一句话转写并交给本地快命令；全双工与旧录音路径共用。"""
    if stop_event is not None and stop_event.is_set():
        return {"ok": False, "error": "CANCELLED", "cancelled": True}
    version = barge_in.generation(session_key) if generation is None else generation
    if version != barge_in.generation(session_key):
        return {"ok": False, "error": "VOICE_INTERRUPTED", "interrupted": True}
    text = session.transcribe(pcm, early=early) if early is not None else session.transcribe(pcm)
    if stop_event is not None and stop_event.is_set():
        return {"ok": False, "error": "CANCELLED", "cancelled": True}
    if version != barge_in.generation(session_key):
        return {"ok": False, "error": "VOICE_INTERRUPTED", "interrupted": True}
    if text.strip() and release_barge_in:
        if not barge_in.release(session_key, generation=version):
            return {"ok": False, "error": "VOICE_INTERRUPTED", "interrupted": True}
        runtime = getattr(cu, "task_runtime", None)
        release_hold = getattr(runtime, "release_voice_hold", None)
        if callable(release_hold):
            release_hold(session_key, version)
    if not execute:
        return {
            "ok": True,
            "transcript": text,
            "matched": False,
            "needs_model": True,
            "capture_reason": reason,
        }
    with barge_in.task(session_key, expected=version, stop_event=stop_event):
        if barge_in.cancelled():
            return {"ok": False, "error": "VOICE_INTERRUPTED", "interrupted": True}
        out = dispatch_transcript(cu, text, allow_risky=allow_risky)
    out.setdefault("capture_reason", reason)
    return out


def listen_once(
    cu,
    *,
    session: VoiceSession | None = None,
    max_seconds: float = 15.0,
    device: int | str | None = None,
    execute: bool = True,
    allow_risky: bool = False,
    stop_event: Event | None = None,
    continuous: bool = False,
    session_key: str | None = None,
    release_barge_in: bool = True,
) -> dict:
    """录一句话并处理：转写 → 本地快命令（未命中则标记 needs_model）。"""
    from .capture import record_utterance

    own = session is None
    version = barge_in.generation(session_key)
    session = session or VoiceSession(TranscriptionClient())
    try:
        if continuous and stop_event is not None:
            recording = session.next_recording(
                max_seconds=max_seconds, device=device, stop_event=stop_event,
            )
            if stop_event.is_set():
                return {"ok": False, "error": "CANCELLED", "cancelled": True}
            if recording is None:
                return {"ok": False, "error": "NO_SPEECH"}
            pcm, reason = recording
        else:
            detector = session.new_detector(max_ms=int(max_seconds * 1000))
            pcm, reason = record_utterance(
                detector, sample_rate=session.sample_rate, device=device,
                on_pause=session.on_pause, stop_event=stop_event,
                should_pause=echo.is_speaking,
            )
        if reason == "cancelled":
            return {"ok": False, "error": "CANCELLED", "cancelled": True, "reason": reason}
        if reason == "muted":
            return {"ok": False, "error": "MUTED", "muted": True, "reason": reason}
        if not pcm:
            return {"ok": False, "error": "NO_SPEECH", "reason": reason,
                    "hint": "没有听到有效语音；确认麦克风权限与输入设备"}
        return process_pcm(
            cu, session, pcm, reason=reason, execute=execute, allow_risky=allow_risky,
            session_key=session_key, release_barge_in=release_barge_in,
            generation=version, stop_event=stop_event,
        )
    finally:
        if own:
            session.close()


__all__ = ["VoiceSession", "dispatch_transcript", "listen_once", "process_pcm"]
