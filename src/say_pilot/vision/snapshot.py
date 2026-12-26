"""把已采集的 PNG 接入 tile frame delta。"""

from __future__ import annotations

from pathlib import Path

from .diff import _png_rows
from .frame_delta import FrameDeltaCache, FrameDeltaError, FrameDeltaResult


def update_from_png(cache: FrameDeltaCache, path: str | Path, *, scope: str) -> FrameDeltaResult:
    """读取截图并更新摘要；只接受项目截图链路生成的 8bit 非隔行 PNG。"""
    try:
        width, height, channels, rows = _png_rows(Path(path).read_bytes())
    except Exception as exc:
        raise FrameDeltaError("截图无法解码为 PNG") from exc
    pixels = b"".join(rows) if channels in (1, 3) else b"".join(
        _strip_alpha(row, channels) for row in rows
    )
    return cache.capture(pixels, width, height, scope=scope)


def _strip_alpha(row: bytes, channels: int) -> bytes:
    if channels == 4:
        out = bytearray()
        for index in range(0, len(row), 4):
            out.extend(row[index:index + 3])
        return bytes(out)
    if channels == 2:
        return row[::2]
    return row


__all__ = ["update_from_png"]
