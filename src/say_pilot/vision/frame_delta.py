"""纯 Python 的 tile frame delta 与图片预算基础。

该模块只保存固定网格的亮度摘要，不改变截图的坐标几何，也不把图像内容写入
日志。真正的截图或 OCR 后端可以把摘要作为视觉兜底路径的传输预算层。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
import hashlib
import json
import math
import time
import uuid
from typing import Sequence


class FrameDeltaError(ValueError):
    """输入帧尺寸或像素格式不合法。"""


@dataclass(frozen=True)
class TileSummary:
    x: int
    y: int
    width: int
    height: int
    digest: str
    mean: int

    def to_dict(self) -> dict[str, int | str]:
        return {
            "x": self.x,
            "y": self.y,
            "width": self.width,
            "height": self.height,
            "digest": self.digest,
            "mean": self.mean,
        }


@dataclass(frozen=True)
class FrameDeltaResult:
    mode: str
    frame_id: str
    base_id: str | None
    scope: str
    width: int
    height: int
    tile_size: int
    tiles: tuple[TileSummary, ...] = ()
    changed_tiles: tuple[TileSummary, ...] = ()
    reason: str = ""
    stored: bool = True

    def to_dict(self) -> dict:
        out = {
            "mode": self.mode,
            "frame_id": self.frame_id,
            "scope": self.scope,
            "width": self.width,
            "height": self.height,
            "tile_size": self.tile_size,
            "stored": self.stored,
        }
        if self.base_id is not None:
            out["base_id"] = self.base_id
        if self.mode == "base":
            out["tiles"] = [tile.to_dict() for tile in self.tiles]
        else:
            out["changed_tiles"] = [tile.to_dict() for tile in self.changed_tiles]
        if self.reason:
            out["reason"] = self.reason
        return out


@dataclass(frozen=True)
class _Frame:
    frame_id: str
    scope: str
    width: int
    height: int
    tile_size: int
    tiles: tuple[TileSummary, ...]
    created_at: float
    metadata_bytes: int


class FrameDeltaCache:
    """维护一个有 TTL、帧数和字节预算的增量帧缓存。"""

    def __init__(
        self,
        scope: str,
        *,
        tile_size: int = 32,
        ttl_seconds: float = 5.0,
        max_frames: int = 8,
        byte_budget: int = 256_000,
        max_delta_ratio: float = 0.5,
        clock=time.monotonic,
    ) -> None:
        self.scope = str(scope)
        self.tile_size = max(1, int(tile_size))
        self.ttl_seconds = max(0.01, float(ttl_seconds))
        self.max_frames = max(1, int(max_frames))
        self.byte_budget = max(1, int(byte_budget))
        self.max_delta_ratio = min(1.0, max(0.0, float(max_delta_ratio)))
        self._clock = clock
        self._frames: deque[_Frame] = deque(maxlen=self.max_frames)
        self._latest: _Frame | None = None
        self._bytes = 0

    @staticmethod
    def _normalize_pixels(
        frame: bytes | bytearray | memoryview | Sequence[int],
        width: int,
        height: int,
    ) -> list[int]:
        expected = width * height
        raw = list(frame)
        if len(raw) == expected:
            return [max(0, min(255, int(value))) for value in raw]
        if len(raw) not in (expected * 3, expected * 4):
            raise FrameDeltaError(
                f"像素数量 {len(raw)} 与尺寸 {width}x{height} 不匹配"
            )
        channels = len(raw) // expected
        return [
            max(
                0,
                min(
                    255,
                    round(
                        0.299 * int(raw[index * channels])
                        + 0.587 * int(raw[index * channels + 1])
                        + 0.114 * int(raw[index * channels + 2])
                    ),
                ),
            )
            for index in range(expected)
        ]

    def _summarize(
        self,
        frame: bytes | bytearray | memoryview | Sequence[int],
        width: int,
        height: int,
    ) -> tuple[TileSummary, ...]:
        width = int(width)
        height = int(height)
        if width <= 0 or height <= 0:
            raise FrameDeltaError("帧尺寸必须为正数")
        pixels = self._normalize_pixels(frame, width, height)
        columns = math.ceil(width / self.tile_size)
        rows = math.ceil(height / self.tile_size)
        summaries: list[TileSummary] = []
        for row in range(rows):
            top = row * self.tile_size
            tile_height = min(self.tile_size, height - top)
            for column in range(columns):
                left = column * self.tile_size
                tile_width = min(self.tile_size, width - left)
                values = bytearray()
                for y in range(top, top + tile_height):
                    start = y * width + left
                    values.extend(pixels[start : start + tile_width])
                summaries.append(
                    TileSummary(
                        x=left,
                        y=top,
                        width=tile_width,
                        height=tile_height,
                        digest=hashlib.sha256(values).hexdigest()[:16],
                        mean=round(sum(values) / max(1, len(values))),
                    )
                )
        return tuple(summaries)

    @staticmethod
    def _metadata_bytes(frame: _Frame) -> int:
        return len(
            json.dumps(
                {
                    "scope": frame.scope,
                    "width": frame.width,
                    "height": frame.height,
                    "tiles": [tile.to_dict() for tile in frame.tiles],
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        )

    def _purge(self, now: float) -> None:
        while self._frames and now - self._frames[0].created_at > self.ttl_seconds:
            self._frames.popleft()
        self._bytes = sum(frame.metadata_bytes for frame in self._frames)
        if self._latest not in self._frames:
            self._latest = self._frames[-1] if self._frames else None

    def clear(self) -> None:
        self._frames.clear()
        self._latest = None
        self._bytes = 0

    def _store(self, frame: _Frame) -> bool:
        if frame.metadata_bytes > self.byte_budget:
            self.clear()
            return False
        if len(self._frames) >= self.max_frames:
            removed = self._frames.popleft()
            self._bytes -= removed.metadata_bytes
        self._frames.append(frame)
        self._latest = frame
        self._bytes += frame.metadata_bytes
        while self._frames and self._bytes > self.byte_budget:
            removed = self._frames.popleft()
            self._bytes -= removed.metadata_bytes
        if self._latest not in self._frames:
            self._latest = None
        return self._latest is frame

    def capture(
        self,
        frame: bytes | bytearray | memoryview | Sequence[int],
        width: int,
        height: int,
        *,
        scope: str | None = None,
        now: float | None = None,
    ) -> FrameDeltaResult:
        current_scope = self.scope if scope is None else str(scope)
        timestamp = self._clock() if now is None else float(now)
        self._purge(timestamp)
        tiles = self._summarize(frame, width, height)
        frame_id = uuid.uuid4().hex
        previous = self._latest
        reason = ""
        mode = "base"
        changed = tiles
        base_id = None
        if previous is None:
            reason = "base_missing"
        elif previous.scope != current_scope:
            reason = "scope_changed"
        elif previous.width != int(width) or previous.height != int(height):
            reason = "dimensions_changed"
        elif len(previous.tiles) != len(tiles):
            reason = "delta_invalid"
        else:
            changed = tuple(
                current
                for old, current in zip(previous.tiles, tiles)
                if old.digest != current.digest
            )
            ratio = len(changed) / max(1, len(tiles))
            if ratio > self.max_delta_ratio:
                reason = "change_ratio"
            else:
                mode = "delta"
                base_id = previous.frame_id
        candidate = _Frame(
            frame_id=frame_id,
            scope=current_scope,
            width=int(width),
            height=int(height),
            tile_size=self.tile_size,
            tiles=tiles,
            created_at=timestamp,
            metadata_bytes=0,
        )
        candidate = replace(candidate, metadata_bytes=self._metadata_bytes(candidate))
        stored = self._store(candidate)
        if not stored:
            # 预算淘汰可能同时清掉旧 base。不能返回引用已不存在的 delta。
            mode = "base"
            base_id = None
            changed = tiles
            reason = reason or "budget_exceeded"
        return FrameDeltaResult(
            mode=mode,
            frame_id=frame_id,
            base_id=base_id,
            scope=current_scope,
            width=int(width),
            height=int(height),
            tile_size=self.tile_size,
            tiles=tiles if mode == "base" else (),
            changed_tiles=changed if mode == "delta" else (),
            reason=reason,
            stored=stored,
        )


__all__ = [
    "FrameDeltaCache",
    "FrameDeltaError",
    "FrameDeltaResult",
    "TileSummary",
]
