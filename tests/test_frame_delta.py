from __future__ import annotations

import pytest

from say_pilot.vision.frame_delta import FrameDeltaCache, FrameDeltaError


def test_first_frame_is_base_then_small_change_is_delta():
    cache = FrameDeltaCache("window:1", tile_size=2, max_delta_ratio=0.75)

    first = cache.capture(bytes([0] * 16), 4, 4, now=0)
    second_pixels = bytearray([0] * 16)
    second_pixels[0] = 255
    second = cache.capture(second_pixels, 4, 4, now=1)

    assert first.mode == "base"
    assert first.reason == "base_missing"
    assert len(first.tiles) == 4
    assert second.mode == "delta"
    assert second.base_id == first.frame_id
    assert len(second.changed_tiles) == 1


def test_unchanged_frame_has_empty_delta():
    cache = FrameDeltaCache("window:1", tile_size=2)

    cache.capture(bytes([10] * 16), 4, 4, now=0)
    result = cache.capture(bytes([10] * 16), 4, 4, now=1)

    assert result.mode == "delta"
    assert result.changed_tiles == ()


def test_large_change_dimensions_scope_and_ttl_fall_back_to_base():
    cache = FrameDeltaCache("window:1", tile_size=2, ttl_seconds=2, max_delta_ratio=0.25)
    cache.capture(bytes([0] * 16), 4, 4, now=0)

    large = cache.capture(bytes([255] * 16), 4, 4, now=1)
    resized = cache.capture(bytes([0] * 25), 5, 5, now=1.5)
    changed_scope = cache.capture(bytes([0] * 16), 4, 4, scope="window:2", now=1.6)
    expired = cache.capture(bytes([0] * 16), 4, 4, now=5)

    assert large.mode == "base"
    assert large.reason == "change_ratio"
    assert resized.mode == "base"
    assert resized.reason == "dimensions_changed"
    assert changed_scope.mode == "base"
    assert changed_scope.reason == "scope_changed"
    assert expired.mode == "base"
    assert expired.reason == "base_missing"


def test_rgb_and_rgba_are_normalized_and_edge_tiles_keep_geometry():
    cache = FrameDeltaCache("window:1", tile_size=2, max_delta_ratio=1.0)
    rgb = bytes([255, 0, 0] * 6)
    result = cache.capture(rgb, 3, 2)

    assert result.mode == "base"
    assert [(tile.x, tile.y, tile.width, tile.height) for tile in result.tiles] == [
        (0, 0, 2, 2),
        (2, 0, 1, 2),
    ]
    rgba = bytes([0, 255, 0, 255] * 6)
    next_result = cache.capture(rgba, 3, 2)
    assert next_result.mode == "delta"
    assert next_result.changed_tiles


def test_frame_cache_respects_frame_and_byte_budgets():
    cache = FrameDeltaCache("window:1", tile_size=1, max_frames=2, byte_budget=1000)
    for index in range(4):
        cache.capture(bytes([index] * 4), 2, 2, now=index)
    assert len(cache._frames) == 2

    tiny_budget = FrameDeltaCache("window:1", tile_size=1, byte_budget=1)
    result = tiny_budget.capture(bytes([1] * 4), 2, 2)
    assert result.stored is False
    assert tiny_budget._latest is None


def test_invalid_pixel_length_raises_frame_delta_error():
    cache = FrameDeltaCache("window:1")

    with pytest.raises(FrameDeltaError):
        cache.capture(bytes([0, 1]), 2, 2)
