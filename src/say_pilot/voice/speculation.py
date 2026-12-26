"""partial transcript 的只读规划预览。

预览不拥有工具，也不会调用执行器。最终完整转写到达后，调用方必须重新运行
正式 Agent；预览只用于减少模型等待时间。
"""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
import os
import threading
import time
from typing import Any, Callable, Mapping

from ..agent.llm import LLMConfig, OpenAICompatibleClient


@dataclass(frozen=True)
class PlanPreview:
    transcript: str
    generation: int
    sequence: int
    text: str
    stale: bool
    created_at: float


@dataclass
class _PendingPreview:
    transcript: str
    generation: int
    sequence: int
    future: Future[str]


class ReadOnlyPlanningModel:
    """只生成可取消的文字预览，不向模型提供任何工具。"""

    def __init__(self, client: Any) -> None:
        self._client = client

    def __call__(self, transcript: str, cancelled: Callable[[], bool]) -> str:
        if cancelled():
            return ""
        message = self._client.chat(
            [
                {
                    "role": "system",
                    "content": (
                        "你只负责把尚未说完的语音指令整理成简短、只读的预备计划。"
                        "不要声称已经执行，不要请求或生成工具调用；只输出给用户看的计划文字。"
                    ),
                },
                {"role": "user", "content": transcript[:4000]},
            ],
            tools=None,
            temperature=0.1,
            cancelled=cancelled,
        )
        if cancelled() or message.get("tool_calls"):
            return ""
        return str(message.get("content") or "").strip()[:1200]


class PartialPlanner:
    """串行取消旧预览；模型回调只接收文本并返回计划文本。"""

    def __init__(self, planner: Callable[[str, Callable[[], bool]], str] | None = None) -> None:
        self._planner = planner
        self._state_lock = threading.Lock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="say-pilot-partial")
        self._pending: _PendingPreview | None = None
        self._generation = 0
        self._sequence = 0
        self._transcript = ""
        self._closed = False

    @property
    def configured(self) -> bool:
        return self._planner is not None

    def update(self, transcript: str, generation: int) -> int:
        """提交新的 partial；新文本或 generation 变化会立即取消旧任务。"""
        text = str(transcript or "").strip()
        with self._state_lock:
            if self._closed:
                return 0
            current = self._pending
            if (current is not None and current.generation == int(generation)
                    and current.transcript == text):
                return current.sequence
            if current is not None:
                current.future.cancel()
            self._pending = None
            self._sequence += 1
            self._generation = int(generation)
            self._transcript = text
            sequence = self._sequence
            if not text or self._planner is None:
                return sequence
            planner = self._planner

            def run() -> str:
                if self._is_cancelled(sequence, generation):
                    return ""
                return planner(text, lambda: self._is_cancelled(sequence, generation))

            future = self._executor.submit(run)
            self._pending = _PendingPreview(text, int(generation), sequence, future)
            return sequence

    def _is_cancelled(self, sequence: int, generation: int) -> bool:
        with self._state_lock:
            current = self._pending
            return (
                self._closed or current is None or sequence != current.sequence
                or generation != current.generation or sequence != self._sequence
                or generation != self._generation
            )

    def preview(self) -> PlanPreview | None:
        with self._state_lock:
            pending = self._pending
            if (pending is None or not pending.future.done()
                    or pending.future.cancelled() or self._closed):
                return None
        try:
            text = pending.future.result()
        except Exception:  # noqa: BLE001 - 预览失败不能影响正式转写
            return None
        text = str(text or "").strip()
        if not text:
            return None
        with self._state_lock:
            if self._closed or self._pending is not pending:
                return None
            return PlanPreview(
                pending.transcript, pending.generation, pending.sequence,
                text, False, time.time(),
            )

    def cancel(self) -> None:
        with self._state_lock:
            pending = self._pending
            self._pending = None
            if pending is not None:
                pending.future.cancel()

    def close(self) -> None:
        with self._state_lock:
            self._closed = True
            pending = self._pending
            self._pending = None
            if pending is not None:
                pending.future.cancel()
        self._executor.shutdown(wait=False, cancel_futures=True)


def partial_planner_from_env(environ: Mapping[str, str] | None = None) -> PartialPlanner:
    """只有显式配置独立 planner 模型时才启用网络请求。"""
    env = os.environ if environ is None else environ
    base_url = env.get("SAY_PILOT_PARTIAL_PLANNER_BASE_URL", "").strip()
    model = env.get("SAY_PILOT_PARTIAL_PLANNER_MODEL", "").strip()
    if not base_url or not model:
        return PartialPlanner()
    try:
        timeout = float(env.get("SAY_PILOT_PARTIAL_PLANNER_TIMEOUT_S", "15") or 15)
    except ValueError:
        timeout = 15.0
    config = LLMConfig(
        base_url=base_url.rstrip("/"), model=model,
        api_key=env.get("SAY_PILOT_PARTIAL_PLANNER_API_KEY", "").strip(),
        timeout_s=max(0.1, min(timeout, 60.0)), vision=False,
    )
    if not config.configured():
        return PartialPlanner()
    return PartialPlanner(ReadOnlyPlanningModel(OpenAICompatibleClient(config)))


__all__ = [
    "PartialPlanner", "PlanPreview", "ReadOnlyPlanningModel",
    "partial_planner_from_env",
]
