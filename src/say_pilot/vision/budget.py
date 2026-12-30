"""截图证据预算。

预算只影响历史证据，不改变当前截图几何。淘汰或删除旧图时同步移除对应
evidence，避免调用方继续引用一个看似存在但文件已不存在的 capture。
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
import time
from typing import Callable


@dataclass
class _Shot:
    capture_id: str
    path: Path
    size_bytes: int
    created_at: float


class ScreenshotBudget:
    """按数量、字节和 TTL 淘汰截图；始终保留刚加入的一张用于当前请求。"""

    def __init__(
        self,
        *,
        max_items: int = 32,
        max_bytes: int = 64 * 1024 * 1024,
        ttl_seconds: float = 600.0,
        clock: Callable[[], float] = time.monotonic,
        unlink: Callable[[Path], None] | None = None,
    ) -> None:
        self.max_items = max(1, int(max_items))
        self.max_bytes = max(1, int(max_bytes))
        self.ttl_seconds = max(0.01, float(ttl_seconds))
        self._clock = clock
        self._unlink = unlink or self._safe_unlink
        self._shots: OrderedDict[str, _Shot] = OrderedDict()
        self._bytes = 0

    @staticmethod
    def _safe_unlink(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    def add(self, capture_id: str, path: str | Path) -> list[str]:
        target = Path(path)
        try:
            size = target.stat().st_size
        except OSError:
            size = 0
        item = _Shot(capture_id, target, size, self._clock())
        removed: list[str] = []
        old = self._shots.pop(capture_id, None)
        if old is not None:
            self._bytes -= old.size_bytes
            if old.path != target:
                self._unlink(old.path)
        self._shots[capture_id] = item
        self._bytes += item.size_bytes
        now = item.created_at
        for key, shot in list(self._shots.items()):
            if key == capture_id:
                continue
            if (now - shot.created_at > self.ttl_seconds
                    or len(self._shots) > self.max_items
                    or self._bytes > self.max_bytes):
                self._drop(key, removed)
        return removed

    def prune(self) -> list[str]:
        """清理已到 TTL 的截图；调用方据此同步失效任务证据。"""
        removed: list[str] = []
        now = self._clock()
        for key, shot in list(self._shots.items()):
            if now - shot.created_at > self.ttl_seconds:
                self._drop(key, removed)
        return removed

    def _drop(self, capture_id: str, removed: list[str]) -> None:
        shot = self._shots.pop(capture_id)
        self._bytes -= shot.size_bytes
        self._unlink(shot.path)
        removed.append(capture_id)

    def remove(self, capture_id: str) -> bool:
        if capture_id not in self._shots:
            return False
        self._drop(capture_id, [])
        return True

    def snapshot(self) -> dict[str, int | float]:
        return {
            "items": len(self._shots),
            "bytes": self._bytes,
            "max_items": self.max_items,
            "max_bytes": self.max_bytes,
            "ttl_seconds": self.ttl_seconds,
        }


__all__ = ["ScreenshotBudget"]
