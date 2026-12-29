"""say-pilot hub 的 MCP 服务：给大脑 agent 提供任务分配与查询工具。"""

from __future__ import annotations

from typing import Any

from . import tasks
from .backends import find_claude_cli, find_codex_cli
from .brain import BRAIN_INSTRUCTIONS
from .config import HubConfig


def _server_class():
    try:
        from mcp.server.mcpserver import MCPServer

        return MCPServer
    except ModuleNotFoundError:  # pragma: no cover - 兼容 mcp 1.x
        from mcp.server.fastmcp import FastMCP

        class _CompatCallToolResult(tuple):
            """兼容旧测试与宿主使用的 ``result.content`` 访问方式。"""

            @property
            def content(self):
                return self[0] if self else []

            @property
            def structured_content(self):
                return self[1] if len(self) > 1 else None

        class _CompatFastMCP(FastMCP):
            async def call_tool(self, name: str, arguments: dict[str, Any]):
                result = await super().call_tool(name, arguments)
                if isinstance(result, _CompatCallToolResult):
                    return result
                if isinstance(result, tuple):
                    return _CompatCallToolResult(result)
                if isinstance(result, list):
                    return _CompatCallToolResult((result, None))
                return result

        return _CompatFastMCP


def _error(exc: Exception) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": False,
        "error": type(exc).__name__,
        "message": str(exc),
    }
    hint = getattr(exc, "hint", None)
    if hint:
        out["hint"] = hint
    return out


def build_hub_server(cfg: HubConfig | None = None):
    server_class = _server_class()
    app = server_class(name="say-pilot-hub", instructions=BRAIN_INSTRUCTIONS)

    def current() -> HubConfig:
        return cfg if cfg is not None else HubConfig.load()

    @app.tool(name="hub_list_agents", description="列出可用的 Codex / Claude agent、默认大脑与工作区配置。")
    def hub_list_agents() -> dict[str, Any]:
        try:
            settings = current()
            codex = find_codex_cli(settings.codex_bin)
            claude = find_claude_cli(settings.claude_bin)
            return {
                "ok": True,
                "default": settings.agent,
                "brain_model": settings.brain_model or None,
                "brain_permission": settings.brain_permission,
                "project": str(settings.project),
                "workspace": str(settings.workspace),
                "max_concurrent": settings.max_concurrent,
                "agents": [
                    {
                        "name": "codex",
                        "available": bool(codex),
                        "cli": codex,
                        "sandbox": settings.codex_sandbox,
                        "permissions": ["request", "auto-review", "full-access"],
                    },
                    {
                        "name": "claude",
                        "available": bool(claude),
                        "cli": claude,
                        "permission_mode": settings.claude_permission_mode,
                        "permissions": ["request", "full-access"],
                    },
                ],
            }
        except Exception as exc:  # noqa: BLE001 - 工具错误以结构化结果返回
            return _error(exc)

    @app.tool(name="hub_list_projects", description="列出 hub 工作区里的项目目录（名称与绝对路径）。")
    def hub_list_projects(limit: int = 200) -> dict[str, Any]:
        try:
            return tasks.list_projects(current(), limit=limit)
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @app.tool(
        name="hub_start_task",
        description=(
            "把任务交给指定 agent 在指定项目里执行。agent 只能是 codex 或 claude；project 可以是工作区下的项目名或绝对路径；"
            "permission 按任务指定 worker 权限：request（请求批准，默认）、auto-review（帮我批准，仅 codex）、full-access（完全访问）。"
            "多个任务可并行启动。"
        ),
    )
    def hub_start_task(
        agent: str,
        project: str,
        prompt: str,
        name: str = "",
        permission: str = "",
    ) -> dict[str, Any]:
        try:
            return tasks.start_task(
                current(),
                agent=agent,
                project=project,
                prompt=prompt,
                name=name,
                permission=permission,
            )
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @app.tool(name="hub_task_status", description="查询单个任务的状态、结果与错误信息。")
    def hub_task_status(task_id: str) -> dict[str, Any]:
        try:
            return tasks.get_task(current(), task_id)
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @app.tool(
        name="hub_wait_task",
        description="等待任务结束并返回结果；timeout_seconds 最多 120 秒，超时返回 timed_out=true，可再次调用。",
    )
    def hub_wait_task(task_id: str, timeout_seconds: float = 60.0) -> dict[str, Any]:
        try:
            return tasks.wait_task(current(), task_id, timeout_seconds=timeout_seconds)
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @app.tool(name="hub_list_tasks", description="列出最近的任务与当前运行中的任务数量。")
    def hub_list_tasks(include_finished: bool = True, limit: int = 20) -> dict[str, Any]:
        try:
            return tasks.list_tasks(
                current(),
                include_finished=include_finished,
                limit=limit,
            )
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @app.tool(
        name="hub_send_task_message",
        description="向已经结束的任务续发消息，恢复该任务的 agent 会话继续执行。",
    )
    def hub_send_task_message(task_id: str, message: str) -> dict[str, Any]:
        try:
            return tasks.send_task_message(current(), task_id, message)
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @app.tool(name="hub_cancel_task", description="取消正在运行或排队中的任务。")
    def hub_cancel_task(task_id: str) -> dict[str, Any]:
        try:
            return tasks.cancel_task(current(), task_id)
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    @app.tool(name="hub_task_output", description="查看任务结果与执行日志尾部，用于排查失败原因。")
    def hub_task_output(task_id: str, max_chars: int = 8000) -> dict[str, Any]:
        try:
            return tasks.task_output(current(), task_id, max_chars=max_chars)
        except Exception as exc:  # noqa: BLE001
            return _error(exc)

    return app


def main() -> None:
    build_hub_server().run()


if __name__ == "__main__":
    main()
