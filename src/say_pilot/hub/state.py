"""hub 的任务与大脑会话状态文件（JSON）。"""

from __future__ import annotations

import json
import re
import time
import uuid
from pathlib import Path
from typing import Any

from ..voice._process import lifecycle_lock
from ..voice._state import updating, write_atomic

_TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,40}$")


def now() -> float:
    return time.time()


def new_task_id() -> str:
    return "t" + uuid.uuid4().hex[:8]


def valid_task_id(task_id: str) -> bool:
    return bool(_TASK_ID_RE.match(str(task_id or "")))


def read_json(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with updating(path):
        write_atomic(path, payload)


def update_active_task(path: Path, task: dict[str, Any], **changes: Any) -> dict[str, Any] | None:
    """父进程、执行器和取消方只能更新同一轮仍在活动的任务。"""
    with lifecycle_lock(path):
        current = read_json(path)
        if current.get("status") not in ("queued", "running"):
            return None
        if current.get("turns") != task.get("turns"):
            return None
        if changes.get("pid") and current.get("pid") not in (0, None, changes["pid"]):
            return None
        if changes.get("status") == "failed" and current.get("pid") != task.get("pid"):
            return None
        current.update(changes)
        write_atomic(path, current)
        return current


def tasks_dir(state_dir: Path) -> Path:
    return Path(state_dir) / "tasks"


def _checked(state_dir: Path, task_id: str, suffix: str) -> Path:
    if not valid_task_id(task_id):
        raise ValueError(f"非法任务 id：{task_id!r}")
    return tasks_dir(state_dir) / f"{task_id}{suffix}"


def task_path(state_dir: Path, task_id: str) -> Path:
    return _checked(state_dir, task_id, ".json")


def task_log_path(state_dir: Path, task_id: str) -> Path:
    return _checked(state_dir, task_id, ".log")


def task_last_path(state_dir: Path, task_id: str) -> Path:
    return _checked(state_dir, task_id, ".last.txt")


def brain_state_path(state_dir: Path) -> Path:
    return Path(state_dir) / "brain.json"


__all__ = [
    "brain_state_path",
    "new_task_id",
    "now",
    "read_json",
    "task_last_path",
    "task_log_path",
    "task_path",
    "tasks_dir",
    "valid_task_id",
    "write_json",
]
