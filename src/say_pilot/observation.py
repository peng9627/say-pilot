"""给模型的节点摘要与观察成本估计。估值仅用于选路，不作为账单。"""

from __future__ import annotations

import json
import hashlib
import math
import os
import time
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Any

from .types import Rect


def compact_tree(result: dict[str, Any]) -> tuple[bool, bool]:
    """缩进保留父子关系。用 JSON 字符串转义换行，防止控件文本伪造成新节点。"""
    lines: list[str] = []
    actionable = sensitive = False

    def walk(nodes: list[dict], depth: int) -> None:
        nonlocal actionable, sensitive
        for node in nodes:
            fields = [node.get("id") or "-", node["role"]]
            label = node.get("label")
            if label:
                fields.append(json.dumps(label, ensure_ascii=False))
            if node.get("password"):
                fields.append("password")
                sensitive = True
            elif node.get("value") is not None:
                fields.append("value=" + json.dumps(node["value"], ensure_ascii=False))
            if node.get("focused"):
                fields.append("focused")
            if not node.get("enabled", True):
                fields.append("disabled")
            if node.get("actions"):
                fields.append("actions=" + ",".join(node["actions"]))
                actionable |= node.get("enabled", True)
            lines.append("  " * depth + " ".join(fields))
            if node.get("children"):
                walk(node["children"], depth + 1)

    walk(result.pop("roots", []), 0)
    result["tree"] = "\n".join(lines)
    return actionable, sensitive


def _positive_setting(name: str, fallback: float) -> float:
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return fallback
    return value if math.isfinite(value) and value > 0 else fallback


def image_tokens(bounds: Rect, max_dimension: int, windows: bool) -> int:
    """未知供应商用 32 像素分块近似，并预留图片坐标说明。支持指定固定单图预算。"""
    scale = 1.0 if windows else 2.0
    if max_dimension and not windows:
        scale = min(scale, max_dimension / max(bounds.width, bounds.height, 1))
    patches = math.ceil(bounds.width * scale / 32) * math.ceil(bounds.height * scale / 32)
    return 180 + math.ceil(_positive_setting("SAY_PILOT_IMAGE_TOKENS", patches * 1.5))


@dataclass
class Costs:
    tree_tokens: int
    image_tokens: int
    tree_ms: float
    image_ms: float
    image_extra_calls: int
    round_ms: float
    tree_extra_calls: int = 0

    def prefer_image(self, strategy: str) -> bool:
        # 权重是每节省一个输入 token 愿意付出的毫秒数。留出 20% 余量减少抖动。
        weight = {"balanced": 0.2, "speed": 0.04, "economy": 0.8}[strategy]
        tree = self.tree_ms + weight * self.tree_tokens + self.tree_extra_calls * self.round_ms
        image = self.image_ms + weight * self.image_tokens + self.image_extra_calls * self.round_ms
        return image < tree * 0.8

    def summary(self) -> dict[str, Any]:
        return {"tree_tokens": self.tree_tokens, "image_tokens": self.image_tokens,
                "tree_ms": round(self.tree_ms), "image_ms": round(self.image_ms),
                "tree_extra_calls": self.tree_extra_calls, "image_extra_calls": self.image_extra_calls,
                "round_ms": round(self.round_ms)}


@dataclass
class ObservationHistory:
    """仅保留上一个范围的数字和快照元数据，过期重新采样。绝不缓存像素。"""

    key: tuple | None = None
    tree_chars: int = 0
    tree_tokens: int = 0
    tree_ms: float = 0.0
    image_ms: float = 0.0
    expires: float = 0.0
    actionable: bool = False
    sensitive: bool = False
    scope: tuple[int | None, int | None] | None = None
    tree_version: str | None = None
    capture_metadata: dict[str, Any] | None = None
    invalidation_reason: str | None = None

    def __post_init__(self) -> None:
        if self.capture_metadata is None:
            self.capture_metadata = {}

    def record_tree(
        self, tree: str, ms: float, cached: bool, actionable: bool, sensitive: bool,
        *, scope: tuple[int | None, int | None] | None = None,
        tree_version: str | None = None, capture_metadata: dict[str, Any] | None = None,
    ) -> None:
        self.tree_chars = len(tree)
        self.tree_tokens = math.ceil(len(tree.encode("utf-8")) / 3) + 60
        if not cached:
            self.tree_ms = ms
            self.expires = time.monotonic() + 10
            self.invalidation_reason = None
        if scope is not None:
            self.scope = scope
        if tree_version is not None:
            self.tree_version = str(tree_version)
        if capture_metadata is not None:
            self.capture_metadata = dict(capture_metadata)
        self.actionable, self.sensitive = actionable, sensitive

    def invalidate(self, reason: str) -> None:
        self.expires = 0.0
        self.invalidation_reason = str(reason)

    def costs(self, tokens: int, for_action: bool, round_ms: float | None, *,
              collected: bool, result_limit: int | None) -> Costs:
        # 只计尚未付出的成本。树正文就已超限时预留一次收窄查询，图片操作则可能需要登记坐标。
        return Costs(
            tree_tokens=self.tree_tokens,
            image_tokens=tokens,
            tree_ms=0.0 if collected else self.tree_ms,
            image_ms=self.image_ms or 120.0,
            image_extra_calls=int(for_action and self.actionable),
            tree_extra_calls=int(result_limit is not None and self.tree_chars > result_limit),
            round_ms=_positive_setting("SAY_PILOT_MODEL_ROUND_MS", round_ms or 700.0),
        )

    def can_skip_tree(self) -> bool:
        return self.tree_tokens > 0 and not self.sensitive and time.monotonic() < self.expires


