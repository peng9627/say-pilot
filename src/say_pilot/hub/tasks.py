"""hub 任务：创建、查询、续发、取消与状态刷新。"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from ..plugin_config import ConfigError
from ..voice.auto import pid_alive
from .backends import child_env, find_claude_cli, find_codex_cli
from .config import (
    DEFAULT_TASK_PERMISSION,
    HUB_AGENTS,
    HubConfig,
    normalize_agent,
    normalize_permission,
)
from .state import (
    new_task_id,
    now,
    read_json,
    task_log_path,
    task_path,
    tasks_dir,
    valid_task_id,
    write_json,
)

TERMINAL_STATUSES = ("done", "failed", "cancelled")
ACTIVE_STATUSES = ("queued", "running")
MAX_PROMPT_CHARS = 20000


def resolve_project(
    cfg: HubConfig, project: str | Path | None
) -> tuple[Path | None, dict[str, Any] | None]:
    raw = str(project or "").strip()
    if not raw:
        return None, {
            "ok": False,
            "error": "EMPTY_PROJECT",
            "message": "缺少项目名称或路径",
            "hint": "例如 project=\"say-pilot\" 或绝对路径",
        }
    workspace = Path(cfg.workspace).expanduser().resolve()
    candidate = Path(raw).expanduser()
    if candidate.is_absolute():
        target = candidate.resolve()
    else:
        target = (workspace / candidate).resolve()
        try:
            target.relative_to(workspace)
        except ValueError:
            return None, {
                "ok": False,
                "error": "PROJECT_OUTSIDE_WORKSPACE",
                "message": f"项目路径超出工作区：{raw}",
                "hint": f"相对路径必须在工作区 {workspace} 内，或用绝对路径指定其他目录",
            }
    if not target.is_dir():
        return None, {
            "ok": False,
            "error": "PROJECT_NOT_FOUND",
            "message": f"项目目录不存在：{target}",
            "hint": f"可以用 hub_list_projects 查看 {workspace} 下的项目",
        }
    return target, None


def list_projects(cfg: HubConfig, limit: int = 200) -> dict[str, Any]:
    workspace = Path(cfg.workspace).expanduser()
    try:
        entries = sorted(workspace.iterdir(), key=lambda entry: entry.name.lower())
    except OSError:
        return {
            "ok": False,
            "error": "WORKSPACE_NOT_FOUND",
            "message": f"工作区不存在：{workspace}",
            "hint": "检查 SAY_PILOT_HUB_WORKSPACE",
        }
    items: list[dict[str, str]] = []
    for entry in entries:
        if entry.name.startswith(".") or not entry.is_dir():
            continue
        items.append({"name": entry.name, "path": str(entry.resolve())})
        if len(items) >= max(1, min(int(limit), 500)):
            break
    return {"ok": True, "workspace": str(workspace), "projects": items}


def _runner_command(task_id: str) -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "runner", task_id]
    return [sys.executable, "-m", "say_pilot.hub.runner", task_id]


def _spawn_runner(cfg: HubConfig, task_id: str) -> int:
    env = child_env(include_src=True)
    env["SAY_PILOT_HUB_STATE_DIR"] = str(cfg.state_dir)
    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "cwd": str(cfg.state_dir),
        "env": env,
        "close_fds": True,
    }
    if os.name == "posix":
        kwargs["start_new_session"] = True
    else:
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
    proc = subprocess.Popen(_runner_command(task_id), **kwargs)
    return proc.pid


def _iter_tasks(cfg: HubConfig) -> list[dict[str, Any]]:
    folder = tasks_dir(cfg.state_dir)
    try:
        files = sorted(folder.glob("*.json"))
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for path in files:
        if not valid_task_id(path.stem):
            continue
        task = read_json(path)
        if task:
            task.setdefault("id", path.stem)
            out.append(task)
    return out


def refresh_task(cfg: HubConfig, task: dict[str, Any]) -> dict[str, Any]:
    if task.get("status") in TERMINAL_STATUSES:
        return task
    task_id = str(task.get("id") or "")
    if not valid_task_id(task_id):
        return task
    path = task_path(cfg.state_dir, task_id)
    pid = int(task.get("pid") or 0)
    if pid and pid_alive(pid):
        fresh = read_json(path)
        return fresh or task
    fresh = read_json(path)
    if fresh:
        task = fresh
        if task.get("status") in TERMINAL_STATUSES:
            return task
        pid = int(task.get("pid") or 0)
        if pid and pid_alive(pid):
            return task
    created = float(task.get("created_at") or 0)
    if not pid and created and (now() - created) < 5.0:
        return task
    time.sleep(0.08)
    fresh = read_json(path)
    if fresh and fresh.get("status") in TERMINAL_STATUSES:
        return fresh
    if fresh:
        task = fresh
        pid = int(task.get("pid") or 0)
        if pid and pid_alive(pid):
            return task
    if task.get("status") in TERMINAL_STATUSES:
        return task
    timestamp = now()
    task["status"] = "failed"
    task["error"] = task.get("error") or "worker 进程异常退出，未写入最终状态"
    task["finished_at"] = timestamp
    task["updated_at"] = timestamp
    write_json(path, task)
    return task


def _refresh_all(cfg: HubConfig) -> list[dict[str, Any]]:
    return [refresh_task(cfg, task) for task in _iter_tasks(cfg)]


def _active_tasks(cfg: HubConfig, exclude_id: str = "") -> list[dict[str, Any]]:
    active: list[dict[str, Any]] = []
    for task in _refresh_all(cfg):
        if task.get("id") == exclude_id:
            continue
        if task.get("status") in ACTIVE_STATUSES:
            active.append(task)
    return active


def public_task(
    task: dict[str, Any],
    *,
    include_result: bool = True,
    max_result: int = 12000,
) -> dict[str, Any]:
    status = str(task.get("status") or "")
    started = float(task.get("started_at") or 0)
    finished = float(task.get("finished_at") or 0)
    if started:
        end = finished if finished else now()
        elapsed = round(max(0.0, end - started), 2)
    else:
        elapsed = 0.0
    out: dict[str, Any] = {
        "id": task.get("id"),
        "agent": task.get("agent"),
        "project": task.get("project"),
        "project_name": task.get("project_name"),
        "name": task.get("name") or "",
        "permission": (task.get("options") or {}).get("permission") or "",
        "status": status,
        "pid": task.get("pid") or 0,
        "session_id": task.get("session_id") or "",
        "turns": task.get("turns") or 1,
        "prompt": str(task.get("prompt") or "")[:2000],
        "created_at": task.get("created_at") or 0,
        "updated_at": task.get("updated_at") or 0,
        "started_at": started,
        "finished_at": finished,
        "elapsed_seconds": elapsed,
        "exit_code": task.get("exit_code"),
        "error": str(task.get("error") or ""),
        "history_turns": len(task.get("history") or []),
    }
    if include_result:
        result = str(task.get("result") or "")
        if len(result) > max_result:
            out["result"] = result[:max_result]
            out["result_truncated"] = True
        else:
            out["result"] = result
            out["result_truncated"] = False
    return out


def _resolve_cli(cfg: HubConfig, agent: str) -> tuple[str | None, dict[str, Any] | None]:
    if agent == "codex":
        cli = find_codex_cli(cfg.codex_bin)
        if cli:
            return cli, None
        return None, {
            "ok": False,
            "error": "CODEX_CLI_NOT_FOUND",
            "message": "找不到 codex 命令行",
            "hint": "确认 Codex 已安装，或在 say-pilot.conf 里设置 SAY_PILOT_HUB_CODEX_BIN",
        }
    cli = find_claude_cli(cfg.claude_bin)
    if cli:
        return cli, None
    return None, {
        "ok": False,
        "error": "CLAUDE_CLI_NOT_FOUND",
        "message": "找不到 Claude 桌面应用内置 CLI",
        "hint": "确认 Claude 桌面应用已安装并登录，或在 say-pilot.conf 里设置 SAY_PILOT_HUB_CLAUDE_BIN 指定现有 CLI 路径",
    }


def start_task(
    cfg: HubConfig,
    *,
    agent: str,
    project: str | Path | None,
    prompt: str,
    name: str = "",
    permission: str = "",
) -> dict[str, Any]:
    try:
        selected_agent = normalize_agent(agent)
    except ConfigError as exc:
        return {
            "ok": False,
            "error": "INVALID_AGENT",
            "message": str(exc),
            "hint": exc.hint or f"agent 只能是 {' 或 '.join(HUB_AGENTS)}",
        }
    try:
        selected_permission = normalize_permission(permission, default=DEFAULT_TASK_PERMISSION)
    except ConfigError as exc:
        return {
            "ok": False,
            "error": "INVALID_PERMISSION",
            "message": str(exc),
            "hint": exc.hint or "permission 只能是 request、auto-review、full-access",
        }
    if selected_agent == "claude" and selected_permission == "auto-review":
        return {
            "ok": False,
            "error": "PERMISSION_UNSUPPORTED",
            "message": "Claude 不支持「帮我批准」：Claude CLI 没有自动评审子代理",
            "hint": "请改用 request 或 full-access，或把 agent 换成 codex",
        }
    content = str(prompt or "").strip()
    if not content:
        return {"ok": False, "error": "EMPTY_PROMPT", "message": "任务内容不能为空"}
    if len(content) > MAX_PROMPT_CHARS:
        return {
            "ok": False,
            "error": "PROMPT_TOO_LONG",
            "message": f"任务内容超过 {MAX_PROMPT_CHARS} 字符，请拆分成多个任务",
        }
    target, error = resolve_project(cfg, project)
    if error or target is None:
        return error or {"ok": False, "error": "PROJECT_NOT_FOUND", "message": "项目目录无效"}
    active = _active_tasks(cfg)
    if len(active) >= cfg.max_concurrent:
        return {
            "ok": False,
            "error": "TOO_MANY_TASKS",
            "message": f"已有 {len(active)} 个任务在运行，达到并发上限 {cfg.max_concurrent}",
            "hint": "等待任务完成或先取消；也可以调高 SAY_PILOT_HUB_MAX_CONCURRENT",
            "active": [public_task(task, include_result=False) for task in active],
        }
    cli, error = _resolve_cli(cfg, selected_agent)
    if error or not cli:
        return error or {"ok": False, "error": "CLI_NOT_FOUND", "message": "找不到命令行"}

    task_id = new_task_id()
    timestamp = now()
    task: dict[str, Any] = {
        "id": task_id,
        "agent": selected_agent,
        "project": str(target),
        "project_name": target.name,
        "name": str(name or "").strip()[:120],
        "prompt": content,
        "status": "queued",
        "pid": 0,
        "session_id": "",
        "turns": 1,
        "history": [{"at": timestamp, "prompt": content}],
        "created_at": timestamp,
        "updated_at": timestamp,
        "started_at": 0.0,
        "finished_at": 0.0,
        "exit_code": None,
        "result": "",
        "error": "",
        "options": {
            "cli": cli,
            "sandbox": cfg.codex_sandbox,
            "permission_mode": cfg.claude_permission_mode,
            "permission": selected_permission,
            "approval_timeout": cfg.approval_timeout,
        },
    }
    write_json(task_path(cfg.state_dir, task_id), task)
    try:
        pid = _spawn_runner(cfg, task_id)
    except OSError as exc:
        task["status"] = "failed"
        task["error"] = f"无法启动 worker：{exc}"
        task["finished_at"] = now()
        task["updated_at"] = now()
        write_json(task_path(cfg.state_dir, task_id), task)
        return {"ok": False, "error": "SPAWN_FAILED", "message": task["error"], "task": public_task(task)}
    fresh = read_json(task_path(cfg.state_dir, task_id))
    if fresh and fresh.get("status") in TERMINAL_STATUSES:
        return {"ok": True, "task": public_task(fresh, include_result=False)}
    if fresh and fresh.get("status") == "running":
        task = fresh
    task["pid"] = int(task.get("pid") or pid)
    task["status"] = "running"
    task["started_at"] = float(task.get("started_at") or now())
    task["updated_at"] = now()
    write_json(task_path(cfg.state_dir, task_id), task)
    return {"ok": True, "task": public_task(task, include_result=False)}


def get_task(cfg: HubConfig, task_id: str) -> dict[str, Any]:
    if not valid_task_id(task_id):
        return {"ok": False, "error": "TASK_NOT_FOUND", "message": f"找不到任务：{task_id}"}
    task = read_json(task_path(cfg.state_dir, task_id))
    if not task:
        return {"ok": False, "error": "TASK_NOT_FOUND", "message": f"找不到任务：{task_id}"}
    task.setdefault("id", task_id)
    task = refresh_task(cfg, task)
    return {"ok": True, "task": public_task(task)}


def list_tasks(
    cfg: HubConfig,
    *,
    include_finished: bool = True,
    limit: int = 20,
) -> dict[str, Any]:
    tasks = _refresh_all(cfg)
    active = [task for task in tasks if task.get("status") in ACTIVE_STATUSES]
    shown = tasks if include_finished else active
    shown = sorted(shown, key=lambda task: float(task.get("created_at") or 0), reverse=True)
    limit_value = max(1, min(int(limit), 100))
    return {
        "ok": True,
        "tasks": [public_task(task, include_result=False) for task in shown[:limit_value]],
        "active": len(active),
        "total": len(tasks),
        "max_concurrent": cfg.max_concurrent,
    }


def wait_task(
    cfg: HubConfig,
    task_id: str,
    timeout_seconds: float = 60.0,
) -> dict[str, Any]:
    if not valid_task_id(task_id):
        return {"ok": False, "error": "TASK_NOT_FOUND", "message": f"找不到任务：{task_id}"}
    try:
        timeout = float(timeout_seconds)
    except (TypeError, ValueError):
        timeout = 60.0
    timeout = max(0.0, min(timeout, 120.0))
    deadline = time.monotonic() + timeout
    while True:
        path = task_path(cfg.state_dir, task_id)
        task = read_json(path)
        if not task:
            return {"ok": False, "error": "TASK_NOT_FOUND", "message": f"找不到任务：{task_id}"}
        task.setdefault("id", task_id)
        task = refresh_task(cfg, task)
        if task.get("status") in TERMINAL_STATUSES:
            return {"ok": True, "task": public_task(task), "timed_out": False}
        if time.monotonic() >= deadline:
            return {
                "ok": True,
                "task": public_task(task, include_result=False),
                "timed_out": True,
            }
        time.sleep(0.15)


def send_task_message(cfg: HubConfig, task_id: str, message: str) -> dict[str, Any]:
    if not valid_task_id(task_id):
        return {"ok": False, "error": "TASK_NOT_FOUND", "message": f"找不到任务：{task_id}"}
    content = str(message or "").strip()
    if not content:
        return {"ok": False, "error": "EMPTY_MESSAGE", "message": "续发内容不能为空"}
    if len(content) > MAX_PROMPT_CHARS:
        return {
            "ok": False,
            "error": "PROMPT_TOO_LONG",
            "message": f"续发内容超过 {MAX_PROMPT_CHARS} 字符，请拆分",
        }
    path = task_path(cfg.state_dir, task_id)
    task = read_json(path)
    if not task:
        return {"ok": False, "error": "TASK_NOT_FOUND", "message": f"找不到任务：{task_id}"}
    task.setdefault("id", task_id)
    task = refresh_task(cfg, task)
    if task.get("status") in ACTIVE_STATUSES:
        return {
            "ok": False,
            "error": "TASK_RUNNING",
            "message": "任务正在运行，等它结束后再续发",
            "task": public_task(task, include_result=False),
        }
    if not str(task.get("session_id") or "").strip():
        return {
            "ok": False,
            "error": "NO_SESSION",
            "message": "该任务没有可恢复的会话 id",
            "hint": "可以直接用 hub_start_task 新建任务",
        }
    active = _active_tasks(cfg, exclude_id=task_id)
    if len(active) >= cfg.max_concurrent:
        return {
            "ok": False,
            "error": "TOO_MANY_TASKS",
            "message": f"已有 {len(active)} 个任务在运行，达到并发上限 {cfg.max_concurrent}",
            "hint": "等待其他任务完成或先取消",
        }
    timestamp = now()
    history = list(task.get("history") or [])
    history.append({"at": timestamp, "prompt": content})
    task.update({
        "prompt": content,
        "status": "queued",
        "pid": 0,
        "turns": int(task.get("turns") or 1) + 1,
        "history": history,
        "updated_at": timestamp,
        "started_at": 0.0,
        "finished_at": 0.0,
        "exit_code": None,
        "result": "",
        "error": "",
    })
    write_json(path, task)
    try:
        pid = _spawn_runner(cfg, task_id)
    except OSError as exc:
        task["status"] = "failed"
        task["error"] = f"无法启动 worker：{exc}"
        task["finished_at"] = now()
        task["updated_at"] = now()
        write_json(path, task)
        return {"ok": False, "error": "SPAWN_FAILED", "message": task["error"], "task": public_task(task)}
    fresh = read_json(path)
    if fresh and fresh.get("status") in TERMINAL_STATUSES:
        return {"ok": True, "task": public_task(fresh, include_result=False)}
    if fresh and fresh.get("status") == "running":
        task = fresh
    task["pid"] = int(task.get("pid") or pid)
    task["status"] = "running"
    task["started_at"] = float(task.get("started_at") or now())
    task["updated_at"] = now()
    write_json(path, task)
    return {"ok": True, "task": public_task(task, include_result=False)}


def _stop_process(pid: int) -> None:
    if not pid:
        return
    if os.name == "posix":
        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            pass
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if not pid_alive(pid):
                return
            time.sleep(0.05)
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass
        return
    try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            timeout=10.0,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def cancel_task(cfg: HubConfig, task_id: str) -> dict[str, Any]:
    if not valid_task_id(task_id):
        return {"ok": False, "error": "TASK_NOT_FOUND", "message": f"找不到任务：{task_id}"}
    path = task_path(cfg.state_dir, task_id)
    task = read_json(path)
    if not task:
        return {"ok": False, "error": "TASK_NOT_FOUND", "message": f"找不到任务：{task_id}"}
    task.setdefault("id", task_id)
    task = refresh_task(cfg, task)
    if task.get("status") in TERMINAL_STATUSES:
        return {
            "ok": False,
            "error": "TASK_NOT_RUNNING",
            "message": f"任务已结束（{task.get('status')}）",
            "task": public_task(task),
        }
    pid = int(task.get("pid") or 0)
    _stop_process(pid)
    fresh = read_json(path)
    if fresh and fresh.get("status") in TERMINAL_STATUSES:
        return {"ok": True, "task": public_task(fresh)}
    timestamp = now()
    task["status"] = "cancelled"
    task["error"] = task.get("error") or "CANCELLED"
    task["finished_at"] = timestamp
    task["updated_at"] = timestamp
    write_json(path, task)
    return {"ok": True, "task": public_task(task)}


def task_log_tail(cfg: HubConfig, task_id: str, max_chars: int = 8000) -> str:
    if not valid_task_id(task_id):
        return ""
    try:
        text = task_log_path(cfg.state_dir, task_id).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return text[-max(200, min(int(max_chars), 60000)):]


def task_output(cfg: HubConfig, task_id: str, max_chars: int = 8000) -> dict[str, Any]:
    if not valid_task_id(task_id):
        return {"ok": False, "error": "TASK_NOT_FOUND", "message": f"找不到任务：{task_id}"}
    path = task_path(cfg.state_dir, task_id)
    task = read_json(path)
    if not task:
        return {"ok": False, "error": "TASK_NOT_FOUND", "message": f"找不到任务：{task_id}"}
    task.setdefault("id", task_id)
    task = refresh_task(cfg, task)
    return {
        "ok": True,
        "task": public_task(task),
        "log_tail": task_log_tail(cfg, task_id, max_chars),
    }


__all__ = [
    "ACTIVE_STATUSES",
    "TERMINAL_STATUSES",
    "cancel_task",
    "get_task",
    "list_projects",
    "list_tasks",
    "public_task",
    "refresh_task",
    "resolve_project",
    "send_task_message",
    "start_task",
    "task_log_tail",
    "task_output",
    "wait_task",
]
