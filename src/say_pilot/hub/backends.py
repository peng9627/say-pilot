"""Codex / Claude CLI 的调用方式、MCP 注入与输出解析。"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from collections.abc import Callable
from typing import Any

from .config import PERMISSION_MODES

MCP_SERVER_NAME = "say_pilot_hub"
HUB_TOOL_NAMES = (
    "hub_list_agents",
    "hub_list_projects",
    "hub_start_task",
    "hub_task_status",
    "hub_wait_task",
    "hub_list_tasks",
    "hub_send_task_message",
    "hub_cancel_task",
    "hub_task_output",
)
CLAUDE_HUB_TOOLS = tuple(f"mcp__{MCP_SERVER_NAME}__{name}" for name in HUB_TOOL_NAMES)
BRAIN_MCP_SERVER_NAME = "say_pilot_brain"
BRAIN_TOOL_NAMES = (
    "brain_computer_status",
    "brain_list_projects",
    "brain_create_project",
    "brain_list_sessions",
    "brain_session_status",
    "brain_token_usage",
    "brain_create_session",
    "brain_list_approvals",
)
CLAUDE_BRAIN_TOOLS = tuple(
    f"mcp__{BRAIN_MCP_SERVER_NAME}__{name}" for name in BRAIN_TOOL_NAMES
)
DESKTOP_MCP_SERVER_NAME = "say_pilot"
DESKTOP_TOOL_NAMES = (
    "permissions",
    "list_windows",
    "open_target",
    "begin_task",
    "task_status",
    "finish_task",
    "verify_task",
    "stop_task",
    "confirm_action",
    "phone_list_devices",
    "phone_screenshot",
    "phone_start_session",
    "phone_send_instruction",
    "phone_session_status",
    "phone_session_step",
    "phone_cancel_session",
    "phone_confirm",
    "phone_tap",
    "phone_swipe",
    "phone_input_text",
    "phone_nav",
    "phone_launch_app",
    "get_ui_tree",
    "act",
    "quick",
    "act_sequence",
    "voice_listen",
    "voice_next",
    "voice_speak",
    "voice_auto_start",
    "voice_auto_stop",
    "voice_auto_status",
    "screenshot",
    "wait_change",
    "register_points",
)
CLAUDE_DESKTOP_TOOLS = tuple(
    f"mcp__{DESKTOP_MCP_SERVER_NAME}__{name}" for name in DESKTOP_TOOL_NAMES
)

_HUB_ENV_KEYS = (
    "SAY_PILOT_HUB_AGENT",
    "SAY_PILOT_HUB_BRAIN_MODEL",
    "SAY_PILOT_HUB_PROJECT",
    "SAY_PILOT_HUB_WORKSPACE",
    "SAY_PILOT_HUB_STATE_DIR",
    "SAY_PILOT_HUB_CODEX_BIN",
    "SAY_PILOT_HUB_CLAUDE_BIN",
    "SAY_PILOT_HUB_CODEX_SANDBOX",
    "SAY_PILOT_HUB_CLAUDE_PERMISSION_MODE",
    "SAY_PILOT_HUB_BRAIN_PERMISSION",
    "SAY_PILOT_HUB_MAX_CONCURRENT",
    "SAY_PILOT_HUB_BRAIN_TIMEOUT",
    "SAY_PILOT_HUB_APPROVAL_TIMEOUT",
)
_CHILD_ENV_STRIP = (
    "CODEX_THREAD_ID",
    "CODEX_SESSION_ID",
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
)


def _is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _override_cli(override: str) -> str | None:
    value = (override or "").strip()
    if not value:
        return None
    candidate = Path(value).expanduser()
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    if os.sep not in value and (os.altsep is None or os.altsep not in value):
        found = shutil.which(value)
        if found:
            return found
    return None


def find_codex_cli(override: str = "") -> str | None:
    selected = _override_cli(override)
    if selected:
        return selected
    found = shutil.which("codex")
    if found:
        return found
    if sys.platform == "darwin":
        candidates = (
            Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"),
            Path.home() / "Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
        )
        for candidate in candidates:
            if _is_executable(candidate):
                return str(candidate)
    return None


def _version_key(name: str) -> tuple[int, ...]:
    parts: list[int] = []
    for piece in name.split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def find_claude_cli(override: str = "") -> str | None:
    """优先复用 Claude 桌面应用内置 CLI，找不到时再回退到 PATH。"""
    selected = _override_cli(override)
    if selected:
        return selected
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / "Claude-3p" / "claude-code"
        try:
            versions = sorted(
                (entry for entry in base.iterdir() if entry.is_dir()),
                key=lambda entry: _version_key(entry.name),
                reverse=True,
            )
        except OSError:
            versions = []
        for version in versions:
            candidate = version / "claude.app" / "Contents" / "MacOS" / "claude"
            if _is_executable(candidate):
                return str(candidate)
    found = shutil.which("claude")
    if found:
        return found
    for candidate in (
        Path.home() / ".local" / "bin" / "claude",
        Path.home() / ".claude" / "local" / "claude",
    ):
        if _is_executable(candidate):
            return str(candidate)
    return None


def host_creds_env() -> dict[str, str]:
    """Claude 桌面端未暴露给 CLI 时，读取本机 host-creds 的环境变量。"""
    if sys.platform != "darwin":
        return {}
    base = Path.home() / "Library" / "Application Support" / "Claude-3p"
    try:
        files = sorted(
            base.glob("host-creds-*.json"),
            key=lambda entry: entry.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return {}
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        env = data.get("env") if isinstance(data, dict) else None
        if not isinstance(env, dict):
            continue
        out = {
            str(key): value
            for key, value in env.items()
            if isinstance(key, str) and isinstance(value, str)
        }
        if out:
            return out
    return {}


def child_env(agent: str | None = None, *, include_src: bool = False) -> dict[str, str]:
    env = dict(os.environ)
    for name in _CHILD_ENV_STRIP:
        env.pop(name, None)
    if include_src:
        src = Path(__file__).resolve().parents[2]
        current = env.get("PYTHONPATH", "")
        parts = [part for part in current.split(os.pathsep) if part]
        if str(src) not in parts:
            parts.insert(0, str(src))
        env["PYTHONPATH"] = os.pathsep.join(parts)
    if agent == "claude":
        for key, value in host_creds_env().items():
            env.setdefault(key, value)
    return env


def hub_mcp_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "mcp"]
    return [sys.executable, "-m", "say_pilot.hub", "mcp"]


def brain_mcp_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "brain-mcp"]
    return [sys.executable, "-m", "say_pilot.hub", "brain-mcp"]


def desktop_mcp_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "desktop-mcp"]
    return [sys.executable, "-m", "say_pilot.mcp_server"]


def desktop_mcp_env() -> dict[str, str]:
    out: dict[str, str] = {}
    for name in ("SAY_PILOT_CONFIG", "SAY_PILOT_HOME"):
        value = os.environ.get(name, "").strip()
        if value:
            out[name] = value
    return out


def mcp_passthrough_env() -> dict[str, str]:
    out: dict[str, str] = {}
    config = os.environ.get("SAY_PILOT_CONFIG", "").strip()
    if config:
        out["SAY_PILOT_CONFIG"] = config
    for name in _HUB_ENV_KEYS:
        value = os.environ.get(name, "").strip()
        if value:
            out[name] = value
    return out


def _codex_server_args(
    server_name: str, command: list[str], env_extra: dict[str, str] | None
) -> list[str]:
    args: list[str] = [
        "-c",
        f"mcp_servers.{server_name}.command={json.dumps(command[0])}",
        "-c",
        f"mcp_servers.{server_name}.args={json.dumps(command[1:])}",
    ]
    for key in sorted(env_extra or {}):
        args += [
            "-c",
            f"mcp_servers.{server_name}.env.{key}={json.dumps((env_extra or {})[key])}",
        ]
    return args


def codex_mcp_args(env_extra: dict[str, str]) -> list[str]:
    return _codex_server_args(MCP_SERVER_NAME, hub_mcp_command(), env_extra)


def brain_codex_mcp_args(env_extra: dict[str, str]) -> list[str]:
    return _codex_server_args(BRAIN_MCP_SERVER_NAME, brain_mcp_command(), env_extra)


def desktop_codex_mcp_args() -> list[str]:
    return _codex_server_args(
        DESKTOP_MCP_SERVER_NAME, desktop_mcp_command(), desktop_mcp_env()
    )


def _claude_server_entry(
    command: list[str], env_extra: dict[str, str] | None = None
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "type": "stdio",
        "command": command[0],
        "args": command[1:],
    }
    if env_extra:
        entry["env"] = env_extra
    return entry


def claude_mcp_json(env_extra: dict[str, str], *, include_desktop: bool = True) -> str:
    servers: dict[str, Any] = {
        MCP_SERVER_NAME: _claude_server_entry(hub_mcp_command(), env_extra),
        BRAIN_MCP_SERVER_NAME: _claude_server_entry(brain_mcp_command(), env_extra),
    }
    if include_desktop:
        servers[DESKTOP_MCP_SERVER_NAME] = _claude_server_entry(
            desktop_mcp_command(), desktop_mcp_env()
        )
    return json.dumps({"mcpServers": servers}, ensure_ascii=False)


def claude_desktop_mcp_json() -> str:
    servers: dict[str, Any] = {
        DESKTOP_MCP_SERVER_NAME: _claude_server_entry(
            desktop_mcp_command(), desktop_mcp_env()
        ),
    }
    return json.dumps({"mcpServers": servers}, ensure_ascii=False)


def cli_argv(cli: str, args: list[str]) -> list[str]:
    if sys.platform == "win32" and cli.lower().endswith((".cmd", ".bat")):
        return ["cmd", "/c", cli, *args]
    return [cli, *args]


CODEX_PERMISSION_SANDBOX = {
    "request": "workspace-write",
    "auto-review": "workspace-write",
    "full-access": "danger-full-access",
}


def _codex_permission_args(mode: str, *, resume: bool) -> list[str]:
    if resume:
        args = ["-c", f'sandbox_mode="{CODEX_PERMISSION_SANDBOX[mode]}"']
        if mode == "full-access":
            return args + ["-c", 'approval_policy="never"']
        reviewer = "user" if mode == "request" else "auto-review"
        return args + ["-c", 'approval_policy="on-request"', "--approvals-reviewer", reviewer]
    if mode == "full-access":
        return ["-c", 'approval_policy="never"']
    if mode == "auto-review":
        return ["--approve-for-me"]
    return ["-c", 'approval_policy="on-request"', "--approvals-reviewer", "user"]


def _codex_mcp_approval_args(include_hub: bool) -> list[str]:
    # codex exec 没有交互审批界面，MCP 工具调用默认会被直接拒绝；这里放行 say-pilot 自己的 MCP 服务。
    servers = [DESKTOP_MCP_SERVER_NAME]
    if include_hub:
        servers = [MCP_SERVER_NAME, BRAIN_MCP_SERVER_NAME, DESKTOP_MCP_SERVER_NAME]
    args: list[str] = []
    for name in servers:
        args += ["-c", f'mcp_servers.{name}.default_tools_approval_mode="approve"']
    return args


def build_codex_command(
    cli: str,
    *,
    project: str | Path,
    session_id: str = "",
    sandbox: str = "workspace-write",
    brain: bool = False,
    permission: str = "",
    model: str = "",
    mcp_env: dict[str, str] | None = None,
    last_message_file: str | Path | None = None,
) -> list[str]:
    mode = (permission or "").strip().lower()
    if mode and mode not in PERMISSION_MODES:
        raise ValueError(f"不支持的权限档位：{mode}")
    if mode:
        sandbox = CODEX_PERMISSION_SANDBOX[mode]
    args: list[str] = ["exec"]
    if session_id:
        args += ["resume", session_id, "--json", "--skip-git-repo-check"]
        if model:
            args += ["-m", model]
        if mode:
            args += _codex_permission_args(mode, resume=True)
        elif brain:
            args += ["-c", 'approval_policy="never"']
        else:
            args += ["--approvals-reviewer", "auto-review"]
    else:
        args += [
            "--json",
            "--skip-git-repo-check",
            "-C",
            str(project),
        ]
        if mode != "auto-review":
            args += ["-s", sandbox]
        if model:
            args += ["-m", model]
        if mode:
            args += _codex_permission_args(mode, resume=False)
        elif brain:
            args += ["-c", 'approval_policy="never"']
        else:
            args += ["--approve-for-me"]
    if mode in ("request", "auto-review"):
        args += _codex_mcp_approval_args(include_hub=brain and mcp_env is not None)
    if brain and mcp_env is not None:
        args += codex_mcp_args(mcp_env)
        args += brain_codex_mcp_args(mcp_env)
    args += desktop_codex_mcp_args()
    if last_message_file is not None:
        args += ["-o", str(last_message_file)]
    return cli_argv(cli, args)


def build_claude_command(
    cli: str,
    *,
    session_id: str = "",
    brain: bool = False,
    permission_mode: str = "auto",
    permission: str = "",
    model: str = "",
    mcp_env: dict[str, str] | None = None,
) -> list[str]:
    mode = (permission or "").strip().lower()
    if mode and mode not in PERMISSION_MODES:
        raise ValueError(f"不支持的权限档位：{mode}")
    if mode == "auto-review":
        raise ValueError("Claude 不支持「帮我批准」：Claude CLI 没有自动评审子代理")
    args = ["-p", "--input-format", "text", "--output-format", "stream-json", "--verbose"]
    if session_id:
        args += ["--resume", session_id]
    if model:
        args += ["--model", model]
    if brain:
        if mcp_env is not None:
            args += ["--mcp-config", claude_mcp_json(mcp_env)]
        else:
            args += ["--mcp-config", claude_desktop_mcp_json()]
        if mode == "full-access":
            args += ["--dangerously-skip-permissions"]
        else:
            args += ["--permission-mode", "dontAsk", "--permission-prompts", "none"]
            args += [
                "--allowedTools",
                *CLAUDE_HUB_TOOLS,
                *CLAUDE_BRAIN_TOOLS,
                *CLAUDE_DESKTOP_TOOLS,
            ]
    else:
        args += ["--mcp-config", claude_desktop_mcp_json()]
        if mode == "full-access" or (not mode and permission_mode == "auto"):
            args += ["--dangerously-skip-permissions"]
        elif mode == "request":
            args += ["--permission-mode", "manual", "--permission-prompts", "none"]
        else:
            args += ["--permission-mode", permission_mode, "--permission-prompts", "none"]
    return cli_argv(cli, args)


@dataclass
class ParsedOutput:
    answer: str = ""
    session_id: str = ""
    is_error: bool = False
    error: str = ""
    soft_error: str = ""
    completed: bool = False


def parse_codex_stream(text: str) -> ParsedOutput:
    parsed = ParsedOutput()
    saw_json = False
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        saw_json = True
        kind = obj.get("type")
        if kind == "thread.started":
            parsed.session_id = str(obj.get("thread_id") or parsed.session_id)
        elif kind == "item.completed":
            item = obj.get("item")
            if not isinstance(item, dict):
                continue
            item_type = item.get("type")
            if item_type == "agent_message":
                value = str(item.get("text") or "").strip()
                if value:
                    parsed.answer = value
            elif item_type == "error":
                severity = str(item.get("severity") or "").lower()
                message = str(item.get("message") or "").strip()
                if message and severity != "warning" and not parsed.soft_error:
                    parsed.soft_error = message
        elif kind == "turn.failed":
            detail = obj.get("error")
            if isinstance(detail, dict):
                message = str(detail.get("message") or "").strip()
            else:
                message = str(detail or "").strip()
            parsed.is_error = True
            parsed.error = message or parsed.error or "Codex turn failed"
        elif kind == "turn.completed":
            parsed.completed = True
        elif kind == "error":
            message = str(obj.get("message") or "").strip()
            if message and not parsed.soft_error:
                parsed.soft_error = message
    if not saw_json:
        parsed.answer = str(text or "").strip()
    return parsed


def parse_claude_stream(text: str) -> ParsedOutput:
    parsed = ParsedOutput()
    saw_json = False
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        saw_json = True
        kind = obj.get("type")
        if kind == "system" and obj.get("subtype") == "init":
            parsed.session_id = str(obj.get("session_id") or parsed.session_id)
        elif kind == "assistant":
            message = obj.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            pieces: list[str] = []
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        piece = str(block.get("text") or "")
                        if piece.strip():
                            pieces.append(piece)
            if pieces:
                parsed.answer = "".join(pieces).strip()
        elif kind == "result":
            parsed.session_id = str(obj.get("session_id") or parsed.session_id)
            result_text = obj.get("result")
            if isinstance(result_text, str) and result_text.strip():
                parsed.answer = result_text.strip()
            parsed.completed = True
            if obj.get("is_error"):
                parsed.is_error = True
                parsed.error = str(result_text or obj.get("subtype") or "Claude CLI 返回错误").strip()
    if not saw_json:
        whole = str(text or "").strip()
        if whole.startswith("{"):
            try:
                obj = json.loads(whole)
            except ValueError:
                obj = None
            if isinstance(obj, dict):
                result_text = obj.get("result")
                if isinstance(result_text, str):
                    parsed.answer = result_text.strip()
                parsed.session_id = str(obj.get("session_id") or "")
                parsed.is_error = bool(obj.get("is_error"))
                if parsed.is_error:
                    parsed.error = parsed.answer or "Claude CLI 返回错误"
                return parsed
        parsed.answer = whole
    return parsed


def parse_agent_output(agent: str, text: str) -> ParsedOutput:
    if agent == "claude":
        return parse_claude_stream(text)
    return parse_codex_stream(text)


@dataclass
class AgentRunResult:
    ok: bool
    answer: str = ""
    session_id: str = ""
    exit_code: int | None = None
    error: str = ""
    stderr_tail: str = ""
    elapsed_ms: int = 0
    timed_out: bool = False
    timings: dict[str, Any] = field(default_factory=dict)
    stdout: str = field(default="", repr=False)


class _CliRun:
    def __init__(self, proc: subprocess.Popen) -> None:
        self.proc = proc

    def interrupt(self) -> bool:
        _terminate(self.proc, grace=0.2)
        return True

    def stop_process(self) -> None:
        _terminate(self.proc, grace=0.1)


def _terminate(proc: subprocess.Popen, grace: float = 2.0) -> None:
    if proc.poll() is not None:
        return
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass
    else:
        try:
            stopped = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10.0,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if stopped.returncode != 0:
                proc.terminate()
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.terminate()
            except OSError:
                pass
    try:
        proc.wait(timeout=grace)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        pass


def run_once(
    cmd: list[str],
    *,
    prompt: str,
    cwd: str | Path,
    agent: str,
    timeout: float,
    codex_last_file: str | Path | None = None,
    env: dict[str, str] | None = None,
    on_run: Callable[[Any], None] | None = None,
) -> AgentRunResult:
    started = time.monotonic()
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "env": env,
    }
    if os.name == "posix":
        kwargs["start_new_session"] = True
    else:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.Popen(cmd, **kwargs)
    except OSError as exc:
        return AgentRunResult(
            ok=False,
            error=f"无法启动 {agent} CLI：{exc}",
            elapsed_ms=int((time.monotonic() - started) * 1000),
        )
    if on_run is not None:
        try:
            on_run(_CliRun(proc))
        except Exception:
            pass
    timed_out = False
    try:
        stdout, stderr = proc.communicate(input=prompt, timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _terminate(proc)
        try:
            stdout, stderr = proc.communicate(timeout=2.0)
        except subprocess.TimeoutExpired:
            stdout, stderr = "", ""
    elapsed_ms = int((time.monotonic() - started) * 1000)
    parsed = parse_agent_output(agent, stdout or "")
    if codex_last_file is not None and agent == "codex":
        last = Path(codex_last_file)
        try:
            if last.is_file():
                content = last.read_text(encoding="utf-8", errors="replace").strip()
                if content:
                    parsed.answer = content
                last.unlink(missing_ok=True)
        except OSError:
            pass
    stderr_tail = (stderr or "").strip()[-2000:]
    answer = (parsed.answer or "").strip()
    if timed_out:
        return AgentRunResult(
            ok=False, answer=answer, session_id=parsed.session_id, exit_code=proc.returncode,
            error=f"{agent} CLI 超时（{int(timeout)} 秒）", stderr_tail=stderr_tail,
            elapsed_ms=elapsed_ms, timed_out=True, stdout=stdout or "",
        )
    ok = proc.returncode == 0 and not parsed.is_error and bool(answer)
    error = ""
    if not ok:
        if parsed.error:
            error = parsed.error
        elif parsed.soft_error:
            error = parsed.soft_error
        elif proc.returncode != 0:
            error = stderr_tail or f"{agent} CLI 退出码 {proc.returncode}"
        else:
            error = f"{agent} CLI 没有返回内容"
    return AgentRunResult(
        ok=ok, answer=answer, session_id=parsed.session_id, exit_code=proc.returncode,
        error=error, stderr_tail=stderr_tail, elapsed_ms=elapsed_ms, stdout=stdout or "",
    )


__all__ = [
    "AgentRunResult",
    "CLAUDE_HUB_TOOLS",
    "CLAUDE_BRAIN_TOOLS",
    "CLAUDE_DESKTOP_TOOLS",
    "CODEX_PERMISSION_SANDBOX",
    "DESKTOP_MCP_SERVER_NAME",
    "DESKTOP_TOOL_NAMES",
    "BRAIN_MCP_SERVER_NAME",
    "BRAIN_TOOL_NAMES",
    "HUB_TOOL_NAMES",
    "MCP_SERVER_NAME",
    "ParsedOutput",
    "build_claude_command",
    "build_codex_command",
    "brain_codex_mcp_args",
    "brain_mcp_command",
    "child_env",
    "claude_desktop_mcp_json",
    "claude_mcp_json",
    "cli_argv",
    "codex_mcp_args",
    "desktop_codex_mcp_args",
    "desktop_mcp_command",
    "desktop_mcp_env",
    "find_claude_cli",
    "find_codex_cli",
    "host_creds_env",
    "hub_mcp_command",
    "mcp_passthrough_env",
    "parse_agent_output",
    "parse_claude_stream",
    "parse_codex_stream",
    "run_once",
]
