"""大脑与 worker 的交互审批状态：每个审批一个 JSON 文件，决定单独落盘。"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from .state import now, read_json, write_json

DEFAULT_APPROVAL_TIMEOUT = 600.0
MIN_APPROVAL_TIMEOUT = 5.0
MAX_APPROVAL_TIMEOUT = 86400.0
WAIT_INTERVAL = 0.15
MAX_SUMMARY_CHARS = 600
MAX_DETAIL_CHARS = 4000

_APPROVAL_ID_RE = re.compile(r"^apv[A-Za-z0-9_-]{4,44}$")
_DECISION_ALIASES = {
    "accept": "accept",
    "allow": "accept",
    "approve": "accept",
    "approved": "accept",
    "yes": "accept",
    "allow_once": "accept",
    "decline": "decline",
    "deny": "decline",
    "reject": "decline",
    "rejected": "decline",
    "no": "decline",
}


def approvals_dir(state_dir: str | Path) -> Path:
    return Path(state_dir) / "approvals"


def new_approval_id() -> str:
    return "apv" + uuid.uuid4().hex[:16]


def valid_approval_id(value: str) -> bool:
    return bool(_APPROVAL_ID_RE.match(str(value or "")))


def normalize_decision(value: str) -> str:
    return _DECISION_ALIASES.get(str(value or "").strip().lower(), "")


def _record_path(state_dir: str | Path, approval_id: str) -> Path:
    return approvals_dir(state_dir) / f"{approval_id}.json"


def _decision_path(state_dir: str | Path, approval_id: str) -> Path:
    return approvals_dir(state_dir) / f"{approval_id}.decision.json"


def _clamp(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    if len(text) > limit:
        return text[:limit].rstrip() + "…"
    return text


def _compact_detail(detail: Any) -> dict[str, Any]:
    if not isinstance(detail, dict):
        return {}
    try:
        raw = json.dumps(detail, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return {}
    if len(raw) > MAX_DETAIL_CHARS:
        return {"truncated": raw[:MAX_DETAIL_CHARS]}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def create(
    state_dir: str | Path,
    *,
    kind: str,
    title: str,
    summary: str = "",
    reason: str = "",
    detail: dict[str, Any] | None = None,
    source: str = "brain",
    agent: str = "codex",
    project: str = "",
    task_id: str = "",
    task_name: str = "",
    timeout: float = DEFAULT_APPROVAL_TIMEOUT,
    approval_id: str = "",
) -> dict[str, Any]:
    approval_id = approval_id if valid_approval_id(approval_id) else new_approval_id()
    created = now()
    record: dict[str, Any] = {
        "id": approval_id,
        "kind": str(kind or "unknown")[:40],
        "title": _clamp(title, 120) or "需要审批",
        "summary": _clamp(summary, MAX_SUMMARY_CHARS),
        "reason": _clamp(reason, MAX_SUMMARY_CHARS),
        "detail": _compact_detail(detail),
        "source": str(source or "brain")[:20],
        "agent": str(agent or "codex")[:20],
        "project": _clamp(project, 200),
        "task_id": str(task_id or "")[:48],
        "task_name": _clamp(task_name, 120),
        "created_at": created,
        "expires_at": created + max(float(timeout or 0.0), 1.0),
    }
    write_json(_record_path(state_dir, approval_id), record)
    return record


def get(state_dir: str | Path, approval_id: str) -> dict[str, Any]:
    if not valid_approval_id(approval_id):
        return {}
    return read_json(_record_path(state_dir, approval_id))


def get_decision(state_dir: str | Path, approval_id: str) -> dict[str, Any]:
    if not valid_approval_id(approval_id):
        return {}
    return read_json(_decision_path(state_dir, approval_id))


def list_pending(state_dir: str | Path, *, at: float | None = None) -> list[dict[str, Any]]:
    directory = approvals_dir(state_dir)
    try:
        entries = sorted(directory.iterdir(), key=lambda item: item.name)
    except OSError:
        return []
    current = now() if at is None else float(at)
    pending: list[dict[str, Any]] = []
    for entry in entries:
        name = entry.name
        if not name.endswith(".json") or name.endswith(".decision.json"):
            continue
        approval_id = name[: -len(".json")]
        if not valid_approval_id(approval_id):
            continue
        record = read_json(entry)
        if not record or not record.get("id"):
            continue
        if float(record.get("expires_at") or 0.0) <= current:
            continue
        if get_decision(state_dir, approval_id):
            continue
        pending.append(record)
    pending.sort(key=lambda item: float(item.get("created_at") or 0.0))
    return pending


def summary_payload(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(record.get("id") or ""),
        "kind": str(record.get("kind") or "unknown"),
        "title": str(record.get("title") or "需要审批"),
        "summary": str(record.get("summary") or ""),
        "reason": str(record.get("reason") or ""),
        "detail": record.get("detail") if isinstance(record.get("detail"), dict) else {},
        "source": str(record.get("source") or "brain"),
        "agent": str(record.get("agent") or "codex"),
        "project": str(record.get("project") or ""),
        "task_id": str(record.get("task_id") or ""),
        "task_name": str(record.get("task_name") or ""),
        "created_at": float(record.get("created_at") or 0.0),
        "expires_at": float(record.get("expires_at") or 0.0),
    }


def pending_payload(state_dir: str | Path, *, at: float | None = None) -> list[dict[str, Any]]:
    return [summary_payload(record) for record in list_pending(state_dir, at=at)]


def _write_decision_exclusive(path: Path, payload: dict[str, Any]) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    except OSError:
        return False
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError:
        return False
    return True


def decide(
    state_dir: str | Path,
    approval_id: str,
    decision: str,
    *,
    by: str = "",
) -> dict[str, Any]:
    if not valid_approval_id(approval_id):
        return {"ok": False, "error": "INVALID_ID", "message": "审批编号无效"}
    normalized = normalize_decision(decision)
    if not normalized:
        return {"ok": False, "error": "INVALID_DECISION", "message": "审批决定只能是允许或拒绝"}
    record = get(state_dir, approval_id)
    if not record:
        return {"ok": False, "error": "NOT_FOUND", "message": "审批不存在或已结束"}
    timestamp = now()
    if float(record.get("expires_at") or 0.0) <= timestamp:
        return {"ok": False, "error": "EXPIRED", "message": "审批已超时"}
    existing = get_decision(state_dir, approval_id)
    if existing:
        return {
            "ok": True,
            "duplicate": True,
            "id": approval_id,
            "decision": str(existing.get("decision") or ""),
            "by": str(existing.get("by") or ""),
            "at": float(existing.get("at") or 0.0),
        }
    payload = {
        "id": approval_id,
        "decision": normalized,
        "by": str(by or "unknown")[:40],
        "at": timestamp,
    }
    if not _write_decision_exclusive(_decision_path(state_dir, approval_id), payload):
        existing = get_decision(state_dir, approval_id)
        if existing:
            return {
                "ok": True,
                "duplicate": True,
                "id": approval_id,
                "decision": str(existing.get("decision") or ""),
                "by": str(existing.get("by") or ""),
                "at": float(existing.get("at") or 0.0),
            }
        return {"ok": False, "error": "DECISION_FAILED", "message": "记录审批决定失败"}
    return {"ok": True, "id": approval_id, "decision": normalized, "by": payload["by"], "at": timestamp}


def wait_for_decision(
    state_dir: str | Path,
    approval_id: str,
    timeout: float,
    *,
    deadline: float | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> str:
    """阻塞等待审批决定，返回 accept / decline / timeout / withdrawn。"""
    limit = time.monotonic() + max(float(timeout or 0.0), 0.0)
    if deadline is not None:
        limit = min(limit, float(deadline))
    while True:
        if cancelled is not None and cancelled():
            return "withdrawn"
        decision = get_decision(state_dir, approval_id)
        if decision:
            value = normalize_decision(str(decision.get("decision") or ""))
            return value or "decline"
        if not get(state_dir, approval_id):
            return "withdrawn"
        if time.monotonic() >= limit:
            return "timeout"
        time.sleep(WAIT_INTERVAL)


def withdraw(state_dir: str | Path, approval_id: str) -> None:
    if not valid_approval_id(approval_id):
        return
    for path in (_decision_path(state_dir, approval_id), _record_path(state_dir, approval_id)):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


__all__ = [
    "DEFAULT_APPROVAL_TIMEOUT",
    "MAX_APPROVAL_TIMEOUT",
    "MIN_APPROVAL_TIMEOUT",
    "approvals_dir",
    "create",
    "decide",
    "get",
    "get_decision",
    "list_pending",
    "new_approval_id",
    "normalize_decision",
    "pending_payload",
    "summary_payload",
    "valid_approval_id",
    "wait_for_decision",
    "withdraw",
]
