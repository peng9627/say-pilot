from __future__ import annotations

from say_pilot.vision.ocr import (
    IncrementalOCRCache,
    OCRToken,
    merge_changed_regions,
    recognize_region,
)


class FakeClock:
    def __init__(self, now: float = 100.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeBackend:
    """按请求区域返回区域内的本地坐标 token。"""

    def __init__(self, tokens=None, *, on_region=None) -> None:
        self.tokens = list(tokens or [])
        self.on_region = on_region
        self.calls: list[tuple[str, tuple[int, int, int, int]]] = []

    def recognize(self, image_path: str, region: tuple[int, int, int, int]) -> list[OCRToken]:
        self.calls.append((image_path, region))
        if self.on_region is not None:
            return self.on_region(image_path, region)
        left, top, _, _ = region
        return [
            OCRToken(
                text=token.text, x=token.x - left, y=token.y - top,
                width=token.width, height=token.height,
                confidence=token.confidence,
            )
            for token in self.tokens
            if left <= token.x and top <= token.y
            and token.x + token.width <= left + region[2]
            and token.y + token.height <= top + region[3]
        ]


def delta(width=100, height=100, tile_size=10, changed=(), **extra):
    payload = {
        "mode": "delta", "width": width, "height": height,
        "tile_size": tile_size, "stored": True,
        "changed_tiles": [
            {"x": x, "y": y, "width": w, "height": h}
            for x, y, w, h in changed
        ],
    }
    payload.update(extra)
    return payload


def base(width=100, height=100, tile_size=10):
    return {
        "mode": "base", "width": width, "height": height,
        "tile_size": tile_size, "stored": True, "reason": "base_missing",
    }


def tile(x, y, width=10, height=10):
    return {"x": x, "y": y, "width": width, "height": height}


def token(text, x, y, width=10, height=5, confidence=0.95):
    return OCRToken(text=text, x=x, y=y, width=width, height=height, confidence=confidence)


def test_first_frame_is_full_then_unchanged_reuses_tokens():
    clock = FakeClock()
    cache = IncrementalOCRCache(clock=clock)
    backend = FakeBackend([token("保存", 5, 5), token("取消", 60, 60)])

    first = cache.update(
        backend, "shot.png", scope="win", image_size=(100, 100), frame_delta=base(),
    )
    assert first["mode"] == "full"
    assert first["ocr_calls"] == 1
    assert [item["text"] for item in first["tokens"]] == ["保存", "取消"]

    second = cache.update(
        backend, "shot.png", scope="win", image_size=(100, 100),
        frame_delta=delta(changed=()),
    )
    assert second["mode"] == "unchanged"
    assert second["ocr_calls"] == 0
    assert second["reused_tokens"] == 2
    assert [item["text"] for item in second["tokens"]] == ["保存", "取消"]
    assert len(backend.calls) == 1


def test_incremental_delta_replaces_tokens_inside_changed_region():
    clock = FakeClock()
    cache = IncrementalOCRCache(clock=clock)
    backend = FakeBackend(
        [token("保存", 5, 5), token("旧文本", 40, 40)],
        on_region=None,
    )

    cache.update(backend, "shot.png", scope="win", image_size=(100, 100), frame_delta=base())

    def on_region(image_path, region):
        assert region == (35, 35, 20, 20)
        return [token("新文本", 5, 5)]

    backend.on_region = on_region
    result = cache.update(
        backend, "shot.png", scope="win", image_size=(100, 100),
        frame_delta=delta(changed=[(40, 40, 10, 10)]),
    )

    assert result["mode"] == "incremental"
    assert result["ocr_calls"] == 1
    assert result["regions"] == [[35, 35, 20, 20]]
    assert [item["text"] for item in result["tokens"]] == ["保存", "新文本"]
    assert result["reused_tokens"] == 1
    assert result["new_tokens"] == 1
    assert result["tokens"][1]["x"] == 40
    assert result["tokens"][1]["y"] == 40


def test_geometry_change_and_ttl_expiry_fall_back_to_full():
    clock = FakeClock()
    cache = IncrementalOCRCache(ttl_seconds=10.0, clock=clock)
    backend = FakeBackend([token("保存", 5, 5)])
    cache.update(backend, "shot.png", scope="win", image_size=(100, 100), frame_delta=base())

    resized = cache.update(
        backend, "shot.png", scope="win", image_size=(120, 100),
        frame_delta=delta(width=120, changed=[(40, 40, 10, 10)]),
    )
    assert resized["mode"] == "full"
    assert resized["reason"] == "geometry_changed"

    clock.advance(11.0)
    expired = cache.update(
        backend, "shot.png", scope="win", image_size=(120, 100),
        frame_delta=delta(width=120, changed=[(40, 40, 10, 10)]),
    )
    assert expired["mode"] == "full"
    assert expired["reason"] == "ocr_cache_expired"


def test_backend_change_falls_back_to_full():
    cache = IncrementalOCRCache(clock=FakeClock())
    first_backend = FakeBackend([token("保存", 5, 5)])
    second_backend = FakeBackend([token("保存", 5, 5)])
    cache.update(first_backend, "shot.png", scope="win", image_size=(100, 100), frame_delta=base())

    result = cache.update(
        second_backend, "shot.png", scope="win", image_size=(100, 100),
        frame_delta=delta(changed=[(40, 40, 10, 10)]),
    )

    assert result["mode"] == "full"
    assert result["reason"] == "backend_changed"
    assert len(second_backend.calls) == 1


def test_boundary_token_falls_back_to_full():
    cache = IncrementalOCRCache(clock=FakeClock())
    backend = FakeBackend([token("保存", 5, 5)])
    cache.update(backend, "shot.png", scope="win", image_size=(100, 100), frame_delta=base())
    full_calls = len(backend.calls)

    backend.on_region = lambda image_path, region: [token("贴边", 0, 0)]
    result = cache.update(
        backend, "shot.png", scope="win", image_size=(100, 100),
        frame_delta=delta(changed=[(40, 40, 10, 10)]),
    )

    assert result["mode"] == "full"
    assert result["reason"] == "ocr_boundary"
    assert len(backend.calls) == full_calls + 2


def test_token_anomaly_falls_back_to_full():
    cache = IncrementalOCRCache(max_tokens=10, clock=FakeClock())
    backend = FakeBackend([token("保存", 5, 5)])
    cache.update(backend, "shot.png", scope="win", image_size=(100, 100), frame_delta=base())

    def on_region(image_path, region):
        if region == (0, 0, 100, 100):
            return [token("保存", 5, 5)]
        return [token(f"t{index}", 0, 0, width=1, height=1) for index in range(65)]

    backend.on_region = on_region
    result = cache.update(
        backend, "shot.png", scope="win", image_size=(100, 100),
        frame_delta=delta(changed=[(40, 40, 10, 10)]),
    )

    assert result["mode"] == "full"
    assert result["reason"] == "ocr_token_anomaly"


def test_backend_failure_and_unconfigured_return_unavailable():
    cache = IncrementalOCRCache(clock=FakeClock())
    missing = cache.update(
        None, "shot.png", scope="win", image_size=(100, 100), frame_delta=None,
    )
    assert missing["mode"] == "unavailable"
    assert missing["reason"] == "ocr_backend_unconfigured"
    assert missing["ocr_calls"] == 0

    class BrokenBackend:
        def recognize(self, image_path, region):
            raise RuntimeError("boom")

    broken = cache.update(
        BrokenBackend(), "shot.png", scope="win", image_size=(100, 100), frame_delta=None,
    )
    assert broken["mode"] == "unavailable"
    assert broken["reason"] == "ocr_backend_error"
    assert broken["tokens"] == []


def test_invalidate_clears_cache_and_next_delta_is_full():
    cache = IncrementalOCRCache(clock=FakeClock())
    backend = FakeBackend([token("保存", 5, 5)])
    cache.update(backend, "shot.png", scope="win", image_size=(100, 100), frame_delta=base())
    assert cache.snapshot()["scopes"] == 1
    assert cache.snapshot()["cached_tokens"] == 1

    cache.invalidate("action")

    snapshot = cache.snapshot()
    assert snapshot["scopes"] == 0
    assert snapshot["cached_tokens"] == 0
    assert snapshot["last_invalidation"]["reason"] == "action"
    result = cache.update(
        backend, "shot.png", scope="win", image_size=(100, 100),
        frame_delta=delta(changed=[]),
    )
    assert result["mode"] == "full"
    assert result["reason"] == "base_missing"


def test_merge_changed_regions_groups_adjacent_tiles_and_pads():
    regions = merge_changed_regions(
        [tile(0, 0), tile(10, 0), tile(90, 90)],
        image_size=(100, 100), tile_size=10,
    )

    assert regions == [(0, 0, 25, 15), (85, 85, 15, 15)]


def test_recognize_region_filters_low_confidence_and_out_of_bounds_tokens():
    backend = FakeBackend([
        token("保存", 2, 2, confidence=0.95),
        token("模糊", 4, 4, confidence=0.3),
        token("越界", 55, 55, confidence=0.99),
    ])

    result = recognize_region(
        backend, "shot.png", region=(0, 0, 60, 60), image_size=(60, 60),
    )

    assert result["available"] is True
    assert [item["text"] for item in result["tokens"]] == ["保存"]
    assert result["coordinate_mapping"] == "region_pixel"

    empty = recognize_region(
        backend, "shot.png", region=(0, 0, 10, 10), image_size=(60, 60),
    )
    assert empty["available"] is False
