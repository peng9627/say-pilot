"""用户接管与前台窗口变化的暂停监控。

平台事件源只负责提供观察值；是否暂停、推进 epoch 和释放恢复信号由
``TaskRuntime`` 决定。合成输入在发送期间通过作用域标记，避免被自己的动作
误判为用户接管。
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import threading
import time
from typing import Any, Callable, Iterator

from . import platform as plat
from . import windows as win_mod
from .task_runtime import TaskRuntime


_synthetic_lock = threading.Lock()
_synthetic_count = 0
_synthetic_grace_until = 0.0
_SYNTHETIC_GRACE_SECONDS = 0.5


@contextmanager
def synthetic_input_scope() -> Iterator[None]:
    """标记当前上下文正在投递由 say-pilot 自己产生的输入。"""
    global _synthetic_count, _synthetic_grace_until
    with _synthetic_lock:
        _synthetic_count += 1
    try:
        yield
    finally:
        with _synthetic_lock:
            _synthetic_count = max(0, _synthetic_count - 1)
            if _synthetic_count == 0:
                _synthetic_grace_until = time.monotonic() + _SYNTHETIC_GRACE_SECONDS


def synthetic_input_active() -> bool:
    with _synthetic_lock:
        return _synthetic_count > 0 or time.monotonic() < _synthetic_grace_until


def sample_input_serial() -> int | None:
    """读取不含键值内容的系统输入序号；平台不支持时返回不可用。"""
    if plat.WINDOWS:
        try:
            import ctypes
            from ctypes import wintypes

            class _LastInputInfo(ctypes.Structure):
                _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

            info = _LastInputInfo()
            info.cbSize = ctypes.sizeof(info)
            if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
                return None
            return int(info.dwTime)
        except (AttributeError, OSError):
            return None
    if plat.MACOS:
        try:
            from Quartz import (  # type: ignore[import-not-found]
                CGEventSourceCounterForEventType,
                kCGAnyInputEventType,
                kCGEventSourceStateCombinedSessionState,
            )

            return int(CGEventSourceCounterForEventType(
                kCGEventSourceStateCombinedSessionState, kCGAnyInputEventType,
            ))
        except (ImportError, AttributeError, TypeError):
            return None
    return None


@dataclass(frozen=True)
class _FrontSample:
    window_id: int
    pid: int | None


class InteractionMonitor:
    """轮询输入序号和前台窗口，把外部变化转成暂停信号。"""

    def __init__(
        self,
        runtime: TaskRuntime,
        session: str | None | Callable[[], str | None],
        *,
        input_serial: Callable[[], Any] | None = None,
        frontmost: Callable[[], Any] | None = None,
        synthetic_active: Callable[[], bool] = synthetic_input_active,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.runtime = runtime
        self.session = session
        self._input_serial = input_serial
        self._frontmost = frontmost or self._default_frontmost
        self._synthetic_active = synthetic_active
        self._clock = clock
        self._lock = threading.Lock()
        self._last_input: Any = None
        self._had_input_sample = False
        self._input_held = False
        self._window_held = False
        self._paused_windows: set[int] = set()
        self._paused_pids: set[int] = set()
        self._rebaseline_input = False
        self._last_poll = 0.0

    @staticmethod
    def _default_frontmost() -> Any:
        try:
            return win_mod.frontmost_window()
        except Exception:  # noqa: BLE001 - 探测不可用不能证明窗口已经离开
            return None

    def _sid(self) -> str | None:
        return self.session() if callable(self.session) else self.session

    @staticmethod
    def _front_sample(value: Any) -> _FrontSample | None:
        if value is None:
            return None
        if isinstance(value, int):
            return _FrontSample(value, None)
        window_id = getattr(value, "window_id", None)
        if isinstance(window_id, int):
            pid = getattr(value, "pid", None)
            return _FrontSample(window_id, int(pid) if isinstance(pid, int) else None)
        if isinstance(value, (tuple, list)) and len(value) == 2:
            window_id, pid = value
            return _FrontSample(int(window_id), int(pid) if pid is not None else None)
        return None

    @staticmethod
    def _matches(sample: _FrontSample, windows: set[int], pids: set[int]) -> bool:
        return sample.window_id in windows or (sample.pid is not None and sample.pid in pids)

    def observe(self, *, now: float | None = None) -> dict[str, Any]:
        """采样一次；返回值只包含暂停状态，不读取或记录用户输入内容。"""
        sid = self._sid()
        timestamp = self._clock() if now is None else float(now)
        active = self.runtime.active_task(sid)
        windows = set(self.runtime.active_windows(sid)) if active is not None else set()
        pids = self.runtime.active_window_pids(sid) if windows else set()
        holds = {item["source"] for item in self.runtime.arbiter.snapshot(sid)}

        synthetic = bool(self._synthetic_active())
        serial: Any = None
        serial_available = False
        if self._input_serial is not None and not synthetic:
            try:
                serial = self._input_serial()
                serial_available = serial is not None
            except Exception:  # noqa: BLE001 - 读取失败只表示探测不可用
                serial_available = False

        front: _FrontSample | None = None
        if active is not None and windows or self._window_held:
            try:
                front = self._front_sample(self._frontmost())
            except Exception:  # noqa: BLE001 - 探测不可用不能触发暂停
                front = None

        pause_sources: list[str] = []
        resume_sources: list[str] = []
        with self._lock:
            self._last_poll = timestamp
            self._input_held = "user_input" in holds
            self._window_held = "window_left" in holds
            if "window_left" not in holds:
                self._paused_windows.clear()
                self._paused_pids.clear()

            if synthetic:
                self._rebaseline_input = True
            elif serial_available:
                if self._rebaseline_input:
                    self._last_input = serial
                    self._had_input_sample = True
                    self._rebaseline_input = False
                elif not self._had_input_sample:
                    self._last_input = serial
                    self._had_input_sample = True
                elif serial != self._last_input:
                    if active is not None and not self._input_held:
                        self._input_held = True
                        pause_sources.append("user_input")
                    self._last_input = serial

            if active is not None and windows and front is not None:
                if self._matches(front, windows, pids):
                    if self._window_held:
                        self._window_held = False
                        self._paused_windows.clear()
                        self._paused_pids.clear()
                        resume_sources.append("window_left")
                elif not self._window_held:
                    self._window_held = True
                    self._paused_windows = set(windows)
                    self._paused_pids = set(pids)
                    pause_sources.append("window_left")
            elif active is None and self._window_held and front is not None:
                if self._paused_windows or self._paused_pids:
                    if self._matches(front, self._paused_windows, self._paused_pids):
                        self._window_held = False
                        self._paused_windows.clear()
                        self._paused_pids.clear()
                        resume_sources.append("window_left")

        for source in pause_sources:
            reason = "检测到用户键鼠接管" if source == "user_input" else "任务窗口已离开前台"
            self.runtime.pause(sid, source, reason, invalidate=True)
        for source in resume_sources:
            self.runtime.release_hold(sid, source)
        return self.snapshot()

    def resume(self, source: str = "user_input") -> list[str]:
        """显式用户操作才能解除接管；只允许释放对应来源的 hold。"""
        removed = self.runtime.release_hold(self._sid(), source)
        with self._lock:
            if source == "user_input":
                self._input_held = False
            elif source == "window_left":
                self._window_held = False
                self._paused_windows.clear()
                self._paused_pids.clear()
            return [source] if removed else []

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "user_input_held": self._input_held,
                "window_held": self._window_held,
                "last_poll": self._last_poll,
            }


__all__ = [
    "InteractionMonitor", "sample_input_serial", "synthetic_input_active",
    "synthetic_input_scope",
]
