"""后台任务执行器：``python -m say_pilot.hub.runner <task_id>``。

由 ``tasks.start_task`` / ``send_task_message`` 以独立进程启动，读任务 JSON，
调用对应 CLI，把 stdout 逐行写入日志并增量记录会话 id，最后写回终态。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from ..plugin_config import ConfigError
from .appserver import run_codex_appserver
from .backends import (
    CODEX_PERMISSION_SANDBOX,
    build_claude_command,
    child_env,
    parse_agent_output,
)
from .claude_appserver import run_claude_appserver
from .config import DEFAULT_APPROVAL_TIMEOUT, HubConfig
from .state import (
    now,
    read_json,
    task_log_path,
    task_path,
    valid_task_id,
    write_json,
)

_MAX_CAPTURE_CHARS = 8 * 1024 * 1024


def _state_dir_from_env() -> Path:
    raw = os.environ.get("SAY_PILOT_HUB_STATE_DIR", "").strip()
    if raw:
        return Path(raw).expanduser()
    return HubConfig.load().state_dir


def _log_line(stream: Any, payload: dict[str, Any]) -> None:
    try:
        stream.write(json.dumps(payload, ensure_ascii=False) + "\n")
        stream.flush()
    except OSError:
        pass


def _event_session_id(agent: str, line: str) -> str:
    text = line.strip()
    if not text.startswith("{"):
        return ""
    try:
        obj = json.loads(text)
    except ValueError:
        return ""
    if not isinstance(obj, dict):
        return ""
    if agent == "codex" and obj.get("type") == "thread.started":
        return str(obj.get("thread_id") or "")
    if agent == "claude":
        if obj.get("type") == "system" and obj.get("subtype") == "init":
            return str(obj.get("session_id") or "")
        if obj.get("type") == "result":
            return str(obj.get("session_id") or "")
    return ""


def run_task(task_id: str) -> int:
    if not valid_task_id(task_id):
        print(f"非法任务 id：{task_id}", file=sys.stderr)
        return 2
    try:
        state_dir = _state_dir_from_env()
    except ConfigError as exc:
        print(f"读取 hub 配置失败：{exc}", file=sys.stderr)
        return 1
    path = task_path(state_dir, task_id)
    task = read_json(path)
    if not task:
        print(f"找不到任务：{task_id}", file=sys.stderr)
        return 1
    task.setdefault("id", task_id)
    agent = str(task.get("agent") or "codex")
    project = str(task.get("project") or "")
    prompt = str(task.get("prompt") or "")
    session_id = str(task.get("session_id") or "")
    options = task.get("options") if isinstance(task.get("options"), dict) else {}
    cli = str(options.get("cli") or "")
    permission_value = str(options.get("permission") or "")
    permission = permission_value or "request"
    use_appserver = agent == "codex" or (agent == "claude" and permission == "request")
    timestamp = now()
    task.update({
        "status": "running",
        "pid": os.getpid(),
        "started_at": timestamp,
        "updated_at": timestamp,
        "error": "",
    })
    write_json(path, task)

    log_path = task_log_path(state_dir, task_id)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if use_appserver:
        command = []
    elif agent == "claude":
        command = build_claude_command(
            cli,
            session_id=session_id,
            brain=False,
            permission_mode=str(options.get("permission_mode") or "auto"),
            permission=permission,
        )

    capture: list[str] = []
    captured = 0
    return_code: int | None = None
    spawn_error = ""
    with log_path.open("a", encoding="utf-8") as log_stream:
        _log_line(log_stream, {
            "type": "hub.turn.start",
            "at": timestamp,
            "task_id": task_id,
            "turn": int(task.get("turns") or 1),
            "agent": agent,
            "project": project,
            "resume": bool(session_id),
            "permission": permission,
        })
        if use_appserver:
            def _on_event(event: dict[str, Any]) -> None:
                _log_line(log_stream, {**event, "at": now(), "task_id": task_id})

            def _on_session(thread_id: str) -> None:
                nonlocal session_id
                if thread_id and thread_id != session_id:
                    session_id = thread_id
                    task["session_id"] = session_id
                    task["updated_at"] = now()
                    write_json(path, task)

            runner = run_claude_appserver if agent == "claude" else run_codex_appserver
            runner_kwargs: dict[str, Any] = {
                "prompt": prompt,
                "cwd": project,
                "session_id": session_id,
                "model": str(options.get("model") or ""),
                "timeout": float(options.get("timeout") or 86400.0),
                "approval_timeout": float(
                    options.get("approval_timeout") or DEFAULT_APPROVAL_TIMEOUT
                ),
                "state_dir": state_dir,
                "context": {
                    "source": "task",
                    "agent": agent,
                    "project": Path(project).name,
                    "task_id": task_id,
                    "task_name": str(task.get("name") or ""),
                },
                "env": child_env(agent, include_src=True),
                "own_session": False,
                "on_event": _on_event,
                "on_session": _on_session,
            }
            if agent == "codex":
                codex_permission = (
                    permission_value if permission_value in CODEX_PERMISSION_SANDBOX else "request"
                )
                sandbox = CODEX_PERMISSION_SANDBOX[codex_permission]
                if not permission_value:
                    legacy_sandbox = str(options.get("sandbox") or "")
                    if legacy_sandbox in {"read-only", "workspace-write", "danger-full-access"}:
                        sandbox = legacy_sandbox
                runner_kwargs.update(
                    {
                        "approval_policy": (
                            "never" if codex_permission == "full-access" else "on-request"
                        ),
                        "approvals_reviewer": (
                            "auto_review" if codex_permission == "auto-review" else "user"
                        ),
                        "sandbox": sandbox,
                    }
                )
            run = runner(cli, **runner_kwargs)
            answer = (run.answer or "").strip()
            return_code = run.exit_code
            session_id = run.session_id or session_id
            ok = run.ok
            error = "" if ok else (run.error or f"{agent} 交互执行失败")
        else:
            kwargs: dict[str, Any] = {
                "cwd": project,
                "stdin": subprocess.PIPE,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.STDOUT,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "env": child_env(agent, include_src=True),
                "bufsize": 1,
            }
            # 与 runner 留在同一进程组：取消任务时 killpg 能同时终止 runner 与 CLI 子进程。
            if os.name != "posix":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            try:
                proc = subprocess.Popen(command, **kwargs)
            except OSError as exc:
                spawn_error = f"无法启动 {agent} CLI：{exc}"
                proc = None
            if proc is not None:
                try:
                    assert proc.stdin is not None and proc.stdout is not None
                    try:
                        proc.stdin.write(prompt)
                        proc.stdin.close()
                    except (BrokenPipeError, OSError):
                        pass
                    for line in proc.stdout:
                        log_stream.write(line if line.endswith("\n") else line + "\n")
                        log_stream.flush()
                        if captured < _MAX_CAPTURE_CHARS:
                            capture.append(line)
                            captured += len(line)
                        discovered = _event_session_id(agent, line)
                        if discovered and discovered != session_id:
                            session_id = discovered
                            task["session_id"] = session_id
                            task["updated_at"] = now()
                            write_json(path, task)
                    return_code = proc.wait()
                except Exception as exc:  # noqa: BLE001 - 子进程异常统一转任务失败
                    spawn_error = f"执行 {agent} CLI 失败：{exc}"
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    try:
                        return_code = proc.wait(timeout=5)
                    except Exception:  # noqa: BLE001
                        return_code = None

            output_text = "".join(capture)
            parsed = parse_agent_output(agent, output_text)
            if parsed.session_id:
                session_id = parsed.session_id
            answer = (parsed.answer or "").strip()
            ok = (
                not spawn_error
                and return_code == 0
                and not parsed.is_error
                and bool(answer)
            )
            error = ""
            if not ok:
                if spawn_error:
                    error = spawn_error
                elif parsed.error:
                    error = parsed.error
                elif parsed.soft_error:
                    error = parsed.soft_error
                elif return_code not in (0, None):
                    error = f"{agent} CLI 退出码 {return_code}"
                else:
                    error = f"{agent} CLI 没有返回内容"
    timestamp = now()
    task.update({
        "status": "done" if ok else "failed",
        "session_id": session_id,
        "result": answer if ok else "",
        "error": error,
        "exit_code": return_code,
        "finished_at": timestamp,
        "updated_at": timestamp,
    })
    write_json(path, task)
    with log_path.open("a", encoding="utf-8") as log_stream:
        _log_line(log_stream, {
            "type": "hub.turn.end",
            "at": timestamp,
            "status": task["status"],
            "exit_code": return_code,
            "session_id": session_id,
            "error": error,
        })
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print("用法：say-pilot-hub runner <task_id>", file=sys.stderr)
        return 2
    return run_task(args[0])


if __name__ == "__main__":
    raise SystemExit(main())
