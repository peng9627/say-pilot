"""独立 hub 模式配置：默认大脑 agent、项目目录与并发上限。"""

from __future__ import annotations

import math
import re
import socket
from dataclasses import dataclass
from pathlib import Path

from ..plugin_config import ConfigError, config_path, load_config

HUB_AGENTS = ("codex", "claude")
CODEX_SANDBOXES = ("read-only", "workspace-write", "danger-full-access")
CLAUDE_PERMISSION_MODES = (
    "auto",
    "acceptEdits",
    "bypassPermissions",
    "manual",
    "dontAsk",
    "plan",
)
PERMISSION_MODES = ("request", "auto-review", "full-access")
DEFAULT_BRAIN_PERMISSION = "request"
DEFAULT_TASK_PERMISSION = "request"
DEFAULT_MAX_CONCURRENT = 4
MAX_CONCURRENT_LIMIT = 16
DEFAULT_BRAIN_TIMEOUT = 600.0
DEFAULT_APPROVAL_TIMEOUT = 600.0


def default_workspace() -> Path:
    idea = Path.home() / "IdeaProjects"
    return idea if idea.is_dir() else Path.home()


def default_host_name() -> str:
    try:
        raw = socket.gethostname()
    except OSError:
        raw = ""
    name = raw.split(".")[0].strip()
    return name or "say-pilot"


