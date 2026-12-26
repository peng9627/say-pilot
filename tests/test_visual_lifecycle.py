from __future__ import annotations

import struct
import zlib

import pytest

from say_pilot import mcp_server
from say_pilot.task_runtime import TaskRuntime
from say_pilot.types import ErrorCode, Rect, SayPilotError, WindowInfo
from say_pilot.vision.budget import ScreenshotBudget
from say_pilot.vision.capture import Capture
from say_pilot.vision.ocr import OCRToken, recognize_region


def _png(path, rgb=(20, 40, 60), width=8, height=8):
    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF))

    raw = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")
    )
    return path


def _capture(tmp_path, name="shot.png"):
    window = WindowInfo(9, 42, "App", "t", Rect(0, 0, 8, 8))
    path = _png(tmp_path / name)
    return Capture(path=path, window=window, pixel_width=8, pixel_height=8, scale=1.0)


def test_screenshot_budget_enforces_items_bytes_and_ttl(tmp_path):
    now = [0.0]
    removed_paths = []
    budget = ScreenshotBudget(
        max_items=2, max_bytes=20, ttl_seconds=5,
        clock=lambda: now[0], unlink=lambda path: removed_paths.append(path),
    )
    paths = []
    for index in range(3):
        path = tmp_path / f"{index}.png"
        path.write_bytes(b"x" * 8)
        paths.append(path)
        removed = budget.add(str(index), path)
        if index == 2:
            assert removed == ["0"]
    now[0] = 6.0
    assert budget.prune() == ["1", "2"]
    assert removed_paths == paths
    assert budget.snapshot()["items"] == 0


def test_forgetting_capture_removes_task_evidence_and_keeps_reason(tmp_path):
    runtime = TaskRuntime()
    runtime.begin_task("s", "验证")
    capture = _capture(tmp_path)
    runtime.record_capture("s", "img1", capture)
    assert runtime.active_task("s").evidence
    assert runtime.forget_capture("s", "img1", "budget") is True
    assert runtime.active_task("s").evidence == []
    with pytest.raises(SayPilotError) as caught:
        runtime.validate_capture("s", "img1", capture.window)
    assert caught.value.code is ErrorCode.STALE_EVIDENCE
    assert caught.value.details["reason"] == "budget"


def test_mcp_budget_eviction_removes_capture_file_and_runtime_evidence(tmp_path):
    server = mcp_server.SayPilot(screenshot_dir=tmp_path, session_key="visual")
    server._screenshot_budget = ScreenshotBudget(max_items=1, ttl_seconds=100)
    first = _capture(tmp_path, "first.png")
    second = _capture(tmp_path, "second.png")
    first_id = server._remember_capture(first)
    second_id = server._remember_capture(second)

    assert first_id not in server._captures and second_id in server._captures
    assert not first.path.exists() and second.path.exists()
    assert server.task_runtime.evidence_for("visual", "") is None
    with pytest.raises(SayPilotError) as caught:
        server.task_runtime.validate_capture("visual", first_id, first.window)
    assert caught.value.code is ErrorCode.STALE_EVIDENCE
    assert caught.value.details["reason"] == "budget"


def test_screenshot_frame_delta_is_attached_to_real_png(tmp_path):
    server = mcp_server.SayPilot(screenshot_dir=tmp_path, session_key="visual")
    capture = _capture(tmp_path)
    first = server._frame_delta(capture)
    second = server._frame_delta(capture)
    assert first["available"] is True and first["mode"] == "base"
    assert second["available"] is True and second["mode"] == "delta"
    assert second["changed_tiles"] == []


def test_ocr_is_optional_and_rejects_low_confidence_or_out_of_bounds_tokens(tmp_path):
    image = _png(tmp_path / "ocr.png")
    assert recognize_region(None, str(image), region=(0, 0, 8, 8), image_size=(8, 8))["available"] is False

    class Backend:
        def __init__(self, tokens):
            self.tokens = tokens

        def recognize(self, image_path, region):
            return self.tokens

    good = OCRToken("保存", 1, 1, 2, 1, 0.9)
    low = OCRToken("弱", 1, 1, 2, 1, 0.2)
    outside = OCRToken("越界", 7, 7, 2, 1, 0.9)
    result = recognize_region(
        Backend([good, low, outside]), str(image), region=(0, 0, 8, 8), image_size=(8, 8),
    )
    assert result["available"] is True
    assert [token["text"] for token in result["tokens"]] == ["保存"]
    assert "id" not in result["tokens"][0]
    assert recognize_region(
        Backend([good]), str(image), region=(7, 0, 2, 2), image_size=(8, 8),
    )["reason"] == "region_out_of_bounds"