def _query_digest(query: str | None) -> str:
    """查询原文可能包含姓名或令牌，缓存只保留不可逆摘要。"""
    value = "" if query is None else str(query)
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _safe_metadata(value: Any) -> Any:
    """只保留诊断需要的结构化元数据，防止调用方误把截图路径或正文写入记录。"""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {
            str(key): _safe_metadata(item)
            for key, item in value.items()
            if str(key) not in {"path", "image_path", "tree", "text", "value"}
        }
    if isinstance(value, (list, tuple)):
        return [_safe_metadata(item) for item in value[:64]]
    return str(type(value).__name__)


@dataclass
class ObservationRecord:
    """一次观察的版本元数据；不保存树正文、像素或可执行句柄。"""

    record_id: str
    version: int
    session: str
    channel: str
    pid: int | None
    window_id: int | None
    query_digest: str
    tree_version: str
    node_count: int
    truncated: bool
    created_at: float
    expires_at: float
    metadata: dict[str, Any]
    invalidation_reason: str | None = None
    invalidated_at: float | None = None

    def active(self, now: float | None = None) -> bool:
        current = time.time() if now is None else float(now)
        return self.invalidation_reason is None and current < self.expires_at

    def to_dict(self, now: float | None = None) -> dict[str, Any]:
        current = time.time() if now is None else float(now)
        return {
            "record_id": self.record_id,
            "version": self.version,
            "session": self.session,
            "channel": self.channel,
            "pid": self.pid,
            "window_id": self.window_id,
            "query_digest": self.query_digest[:16],
            "tree_version": self.tree_version,
            "node_count": self.node_count,
            "truncated": self.truncated,
            "age_ms": round(max(0.0, current - self.created_at) * 1000, 1),
            "active": self.active(current),
            "invalidation_reason": self.invalidation_reason,
            "metadata": dict(self.metadata),
        }


class ObservationCache:
    """有界、带版本的观察元数据账本。

    这里刻意不保存可复用的树正文、坐标、截图文件或像素。调用方可以查看某次
    观察的版本与失效原因，但仍必须重新采集才能得到可执行句柄。
    """

    def __init__(
        self,
        *,
        ttl_seconds: float = 10.0,
        max_records: int = 256,
        clock=time.time,
    ) -> None:
        self.ttl_seconds = max(0.01, float(ttl_seconds))
        self.max_records = max(1, int(max_records))
        self._clock = clock
        self._records: deque[ObservationRecord] = deque(maxlen=self.max_records)
        self._version = 0
        self._last_invalidation: dict[str, Any] | None = None

    def record(
        self,
        *,
        session: str,
        channel: str,
        pid: int | None = None,
        window_id: int | None = None,
        query: str | None = None,
        tree_version: str | None = None,
        node_count: int = 0,
        truncated: bool = False,
        metadata: dict[str, Any] | None = None,
        ttl_seconds: float | None = None,
    ) -> ObservationRecord:
        now = float(self._clock())
        ttl = self.ttl_seconds if ttl_seconds is None else max(0.01, float(ttl_seconds))
        self._version += 1
        version = self._version
        source_version = str(tree_version or "")
        record = ObservationRecord(
            record_id=f"obs-{version:08d}-{uuid.uuid4().hex[:8]}",
            version=version,
            session=str(session),
            channel=str(channel),
            pid=None if pid is None else int(pid),
            window_id=None if window_id is None else int(window_id),
            query_digest=_query_digest(query),
            tree_version=source_version or f"record-{version}",
            node_count=max(0, int(node_count)),
            truncated=bool(truncated),
            created_at=now,
            expires_at=now + ttl,
            metadata=_safe_metadata(dict(metadata or {})),
        )
        self._records.append(record)
        return record

    def latest(
        self,
        *,
        session: str,
        channel: str | None = None,
        pid: int | None = None,
        window_id: int | None = None,
        query: str | None = None,
        active_only: bool = True,
    ) -> ObservationRecord | None:
        now = float(self._clock())
        digest = _query_digest(query) if query is not None else None
        for record in reversed(self._records):
            if record.session != str(session):
                continue
            if channel is not None and record.channel != str(channel):
                continue
            if pid is not None and record.pid != int(pid):
                continue
            if window_id is not None and record.window_id != int(window_id):
                continue
            if digest is not None and record.query_digest != digest:
                continue
            if active_only and not record.active(now):
                continue
            return record
        return None

    def invalidate(
        self,
        reason: str,
        *,
        session: str | None = None,
        channel: str | None = None,
        pid: int | None = None,
        window_id: int | None = None,
    ) -> int:
        now = float(self._clock())
        changed = 0
        for record in self._records:
            if not record.active(now):
                continue
            if session is not None and record.session != str(session):
                continue
            if channel is not None and record.channel != str(channel):
                continue
            if pid is not None and record.pid != int(pid):
                continue
            if window_id is not None and record.window_id != int(window_id):
                continue
            record.invalidation_reason = str(reason)
            record.invalidated_at = now
            changed += 1
        self._last_invalidation = {
            "reason": str(reason),
            "records": changed,
            "at": now,
        }
        return changed

    def snapshot(self, *, recent: int = 12) -> dict[str, Any]:
        now = float(self._clock())
        active = sum(record.active(now) for record in self._records)
        limit = max(0, min(int(recent), self.max_records))
        records = list(self._records)[-limit:] if limit else []
        return {
            "enabled": True,
            "cache_scope": "metadata_only",
            "version": self._version,
            "records_total": len(self._records),
            "records_active": active,
            "last_invalidation": self._last_invalidation,
            "recent": [record.to_dict(now) for record in records],
        }