def normalize_host_id(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", str(value or "").strip()).strip("-_")
    if cleaned:
        return cleaned[:48]
    fallback = re.sub(r"[^a-z0-9_-]+", "-", default_host_name().lower()).strip("-_")
    return (fallback or "say-pilot")[:48]


def normalize_agent(value: str) -> str:
    agent = (value or "").strip().lower()
    if agent not in HUB_AGENTS:
        raise ConfigError(
            f"不支持的 hub agent：{agent or '(空)'}",
            "SAY_PILOT_HUB_AGENT 只能是 codex 或 claude",
        )
    return agent


def normalize_codex_sandbox(value: str) -> str:
    sandbox = (value or "").strip() or "workspace-write"
    if sandbox not in CODEX_SANDBOXES:
        raise ConfigError(
            f"不支持的 Codex 沙箱：{sandbox}",
            "SAY_PILOT_HUB_CODEX_SANDBOX 只能是 read-only、workspace-write 或 danger-full-access",
        )
    return sandbox


def normalize_claude_permission_mode(value: str) -> str:
    mode = (value or "").strip() or "auto"
    if mode not in CLAUDE_PERMISSION_MODES:
        raise ConfigError(
            f"不支持的 Claude 权限模式：{mode}",
            "SAY_PILOT_HUB_CLAUDE_PERMISSION_MODE 只能是 "
            + "、".join(CLAUDE_PERMISSION_MODES),
        )
    return mode


def normalize_permission(value: str, *, default: str = "") -> str:
    """归一化三档执行权限：request（请求批准）/ auto-review（帮我批准）/ full-access（完全访问）。"""
    mode = (value or "").strip().lower()
    if not mode:
        return default
    if mode not in PERMISSION_MODES:
        raise ConfigError(
            f"不支持的权限档位：{mode}",
            "只能是 "
            + "、".join(PERMISSION_MODES)
            + "（request=请求批准，auto-review=帮我批准，full-access=完全访问）",
        )
    return mode


def _parse_int(value: str, name: str, default: int, low: int, high: int) -> int:
    raw = (value or "").strip()
    if not raw:
        return default
    try:
        number = int(raw)
    except ValueError as exc:
        raise ConfigError(f"配置项 {name} 必须是整数", f"{name} 取 {low} 到 {high}") from exc
    if not math.isfinite(number) or number < low or number > high:
        raise ConfigError(f"配置项 {name} 超出范围", f"{name} 取 {low} 到 {high}")
    return number


def _parse_float(value: str, name: str, default: float, low: float, high: float) -> float:
    raw = (value or "").strip()
    if not raw:
        return default
    try:
        number = float(raw)
    except ValueError as exc:
        raise ConfigError(f"配置项 {name} 必须是数字", f"{name} 取 {low} 到 {high} 秒") from exc
    if number < low or number > high:
        raise ConfigError(f"配置项 {name} 超出范围", f"{name} 取 {low} 到 {high} 秒")
    return number


def _text(settings, name: str) -> str:
    return settings.get(name, "").strip()


@dataclass(frozen=True)
class HubConfig:
    agent: str = "codex"
    brain_model: str = ""
    project: Path = Path.cwd()
    workspace: Path = Path.home()
    state_dir: Path = Path.home() / ".config" / "say-pilot" / "hub"
    codex_bin: str = ""
    claude_bin: str = ""
    codex_sandbox: str = "workspace-write"
    claude_permission_mode: str = "auto"
    brain_permission: str = DEFAULT_BRAIN_PERMISSION
    max_concurrent: int = DEFAULT_MAX_CONCURRENT
    brain_timeout: float = DEFAULT_BRAIN_TIMEOUT
    approval_timeout: float = DEFAULT_APPROVAL_TIMEOUT
    cloud_url: str = ""
    cloud_token: str = ""
    web_host: str = "127.0.0.1"
    web_port: int = 8765
    web_users: str = ""
    web_secret: str = ""
    telegram_token: str = ""
    telegram_allowed_users: str = ""
    telegram_proxy: str = ""
    host_id: str = ""
    host_name: str = ""

    def __post_init__(self) -> None:
        if not self.host_id:
            object.__setattr__(self, "host_id", normalize_host_id(""))
        if not self.host_name:
            object.__setattr__(self, "host_name", default_host_name()[:80])
        object.__setattr__(
            self,
            "brain_permission",
            normalize_permission(self.brain_permission, default=DEFAULT_BRAIN_PERMISSION),
        )

    @classmethod
    def load(
        cls,
        *,
        agent: str | None = None,
        project: str | Path | None = None,
        workspace: str | Path | None = None,
    ) -> "HubConfig":
        settings = load_config()

        workspace_raw = str(workspace).strip() if workspace is not None else ""
        if not workspace_raw:
            workspace_raw = settings.get("SAY_PILOT_HUB_WORKSPACE", "").strip()
        selected_workspace = (
            Path(workspace_raw).expanduser().resolve() if workspace_raw else default_workspace()
        )

        project_raw = str(project).strip() if project is not None else ""
        if not project_raw:
            project_raw = settings.get("SAY_PILOT_HUB_PROJECT", "").strip()
        if project_raw:
            project_path = Path(project_raw).expanduser()
            if not project_path.is_absolute():
                project_path = selected_workspace / project_path
            selected_project = project_path.resolve()
        else:
            selected_project = selected_workspace

        state_raw = settings.get("SAY_PILOT_HUB_STATE_DIR", "").strip()
        selected_state = (
            Path(state_raw).expanduser() if state_raw else config_path().parent / "hub"
        )

        agent_raw = str(agent).strip() if agent is not None else ""
        if not agent_raw:
            agent_raw = settings.get("SAY_PILOT_HUB_AGENT", "codex")

        return cls(
            agent=normalize_agent(agent_raw),
            brain_model=settings.get("SAY_PILOT_HUB_BRAIN_MODEL", "").strip(),
            project=selected_project,
            workspace=selected_workspace,
            state_dir=selected_state,
            codex_bin=settings.get("SAY_PILOT_HUB_CODEX_BIN", "").strip(),
            claude_bin=settings.get("SAY_PILOT_HUB_CLAUDE_BIN", "").strip(),
            codex_sandbox=normalize_codex_sandbox(
                settings.get("SAY_PILOT_HUB_CODEX_SANDBOX", "workspace-write")
            ),
            claude_permission_mode=normalize_claude_permission_mode(
                settings.get("SAY_PILOT_HUB_CLAUDE_PERMISSION_MODE", "auto")
            ),
            brain_permission=normalize_permission(
                settings.get("SAY_PILOT_HUB_BRAIN_PERMISSION", ""),
                default=DEFAULT_BRAIN_PERMISSION,
            ),
            max_concurrent=_parse_int(
                settings.get("SAY_PILOT_HUB_MAX_CONCURRENT", ""),
                "SAY_PILOT_HUB_MAX_CONCURRENT",
                DEFAULT_MAX_CONCURRENT,
                1,
                MAX_CONCURRENT_LIMIT,
            ),
            brain_timeout=_parse_float(
                settings.get("SAY_PILOT_HUB_BRAIN_TIMEOUT", ""),
                "SAY_PILOT_HUB_BRAIN_TIMEOUT",
                DEFAULT_BRAIN_TIMEOUT,
                5.0,
                7200.0,
            ),
            approval_timeout=_parse_float(
                settings.get("SAY_PILOT_HUB_APPROVAL_TIMEOUT", ""),
                "SAY_PILOT_HUB_APPROVAL_TIMEOUT",
                DEFAULT_APPROVAL_TIMEOUT,
                5.0,
                86400.0,
            ),
            cloud_url=settings.get("SAY_PILOT_HUB_CLOUD_URL", "").strip().rstrip("/"),
            cloud_token=settings.get("SAY_PILOT_HUB_CLOUD_TOKEN", "").strip(),
            web_host=settings.get("SAY_PILOT_HUB_WEB_HOST", "127.0.0.1").strip() or "127.0.0.1",
            web_port=_parse_int(
                settings.get("SAY_PILOT_HUB_WEB_PORT", ""),
                "SAY_PILOT_HUB_WEB_PORT",
                8765,
                1,
                65535,
            ),
            web_users=settings.get("SAY_PILOT_HUB_WEB_USERS", "").strip(),
            web_secret=_text(settings, "SAY_PILOT_HUB_WEB_" + "SECRET"),
            telegram_token=_text(settings, "SAY_PILOT_HUB_TELEGRAM_" + "TOKEN"),
            telegram_allowed_users=settings.get(
                "SAY_PILOT_HUB_TELEGRAM_ALLOWED_USERS", ""
            ).strip(),
            telegram_proxy=settings.get("SAY_PILOT_HUB_TELEGRAM_PROXY", "").strip(),
            host_id=normalize_host_id(settings.get("SAY_PILOT_HUB_HOST_ID", "")),
            host_name=settings.get("SAY_PILOT_HUB_HOST_NAME", "").strip()[:80],
        )

    def public_dict(self) -> dict[str, object]:
        return {
            "agent": self.agent,
            "brain_model": self.brain_model or None,
            "project": str(self.project),
            "workspace": str(self.workspace),
            "state_dir": str(self.state_dir),
            "codex_bin": self.codex_bin or None,
            "claude_bin": self.claude_bin or None,
            "codex_sandbox": self.codex_sandbox,
            "claude_permission_mode": self.claude_permission_mode,
            "brain_permission": self.brain_permission,
            "max_concurrent": self.max_concurrent,
            "brain_timeout": self.brain_timeout,
            "approval_timeout": self.approval_timeout,
            "cloud_configured": bool(self.cloud_url and self.cloud_token),
            "cloud_url": self.cloud_url or None,
            "web_host": self.web_host,
            "web_port": self.web_port,
            "web_users_configured": bool(self.web_users),
            "telegram_configured": bool(self.telegram_token),
            "telegram_allowed_users_configured": bool(self.telegram_allowed_users),
            "host_id": self.host_id,
            "host_name": self.host_name,
        }


__all__ = [
    "CLAUDE_PERMISSION_MODES",
    "CODEX_SANDBOXES",
    "DEFAULT_APPROVAL_TIMEOUT",
    "DEFAULT_BRAIN_PERMISSION",
    "DEFAULT_BRAIN_TIMEOUT",
    "DEFAULT_MAX_CONCURRENT",
    "DEFAULT_TASK_PERMISSION",
    "HUB_AGENTS",
    "HubConfig",
    "MAX_CONCURRENT_LIMIT",
    "PERMISSION_MODES",
    "default_workspace",
    "normalize_agent",
    "normalize_claude_permission_mode",
    "normalize_codex_sandbox",
    "normalize_permission",
]
