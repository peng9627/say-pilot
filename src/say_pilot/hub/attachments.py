"""Hub 附件：校验、保存与大脑提示说明。"""

from __future__ import annotations

import base64
import binascii
import os
import re
import secrets
from pathlib import Path
from typing import Any

MAX_ATTACHMENT_COUNT = 10
MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024
MAX_ATTACHMENT_TOTAL_BYTES = 20 * 1024 * 1024
MAX_FILENAME_CHARS = 120

ALLOWED_EXTENSIONS = frozenset({
    ".bmp", ".c", ".cpp", ".csv", ".gif", ".go", ".heic", ".jpeg", ".jpg",
    ".js", ".jsx", ".json", ".md", ".pdf", ".png", ".py", ".rs", ".text",
    ".ts", ".tsx", ".txt", ".webp", ".yaml", ".yml",
})
_IMAGE_EXTENSIONS = frozenset({".bmp", ".gif", ".heic", ".jpeg", ".jpg", ".png", ".webp"})
_TEXT_EXTENSIONS = frozenset({
    ".c", ".cpp", ".csv", ".go", ".js", ".jsx", ".json", ".md", ".py", ".rs",
    ".text", ".ts", ".tsx", ".txt", ".yaml", ".yml",
})
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,48}$")
_DATA_URL_RE = re.compile(r"^data:([^;,]*)(;base64)?,(.*)$", re.S | re.I)


def _filename(value: Any) -> str:
    raw = str(value or "").replace("\\", "/").split("/")[-1]
    raw = "".join(ch for ch in raw if ch >= " " and ch != "\x7f").strip()
    if raw in ("", ".", ".."):
        return ""
    if len(raw) > MAX_FILENAME_CHARS:
        suffix = Path(raw).suffix
        stem = raw[: MAX_FILENAME_CHARS - len(suffix)].rstrip()
        raw = stem + suffix
    return raw


def _kind(name: str, mime: str) -> str:
    extension = Path(name).suffix.lower()
    if mime.startswith("image/") or extension in _IMAGE_EXTENSIONS:
        return "image"
    if mime == "application/pdf" or extension == ".pdf":
        return "pdf"
    if mime.startswith("text/") or extension in _TEXT_EXTENSIONS:
        return "text"
    return "file"


def _error(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": code, "message": message}


def normalize_metadata(items: Any) -> list[dict[str, Any]]:
    """只保留可以公开、可以写入聊天记录的附件信息。"""
    if not isinstance(items, list):
        return []
    cleaned: list[dict[str, Any]] = []
    for item in items[:MAX_ATTACHMENT_COUNT]:
        if not isinstance(item, dict):
            continue
        identifier = str(item.get("id") or "")
        if not _ID_RE.match(identifier):
            continue
        name = _filename(item.get("name"))
        if not name:
            continue
        mime = str(item.get("mime") or "application/octet-stream").strip().lower()[:120]
        try:
            size = max(0, int(item.get("size") or 0))
        except (TypeError, ValueError):
            size = 0
        kind = str(item.get("kind") or "").strip().lower()
        if kind not in ("image", "text", "pdf", "file"):
            kind = _kind(name, mime)
        cleaned.append({"id": identifier, "name": name, "mime": mime, "size": size, "kind": kind})
    return cleaned


def public_metadata(items: Any) -> list[dict[str, Any]]:
    return normalize_metadata(items)


def _decode_base64(raw: Any, mime: str) -> tuple[str, bytes] | None:
    value = str(raw or "")
    match = _DATA_URL_RE.match(value)
    if match:
        if not match.group(2):
            return None
        mime = (match.group(1) or mime or "application/octet-stream").strip().lower()[:120]
        value = match.group(3)
    payload = re.sub(r"\s+", "", value)
    if not payload:
        return None
    try:
        data = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        return None
    if base64.b64encode(data).decode("ascii").rstrip("=") != payload.rstrip("="):
        return None
    return mime, data


def decode_and_save(state_dir: Path, items: Any) -> dict[str, Any]:
    """校验上传附件并保存到本机状态目录，返回内部路径与公开元数据。"""
    if not isinstance(items, list) or not items:
        return {"ok": True, "attachments": []}
    if len(items) > MAX_ATTACHMENT_COUNT:
        return _error("TOO_MANY_ATTACHMENTS", f"最多一次发送 {MAX_ATTACHMENT_COUNT} 个附件")
    prepared: list[tuple[str, str, str, bytes]] = []
    total = 0
    for item in items:
        if not isinstance(item, dict):
            return _error("INVALID_ATTACHMENT", "附件格式不正确")
        name = _filename(item.get("name"))
        if not name:
            return _error("INVALID_ATTACHMENT_NAME", "附件文件名无效")
        extension = Path(name).suffix.lower()
        if extension not in ALLOWED_EXTENSIONS:
            return _error("ATTACHMENT_TYPE_NOT_ALLOWED", f"不支持发送这种文件：{name}")
        mime = str(item.get("mime") or "application/octet-stream").strip().lower()[:120]
        decoded = _decode_base64(item.get("data"), mime)
        if decoded is None:
            return _error("INVALID_ATTACHMENT_DATA", f"附件内容不是有效的 base64：{name}")
        mime, data = decoded
        if not data:
            return _error("EMPTY_ATTACHMENT", f"附件是空的：{name}")
        if len(data) > MAX_ATTACHMENT_BYTES:
            return _error("ATTACHMENT_TOO_LARGE", f"单个附件不能超过 8 MB：{name}")
        total += len(data)
        if total > MAX_ATTACHMENT_TOTAL_BYTES:
            return _error("ATTACHMENTS_TOO_LARGE", "附件总大小不能超过 20 MB")
        prepared.append((name, mime, _kind(name, mime), data))
    root = Path(state_dir) / "attachments"
    saved: list[dict[str, Any]] = []
    for name, mime, kind, data in prepared:
        identifier = "a" + secrets.token_hex(8)
        folder = root / identifier
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = folder / name
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        try:
            descriptor = os.open(str(target), flags, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
        except OSError as exc:
            return _error("ATTACHMENT_SAVE_FAILED", f"保存附件失败：{exc}")
        saved.append({
            "id": identifier,
            "name": name,
            "mime": mime,
            "size": len(data),
            "kind": kind,
            "path": str(target),
        })
    return {"ok": True, "attachments": saved}


def describe_for_prompt(items: Any) -> str:
    records = items if isinstance(items, list) else []
    lines: list[str] = []
    for item in records:
        if not isinstance(item, dict):
            continue
        name = _filename(item.get("name"))
        if not name:
            continue
        mime = str(item.get("mime") or "application/octet-stream")[:120]
        size = int(item.get("size") or 0)
        path = str(item.get("path") or "")
        detail = f"{name}（{mime}，{size} 字节）"
        if path:
            detail += f"：{path}"
        lines.append("- " + detail)
    if not lines:
        return ""
    return "用户上传了以下附件，可按本机路径读取：\n" + "\n".join(lines)


__all__ = [
    "ALLOWED_EXTENSIONS",
    "MAX_ATTACHMENT_BYTES",
    "MAX_ATTACHMENT_COUNT",
    "MAX_ATTACHMENT_TOTAL_BYTES",
    "decode_and_save",
    "describe_for_prompt",
    "normalize_metadata",
    "public_metadata",
]
