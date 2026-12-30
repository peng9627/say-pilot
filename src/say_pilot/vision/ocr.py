"""区域 OCR 的可插拔边界。

项目不强制依赖某个识别库。调用方可以注入本地 OCR 引擎；未配置、失败、
低置信度或结果越界时返回 ``available=False``，由调用方回退到语义树或视觉模型。
"""

from __future__ import annotations

import math
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class OCRToken:
    text: str
    x: float
    y: float
    width: float
    height: float
    confidence: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text, "x": self.x, "y": self.y,
            "width": self.width, "height": self.height,
            "confidence": self.confidence,
        }


class OCRBackend(Protocol):
    def recognize(self, image_path: str, region: tuple[int, int, int, int]) -> list[OCRToken]: ...


def recognize_region(
    backend: OCRBackend | None,
    image_path: str,
    *,
    region: tuple[int, int, int, int],
    image_size: tuple[int, int],
    min_confidence: float = 0.6,
) -> dict[str, Any]:
    """识别指定像素区域并保留到全局逻辑坐标的映射。"""
    if backend is None:
        return {"available": False, "reason": "ocr_backend_unconfigured", "tokens": []}
    left, top, width, height = region
    image_width, image_height = image_size
    if (width <= 0 or height <= 0 or left < 0 or top < 0
            or left + width > image_width or top + height > image_height):
        return {"available": False, "reason": "region_out_of_bounds", "tokens": []}
    try:
        raw = backend.recognize(image_path, region)
    except Exception:  # noqa: BLE001 - 可选识别器失败必须可回退
        return {"available": False, "reason": "ocr_backend_error", "tokens": []}
    tokens: list[OCRToken] = []
    for item in raw or []:
        if not isinstance(item, OCRToken) or not item.text.strip():
            continue
        try:
            finite = all(math.isfinite(float(value)) for value in (
                item.x, item.y, item.width, item.height, item.confidence,
            ))
        except (TypeError, ValueError):
            finite = False
        if not finite:
            continue
        if item.confidence < min_confidence:
            continue
        if (item.x < 0 or item.y < 0 or item.width <= 0 or item.height <= 0
                or item.x + item.width > width or item.y + item.height > height):
            continue
        tokens.append(OCRToken(
            text=item.text.strip()[:500], x=item.x, y=item.y,
            width=item.width, height=item.height, confidence=item.confidence,
        ))
    return {
        "available": bool(tokens), "reason": None if tokens else "no_confident_text",
        "region": list(region), "tokens": [token.to_dict() for token in tokens],
        "coordinate_mapping": "region_pixel",
    }


@dataclass
class _OCRState:
    backend: OCRBackend
    width: int
    height: int
    tile_size: int
    tokens: tuple[OCRToken, ...]
    updated_at: float


def _frame_delta_dict(frame_delta: Any) -> dict[str, Any]:
    if frame_delta is None:
        return {}
    if isinstance(frame_delta, dict):
        return frame_delta
    converter = getattr(frame_delta, "to_dict", None)
    return converter() if callable(converter) else {}


def _tile_box(tile: Any) -> tuple[int, int, int, int] | None:
    try:
        if isinstance(tile, dict):
            values = (tile["x"], tile["y"], tile["width"], tile["height"])
        else:
            values = (tile.x, tile.y, tile.width, tile.height)
        x, y, width, height = (int(round(float(value))) for value in values)
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    if width <= 0 or height <= 0:
        return None
    return x, y, width, height


def _overlaps(left: tuple[int, int, int, int], right: tuple[int, int, int, int]) -> bool:
    lx, ly, lw, lh = left
    rx, ry, rw, rh = right
    return lx < rx + rw and rx < lx + lw and ly < ry + rh and ry < ly + lh


def _merge_rectangles(rectangles: list[tuple[int, int, int, int]]) -> list[tuple[int, int, int, int]]:
    merged = list(rectangles)
    changed = True
    while changed:
        changed = False
        output: list[tuple[int, int, int, int]] = []
        while merged:
            current = merged.pop()
            index = 0
            while index < len(merged):
                if _overlaps(current, merged[index]):
                    other = merged.pop(index)
                    x = min(current[0], other[0])
                    y = min(current[1], other[1])
                    right = max(current[0] + current[2], other[0] + other[2])
                    bottom = max(current[1] + current[3], other[1] + other[3])
                    current = (x, y, right - x, bottom - y)
                    changed = True
                    index = 0
                else:
                    index += 1
            output.append(current)
        merged = output
    return sorted(merged, key=lambda rect: (rect[1], rect[0], rect[3], rect[2]))


