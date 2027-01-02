"""大脑专用 MCP：工具注册、项目/会话/用量查询与注入边界。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from datetime import date, datetime, time
from pathlib import Path

import pytest

from say_pilot.hub import brain_mcp
from say_pilot.hub.appserver import build_appserver_command
from say_pilot.hub.backends import (
    BRAIN_TOOL_NAMES,
    build_claude_command,
    build_codex_command,
)
from say_pilot.hub.claude_appserver import build_claude_appserver_command
from say_pilot.hub.config import HubConfig


def _make_cfg(tmp_path: Path) -> HubConfig:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    project = workspace / "project"
    project.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    return HubConfig(
        agent="codex",
        project=project,
        workspace=workspace,
        state_dir=state,
    )


def _today_iso(hour: int) -> str:
    return datetime.combine(date.today(), time(hour, 0)).astimezone().isoformat()


def _write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )
    return path


def _call_json(app, name: str, arguments: dict) -> dict:
    result = asyncio.run(app.call_tool(name, arguments))
    return json.loads(result.content[0].text)


def _session_fixture(tmp_path: Path, monkeypatch):
    cfg = _make_cfg(tmp_path)
    codex_sid = "codex-session-0001"
    claude_sid = "claude-session-0002"
    codex_home = tmp_path / "codex"
    codex_path = _write_jsonl(
        codex_home / "sessions" / "2026" / "12" / "29"
        / f"rollout-2026-12-29T10-00-00-{codex_sid}.jsonl",
        [
            {
                "type": "session_meta",
                "timestamp": _today_iso(10),
                "payload": {"id": codex_sid, "session_id": codex_sid, "cwd": str(cfg.project)},
            },
            {
                "type": "response_item",
                "timestamp": _today_iso(10),
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "<environment_context>ignore me"}],
                },
            },
            {
                "type": "response_item",
                "timestamp": _today_iso(10),
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "修复登录"}],
                },
            },
            {
                "type": "response_item",
                "timestamp": _today_iso(10),
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "开始修复"}],
                },
            },
            {
                "type": "event_msg",
                "timestamp": _today_iso(10),
                "payload": {"type": "task_started"},
            },
            {
                "type": "token_usage_record",
                "timestamp": _today_iso(10),
                "payload": {"usage": {"input_tokens": 1000, "cached_input_tokens": 200, "output_tokens": 100}},
            },
            {
                "type": "token_usage_record",
                "timestamp": _today_iso(11),
                "payload": {"usage": {"input_tokens": 500, "cached_input_tokens": 0, "output_tokens": 50}},
            },
        ],
    )
    claude_root = tmp_path / "claude"
    claude_path = _write_jsonl(
        claude_root / "-workspace-project" / f"{claude_sid}.jsonl",
        [
            {
                "type": "user",
                "sessionId": claude_sid,
                "cwd": str(cfg.project),
                "timestamp": _today_iso(12),
                "message": {"content": "检查 token"},
            },
            {
                "type": "assistant",
                "sessionId": claude_sid,
                "cwd": str(cfg.project),
                "timestamp": _today_iso(12),
                "message": {
                    "id": "msg-1",
                    "content": [{"type": "text", "text": "检查结果"}],
                    "usage": {
                        "input_tokens": 100,
                        "cache_read_input_tokens": 50,
                        "cache_creation_input_tokens": 10,
                        "output_tokens": 20,
                    },
                },
            },
            {
                "type": "assistant",
                "sessionId": claude_sid,
                "cwd": str(cfg.project),
                "timestamp": _today_iso(12),
                "message": {
                    "id": "msg-1",
                    "content": [{"type": "text", "text": "检查结果"}],
                    "usage": {
                        "input_tokens": 100,
                        "cache_read_input_tokens": 50,
                        "cache_creation_input_tokens": 10,
                        "output_tokens": 20,
                    },
                },
            },
        ],
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("CLAUDE_PROJECTS_DIR", str(claude_root))
    return cfg, codex_sid, claude_sid, codex_path, claude_path


def test_brain_mcp_registers_tools_and_basic_reads(tmp_path):
    cfg = _make_cfg(tmp_path)
    app = brain_mcp.build_brain_server(cfg)

    tools = asyncio.run(app.list_tools())
    assert [tool.name for tool in tools] == list(BRAIN_TOOL_NAMES)

    status = _call_json(app, "brain_computer_status", {})
    assert status["ok"] is True
    assert status["computer"]["hostname"]
    assert status["hub"]["project"] == str(cfg.project)
    assert status["hub"]["workspace"] == str(cfg.workspace)
    assert status["disk"] is not None

    projects = _call_json(app, "brain_list_projects", {})
    assert projects["ok"] is True
    assert projects["projects"][0]["name"] == "project"
    assert projects["projects"][0]["current"] is True


def test_brain_list_projects_includes_current_workspace_project(tmp_path):
    cfg = _make_cfg(tmp_path)
    cfg = HubConfig(
        agent=cfg.agent,
        project=cfg.project,
        workspace=cfg.project,
        state_dir=cfg.state_dir,
    )

    projects = brain_mcp._list_projects(cfg)

    assert projects["ok"] is True
    assert projects["current_project"] == str(cfg.project.resolve())
    assert len(projects["projects"]) == 1
    item = projects["projects"][0]
    assert item["name"] == "project"
    assert item["path"] == str(cfg.project.resolve())
    assert item["current"] is True


def test_brain_create_project_validates_creates_and_avoids_overwrite(tmp_path):
    cfg = _make_cfg(tmp_path)

    created = brain_mcp._create_project(cfg, "new-app")
    assert created["ok"] is True
    assert created["project"]["path"] == str((cfg.workspace / "new-app").resolve())
    assert (cfg.workspace / "new-app").is_dir()

    duplicate = brain_mcp._create_project(cfg, "new-app")
    assert duplicate["error"] == "PROJECT_EXISTS"

    for value, error in (
        ("", "EMPTY_NAME"),
        ("../escape", "INVALID_NAME"),
        ("nested/app", "INVALID_NAME"),
        ("nested\\app", "INVALID_NAME"),
        (".hidden", "INVALID_NAME"),
        ("..", "INVALID_NAME"),
        ("x" * 121, "INVALID_NAME"),
    ):
        result = brain_mcp._create_project(cfg, value)
        assert result["ok"] is False
        assert result["error"] == error
    assert not (tmp_path / "escape").exists()

    if shutil.which("git"):
        git_created = brain_mcp._create_project(cfg, "git-app", git_init=True)
        assert git_created["ok"] is True
        assert git_created["project"]["is_git"] is True
        assert (cfg.workspace / "git-app" / ".git").exists()


def test_brain_lists_sessions_and_inspects_status(tmp_path, monkeypatch):
    cfg, codex_sid, claude_sid, codex_path, _ = _session_fixture(tmp_path, monkeypatch)
    duplicate_path = codex_path.parent / f"rollout-duplicate-{codex_sid}.jsonl"
    duplicate_path.write_text(codex_path.read_text(encoding="utf-8"), encoding="utf-8")
    original_mtime = codex_path.stat().st_mtime
    os.utime(duplicate_path, (original_mtime - 1, original_mtime - 1))

    listed = brain_mcp._list_sessions(cfg)
    assert listed["ok"] is True
    assert listed["count"] == 2
    assert {item["session_id"] for item in listed["sessions"]} == {codex_sid, claude_sid}

    claude_only = brain_mcp._list_sessions(cfg, engine="claude", project="project")
    assert claude_only["ok"] is True
    assert [item["session_id"] for item in claude_only["sessions"]] == [claude_sid]

    searched = brain_mcp._list_sessions(cfg, query="修复")
    assert [item["session_id"] for item in searched["sessions"]] == [codex_sid]
    assert brain_mcp._list_sessions(cfg, engine="other")["error"] == "INVALID_ENGINE"

    codex_status = brain_mcp._session_status(cfg, codex_sid)
    assert codex_status["ok"] is True
    assert codex_status["session"]["file"] == str(codex_path)
    assert codex_status["session"]["title"] == "修复登录"
    assert codex_status["session"]["user_messages"] == 1
    assert codex_status["session"]["assistant_messages"] == 1
    assert codex_status["session"]["turns"] == 1
    assert codex_status["session"]["token_usage"]["calls"] == 2
    assert codex_status["session"]["token_usage"]["total_tokens"] == 1650
    assert codex_status["session"]["last_message"]["role"] == "assistant"

    claude_status = brain_mcp._session_status(cfg, claude_sid)
    assert claude_status["ok"] is True
    assert claude_status["session"]["title"] == "检查 token"
    assert claude_status["session"]["token_usage"]["calls"] == 1
    assert claude_status["session"]["token_usage"]["total_tokens"] == 180

    missing = brain_mcp._session_status(cfg, "missing-session")
    assert missing["ok"] is False
    assert missing["error"] == "SESSION_NOT_FOUND"


def test_codex_rollout_running_uses_terminal_event_and_recency(tmp_path):
    active = _write_jsonl(
        tmp_path / "active.jsonl",
        [
            {"type": "event_msg", "payload": {"type": "task_started"}},
        ],
    )
    assert brain_mcp._codex_rollout_running(active) is True

    completed = _write_jsonl(
        tmp_path / "completed.jsonl",
        [
            {"type": "event_msg", "payload": {"type": "task_started"}},
            {"type": "event_msg", "payload": {"type": "task_complete"}},
        ],
    )
    assert brain_mcp._codex_rollout_running(completed) is False

    stale = _write_jsonl(
        tmp_path / "stale.jsonl",
        [
            {"type": "event_msg", "payload": {"type": "task_started"}},
        ],
    )
    old = datetime.now().timestamp() - brain_mcp._ROLLOUT_RUNNING_WINDOW_SECONDS - 1
    os.utime(stale, (old, old))
    assert brain_mcp._codex_rollout_running(stale) is False


def test_brain_token_usage_rolls_up_codex_and_claude(tmp_path, monkeypatch):
    cfg, _, _, _, _ = _session_fixture(tmp_path, monkeypatch)

    stats = brain_mcp._usage_stats(cfg, days=1)
    assert stats["ok"] is True
    assert stats["from_day"] == date.today().isoformat()
    assert stats["to_day"] == date.today().isoformat()
    assert stats["total"]["calls"] == 3
    assert stats["total"]["input_tokens"] == 1400
    assert stats["total"]["cached_input_tokens"] == 250
    assert stats["total"]["cache_creation_tokens"] == 10
    assert stats["total"]["output_tokens"] == 170
    assert stats["total"]["total_tokens"] == 1830
    assert stats["total"]["cache_hit_rate"] == pytest.approx(250 / 1650, abs=0.0001)
    assert stats["by_engine"]["codex"]["total_tokens"] == 1650
    assert stats["by_engine"]["claude"]["total_tokens"] == 180
    assert stats["daily"][0]["total"]["total_tokens"] == 1830
    assert stats["projects"][0]["total"]["total_tokens"] == 1830
    assert stats["unattributed_calls"] == 0

    invalid = brain_mcp._usage_stats(cfg, from_day="2026-13-01")
    assert invalid["error"] == "INVALID_DATE_RANGE"
    reversed_range = brain_mcp._usage_stats(cfg, from_day="2026-12-30", to_day="2026-12-29")
    assert reversed_range["error"] == "INVALID_DATE_RANGE"


def test_brain_create_session_defaults_to_current_config(tmp_path, monkeypatch):
    cfg = _make_cfg(tmp_path)
    calls: list[tuple[HubConfig, dict]] = []

    def fake_start_task(selected_cfg, **kwargs):
        calls.append((selected_cfg, kwargs))
        return {"ok": True, "task": {"id": "task-1"}}

    monkeypatch.setattr(brain_mcp.tasks, "start_task", fake_start_task)
    app = brain_mcp.build_brain_server(cfg)

    created = _call_json(app, "brain_create_session", {"prompt": "  检查当前项目  "})
    assert created["ok"] is True
    assert calls[-1][0] is cfg
    assert calls[-1][1] == {
        "agent": cfg.agent,
        "project": str(cfg.project),
        "prompt": "检查当前项目",
        "name": "",
        "permission": "",
    }

    empty = _call_json(app, "brain_create_session", {"prompt": "  "})
    assert empty["error"] == "EMPTY_PROMPT"
    assert len(calls) == 1


def test_brain_mcp_is_injected_only_for_brain_commands(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    mcp_env = {"SAY_PILOT_HUB_STATE_DIR": str(tmp_path / "state")}

    brain_codex = build_codex_command(
        "codex-cli", project=project, brain=True, permission="request", mcp_env=mcp_env
    )
    worker_codex = build_codex_command(
        "codex-cli", project=project, permission="request", mcp_env=mcp_env
    )
    assert any(str(part).startswith("mcp_servers.say_pilot_brain.command=") for part in brain_codex)
    assert not any("say_pilot_brain" in str(part) for part in worker_codex)

    brain_claude = build_claude_command(
        "claude-cli", brain=True, permission="request", mcp_env=mcp_env
    )
    brain_payload = json.loads(brain_claude[brain_claude.index("--mcp-config") + 1])
    allowed = brain_claude[brain_claude.index("--allowedTools") + 1 :]
    assert "say_pilot_brain" in brain_payload["mcpServers"]
    assert "mcp__say_pilot_brain__brain_computer_status" in allowed

    worker_claude = build_claude_command("claude-cli", permission="request")
    worker_payload = json.loads(worker_claude[worker_claude.index("--mcp-config") + 1])
    assert "say_pilot_brain" not in worker_payload["mcpServers"]
    assert not any("say_pilot_brain" in str(part) for part in worker_claude)

    brain_appserver = build_appserver_command("codex-cli", brain=True, mcp_env=mcp_env)
    worker_appserver = build_appserver_command("codex-cli", brain=False, mcp_env=mcp_env)
    assert any("say_pilot_brain" in str(part) for part in brain_appserver)
    assert not any("say_pilot_brain" in str(part) for part in worker_appserver)

    brain_claude_app = build_claude_appserver_command(
        "claude-cli", brain=True, mcp_env=mcp_env
    )
    brain_app_payload = json.loads(brain_claude_app[brain_claude_app.index("--mcp-config") + 1])
    assert "say_pilot_brain" in brain_app_payload["mcpServers"]
    assert any(
        "say_pilot_brain" in str(part)
        for part in brain_claude_app[brain_claude_app.index("--allowedTools") + 1 :]
    )
    worker_claude_app = build_claude_appserver_command(
        "claude-cli", brain=False, mcp_env=mcp_env
    )
    worker_app_payload = json.loads(
        worker_claude_app[worker_claude_app.index("--mcp-config") + 1]
    )
    assert "say_pilot_brain" not in worker_app_payload["mcpServers"]
    assert not any(
        "say_pilot_brain" in str(part)
        for part in worker_claude_app[worker_claude_app.index("--allowedTools") + 1 :]
    )


def test_finished_task_does_not_make_complete_session_running(tmp_path, monkeypatch):
    cfg, sid, _, path, _ = _session_fixture(tmp_path, monkeypatch)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"type": "event_msg", "payload": {"type": "task_complete"}}) + "\n")
    monkeypatch.setattr(brain_mcp.tasks, "get_task", lambda *_: {
        "ok": True, "task": {"id": "t1234", "session_id": sid, "status": "done"},
    })
    result = brain_mcp._session_status(cfg, "t1234")
    assert result["task"]["id"] == "t1234"
    assert not result["session"]["running"]
    assert result["session"]["running_source"] == ""


def test_status_requires_matching_session_id(tmp_path, monkeypatch):
    cfg, sid, _, _, _ = _session_fixture(tmp_path, monkeypatch)
    assert brain_mcp._session_status(cfg, sid[:-1])["error"] == "SESSION_NOT_FOUND"
