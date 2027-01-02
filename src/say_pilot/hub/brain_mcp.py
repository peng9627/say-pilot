"""大脑专用的本机状态与项目、会话管理 MCP 服务。

这些工具只注入大脑 agent；worker 仍然只拿到桌面控制工具。
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import socket
import subprocess
import time
from copy import deepcopy
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator, NamedTuple

from . import approvals, tasks
from .backends import find_claude_cli, find_codex_cli
from .config import HubConfig
from .mcp_server import _error, _server_class
from .state import brain_state_path, read_json

_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,80}$")
_UUID_RE = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", re.IGNORECASE
)
_INJECTED_PREFIXES = (
    "# agents.md",
    "<agents",
    "<instructions>",
    "<environment_context>",
    "<app-context>",
    "<skills_instructions>",
    "<command-name>",
    "<command-message>",
    "<local-command",
    "caveat:",
    "this session is being continued",
    "[request interrupted",
)


def _nonneg(value: Any) -> int:
    if isinstance(value, bool):
        return 0
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0
    return int(number) if number > 0 else 0


def _parse_timestamp(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if number <= 0:
            return None
        return number / 1000.0 if number > 1e12 else number
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _local_day(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).date().isoformat()


def _iso(timestamp: float) -> str:
    if not timestamp:
        return ""
    return datetime.fromtimestamp(timestamp).astimezone().isoformat(timespec="seconds")


def _iter_json_lines(
    path: Path, *, max_lines: int = 0, raise_io_errors: bool = False,
) -> Iterator[dict[str, Any]]:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for index, line in enumerate(handle):
                if max_lines and index >= max_lines:
                    break
                text = line.strip()
                if not text:
                    continue
                try:
                    item = json.loads(text)
                except (TypeError, ValueError):
                    continue
                if isinstance(item, dict):
                    yield item
    except OSError:
        if raise_io_errors:
            raise
        return


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") in (
            "text",
            "input_text",
            "output_text",
        ):
            text = block.get("text")
            if isinstance(text, str):
                parts.append(text)
    return "\n".join(parts)


def _looks_injected(text: str) -> bool:
    head = str(text or "").lstrip()[:400].lower()
    if not head:
        return True
    return head.startswith(_INJECTED_PREFIXES) or "<instructions>" in head[:120]


def _shorten(text: str, limit: int) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) <= limit:
        return clean
    return clean[:limit].rstrip() + "…"


def _codex_home() -> Path:
    raw = os.environ.get("CODEX_HOME", "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".codex"


def _claude_projects_dir() -> Path:
    raw = os.environ.get("CLAUDE_PROJECTS_DIR", "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".claude" / "projects"


def _empty_bucket() -> dict[str, int]:
    return {
        "calls": 0,
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "cache_creation_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
    }


def _add_usage(
    bucket: dict[str, int],
    input_tokens: int,
    cached_input: int,
    cache_creation: int,
    output_tokens: int,
) -> None:
    bucket["calls"] += 1
    bucket["input_tokens"] += input_tokens
    bucket["cached_input_tokens"] += cached_input
    bucket["cache_creation_tokens"] += cache_creation
    bucket["output_tokens"] += output_tokens
    bucket["total_tokens"] += input_tokens + cached_input + cache_creation + output_tokens


def _codex_usage_values(usage: dict[str, Any]) -> tuple[int, int, int, int] | None:
    raw_input = _nonneg(usage.get("input_tokens"))
    # Codex 的 cached_input_tokens 是 input_tokens 的子集，只取不越界的部分。
    cached_input = min(_nonneg(usage.get("cached_input_tokens")), raw_input)
    output_tokens = _nonneg(usage.get("output_tokens"))
    if raw_input + output_tokens <= 0:
        return None
    return raw_input - cached_input, cached_input, 0, output_tokens


def _claude_usage_values(usage: dict[str, Any]) -> tuple[int, int, int, int] | None:
    input_tokens = _nonneg(usage.get("input_tokens"))
    cached_input = _nonneg(usage.get("cache_read_input_tokens"))
    cache_creation = _nonneg(usage.get("cache_creation_input_tokens"))
    output_tokens = _nonneg(usage.get("output_tokens"))
    if input_tokens + cached_input + cache_creation + output_tokens <= 0:
        return None
    return input_tokens, cached_input, cache_creation, output_tokens


def _memory_info() -> dict[str, Any] | None:
    system = platform.system()
    total = 0
    available = 0
    try:
        if system == "Linux":
            values: dict[str, int] = {}
            with open("/proc/meminfo", encoding="utf-8") as handle:
                for line in handle:
                    key, _, rest = line.partition(":")
                    parts = rest.split()
                    if parts:
                        values[key] = int(parts[0]) * 1024
            total = values.get("MemTotal", 0)
            available = values.get("MemAvailable", values.get("MemFree", 0))
        elif system == "Darwin":
            total_run = subprocess.run(
                ["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=2
            )
            total = int(total_run.stdout.strip() or 0)
            vm_run = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=2)
            page_size = 4096
            match = re.search(r"page size of (\d+) bytes", vm_run.stdout)
            if match:
                page_size = int(match.group(1))
            pages: dict[str, int] = {}
            for line in vm_run.stdout.splitlines():
                key, _, rest = line.partition(":")
                number = re.search(r"(\d+)", rest)
                if number:
                    pages[key.strip()] = int(number.group(1))
            available = (
                pages.get("Pages free", 0)
                + pages.get("Pages inactive", 0)
                + pages.get("Pages speculative", 0)
                + pages.get("Pages purgeable", 0)
            ) * page_size
        elif system == "Windows":
            import ctypes

            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = _MemoryStatusEx()
            status.dwLength = ctypes.sizeof(status)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                total = int(status.ullTotalPhys)
                available = int(status.ullAvailPhys)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if total <= 0:
        return None
    available = max(0, min(available, total))
    used = total - available
    return {
        "total_bytes": total,
        "available_bytes": available,
        "used_bytes": used,
        "used_percent": round(used * 100.0 / total, 1),
    }


def _uptime_seconds() -> float | None:
    system = platform.system()
    try:
        if system == "Linux":
            with open("/proc/uptime", encoding="utf-8") as handle:
                return float(handle.read().split()[0])
        if system == "Darwin":
            result = subprocess.run(
                ["sysctl", "-n", "kern.boottime"], capture_output=True, text=True, timeout=2
            )
            match = re.search(r"sec = (\d+)", result.stdout)
            if match:
                return max(0.0, time.time() - int(match.group(1)))
        if system == "Windows":
            import ctypes

            return float(ctypes.windll.kernel32.GetTickCount64()) / 1000.0
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return None


def _disk_info(path: Path) -> dict[str, Any] | None:
    try:
        usage = shutil.disk_usage(str(path))
    except OSError:
        return None
    total = int(usage.total)
    used = int(usage.used)
    return {
        "path": str(path),
        "total_bytes": total,
        "used_bytes": used,
        "free_bytes": int(usage.free),
        "used_percent": round(used * 100.0 / total, 1) if total else 0.0,
    }


def _computer_status(cfg: HubConfig) -> dict[str, Any]:
    try:
        load_average = list(os.getloadavg())
    except (AttributeError, OSError):
        load_average = []
    active_tasks = 0
    try:
        listing = tasks.list_tasks(cfg, include_finished=False, limit=100)
        active_tasks = int(listing.get("active") or len(listing.get("tasks") or []))
    except Exception:  # noqa: BLE001 - 状态查询尽量返回其余信息
        active_tasks = 0
    try:
        pending_approvals = len(approvals.pending_payload(cfg.state_dir))
    except Exception:  # noqa: BLE001
        pending_approvals = 0
    brain_state = read_json(brain_state_path(cfg.state_dir))
    workspace = Path(cfg.workspace).expanduser()
    disk_target = cfg.project if Path(cfg.project).exists() else workspace
    return {
        "ok": True,
        "computer": {
            "hostname": socket.gethostname(),
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "python": platform.python_version(),
            "cpu_count": os.cpu_count(),
            "load_average": [round(value, 2) for value in load_average],
            "memory": _memory_info(),
            "uptime_seconds": _uptime_seconds(),
        },
        "disk": _disk_info(disk_target),
        "hub": {
            "agent": cfg.agent,
            "brain_model": cfg.brain_model or "",
            "brain_permission": cfg.brain_permission,
            "project": str(cfg.project),
            "workspace": str(cfg.workspace),
            "state_dir": str(cfg.state_dir),
            "max_concurrent": cfg.max_concurrent,
            "active_tasks": active_tasks,
            "pending_approvals": pending_approvals,
            "codex_available": bool(find_codex_cli(cfg.codex_bin)),
            "claude_available": bool(find_claude_cli(cfg.claude_bin)),
            "brain_session_id": str(brain_state.get("session_id") or ""),
        },
    }


def _git_branch(project: Path) -> str:
    git_path = project / ".git"
    head_path: Path | None = None
    try:
        if git_path.is_dir():
            head_path = git_path / "HEAD"
        elif git_path.is_file():
            line = git_path.read_text(encoding="utf-8", errors="replace").strip()
            if line.startswith("gitdir:"):
                git_dir = Path(line.split(":", 1)[1].strip())
                if not git_dir.is_absolute():
                    git_dir = project / git_dir
                head_path = git_dir / "HEAD"
        if head_path is None:
            return ""
        content = head_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if content.startswith("ref: refs/heads/"):
        return content[len("ref: refs/heads/") :]
    if content:
        return content[:8]
    return ""


def _git_dirty(project: Path) -> bool | None:
    if not shutil.which("git"):
        return None
    try:
        result = subprocess.run(
            ["git", "-C", str(project), "status", "--porcelain", "--untracked-files=no"],
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return bool(result.stdout.strip())


def _active_task_counts(cfg: HubConfig) -> dict[str, int]:
    counts: dict[str, int] = {}
    try:
        listing = tasks.list_tasks(cfg, include_finished=False, limit=100)
    except Exception:  # noqa: BLE001
        return counts
    for task in listing.get("tasks") or []:
        raw = str(task.get("project") or "").strip()
        if not raw:
            continue
        try:
            key = str(Path(raw).expanduser().resolve())
        except OSError:
            key = raw
        counts[key] = counts.get(key, 0) + 1
    return counts


def _list_projects(
    cfg: HubConfig,
    *,
    include_git_status: bool = False,
    include_session_projects: bool = False,
    limit: int = 200,
) -> dict[str, Any]:
    workspace = Path(cfg.workspace).expanduser()
    if not workspace.is_dir():
        return {
            "ok": False,
            "error": "WORKSPACE_NOT_FOUND",
            "message": f"工作区不存在：{workspace}",
            "hint": "检查 SAY_PILOT_HUB_WORKSPACE",
        }
    try:
        entries = sorted(workspace.iterdir(), key=lambda entry: entry.name.lower())
    except OSError as exc:
        return {"ok": False, "error": "WORKSPACE_UNREADABLE", "message": str(exc)}
    active_counts = _active_task_counts(cfg)
    current = Path(cfg.project).expanduser()
    try:
        current_key = str(current.resolve())
    except OSError:
        current_key = str(current)
    items: list[dict[str, Any]] = []
    limit_value = max(1, min(int(limit), 500))
    for entry in entries:
        if entry.name.startswith(".") or not entry.is_dir():
            continue
        try:
            resolved = entry.resolve()
            stat = entry.stat()
        except OSError:
            continue
        is_git = (entry / ".git").exists()
        item: dict[str, Any] = {
            "name": entry.name,
            "path": str(resolved),
            "source": "workspace",
            "is_git": is_git,
            "branch": _git_branch(entry) if is_git else "",
            "updated_at": stat.st_mtime,
            "updated_at_iso": _iso(stat.st_mtime),
            "active_tasks": active_counts.get(str(resolved), 0),
            "running_sessions": 0,
            "current": str(resolved) == current_key,
        }
        if include_git_status and is_git:
            item["dirty"] = _git_dirty(entry)
        items.append(item)
        if len(items) >= limit_value:
            break
    if not any(item.get("path") == current_key for item in items) and current.is_dir():
        try:
            current_stat = current.stat()
            current_is_git = (current / ".git").exists()
            current_item: dict[str, Any] = {
                "name": current.name or str(current),
                "path": current_key,
                "source": "current_project",
                "is_git": current_is_git,
                "branch": _git_branch(current) if current_is_git else "",
                "updated_at": current_stat.st_mtime,
                "updated_at_iso": _iso(current_stat.st_mtime),
                "active_tasks": active_counts.get(current_key, 0),
                "running_sessions": 0,
                "current": True,
            }
            if include_git_status and current_is_git:
                current_item["dirty"] = _git_dirty(current)
            items.insert(0, current_item)
            items = items[:limit_value]
        except OSError:
            pass
    if include_session_projects and len(items) < limit_value:
        known_paths = {str(item.get("path") or "") for item in items}
        session_projects: dict[str, dict[str, Any]] = {}
        try:
            sessions = _list_sessions(cfg, limit=100).get("sessions") or []
        except Exception:  # noqa: BLE001
            sessions = []
        for session in sessions:
            if not session.get("running"):
                continue
            raw_cwd = str(session.get("cwd") or "").strip()
            if not raw_cwd:
                continue
            try:
                project_path = Path(raw_cwd).expanduser().resolve()
            except OSError:
                continue
            if not project_path.is_dir():
                continue
            path_key = str(project_path)
            if path_key in known_paths:
                for item in items:
                    if item.get("path") == path_key:
                        item["running_sessions"] = int(item.get("running_sessions") or 0) + 1
                continue
            bucket = session_projects.setdefault(
                path_key,
                {
                    "name": project_path.name or path_key,
                    "path": path_key,
                    "source": "active_session",
                    "is_git": (project_path / ".git").exists(),
                    "branch": "",
                    "updated_at": float(session.get("updated_at") or 0.0),
                    "updated_at_iso": str(session.get("updated_at_iso") or ""),
                    "active_tasks": 0,
                    "running_sessions": 0,
                    "current": path_key == current_key,
                },
            )
            bucket["running_sessions"] = int(bucket.get("running_sessions") or 0) + 1
            updated_at = float(session.get("updated_at") or 0.0)
            if updated_at > float(bucket.get("updated_at") or 0.0):
                bucket["updated_at"] = updated_at
                bucket["updated_at_iso"] = str(session.get("updated_at_iso") or "")
            if bucket["is_git"] and not bucket["branch"]:
                bucket["branch"] = _git_branch(project_path)
        for item in sorted(
            session_projects.values(),
            key=lambda value: (float(value.get("updated_at") or 0.0), value["name"].lower()),
            reverse=True,
        ):
            if len(items) >= limit_value:
                break
            items.append(item)
    return {
        "ok": True,
        "workspace": str(workspace),
        "current_project": current_key,
        "projects": items,
    }


def _create_project(cfg: HubConfig, name: str, git_init: bool = False) -> dict[str, Any]:
    raw = str(name or "").strip()
    if not raw:
        return {"ok": False, "error": "EMPTY_NAME", "message": "项目名称不能为空"}
    if len(raw) > 120:
        return {"ok": False, "error": "INVALID_NAME", "message": "项目名称过长（最多 120 字符）"}
    if raw in (".", "..") or raw.startswith(".") or "/" in raw or "\\" in raw or "\x00" in raw:
        return {
            "ok": False,
            "error": "INVALID_NAME",
            "message": "项目名称只能是工作区下的单层目录名，不能包含路径分隔符或以点开头",
        }
    workspace = Path(cfg.workspace).expanduser()
    if not workspace.is_dir():
        return {
            "ok": False,
            "error": "WORKSPACE_NOT_FOUND",
            "message": f"工作区不存在：{workspace}",
            "hint": "检查 SAY_PILOT_HUB_WORKSPACE",
        }
    try:
        workspace_resolved = workspace.resolve()
        target = (workspace_resolved / raw).resolve()
    except OSError as exc:
        return {"ok": False, "error": "INVALID_NAME", "message": str(exc)}
    if target.parent != workspace_resolved:
        return {
            "ok": False,
            "error": "INVALID_NAME",
            "message": "项目路径必须直接位于工作区下",
        }
    if target.exists():
        return {
            "ok": False,
            "error": "PROJECT_EXISTS",
            "message": f"项目目录已存在：{target}",
            "hint": "可以用 brain_list_projects 查看现有项目",
        }
    try:
        target.mkdir(parents=False, exist_ok=False)
    except OSError as exc:
        return {"ok": False, "error": "CREATE_FAILED", "message": str(exc)}
    git_initialized = False
    if git_init:
        try:
            result = subprocess.run(
                ["git", "init", "-q"],
                cwd=str(target),
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode != 0:
                shutil.rmtree(target, ignore_errors=True)
                return {
                    "ok": False,
                    "error": "GIT_INIT_FAILED",
                    "message": (result.stderr or result.stdout or "git init 失败").strip(),
                }
            git_initialized = True
        except (OSError, subprocess.SubprocessError) as exc:
            shutil.rmtree(target, ignore_errors=True)
            return {"ok": False, "error": "GIT_INIT_FAILED", "message": str(exc)}
    return {
        "ok": True,
        "project": {
            "name": raw,
            "path": str(target),
            "is_git": git_initialized,
            "branch": _git_branch(target) if git_initialized else "",
        },
    }


class _LogVersion(NamedTuple):
    """文件替换可能保留修改时间和大小，因此同时检查文件身份和状态变更时间。"""

    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int

    @classmethod
    def from_stat(cls, stat: os.stat_result) -> _LogVersion:
        return cls(stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def _session_files(limit: int | None = None) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    codex_home = _codex_home()
    roots = (
        ("codex", codex_home / "sessions", "**/rollout-*.jsonl"),
        ("codex", codex_home / "archived_sessions", "**/*.jsonl"),
        ("claude", _claude_projects_dir(), "*/*.jsonl"),
    )
    # 不缓存目录清单。每次枚举都可见新增、删除、迁移和原地追加的日志。
    for engine, root, pattern in roots:
        try:
            for path in root.glob(pattern):
                try:
                    stat = path.stat()
                except OSError:
                    continue
                if stat.st_size > 0:
                    items.append({
                        "engine": engine, "path": path, "mtime": stat.st_mtime,
                        "size": stat.st_size, "version": _LogVersion.from_stat(stat),
                    })
        except OSError:
            continue
    items.sort(key=lambda item: item["version"].mtime_ns, reverse=True)
    return items if limit is None else items[:limit]


def _codex_head(path: Path) -> dict[str, Any]:
    session_id = ""
    cwd = ""
    title = ""
    created_at = 0.0
    for row in _iter_json_lines(path, max_lines=160, raise_io_errors=True):
        row_type = str(row.get("type") or "")
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        if row_type == "session_meta":
            session_id = str(payload.get("id") or payload.get("session_id") or session_id)
            cwd = str(payload.get("cwd") or cwd)
            created_at = _parse_timestamp(payload.get("timestamp")) or _parse_timestamp(
                row.get("timestamp")
            ) or created_at
        elif row_type == "response_item" and not title:
            if payload.get("type") == "message" and payload.get("role") == "user":
                text = _content_text(payload.get("content"))
                if text and not _looks_injected(text):
                    title = _shorten(text, 80)
        if session_id and cwd and title:
            break
    if not session_id:
        match = _UUID_RE.search(path.name)
        session_id = match.group(1) if match else path.stem
    return {"session_id": session_id, "cwd": cwd, "title": title, "created_at": created_at}


def _claude_head(path: Path) -> dict[str, Any]:
    session_id = path.stem
    cwd = ""
    title = ""
    created_at = 0.0
    for row in _iter_json_lines(path, max_lines=160, raise_io_errors=True):
        sid = row.get("sessionId")
        if isinstance(sid, str) and sid:
            session_id = sid
        if isinstance(row.get("cwd"), str) and row.get("cwd"):
            cwd = str(row["cwd"])
        timestamp = _parse_timestamp(row.get("timestamp"))
        if timestamp and not created_at:
            created_at = timestamp
        row_type = str(row.get("type") or "")
        if not title and row_type == "summary" and isinstance(row.get("summary"), str):
            title = _shorten(str(row["summary"]), 80)
        if not title and row_type == "user":
            message = row.get("message") if isinstance(row.get("message"), dict) else {}
            text = _content_text(message.get("content"))
            if text and not _looks_injected(text):
                title = _shorten(text, 80)
        if title and cwd:
            break
    return {"session_id": session_id, "cwd": cwd, "title": title, "created_at": created_at}


@lru_cache(maxsize=16384)
def _cached_head(engine: str, path: Path, version: _LogVersion) -> dict[str, Any]:
    return _codex_head(path) if engine == "codex" else _claude_head(path)


def _session_head(engine: str, path: Path, version: _LogVersion | None = None) -> dict[str, Any]:
    try:
        return _cached_head(engine, path, version or _LogVersion.from_stat(path.stat())).copy()
    except OSError:
        # 正在轮换或暂时不可读的日志不能把文件名作为真实 ID 写入缓存。
        return {}


_ROLLOUT_RUNNING_WINDOW_SECONDS = 15 * 60


def _reversed_lines(path: Path) -> Iterator[bytes]:
    """按块自后向前读取 JSONL。跨块的长行拼好后再解码，避免截断多字节字符。"""
    with path.open("rb") as stream:
        end = stream.seek(0, os.SEEK_END)
        parts: list[bytes] = []
        while end:
            start = max(0, end - 64 * 1024)
            stream.seek(start)
            lines = stream.read(end - start).split(b"\n")
            if len(lines) > 1:
                yield b"".join((lines[-1], *reversed(parts)))
                yield from reversed(lines[1:-1])
                parts.clear()
            parts.append(lines[0])
            end = start
        if parts:
            yield b"".join(reversed(parts))


@lru_cache(maxsize=512)
def _last_rollout_running(path: Path, version: _LogVersion) -> bool:
    for line in _reversed_lines(path):
        if not line.strip():
            continue
        try:
            row = json.loads(line.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("type") != "event_msg":
            continue
        payload = row.get("payload")
        event_type = str(payload.get("type")) if isinstance(payload, dict) else ""
        if event_type == "task_started":
            return True
        if event_type in {"task_complete", "turn_aborted", "task_failed"}:
            return False
    return False


def _codex_rollout_running(
    path: Path, *, now: float | None = None, version: _LogVersion | None = None,
) -> bool:
    # 缓存最后一条任务事件，过期判断仍需随当前时间刷新。
    try:
        version = version or _LogVersion.from_stat(path.stat())
        current = time.time() if now is None else float(now)
        if current - version.mtime_ns / 1e9 >= _ROLLOUT_RUNNING_WINDOW_SECONDS:
            return False
        return _last_rollout_running(path, version)
    except OSError:
        return False


def _active_task_map(cfg: HubConfig) -> dict[str, dict[str, Any]]:
    mapping: dict[str, dict[str, Any]] = {}
    try:
        listing = tasks.list_tasks(cfg, include_finished=False, limit=100)
    except Exception:  # noqa: BLE001
        return mapping
    for task in listing.get("tasks") or []:
        session_id = str(task.get("session_id") or "")
        if session_id:
            mapping[session_id] = task
    return mapping


def _project_matches(cwd: str, project: str, workspace: Path) -> bool:
    value = str(project or "").strip()
    if not value:
        return True
    if not cwd:
        return False
    candidate = Path(cwd).expanduser()
    raw = Path(value).expanduser()
    has_separator = os.sep in value or (os.altsep is not None and os.altsep in value)
    if raw.is_absolute() or has_separator:
        target = raw if raw.is_absolute() else workspace / raw
        try:
            candidate.resolve().relative_to(target.resolve())
            return True
        except (OSError, ValueError):
            return False
    lower = value.lower()
    return candidate.name.lower() == lower or any(
        part.lower() == lower for part in candidate.parts
    )


def _list_sessions(
    cfg: HubConfig,
    *,
    engine: str = "",
    project: str = "",
    query: str = "",
    limit: int = 20,
) -> dict[str, Any]:
    selected_engine = str(engine or "").strip().lower()
    if selected_engine and selected_engine not in ("codex", "claude"):
        return {"ok": False, "error": "INVALID_ENGINE", "message": "engine 只能是 codex 或 claude"}
    workspace = Path(cfg.workspace).expanduser()
    active = _active_task_map(cfg)
    keyword = str(query or "").strip().lower()
    limit_value = max(1, min(int(limit), 100))
    now = time.time()
    sessions: list[dict[str, Any]] = []
    seen_session_ids: set[str] = set()
    for item in _session_files():
        if selected_engine and item["engine"] != selected_engine:
            continue
        head = _session_head(item["engine"], item["path"], item["version"])
        if not head:
            continue
        cwd = head["cwd"]
        if not _project_matches(cwd, project, workspace):
            continue
        session_id = head["session_id"]
        title = head["title"] or (
            f"{item['engine']} 会话 {session_id[:8]}"
        )
        if keyword and keyword not in title.lower() and keyword not in session_id.lower() and keyword not in cwd.lower():
            continue
        if session_id in seen_session_ids:
            continue
        seen_session_ids.add(session_id)
        task = active.get(session_id)
        rollout_running = not task and item["engine"] == "codex" and _codex_rollout_running(
            item["path"], now=now, version=item["version"]
        )
        running = bool(task) or rollout_running
        running_source = "task" if task else ("rollout" if rollout_running else "")
        sessions.append(
            {
                "session_id": session_id,
                "engine": item["engine"],
                "title": title,
                "project": Path(cwd).name if cwd else "",
                "cwd": cwd,
                "updated_at": item["mtime"],
                "updated_at_iso": _iso(item["mtime"]),
                "size_bytes": item["size"],
                "running": running,
                "running_source": running_source,
                "task_id": str(task.get("id") or "") if task else "",
            }
        )
        if len(sessions) >= limit_value:
            break
    return {
        "ok": True,
        "count": len(sessions),
        "sessions": sessions,
    }


@lru_cache(maxsize=128)
def _cached_inspection(engine: str, path: Path, version: _LogVersion) -> dict[str, Any]:
    head = _cached_head(engine, path, version)
    cwd = head["cwd"]
    user_messages = 0
    assistant_messages = 0
    turns = 0
    usage = _empty_bucket()
    last_timestamp = 0.0
    last_role = ""
    last_text = ""
    claude_usage: dict[str, dict[str, Any]] = {}
    for row in _iter_json_lines(path, raise_io_errors=True):
        timestamp = _parse_timestamp(row.get("timestamp"))
        if timestamp:
            last_timestamp = max(last_timestamp, timestamp)
        row_type = str(row.get("type") or "")
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        if engine == "codex":
            if row_type == "session_meta":
                cwd = str(payload.get("cwd") or cwd)
            elif row_type == "response_item" and payload.get("type") == "message":
                role = str(payload.get("role") or "")
                text = _content_text(payload.get("content"))
                if role == "user" and text and not _looks_injected(text):
                    user_messages += 1
                    last_role, last_text = "user", text
                elif role == "assistant" and text:
                    assistant_messages += 1
                    last_role, last_text = "assistant", text
            elif row_type == "event_msg" and payload.get("type") == "task_started":
                turns += 1
            elif row_type == "token_usage_record":
                raw_usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
                values = _codex_usage_values(raw_usage)
                if values:
                    _add_usage(usage, *values)
        else:
            if isinstance(row.get("cwd"), str) and row.get("cwd"):
                cwd = str(row["cwd"])
            message = row.get("message") if isinstance(row.get("message"), dict) else {}
            if row_type == "user":
                text = _content_text(message.get("content"))
                if text and not _looks_injected(text):
                    user_messages += 1
                    turns += 1
                    last_role, last_text = "user", text
            elif row_type == "assistant":
                content = message.get("content")
                text = _content_text(content)
                if text:
                    assistant_messages += 1
                    last_role, last_text = "assistant", text
                raw_usage = message.get("usage") if isinstance(message.get("usage"), dict) else {}
                values = _claude_usage_values(raw_usage)
                if values:
                    key = str(message.get("id") or row.get("uuid") or f"{row_type}-{user_messages}-{assistant_messages}")
                    existing = claude_usage.get(key)
                    if existing is None:
                        claude_usage[key] = {"values": list(values), "timestamp": timestamp or 0.0}
                    else:
                        existing["values"] = [
                            max(left, right) for left, right in zip(existing["values"], values)
                        ]
                        existing["timestamp"] = max(float(existing["timestamp"]), timestamp or 0.0)
    for entry in claude_usage.values():
        _add_usage(usage, *entry["values"])
    updated_at = max(last_timestamp, version.mtime_ns / 1e9)
    return {
        "session_id": head["session_id"],
        "engine": engine,
        "title": head["title"] or f"{engine} 会话 {head['session_id'][:8]}",
        "project": Path(cwd).name if cwd else "",
        "cwd": cwd,
        "file": str(path),
        "created_at": head["created_at"],
        "created_at_iso": _iso(head["created_at"]),
        "updated_at": updated_at,
        "updated_at_iso": _iso(updated_at),
        "size_bytes": version.size,
        "user_messages": user_messages,
        "assistant_messages": assistant_messages,
        "turns": turns,
        "token_usage": usage,
        "last_message": {"role": last_role, "text": _shorten(last_text, 400)},
    }


def _inspect_session_file(engine: str, path: Path) -> dict[str, Any]:
    # 状态查询还会附加随任务变化的运行信息，不要把这些信息写入共享缓存。
    try:
        return deepcopy(_cached_inspection(engine, path, _LogVersion.from_stat(path.stat())))
    except OSError:
        return {}


def _find_session_file(session_id: str) -> tuple[str, Path] | None:
    target = str(session_id or "").strip()
    if not _SESSION_ID_RE.fullmatch(target):
        return None
    # _session_files is sorted by mtime, so duplicate rollout fragments for
    # one logical session resolve to the newest fragment consistently.
    for item in _session_files():
        path = item["path"]
        if _session_head(item["engine"], path, item["version"]).get("session_id") == target:
            return item["engine"], path
    return None


def _session_status(cfg: HubConfig, session_id: str) -> dict[str, Any]:
    raw_id = str(session_id or "").strip()
    if not raw_id:
        return {"ok": False, "error": "EMPTY_SESSION_ID", "message": "缺少会话 id"}
    task: dict[str, Any] | None = None
    try:
        task_result = tasks.get_task(cfg, raw_id)
    except Exception:  # noqa: BLE001
        task_result = {"ok": False}
    if task_result.get("ok") and isinstance(task_result.get("task"), dict):
        task = task_result["task"]
    lookup_id = str(task.get("session_id") or raw_id) if task else raw_id
    found = _find_session_file(lookup_id)
    brain_state = read_json(brain_state_path(cfg.state_dir))
    brain_session_id = str(brain_state.get("session_id") or "")
    session = _inspect_session_file(*found) if found else {}
    if not found or session.get("session_id") != lookup_id:
        if task is None:
            return {
                "ok": False,
                "error": "SESSION_NOT_FOUND",
                "message": f"找不到会话：{raw_id}",
                "hint": "先用 brain_list_sessions 查看可用会话",
            }
        session = {
            "session_id": str(task.get("session_id") or task.get("id") or raw_id),
            "engine": str(task.get("agent") or ""),
            "title": str(task.get("name") or _shorten(str(task.get("prompt") or ""), 80)),
            "project": str(task.get("project_name") or ""),
            "cwd": str(task.get("project") or ""),
            "status": str(task.get("status") or ""),
            "running": str(task.get("status") or "") in ("queued", "running"),
            "running_source": "task",
        }
        return {
            "ok": True,
            "session": session,
            "task": task,
            "brain": {"is_brain_session": False, "turns": 0},
        }
    engine, path = found
    active_task = None
    if (task and task.get("status") in tasks.ACTIVE_STATUSES
            and str(task.get("session_id") or "") == session["session_id"]):
        active_task = task
    else:
        active_task = _active_task_map(cfg).get(session["session_id"])
    rollout_running = not active_task and engine == "codex" and _codex_rollout_running(path)
    running = bool(active_task) or rollout_running
    session["running"] = running
    session["running_source"] = "task" if active_task else ("rollout" if rollout_running else "")
    session["status"] = "running" if running else "idle"
    session["task_id"] = str(active_task.get("id") or "") if active_task else ""
    is_brain = bool(brain_session_id) and session["session_id"] == brain_session_id
    return {
        "ok": True,
        "session": session,
        "task": task,
        "brain": {
            "is_brain_session": is_brain,
            "turns": int(brain_state.get("turns") or 0) if is_brain else 0,
            "conversation_id": str(brain_state.get("conversation_id") or "") if is_brain else "",
        },
    }


def _parse_day(value: str) -> date:
    text = str(value or "").strip()
    if not _DAY_RE.match(text):
        raise ValueError("日期格式应为 YYYY-MM-DD")
    return datetime.strptime(text, "%Y-%m-%d").date()


def _usage_stats(
    cfg: HubConfig,
    *,
    days: int = 7,
    from_day: str = "",
    to_day: str = "",
    engine: str = "",
    project: str = "",
) -> dict[str, Any]:
    selected_engine = str(engine or "").strip().lower()
    if selected_engine and selected_engine not in ("codex", "claude"):
        return {"ok": False, "error": "INVALID_ENGINE", "message": "engine 只能是 codex 或 claude"}
    try:
        end_date = _parse_day(to_day) if str(to_day or "").strip() else date.today()
        if str(from_day or "").strip():
            start_date = _parse_day(from_day)
        else:
            span = max(1, min(int(days), 365))
            start_date = end_date - timedelta(days=span - 1)
    except (ValueError, TypeError) as exc:
        return {"ok": False, "error": "INVALID_DATE_RANGE", "message": str(exc)}
    if start_date > end_date:
        return {"ok": False, "error": "INVALID_DATE_RANGE", "message": "起始日期不能晚于结束日期"}
    start_text = start_date.isoformat()
    end_text = end_date.isoformat()
    cutoff = datetime.combine(start_date, datetime.min.time()).timestamp()
    workspace = Path(cfg.workspace).expanduser()
    total = _empty_bucket()
    by_engine: dict[str, dict[str, int]] = {}
    by_day: dict[str, dict[str, Any]] = {}
    by_project: dict[str, dict[str, Any]] = {}
    unattributed = 0

    def add_record(
        day: str,
        engine_name: str,
        cwd: str,
        values: tuple[int, int, int, int],
    ) -> None:
        nonlocal unattributed
        if not _project_matches(cwd, project, workspace):
            return
        if not cwd:
            unattributed += 1
        _add_usage(total, *values)
        engine_bucket = by_engine.setdefault(engine_name, _empty_bucket())
        _add_usage(engine_bucket, *values)
        day_slice = by_day.setdefault(
            day, {"day": day, "total": _empty_bucket(), "by_engine": {}}
        )
        _add_usage(day_slice["total"], *values)
        day_engine = day_slice["by_engine"].setdefault(engine_name, _empty_bucket())
        _add_usage(day_engine, *values)
        project_key = cwd or "unknown"
        project_slice = by_project.setdefault(
            project_key,
            {
                "project": Path(cwd).name if cwd else "unknown",
                "cwd": cwd,
                "total": _empty_bucket(),
                "by_engine": {},
            },
        )
        _add_usage(project_slice["total"], *values)
        project_engine = project_slice["by_engine"].setdefault(engine_name, _empty_bucket())
        _add_usage(project_engine, *values)

    for item in _session_files(limit=600):
        if float(item["mtime"]) < cutoff:
            continue
        engine_name = item["engine"]
        if selected_engine and engine_name != selected_engine:
            continue
        path = item["path"]
        head = _session_head(engine_name, path, item["version"])
        if not head:
            continue
        cwd = head["cwd"]
        if engine_name == "codex":
            for row in _iter_json_lines(path):
                row_type = str(row.get("type") or "")
                payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
                if row_type == "session_meta":
                    cwd = str(payload.get("cwd") or cwd)
                    continue
                if row_type != "token_usage_record":
                    continue
                timestamp = _parse_timestamp(row.get("timestamp"))
                if timestamp is None:
                    continue
                day = _local_day(timestamp)
                if day < start_text or day > end_text:
                    continue
                raw_usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
                values = _codex_usage_values(raw_usage)
                if values:
                    add_record(day, "codex", cwd, values)
        else:
            claude_usage: dict[str, dict[str, Any]] = {}
            for index, row in enumerate(_iter_json_lines(path)):
                if isinstance(row.get("cwd"), str) and row.get("cwd"):
                    cwd = str(row["cwd"])
                message = row.get("message") if isinstance(row.get("message"), dict) else {}
                raw_usage = message.get("usage") if isinstance(message.get("usage"), dict) else {}
                if not raw_usage:
                    continue
                values = _claude_usage_values(raw_usage)
                if not values:
                    continue
                timestamp = _parse_timestamp(row.get("timestamp"))
                key = str(message.get("id") or row.get("uuid") or f"{path}-{index}")
                existing = claude_usage.get(key)
                if existing is None:
                    claude_usage[key] = {
                        "values": list(values),
                        "timestamp": timestamp or 0.0,
                        "cwd": cwd,
                    }
                else:
                    existing["values"] = [
                        max(left, right) for left, right in zip(existing["values"], values)
                    ]
                    if timestamp:
                        existing["timestamp"] = max(float(existing["timestamp"]), timestamp)
                    if cwd:
                        existing["cwd"] = cwd
            for entry in claude_usage.values():
                timestamp = float(entry.get("timestamp") or 0.0)
                if not timestamp:
                    continue
                day = _local_day(timestamp)
                if day < start_text or day > end_text:
                    continue
                add_record(day, "claude", str(entry.get("cwd") or cwd), tuple(entry["values"]))

    total_out = dict(total)
    input_like = total["input_tokens"] + total["cached_input_tokens"]
    total_out["cache_hit_rate"] = (
        round(total["cached_input_tokens"] / input_like, 4) if input_like > 0 else 0.0
    )
    return {
        "ok": True,
        "from_day": start_text,
        "to_day": end_text,
        "total": total_out,
        "by_engine": by_engine,
        "daily": [by_day[key] for key in sorted(by_day)],
        "projects": sorted(
            by_project.values(), key=lambda item: item["total"]["total_tokens"], reverse=True
        ),
        "unattributed_calls": unattributed,
    }


def _create_session(
    cfg: HubConfig,
    *,
    prompt: str,
    agent: str = "",
    project: str = "",
    name: str = "",
    permission: str = "",
) -> dict[str, Any]:
    text = str(prompt or "").strip()
    if not text:
        return {"ok": False, "error": "EMPTY_PROMPT", "message": "会话指令不能为空"}
    selected_agent = str(agent or "").strip() or cfg.agent
    selected_project = str(project or "").strip() or str(cfg.project)
    return tasks.start_task(
        cfg,
        agent=selected_agent,
        project=selected_project,
        prompt=text,
        name=name,
        permission=permission,
    )


def build_brain_server(cfg: HubConfig | None = None):
    server_class = _server_class()
    app = server_class(
        name="say-pilot-brain",
        instructions="say-pilot 大脑专用工具：查看本机状态、项目和会话，统计 token 用量，以及新建项目或 worker 会话。",
    )

    def current() -> HubConfig:
        return cfg if cfg is not None else HubConfig.load()

    @app.tool(
        name="brain_computer_status",
        description="查看当前电脑状态：CPU、负载、内存、磁盘、运行时间、hub 配置、活跃任务与待审批数量。",
    )
    def brain_computer_status() -> dict[str, Any]:
        try:
            return _computer_status(current())
        except Exception as exc:  # noqa: BLE001 - 工具错误以结构化结果返回
            return _error(exc)

    @app.tool(
        name="brain_list_projects",
        description="列出大脑工作区项目，并补充当前仍有 Codex 会话的外部项目：名称、路径、Git 分支、更新时间、活跃任务数和运行中会话数；可选用 include_git_status 查看未提交变更。",
    )
    def brain_list_projects(include_git_status: bool = False, limit: int = 200) -> dict[str, Any]:
        try:
            return _list_projects(
                current(),
                include_git_status=include_git_status,
                include_session_projects=True,
                limit=limit,
            )
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @app.tool(
        name="brain_create_project",
        description="在工作区下新建项目目录；只有用户明确要求新建项目时使用。git_init=true 时同时执行 git init。",
    )
    def brain_create_project(name: str, git_init: bool = False) -> dict[str, Any]:
        try:
            return _create_project(current(), name, git_init=git_init)
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @app.tool(
        name="brain_list_sessions",
        description="列出 Codex / Claude 的历史会话（按最近活动倒序），可按 engine、project、关键词 query 筛选；包含运行状态。",
    )
    def brain_list_sessions(
        engine: str = "", project: str = "", query: str = "", limit: int = 20
    ) -> dict[str, Any]:
        try:
            return _list_sessions(
                current(),
                engine=engine,
                project=project,
                query=query,
                limit=limit,
            )
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @app.tool(
        name="brain_session_status",
        description="查看指定会话的状态、项目、消息数、token 用量与最近活动；也支持传 hub 任务 id。",
    )
    def brain_session_status(session_id: str) -> dict[str, Any]:
        try:
            return _session_status(current(), session_id)
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @app.tool(
        name="brain_token_usage",
        description=(
            "统计 Codex / Claude 的 token 用量。默认最近 days 天，也可用 from_day/to_day（YYYY-MM-DD）指定范围；"
            "可按 engine、project 过滤，返回总量、每日趋势、分引擎和分项目统计。"
        ),
    )
    def brain_token_usage(
        days: int = 7,
        from_day: str = "",
        to_day: str = "",
        engine: str = "",
        project: str = "",
    ) -> dict[str, Any]:
        try:
            return _usage_stats(
                current(),
                days=days,
                from_day=from_day,
                to_day=to_day,
                engine=engine,
                project=project,
            )
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @app.tool(
        name="brain_create_session",
        description=(
            "为 worker 新建一个会话并下发任务：默认使用当前配置的 agent 和项目，可覆盖 agent、project、name、permission。"
            "返回任务 id，之后用 hub_task_status / hub_wait_task 查看结果。"
        ),
    )
    def brain_create_session(
        prompt: str,
        agent: str = "",
        project: str = "",
        name: str = "",
        permission: str = "",
    ) -> dict[str, Any]:
        try:
            return _create_session(
                current(),
                prompt=prompt,
                agent=agent,
                project=project,
                name=name,
                permission=permission,
            )
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @app.tool(name="brain_list_approvals", description="列出当前等待用户处理的审批请求。")
    def brain_list_approvals() -> dict[str, Any]:
        try:
            items = approvals.pending_payload(current().state_dir)
            return {"ok": True, "count": len(items), "approvals": items}
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    return app


def main() -> None:
    build_brain_server().run()


if __name__ == "__main__":
    main()