def merge_changed_regions(
    changed_tiles: list[Any] | tuple[Any, ...],
    *,
    image_size: tuple[int, int],
    tile_size: int,
    padding: int | None = None,
) -> list[tuple[int, int, int, int]]:
    """把相邻变化 tile 合并成少量裁剪区域，并向外留出文字跨界余量。"""
    width, height = (int(image_size[0]), int(image_size[1]))
    size = max(1, int(tile_size))
    boxes: dict[tuple[int, int], tuple[int, int, int, int]] = {}
    for tile in changed_tiles or ():
        box = _tile_box(tile)
        if box is None:
            raise ValueError("invalid_changed_tile")
        x, y, tile_width, tile_height = box
        if (x < 0 or y < 0 or x + tile_width > width or y + tile_height > height):
            raise ValueError("changed_tile_out_of_bounds")
        boxes[(x // size, y // size)] = box
    if not boxes:
        return []

    clusters: list[tuple[int, int, int, int]] = []
    pending = set(boxes)
    while pending:
        start = pending.pop()
        queue = [start]
        left = top = 10**9
        right = bottom = -1
        while queue:
            column, row = queue.pop()
            x, y, tile_width, tile_height = boxes[(column, row)]
            left, top = min(left, x), min(top, y)
            right, bottom = max(right, x + tile_width), max(bottom, y + tile_height)
            for neighbor in ((column - 1, row), (column + 1, row), (column, row - 1), (column, row + 1)):
                if neighbor in pending:
                    pending.remove(neighbor)
                    queue.append(neighbor)
        clusters.append((left, top, right - left, bottom - top))

    pad = max(0, size // 2) if padding is None else max(0, int(padding))
    expanded: list[tuple[int, int, int, int]] = []
    for x, y, region_width, region_height in clusters:
        left = max(0, x - pad)
        top = max(0, y - pad)
        right = min(width, x + region_width + pad)
        bottom = min(height, y + region_height + pad)
        expanded.append((left, top, right - left, bottom - top))
    return _merge_rectangles(expanded)


class IncrementalOCRCache:
    """只在变化区域重新识别文字，并把结果合并回上一帧的图像像素坐标。

    缓存仅存在当前进程内，不保存截图或持久化正文。首帧、大变化、尺寸变化、
    后端变化、裁剪边界可能截断文字时都回退整图识别，避免拼出残缺内容。
    """

    def __init__(
        self,
        *,
        ttl_seconds: float = 30.0,
        max_scopes: int = 8,
        max_regions: int = 8,
        max_incremental_fraction: float = 0.55,
        max_tokens: int = 4000,
        clock=time.monotonic,
    ) -> None:
        self.ttl_seconds = max(0.01, float(ttl_seconds))
        self.max_scopes = max(1, int(max_scopes))
        self.max_regions = max(1, int(max_regions))
        self.max_incremental_fraction = min(1.0, max(0.0, float(max_incremental_fraction)))
        self.max_tokens = max(1, int(max_tokens))
        self._clock = clock
        self._states: OrderedDict[str, _OCRState] = OrderedDict()
        self._calls = 0
        self._last_invalidation: dict[str, Any] | None = None

    def invalidate(self, reason: str = "action") -> None:
        removed = len(self._states)
        self._states.clear()
        self._last_invalidation = {
            "reason": str(reason), "scopes": removed, "at": float(self._clock()), "calls": self._calls,
        }

    def snapshot(self) -> dict[str, Any]:
        now = float(self._clock())
        return {
            "enabled": True,
            "scopes": len(self._states),
            "cached_tokens": sum(len(state.tokens) for state in self._states.values()),
            "active": sum(now - state.updated_at <= self.ttl_seconds for state in self._states.values()),
            "calls": self._calls,
            "last_invalidation": self._last_invalidation,
        }

    @staticmethod
    def _tokens_from_result(result: dict[str, Any], *, offset_x: int, offset_y: int) -> list[OCRToken]:
        converted: list[OCRToken] = []
        for raw in result.get("tokens") or ():
            converted.append(OCRToken(
                text=str(raw["text"]),
                x=offset_x + float(raw["x"]),
                y=offset_y + float(raw["y"]),
                width=float(raw["width"]),
                height=float(raw["height"]),
                confidence=float(raw.get("confidence", 1.0)),
            ))
        return converted

    @staticmethod
    def _result(
        *,
        mode: str,
        tokens: list[OCRToken] | tuple[OCRToken, ...],
        regions: list[tuple[int, int, int, int]],
        ocr_calls: int,
        reused_tokens: int,
        reason: str | None = None,
    ) -> dict[str, Any]:
        ordered = sorted(tokens, key=lambda token: (token.y, token.x, token.text))
        available = bool(ordered)
        return {
            "available": available,
            "reason": reason if reason is not None else (None if available else "no_confident_text"),
            "mode": mode,
            "tokens": [token.to_dict() for token in ordered],
            "regions": [list(region) for region in regions],
            "ocr_calls": ocr_calls,
            "new_tokens": max(0, len(ordered) - reused_tokens),
            "reused_tokens": reused_tokens,
            "coordinate_mapping": "image_pixel",
        }

    def _remember(self, scope: str, state: _OCRState) -> None:
        self._states[scope] = state
        self._states.move_to_end(scope)
        while len(self._states) > self.max_scopes:
            self._states.popitem(last=False)

    def _full(
        self,
        backend: OCRBackend | None,
        image_path: str,
        *,
        scope: str,
        width: int,
        height: int,
        tile_size: int,
        min_confidence: float,
        reason: str | None,
    ) -> dict[str, Any]:
        if backend is None:
            self._states.pop(scope, None)
            return self._result(
                mode="unavailable", tokens=[], regions=[], ocr_calls=0,
                reused_tokens=0, reason="ocr_backend_unconfigured",
            )
        self._calls += 1
        result = recognize_region(
            backend, image_path, region=(0, 0, width, height),
            image_size=(width, height), min_confidence=min_confidence,
        )
        if result.get("reason") in {
            "ocr_backend_unconfigured", "region_out_of_bounds", "ocr_backend_error",
        }:
            self._states.pop(scope, None)
            return self._result(
                mode="unavailable", tokens=[], regions=[], ocr_calls=1,
                reused_tokens=0, reason=str(result.get("reason")),
            )
        tokens = self._tokens_from_result(result, offset_x=0, offset_y=0)
        if len(tokens) > self.max_tokens:
            self._states.pop(scope, None)
            return self._result(
                mode="unavailable", tokens=[], regions=[], ocr_calls=1,
                reused_tokens=0, reason="ocr_token_limit",
            )
        self._remember(scope, _OCRState(
            backend=backend, width=width, height=height, tile_size=tile_size,
            tokens=tuple(tokens), updated_at=float(self._clock()),
        ))
        return self._result(
            mode="full", tokens=tokens, regions=[(0, 0, width, height)],
            ocr_calls=1, reused_tokens=0, reason=reason,
        )

    def update(
        self,
        backend: OCRBackend | None,
        image_path: str,
        *,
        scope: str,
        image_size: tuple[int, int],
        frame_delta: Any,
        min_confidence: float = 0.6,
    ) -> dict[str, Any]:
        width, height = (int(image_size[0]), int(image_size[1]))
        if width <= 0 or height <= 0:
            return self._result(
                mode="unavailable", tokens=[], regions=[], ocr_calls=0,
                reused_tokens=0, reason="invalid_image_size",
            )
        delta = _frame_delta_dict(frame_delta)
        try:
            tile_size = max(1, int(delta.get("tile_size") or 0))
        except (TypeError, ValueError):
            tile_size = 0
        if not delta or tile_size <= 0 or not delta.get("stored", True):
            return self._full(
                backend, image_path, scope=scope, width=width, height=height,
                tile_size=tile_size or 1, min_confidence=min_confidence,
                reason="frame_delta_unavailable" if not delta else str(delta.get("reason") or "frame_delta_unavailable"),
            )

        now = float(self._clock())
        state = self._states.get(scope)
        fallback_reason: str | None = None
        if state is None:
            fallback_reason = str(delta.get("reason") or "base_missing")
        elif state.backend is not backend:
            fallback_reason = "backend_changed"
        elif (state.width, state.height, state.tile_size) != (width, height, tile_size):
            fallback_reason = "geometry_changed"
        elif now - state.updated_at > self.ttl_seconds:
            fallback_reason = "ocr_cache_expired"
        elif delta.get("width") != width or delta.get("height") != height:
            fallback_reason = "delta_dimensions_mismatch"
        elif delta.get("mode") != "delta":
            fallback_reason = str(delta.get("reason") or "frame_delta_not_incremental")

        if fallback_reason is not None or state is None:
            return self._full(
                backend, image_path, scope=scope, width=width, height=height,
                tile_size=tile_size, min_confidence=min_confidence,
                reason=fallback_reason,
            )

        changed = delta.get("changed_tiles") or []
        if not changed:
            self._states.move_to_end(scope)
            return self._result(
                mode="unchanged", tokens=state.tokens, regions=[], ocr_calls=0,
                reused_tokens=len(state.tokens),
            )
        if len(changed) > max(64, self.max_regions * 32):
            return self._full(
                backend, image_path, scope=scope, width=width, height=height,
                tile_size=tile_size, min_confidence=min_confidence,
                reason="change_ratio",
            )
        try:
            regions = merge_changed_regions(
                changed, image_size=(width, height), tile_size=tile_size,
            )
        except ValueError:
            return self._full(
                backend, image_path, scope=scope, width=width, height=height,
                tile_size=tile_size, min_confidence=min_confidence,
                reason="delta_invalid",
            )
        area = sum(region_width * region_height for _, _, region_width, region_height in regions)
        if (not regions or len(regions) > self.max_regions
                or area / max(1, width * height) > self.max_incremental_fraction):
            return self._full(
                backend, image_path, scope=scope, width=width, height=height,
                tile_size=tile_size, min_confidence=min_confidence,
                reason="change_ratio",
            )

        new_tokens: list[OCRToken] = []
        calls = 0
        for left, top, region_width, region_height in regions:
            self._calls += 1
            calls += 1
            result = recognize_region(
                backend, image_path,
                region=(left, top, region_width, region_height),
                image_size=(width, height), min_confidence=min_confidence,
            )
            if result.get("reason") in {
                "ocr_backend_error", "region_out_of_bounds",
            }:
                return self._full(
                    backend, image_path, scope=scope, width=width, height=height,
                    tile_size=tile_size, min_confidence=min_confidence,
                    reason="ocr_backend_error",
                )
            converted = self._tokens_from_result(result, offset_x=left, offset_y=top)
            if len(converted) > max(64, self.max_tokens // max(1, len(regions))):
                return self._full(
                    backend, image_path, scope=scope, width=width, height=height,
                    tile_size=tile_size, min_confidence=min_confidence,
                    reason="ocr_token_anomaly",
                )
            right, bottom = left + region_width, top + region_height
            for token in converted:
                touches_interior_edge = (
                    (left > 0 and token.x <= left + 0.5)
                    or (right < width and token.x + token.width >= right - 0.5)
                    or (top > 0 and token.y <= top + 0.5)
                    or (bottom < height and token.y + token.height >= bottom - 0.5)
                )
                if touches_interior_edge:
                    return self._full(
                        backend, image_path, scope=scope, width=width, height=height,
                        tile_size=tile_size, min_confidence=min_confidence,
                        reason="ocr_boundary",
                    )
            new_tokens.extend(converted)

        kept = [
            token for token in state.tokens
            if not any(_overlaps(
                (int(math.floor(token.x)), int(math.floor(token.y)),
                 max(1, int(math.ceil(token.width))), max(1, int(math.ceil(token.height)))),
                region,
            ) for region in regions)
        ]
        merged_tokens = kept + new_tokens
        if len(merged_tokens) > self.max_tokens:
            return self._full(
                backend, image_path, scope=scope, width=width, height=height,
                tile_size=tile_size, min_confidence=min_confidence,
                reason="ocr_token_limit",
            )
        self._remember(scope, _OCRState(
            backend=backend, width=width, height=height, tile_size=tile_size,
            tokens=tuple(merged_tokens), updated_at=float(self._clock()),
        ))
        return self._result(
            mode="incremental", tokens=merged_tokens, regions=regions,
            ocr_calls=calls, reused_tokens=len(kept),
        )


__all__ = [
    "IncrementalOCRCache", "OCRBackend", "OCRToken", "merge_changed_regions",
    "recognize_region",
]
