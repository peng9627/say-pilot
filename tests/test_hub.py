"""独立 hub：配置、大脑、任务、MCP、网页、Telegram、语音循环与命令行。"""

from __future__ import annotations

import asyncio
import http.client
import http.cookiejar
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import replace
from pathlib import Path
from string import Template

import pytest

from say_pilot.hub import __main__ as hub_cli
from say_pilot.hub import approvals, conversations
from say_pilot.hub import tasks
from say_pilot.hub.backends import (
    BRAIN_TOOL_NAMES,
    DESKTOP_TOOL_NAMES,
    HUB_TOOL_NAMES,
    build_claude_command,
    build_codex_command,
    child_env,
    parse_claude_stream,
    parse_codex_stream,
    run_once,
)
from say_pilot.hub.brain import HubBrain
from say_pilot.hub.config import HubConfig
from say_pilot.hub.mcp_server import build_hub_server
from say_pilot.hub.telegram import TelegramBot, parse_allowed_users, split_message
from say_pilot.hub.web import HubWebServer
from say_pilot.plugin_config import ConfigError
from say_pilot.voice.auto import pid_alive


_FAKE_CLI = Template(
    '''#!$python
import json
import os
import sys
import time

for stream in (sys.stdin, sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8", errors="replace")

kind = "$kind"
args = sys.argv[1:]
if kind == "claude" and "--input-format" in args and args[args.index("--input-format") + 1] == "stream-json":
    def send(obj):
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
        sys.stdout.flush()

    pid_path = os.environ.get("FAKE_PID_FILE")
    if pid_path:
        with open(pid_path, "a", encoding="utf-8") as handle:
            handle.write(str(os.getpid()) + "\\n")
    prompt = ""
    for raw in sys.stdin:
        try:
            message = json.loads(raw)
        except Exception:
            continue
        if message.get("type") != "user":
            continue
        content = (message.get("message") or {}).get("content")
        if isinstance(content, list):
            prompt = "".join(
                str(block.get("text") or "")
                for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            )
        else:
            prompt = str(content or "")
        break
    session_id = os.environ.get("FAKE_SESSION_ID", "sid-" + kind)
    resumed = "--resume" in args
    if resumed:
        session_id = args[args.index("--resume") + 1]
    log_path = os.environ.get("FAKE_AGENT_LOG")
    if log_path:
        with open(log_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"kind": kind, "argv": args, "cwd": os.getcwd(), "prompt": prompt, "app_server": True, "resumed": resumed, "thread_id": session_id}, ensure_ascii=False) + "\\n")
    delay = float(os.environ.get("FAKE_AGENT_DELAY", "0") or 0)
    if delay:
        time.sleep(delay)
    if os.environ.get("FAKE_AGENT_FAIL") == "1":
        print("fake failure", file=sys.stderr)
        sys.exit(1)
    if resumed and os.environ.get("FAKE_SESSION_LOST") == "1":
        send({"type": "result", "session_id": "gone", "result": "No conversation found with session ID", "is_error": True})
        sys.exit(1)
    send({"type": "system", "subtype": "init", "session_id": session_id})
    answer = os.environ.get("FAKE_AGENT_ANSWER", kind + " answer")
    if os.environ.get("FAKE_APPROVAL") == "1":
        request_id = "req-claude-1"
        send({"type": "control_request", "request_id": request_id, "request": {"subtype": "can_use_tool", "tool_name": "Bash", "display_name": "Bash", "input": {"command": "curl https://example.com", "description": "需要联网"}, "description": "需要联网", "tool_use_id": "toolu-1", "permission_suggestions": []}})
        decision = "decline"
        for raw in sys.stdin:
            try:
                reply = json.loads(raw)
            except Exception:
                continue
            response = reply.get("response") or {}
            if response.get("request_id") != request_id:
                continue
            inner = response.get("response") or {}
            if isinstance(inner, dict) and inner.get("behavior") == "allow":
                decision = "accept"
            break
        answer = answer + " [" + decision + "]"
    send({"type": "assistant", "message": {"content": [{"type": "text", "text": answer}]}})
    send({"type": "result", "session_id": session_id, "result": answer, "is_error": False})
    sys.exit(0)
if args and args[0] == "app-server":
    def send(obj):
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
        sys.stdout.flush()

    pid_path = os.environ.get("FAKE_PID_FILE")
    if pid_path:
        with open(pid_path, "a", encoding="utf-8") as handle:
            handle.write(str(os.getpid()) + "\\n")
    log_path = os.environ.get("FAKE_AGENT_LOG")
    answer = os.environ.get("FAKE_AGENT_ANSWER", kind + " answer")
    session_id = os.environ.get("FAKE_SESSION_ID", "sid-" + kind)
    resumed = False
    params = {}
    thread_id = ""
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            message = json.loads(raw)
        except Exception:
            continue
        method = message.get("method")
        msg_id = message.get("id")
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": msg_id, "result": {"userAgent": "fake"}})
        elif method == "thread/start":
            params = message.get("params") or {}
            resumed = False
            thread_id = session_id
            send({"jsonrpc": "2.0", "id": msg_id, "result": {"thread": {"id": session_id}}})
        elif method == "thread/resume":
            params = message.get("params") or {}
            resumed = True
            thread_id = str(params.get("threadId") or session_id)
            if os.environ.get("FAKE_SESSION_LOST") == "1":
                send({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32600, "message": "no rollout found for thread id " + thread_id}})
            else:
                send({"jsonrpc": "2.0", "id": msg_id, "result": {"thread": {"id": thread_id}}})
        elif method == "turn/start":
            turn_params = message.get("params") or {}
            text = ""
            for item in turn_params.get("input") or []:
                if isinstance(item, dict) and item.get("type") == "text":
                    text += str(item.get("text") or "")
            if log_path:
                with open(log_path, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps({"kind": kind, "argv": args, "cwd": os.getcwd(), "prompt": text, "app_server": True, "resumed": resumed, "thread_id": thread_id, "params": params}, ensure_ascii=False) + "\\n")
            send({"jsonrpc": "2.0", "id": msg_id, "result": {"turn": {"id": "turn-1", "status": "inProgress"}}})
            delay = float(os.environ.get("FAKE_AGENT_DELAY", "0") or 0)
            if delay:
                time.sleep(delay)
            if os.environ.get("FAKE_AGENT_FAIL") == "1":
                send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"turn": {"id": "turn-1", "status": "failed", "error": {"message": "fake failure"}}}})
                continue
            if os.environ.get("FAKE_APPROVAL") == "1":
                send({"jsonrpc": "2.0", "id": 900, "method": "item/commandExecution/requestApproval", "params": {"threadId": thread_id, "turnId": "turn-1", "itemId": "cmd-1", "command": "curl https://example.com", "cwd": os.getcwd(), "reason": "需要联网"}})
                decision = ""
                while True:
                    reply = sys.stdin.readline()
                    if not reply:
                        break
                    reply = reply.strip()
                    if not reply:
                        continue
                    try:
                        parsed = json.loads(reply)
                    except Exception:
                        continue
                    if parsed.get("id") == 900:
                        decision = str((parsed.get("result") or {}).get("decision") or "")
                        break
                answer = answer + " [" + decision + "]"
            send({"jsonrpc": "2.0", "method": "item/completed", "params": {"item": {"id": "msg-1", "type": "agentMessage", "text": answer}}})
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"turn": {"id": "turn-1", "status": "completed", "error": None}}})
        elif method == "initialized":
            pass
        elif msg_id is not None:
            send({"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": "unsupported"}})
    sys.exit(0)
prompt = sys.stdin.read() if not sys.stdin.isatty() else ""
log_path = os.environ.get("FAKE_AGENT_LOG")
if log_path:
    with open(log_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"kind": kind, "argv": args, "cwd": os.getcwd(), "prompt": prompt}, ensure_ascii=False) + "\\n")
pid_path = os.environ.get("FAKE_PID_FILE")
if pid_path:
    with open(pid_path, "a", encoding="utf-8") as handle:
        handle.write(str(os.getpid()) + "\\n")
delay = float(os.environ.get("FAKE_AGENT_DELAY", "0") or 0)
if delay:
    time.sleep(delay)
if os.environ.get("FAKE_AGENT_FAIL") == "1":
    print("fake failure", file=sys.stderr)
    sys.exit(1)
session_id = os.environ.get("FAKE_SESSION_ID", "sid-" + kind)
resuming = "resume" in args or "--resume" in args
if resuming and os.environ.get("FAKE_SESSION_LOST") == "1":
    if kind == "codex":
        print(json.dumps({"type": "error", "message": "session not found"}))
    else:
        print(json.dumps({"type": "result", "session_id": "gone", "result": "session not found", "is_error": True}))
    sys.exit(1)
if resuming:
    if kind == "codex" and "resume" in args:
        session_id = args[args.index("resume") + 1]
    if kind == "claude" and "--resume" in args:
        session_id = args[args.index("--resume") + 1]
answer = os.environ.get("FAKE_AGENT_ANSWER", kind + " answer")
if kind == "codex":
    print(json.dumps({"type": "thread.started", "thread_id": session_id}))
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": answer}}))
    print(json.dumps({"type": "turn.completed"}))
    if "-o" in args:
        with open(args[args.index("-o") + 1], "w", encoding="utf-8") as handle:
            handle.write(answer)
else:
    print(json.dumps({"type": "system", "subtype": "init", "session_id": session_id}))
    print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": answer}]}}))
    print(json.dumps({"type": "result", "session_id": session_id, "result": answer, "is_error": False}))
'''
)


class _FakeHub:
    def __init__(self, cfg: HubConfig) -> None:
        self.cfg = cfg
        self.busy = False
        self.asked: list[str] = []
        self.sources: list[str] = []
        self.reset_count = 0
        self.conversation_id = ""

    def ask(self, text: str, *, source: str = "desktop") -> dict:
        self.asked.append(text)
        self.sources.append(source)
        answer = "收到：" + text
        self.conversation_id = conversations.record_exchange(
            self.cfg.state_dir,
            self.conversation_id,
            source=source,
            user_text=text,
            answer=answer,
        )
        return {
            "ok": True,
            "answer": answer,
            "agent": self.cfg.agent,
            "elapsed_ms": 1,
            "conversation_id": self.conversation_id,
        }

    def reset_session(self) -> dict:
        self.reset_count += 1
        self.conversation_id = ""
        conversations.clear_active(self.cfg.state_dir)
        return {"ok": True}


def _write_fake_cli(folder: Path, kind: str) -> Path:
    script = _FAKE_CLI.substitute(python=sys.executable, kind=kind)
    if sys.platform != "win32":
        path = folder / f"fake-{kind}"
        path.write_text(script, encoding="utf-8")
        path.chmod(0o755)
        return path
    script_path = folder / f"fake-{kind}.py"
    script_path.write_text(script, encoding="utf-8")
    launcher = folder / f"fake-{kind}.cmd"
    launcher.write_text(
        f'@echo off\r\n"{sys.executable}" "{script_path}" %*\r\n',
        encoding="mbcs",
    )
    return launcher


def _toml_string(value: str | Path) -> str:
    return json.dumps(str(value), ensure_ascii=False)


@pytest.fixture
def fake_clis(tmp_path: Path) -> dict[str, Path]:
    return {kind: _write_fake_cli(tmp_path, kind) for kind in ("codex", "claude")}


def _make_cfg(tmp_path: Path, fake_clis: dict[str, Path], **overrides) -> HubConfig:
    project = tmp_path / "proj"
    project.mkdir(exist_ok=True)
    cfg = HubConfig(
        agent="codex",
        project=project,
        workspace=tmp_path,
        state_dir=tmp_path / "state",
        codex_bin=str(fake_clis["codex"]),
        claude_bin=str(fake_clis["claude"]),
    )
    return replace(cfg, **overrides) if overrides else cfg


def _read_log(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _request(opener, url: str, *, data=None, headers=None):
    body = None
    merged = dict(headers or {})
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        merged.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(
        url, data=body, method="POST" if body is not None else "GET", headers=merged
    )
    try:
        with opener.open(request, timeout=5) as response:
            return response.status, response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


def test_hub_config_load_public_dict_and_project_resolution(tmp_path, monkeypatch, fake_clis):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "proj").mkdir()
    (workspace / ".hidden").mkdir()
    cfg_path = tmp_path / "say-pilot.conf"
    lines = [
        'SAY_PILOT_HUB_AGENT = "claude"',
        'SAY_PILOT_HUB_PROJECT = "proj"',
        "SAY_PILOT_HUB_WORKSPACE = " + _toml_string(workspace),
        "SAY_PILOT_HUB_STATE_DIR = " + _toml_string(tmp_path / "state"),
        'SAY_PILOT_HUB_MAX_CONCURRENT = "2"',
        'SAY_PILOT_HUB_WEB_USERS = "admin:web-pass-123"',
        "SAY_PILOT_HUB_WEB_" + "SEC" + 'RET = "web-key-456"',
        "SAY_PILOT_HUB_TELEGRAM_" + "TOK" + 'EN = "tg-key-789"',
        'SAY_PILOT_HUB_TELEGRAM_ALLOWED_USERS = "42"',
    ]
    cfg_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(cfg_path))
    for name in (
        "SAY_PILOT_HUB_AGENT",
        "SAY_PILOT_HUB_PROJECT",
        "SAY_PILOT_HUB_WORKSPACE",
        "SAY_PILOT_HUB_STATE_DIR",
        "SAY_PILOT_HUB_MAX_CONCURRENT",
        "SAY_PILOT_HUB_WEB_USERS",
        "SAY_PILOT_HUB_TELEGRAM_ALLOWED_USERS",
    ):
        monkeypatch.delenv(name, raising=False)

    cfg = HubConfig.load()
    assert cfg.agent == "claude"
    assert cfg.project == (workspace / "proj").resolve()
    assert cfg.workspace == workspace.resolve()
    assert cfg.max_concurrent == 2
    public = cfg.public_dict()
    dumped = json.dumps(public)
    assert public["web_users_configured"] is True
    assert public["telegram_configured"] is True
    assert "web-pass-123" not in dumped
    assert "web-key-456" not in dumped
    assert "tg-key-789" not in dumped

    with pytest.raises(ConfigError):
        HubConfig.load(agent="unknown")

    target, error = tasks.resolve_project(cfg, "proj")
    assert error is None and target == (workspace / "proj").resolve()
    _, error = tasks.resolve_project(cfg, "../escape")
    assert error is not None and error["error"] == "PROJECT_OUTSIDE_WORKSPACE"
    target, error = tasks.resolve_project(cfg, str(tmp_path))
    assert error is None and target == tmp_path.resolve()
    _, error = tasks.resolve_project(cfg, "missing")
    assert error is not None and error["error"] == "PROJECT_NOT_FOUND"
    listing = tasks.list_projects(cfg)
    assert [item["name"] for item in listing["projects"]] == ["proj"]


def test_plugin_config_accepts_hub_keys_and_keeps_hint(tmp_path, monkeypatch):
    path = tmp_path / "say-pilot.conf"
    path.write_text('SAY_PILOT_HUB_AGENT = "claude"\n', encoding="utf-8")
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(path))
    monkeypatch.delenv("SAY_PILOT_HUB_AGENT", raising=False)
    assert HubConfig.load().agent == "claude"

    bad = tmp_path / "bad.conf"
    bad.write_text('SAY_PILOT_UNKNOWN_KEY = "1"\n', encoding="utf-8")
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(bad))
    with pytest.raises(ConfigError) as info:
        HubConfig.load()
    assert "宿主 agent" in (info.value.hint or "")


def test_hub_config_cloud_credentials_are_not_exposed(tmp_path, monkeypatch):
    path = tmp_path / "say-pilot.conf"
    path.write_text(
        'SAY_PILOT_HUB_CLOUD_URL = "https://hub.example.workers.dev"\n'
        'SAY_PILOT_HUB_CLOUD_TOKEN = "cloud-agent-token"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(path))
    for name in (
        "SAY_PILOT_HUB_CLOUD_URL",
        "SAY_PILOT_HUB_CLOUD_TOKEN",
        "SAY_PILOT_HUB_WEB_USERS",
        "SAY_PILOT_HUB_TELEGRAM_ALLOWED_USERS",
    ):
        monkeypatch.delenv(name, raising=False)
    cfg = HubConfig.load()
    assert cfg.cloud_url == "https://hub.example.workers.dev"
    assert cfg.cloud_token == "cloud-agent-token"
    public = cfg.public_dict()
    assert public["cloud_configured"] is True
    assert public["cloud_url"] == "https://hub.example.workers.dev"
    assert "cloud-agent-token" not in json.dumps(public)


def test_brain_codex_uses_mcp_and_resumes_session(tmp_path, monkeypatch, fake_clis):
    cfg = _make_cfg(tmp_path, fake_clis)
    log_path = tmp_path / "agent.log"
    monkeypatch.setenv("FAKE_AGENT_LOG", str(log_path))
    monkeypatch.delenv("FAKE_SESSION_LOST", raising=False)
    monkeypatch.delenv("FAKE_AGENT_DELAY", raising=False)
    monkeypatch.delenv("FAKE_AGENT_FAIL", raising=False)
    brain = HubBrain(cfg)

    first = brain.ask("帮我看看项目")
    assert first["ok"] is True
    assert first["answer"] == "codex answer"
    assert first["session_id"] == "sid-codex"
    assert first["turns"] == 1
    records = _read_log(log_path)
    assert len(records) == 1
    argv = records[0]["argv"]
    assert argv[:1] == ["app-server"]
    params = records[0]["params"]
    assert params["sandbox"] == "workspace-write"
    assert params["approvalPolicy"] == "on-request"
    assert params["approvalsReviewer"] == "user"
    assert params["cwd"] == str(cfg.project)
    assert any("SAY_PILOT_HUB_BRAIN_PERMISSION" in str(part) for part in argv)
    assert any(str(part).startswith("mcp_servers.say_pilot_hub.command=") for part in argv)
    assert any(str(part).startswith("mcp_servers.say_pilot_hub.args=") for part in argv)
    assert any(str(part).startswith("mcp_servers.say_pilot_brain.command=") for part in argv)
    assert any(str(part).startswith("mcp_servers.say_pilot_brain.args=") for part in argv)
    assert any(str(part).startswith("mcp_servers.say_pilot.command=") for part in argv)
    assert any(str(part).startswith("mcp_servers.say_pilot.args=") for part in argv)
    assert any("SAY_PILOT_HUB_APPROVAL_TIMEOUT" in str(part) for part in argv)
    assert 'mcp_servers.say_pilot_hub.default_tools_approval_mode="approve"' in argv
    assert 'mcp_servers.say_pilot_brain.default_tools_approval_mode="approve"' in argv
    assert 'mcp_servers.say_pilot.default_tools_approval_mode="approve"' in argv
    assert "用户消息" in records[0]["prompt"]
    assert records[0]["cwd"] == str(cfg.project)

    second = brain.ask("继续")
    assert second["ok"] is True
    assert second["turns"] == 2
    records = _read_log(log_path)
    assert len(records) == 2
    resume_argv = records[1]["argv"]
    assert records[1]["resumed"] is True
    resume_params = records[1]["params"]
    assert resume_params["threadId"] == "sid-codex"
    assert resume_params["sandbox"] == "workspace-write"
    assert resume_params["approvalPolicy"] == "on-request"
    assert resume_params["approvalsReviewer"] == "user"
    assert any(str(part).startswith("mcp_servers.say_pilot.command=") for part in resume_argv)
    assert 'mcp_servers.say_pilot_hub.default_tools_approval_mode="approve"' in resume_argv
    assert records[1]["prompt"] == "继续"

    state = json.loads((cfg.state_dir / "brain.json").read_text(encoding="utf-8"))
    assert state["session_id"] == "sid-codex"
    assert state["turns"] == 2
    assert brain.reset_session()["ok"] is True
    state = json.loads((cfg.state_dir / "brain.json").read_text(encoding="utf-8"))
    assert state["session_id"] == ""


def test_brain_async_steers_stream_and_stops_only_current_turn(tmp_path, fake_clis):
    import threading

    cfg = _make_cfg(tmp_path, fake_clis)
    brain = HubBrain(cfg)
    events = []
    started = threading.Event()
    release = threading.Event()
    holder = {}

    class FakeRun:
        def __init__(self):
            self.steers = []
            self.interrupted = False

        def steer(self, text):
            self.steers.append(text)
            return True

        def interrupt(self):
            self.interrupted = True
            release.set()
            return True

    def fake_run(text, session_id, *, on_event=None, on_run=None):
        run = FakeRun()
        holder["run"] = run
        if on_run:
            on_run(run)
        started.set()
        if on_event:
            on_event({"type": "brain.text.delta", "text": "流式片段"})
        release.wait(3.0)
        return {"ok": True, "answer": "完整答复", "session_id": "sid", "elapsed_ms": 1}

    brain._run = fake_run
    brain.add_listener(events.append)
    first = brain.ask("第一条", source="web", sync=False, async_mode=True, client_id="job-1")
    assert first["running"] is True
    assert started.wait(2.0)

    second = brain.ask("补充要求", source="web", sync=False, async_mode=True, client_id="job-2")
    assert second["steered"] is True
    assert holder["run"].steers == ["补充要求"]

    stopped = brain.stop()
    assert stopped["stopped"] is True
    final = brain.wait_turn(first["turn_id"], timeout=3.0)
    assert final["error"] == "BRAIN_STOPPED"
    assert holder["run"].interrupted is True
    assert any(event["type"] == "brain.text.delta" and event["text"] == "流式片段" for event in events)
    assert sum(event["type"] == "brain.stopped" for event in events) == 1
    assert sum(event["type"] == "brain.turn.completed" for event in events) == 1


def test_brain_claude_uses_mcp_json_and_allowed_tools(tmp_path, monkeypatch, fake_clis):
    cfg = _make_cfg(tmp_path, fake_clis, agent="claude")
    log_path = tmp_path / "agent.log"
    monkeypatch.setenv("FAKE_AGENT_LOG", str(log_path))
    monkeypatch.delenv("FAKE_SESSION_LOST", raising=False)
    monkeypatch.delenv("FAKE_AGENT_DELAY", raising=False)
    brain = HubBrain(cfg)

    result = brain.ask("hello")
    assert result["ok"] is True
    assert result["answer"] == "claude answer"
    first = _read_log(log_path)[0]
    assert first["app_server"] is True and "hello" in first["prompt"]
    argv = first["argv"]
    assert argv[0] == "-p"
    mcp = json.loads(argv[argv.index("--mcp-config") + 1])
    server = mcp["mcpServers"]["say_pilot_hub"]
    assert server["args"] == ["-m", "say_pilot.hub", "mcp"]
    assert server["env"]["SAY_PILOT_HUB_STATE_DIR"] == str(cfg.state_dir)
    assert not any("WEB" in key or "TELEGRAM" in key for key in server["env"])
    brain_server = mcp["mcpServers"]["say_pilot_brain"]
    assert brain_server["args"] == ["-m", "say_pilot.hub", "brain-mcp"]
    assert brain_server["env"]["SAY_PILOT_HUB_STATE_DIR"] == str(cfg.state_dir)
    desktop = mcp["mcpServers"]["say_pilot"]
    assert desktop["args"] == ["-m", "say_pilot.mcp_server"]
    assert argv[argv.index("--permission-mode") + 1] == "manual"
    assert argv[argv.index("--permission-prompt-tool") + 1] == "stdio"
    assert "--permission-prompts" not in argv
    assert "--dangerously-skip-permissions" not in argv
    allowed = argv[argv.index("--allowedTools") + 1:]
    short_names = {name.rsplit("__", 1)[-1] for name in allowed}
    assert set(HUB_TOOL_NAMES).issubset(short_names)
    assert set(BRAIN_TOOL_NAMES).issubset(short_names)
    assert set(DESKTOP_TOOL_NAMES).issubset(short_names)

    resumed = brain.ask("again")
    assert resumed["ok"] is True
    resume_argv = _read_log(log_path)[1]["argv"]
    assert resume_argv[resume_argv.index("--resume") + 1] == "sid-claude"


@pytest.mark.parametrize(
    ("tier", "sandbox", "resume_reviewer"),
    [
        ("request", "workspace-write", "user"),
        ("auto-review", "workspace-write", "auto-review"),
        ("full-access", "danger-full-access", ""),
    ],
)
def test_brain_codex_permission_tiers(
    tmp_path, monkeypatch, fake_clis, tier, sandbox, resume_reviewer
):
    cfg = _make_cfg(tmp_path, fake_clis, brain_permission=tier)
    log_path = tmp_path / "agent.log"
    monkeypatch.setenv("FAKE_AGENT_LOG", str(log_path))
    monkeypatch.delenv("FAKE_SESSION_LOST", raising=False)
    monkeypatch.delenv("FAKE_AGENT_DELAY", raising=False)
    monkeypatch.delenv("FAKE_AGENT_FAIL", raising=False)
    brain = HubBrain(cfg)

    assert brain.ask("第一句")["ok"] is True
    first = _read_log(log_path)[0]
    argv = first["argv"]
    if tier == "request":
        assert argv[0] == "app-server"
        assert first["params"]["sandbox"] == sandbox
        assert first["params"]["approvalPolicy"] == "on-request"
        assert first["params"]["approvalsReviewer"] == "user"
        assert "--approve-for-me" not in argv
    elif tier == "auto-review":
        assert argv[0] == "app-server"
        assert first["params"]["sandbox"] == sandbox
        assert first["params"]["approvalPolicy"] == "on-request"
        assert first["params"]["approvalsReviewer"] == "auto_review"
    else:
        assert argv[0] == "app-server"
        assert first["params"]["sandbox"] == sandbox
        assert first["params"]["approvalPolicy"] == "never"
        assert first["params"]["approvalsReviewer"] == "user"
    if tier in ("request", "auto-review", "full-access"):
        assert 'mcp_servers.say_pilot_hub.default_tools_approval_mode="approve"' in argv
        assert 'mcp_servers.say_pilot_brain.default_tools_approval_mode="approve"' in argv
        assert 'mcp_servers.say_pilot.default_tools_approval_mode="approve"' in argv

    assert brain.ask("第二句")["ok"] is True
    second = _read_log(log_path)[1]
    if tier in ("request", "auto-review", "full-access"):
        assert second["resumed"] is True
        assert second["params"]["threadId"] == "sid-codex"
        assert second["params"]["sandbox"] == sandbox
        assert second["params"]["approvalPolicy"] == ("never" if tier == "full-access" else "on-request")
        assert second["params"]["approvalsReviewer"] == ("auto_review" if tier == "auto-review" else "user")
        assert 'mcp_servers.say_pilot_hub.default_tools_approval_mode="approve"' in second["argv"]
        assert 'mcp_servers.say_pilot_brain.default_tools_approval_mode="approve"' in second["argv"]
    else:
        resumed = second["argv"]
        assert "resume" in resumed
        assert f'sandbox_mode="{sandbox}"' in resumed
        if resume_reviewer:
            assert 'approval_policy="on-request"' in resumed
            assert resumed[resumed.index("--approvals-reviewer") + 1] == resume_reviewer
            assert "--approve-for-me" not in resumed
            assert 'mcp_servers.say_pilot_hub.default_tools_approval_mode="approve"' in resumed
            assert 'mcp_servers.say_pilot_brain.default_tools_approval_mode="approve"' in resumed
        else:
            assert 'approval_policy="never"' in resumed
            assert "--approvals-reviewer" not in resumed


def test_brain_claude_permission_tiers(tmp_path, monkeypatch, fake_clis):
    log_path = tmp_path / "agent.log"
    monkeypatch.setenv("FAKE_AGENT_LOG", str(log_path))
    monkeypatch.delenv("FAKE_SESSION_LOST", raising=False)
    monkeypatch.delenv("FAKE_AGENT_DELAY", raising=False)
    monkeypatch.delenv("FAKE_AGENT_FAIL", raising=False)

    (tmp_path / "full").mkdir()
    full = HubBrain(
        _make_cfg(tmp_path / "full", fake_clis, agent="claude", brain_permission="full-access")
    )
    assert full.ask("你好")["ok"] is True
    argv = _read_log(log_path)[0]["argv"]
    assert "--dangerously-skip-permissions" in argv
    assert "--permission-mode" not in argv
    assert "--allowedTools" not in argv
    payload = json.loads(argv[argv.index("--mcp-config") + 1])
    assert set(payload["mcpServers"]) == {"say_pilot_hub", "say_pilot_brain", "say_pilot"}

    (tmp_path / "blocked").mkdir()
    blocked = HubBrain(
        _make_cfg(
            tmp_path / "blocked", fake_clis, agent="claude", brain_permission="auto-review"
        )
    )
    result = blocked.ask("你好")
    assert result["ok"] is False
    assert result["error"] == "BRAIN_PERMISSION_UNSUPPORTED"
    assert "帮我批准" in result["message"]
    assert len(_read_log(log_path)) == 1
    history = conversations.list_conversations(blocked.cfg.state_dir)
    assert history["conversations"]


def test_brain_retries_fresh_when_session_lost(tmp_path, monkeypatch, fake_clis):
    cfg = _make_cfg(tmp_path, fake_clis)
    log_path = tmp_path / "agent.log"
    monkeypatch.setenv("FAKE_AGENT_LOG", str(log_path))
    monkeypatch.delenv("FAKE_SESSION_LOST", raising=False)
    monkeypatch.delenv("FAKE_AGENT_DELAY", raising=False)
    brain = HubBrain(cfg)
    assert brain.ask("第一句")["ok"] is True

    monkeypatch.setenv("FAKE_SESSION_LOST", "1")
    result = brain.ask("第二句")
    assert result["ok"] is True
    assert result["session_reset"] is True
    assert result["turns"] == 1
    records = _read_log(log_path)
    assert len(records) == 2
    assert records[1]["resumed"] is False


def test_worker_commands_include_desktop_mcp(tmp_path, monkeypatch):
    monkeypatch.delenv("SAY_PILOT_CONFIG", raising=False)
    codex = build_codex_command("codex-cli", project=tmp_path, sandbox="workspace-write")
    assert "--approve-for-me" in codex
    assert any(str(part).startswith("mcp_servers.say_pilot.command=") for part in codex)
    assert any(str(part).startswith("mcp_servers.say_pilot.args=") for part in codex)
    assert not any("say_pilot_hub" in str(part) for part in codex)
    assert not any("say_pilot_brain" in str(part) for part in codex)

    resumed = build_codex_command("codex-cli", project=tmp_path, session_id="sid-1")
    assert "--approvals-reviewer" in resumed
    assert any(str(part).startswith("mcp_servers.say_pilot.command=") for part in resumed)

    claude = build_claude_command("claude-cli", permission_mode="auto")
    payload = json.loads(claude[claude.index("--mcp-config") + 1])
    assert list(payload["mcpServers"]) == ["say_pilot"]
    assert payload["mcpServers"]["say_pilot"]["args"] == ["-m", "say_pilot.mcp_server"]
    assert "--dangerously-skip-permissions" in claude

    restricted = build_claude_command("claude-cli", permission_mode="plan")
    restricted_payload = json.loads(restricted[restricted.index("--mcp-config") + 1])
    assert "say_pilot" in restricted_payload["mcpServers"]
    assert restricted[restricted.index("--permission-mode") + 1] == "plan"


def test_build_commands_apply_explicit_permission(tmp_path):
    request_new = build_codex_command("codex-cli", project=tmp_path, permission="request")
    assert request_new[request_new.index("-s") + 1] == "workspace-write"
    assert 'approval_policy="on-request"' in request_new
    assert request_new[request_new.index("--approvals-reviewer") + 1] == "user"
    assert "--approve-for-me" not in request_new
    assert 'mcp_servers.say_pilot.default_tools_approval_mode="approve"' in request_new
    assert not any("say_pilot_hub" in str(part) for part in request_new)

    review_new = build_codex_command("codex-cli", project=tmp_path, permission="auto-review")
    assert "--approve-for-me" in review_new
    assert "-s" not in review_new
    assert "--approvals-reviewer" not in review_new

    full_new = build_codex_command("codex-cli", project=tmp_path, permission="full-access")
    assert full_new[full_new.index("-s") + 1] == "danger-full-access"
    assert 'approval_policy="never"' in full_new
    assert "--approve-for-me" not in full_new
    assert not any("default_tools_approval_mode" in str(part) for part in full_new)

    brain_request = build_codex_command(
        "codex-cli", project=tmp_path, brain=True, permission="request", mcp_env={}
    )
    assert 'mcp_servers.say_pilot_hub.default_tools_approval_mode="approve"' in brain_request
    assert 'mcp_servers.say_pilot_brain.default_tools_approval_mode="approve"' in brain_request
    assert 'mcp_servers.say_pilot.default_tools_approval_mode="approve"' in brain_request

    request_resume = build_codex_command(
        "codex-cli", project=tmp_path, session_id="sid-1", permission="request"
    )
    assert 'sandbox_mode="workspace-write"' in request_resume
    assert 'approval_policy="on-request"' in request_resume
    assert request_resume[request_resume.index("--approvals-reviewer") + 1] == "user"

    review_resume = build_codex_command(
        "codex-cli", project=tmp_path, session_id="sid-1", permission="auto-review"
    )
    assert 'sandbox_mode="workspace-write"' in review_resume
    assert review_resume[review_resume.index("--approvals-reviewer") + 1] == "auto-review"

    full_resume = build_codex_command(
        "codex-cli", project=tmp_path, session_id="sid-1", permission="full-access"
    )
    assert 'sandbox_mode="danger-full-access"' in full_resume
    assert 'approval_policy="never"' in full_resume
    assert "--approvals-reviewer" not in full_resume

    with pytest.raises(ValueError):
        build_codex_command("codex-cli", project=tmp_path, permission="bogus")

    claude_full = build_claude_command("claude-cli", permission="full-access")
    assert "--dangerously-skip-permissions" in claude_full
    assert "--permission-mode" not in claude_full
    claude_request = build_claude_command("claude-cli", permission="request")
    assert claude_request[claude_request.index("--permission-mode") + 1] == "manual"
    assert "--dangerously-skip-permissions" not in claude_request
    claude_brain_full = build_claude_command(
        "claude-cli", brain=True, permission="full-access", mcp_env={}
    )
    assert "--dangerously-skip-permissions" in claude_brain_full
    payload = json.loads(claude_brain_full[claude_brain_full.index("--mcp-config") + 1])
    assert set(payload["mcpServers"]) == {"say_pilot_hub", "say_pilot_brain", "say_pilot"}
    with pytest.raises(ValueError):
        build_claude_command("claude-cli", permission="auto-review")
    with pytest.raises(ValueError):
        build_claude_command("claude-cli", permission="bogus")


def test_desktop_tool_allowlist_matches_mcp_server():
    from say_pilot.mcp_server import build_server

    server = build_server(enable_voice_widget=False)
    names = tuple(tool.name for tool in asyncio.run(server.list_tools()))
    assert names == DESKTOP_TOOL_NAMES


def test_run_once_times_out_and_kills_child(tmp_path, monkeypatch, fake_clis):
    monkeypatch.setenv("FAKE_AGENT_DELAY", "5")
    monkeypatch.delenv("FAKE_AGENT_FAIL", raising=False)
    result = run_once(
        build_codex_command(str(fake_clis["codex"]), project=tmp_path, brain=True, mcp_env={}),
        prompt="hi",
        cwd=tmp_path,
        agent="codex",
        timeout=0.4,
        env=child_env("codex"),
    )
    assert result.ok is False
    assert result.timed_out is True
    assert "超时" in result.error


def test_parse_streams_handle_answers_and_errors():
    codex = parse_codex_stream(
        "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "t1"}),
                json.dumps(
                    {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}}
                ),
                json.dumps({"type": "turn.completed"}),
            ]
        )
    )
    assert codex.answer == "done" and codex.session_id == "t1" and not codex.is_error
    claude = parse_claude_stream(
        "\n".join(
            [
                json.dumps({"type": "system", "subtype": "init", "session_id": "s1"}),
                json.dumps(
                    {"type": "result", "session_id": "s1", "result": "ok", "is_error": False}
                ),
            ]
        )
    )
    assert claude.answer == "ok" and claude.session_id == "s1"
    failed = parse_claude_stream(
        json.dumps({"type": "result", "result": "boom", "is_error": True})
    )
    assert failed.is_error and failed.error == "boom"


def test_task_lifecycle_start_wait_resume_and_output(tmp_path, monkeypatch, fake_clis):
    cfg = _make_cfg(tmp_path, fake_clis)
    log_path = tmp_path / "agent.log"
    monkeypatch.setenv("FAKE_AGENT_LOG", str(log_path))
    monkeypatch.setenv("FAKE_AGENT_DELAY", "0")
    monkeypatch.delenv("FAKE_AGENT_FAIL", raising=False)
    monkeypatch.delenv("FAKE_SESSION_LOST", raising=False)

    started = tasks.start_task(cfg, agent="codex", project="proj", prompt="do it", name="demo")
    assert started["ok"] is True
    task_id = started["task"]["id"]
    waited = tasks.wait_task(cfg, task_id, timeout_seconds=20)
    assert waited["ok"] is True and waited["timed_out"] is False
    task = waited["task"]
    assert task["status"] == "done"
    assert task["result"] == "codex answer"
    assert task["session_id"] == "sid-codex"
    assert task["turns"] == 1

    resumed = tasks.send_task_message(cfg, task_id, "再来一轮")
    assert resumed["ok"] is True
    waited = tasks.wait_task(cfg, task_id, timeout_seconds=20)
    assert waited["task"]["status"] == "done"
    assert waited["task"]["turns"] == 2
    records = _read_log(log_path)
    assert len(records) == 2
    assert records[0].get("app_server") is True
    assert records[1]["resumed"] is True
    assert records[1]["prompt"] == "再来一轮"

    listed = tasks.list_tasks(cfg, include_finished=False)
    assert listed["active"] == 0
    output = tasks.task_output(cfg, task_id)
    assert output["ok"] is True
    assert "hub.turn.end" in output["log_tail"]


def test_task_permission_is_chosen_per_task(tmp_path, monkeypatch, fake_clis):
    cfg = _make_cfg(tmp_path, fake_clis)
    log_path = tmp_path / "agent.log"
    monkeypatch.setenv("FAKE_AGENT_LOG", str(log_path))
    monkeypatch.setenv("FAKE_AGENT_DELAY", "0")
    monkeypatch.delenv("FAKE_AGENT_FAIL", raising=False)
    monkeypatch.delenv("FAKE_SESSION_LOST", raising=False)

    invalid = tasks.start_task(
        cfg, agent="codex", project="proj", prompt="x", permission="yolo"
    )
    assert invalid["ok"] is False
    assert invalid["error"] == "INVALID_PERMISSION"
    assert invalid["hint"]

    blocked = tasks.start_task(
        cfg, agent="claude", project="proj", prompt="x", permission="auto-review"
    )
    assert blocked["ok"] is False
    assert blocked["error"] == "PERMISSION_UNSUPPORTED"

    started = tasks.start_task(
        cfg, agent="codex", project="proj", prompt="full run", permission="full-access"
    )
    assert started["ok"] is True
    assert started["task"]["permission"] == "full-access"
    waited = tasks.wait_task(cfg, started["task"]["id"], timeout_seconds=20)
    assert waited["task"]["status"] == "done"
    assert waited["task"]["permission"] == "full-access"
    record = _read_log(log_path)[0]
    assert record["app_server"] is True
    assert record["argv"][0] == "app-server"
    assert record["params"]["sandbox"] == "danger-full-access"
    assert record["params"]["approvalPolicy"] == "never"
    assert record["params"]["approvalsReviewer"] == "user"

    default = tasks.start_task(cfg, agent="claude", project="proj", prompt="plain")
    assert default["ok"] is True
    assert default["task"]["permission"] == "request"
    waited = tasks.wait_task(cfg, default["task"]["id"], timeout_seconds=20)
    assert waited["task"]["status"] == "done"
    claude_argv = _read_log(log_path)[1]["argv"]
    assert claude_argv[claude_argv.index("--permission-mode") + 1] == "manual"
    assert "--dangerously-skip-permissions" not in claude_argv


@pytest.mark.parametrize(
    ("permission", "sandbox", "approval_policy", "reviewer"),
    [
        ("request", "workspace-write", "on-request", "user"),
        ("auto-review", "workspace-write", "on-request", "auto_review"),
        ("full-access", "danger-full-access", "never", "user"),
    ],
)
def test_task_codex_permission_tiers_use_appserver(
    tmp_path, monkeypatch, fake_clis, permission, sandbox, approval_policy, reviewer
):
    cfg = _make_cfg(tmp_path, fake_clis)
    log_path = tmp_path / "agent.log"
    monkeypatch.setenv("FAKE_AGENT_LOG", str(log_path))
    monkeypatch.delenv("FAKE_AGENT_FAIL", raising=False)
    monkeypatch.delenv("FAKE_SESSION_LOST", raising=False)
    started = tasks.start_task(
        cfg, agent="codex", project="proj", prompt="run", permission=permission
    )
    assert started["ok"] is True
    waited = tasks.wait_task(cfg, started["task"]["id"], timeout_seconds=20)
    assert waited["task"]["status"] == "done"
    record = _read_log(log_path)[0]
    assert record["app_server"] is True
    assert record["argv"][0] == "app-server"
    assert record["params"]["sandbox"] == sandbox
    assert record["params"]["approvalPolicy"] == approval_policy
    assert record["params"]["approvalsReviewer"] == reviewer


def test_tasks_run_in_parallel_and_enforce_concurrency(tmp_path, monkeypatch, fake_clis):
    cfg = _make_cfg(tmp_path, fake_clis, max_concurrent=2)
    monkeypatch.setenv("FAKE_AGENT_DELAY", "1.0")
    monkeypatch.delenv("FAKE_AGENT_FAIL", raising=False)
    first = tasks.start_task(cfg, agent="codex", project="proj", prompt="one")
    second = tasks.start_task(cfg, agent="claude", project="proj", prompt="two")
    assert first["ok"] and second["ok"]
    third = tasks.start_task(cfg, agent="codex", project="proj", prompt="three")
    assert third["ok"] is False
    assert third["error"] == "TOO_MANY_TASKS"

    one = tasks.wait_task(cfg, first["task"]["id"], timeout_seconds=20)["task"]
    two = tasks.wait_task(cfg, second["task"]["id"], timeout_seconds=20)["task"]
    assert one["status"] == "done" and two["status"] == "done"
    assert max(one["started_at"], two["started_at"]) < min(one["finished_at"], two["finished_at"])

    after = tasks.start_task(cfg, agent="codex", project="proj", prompt="four")
    assert after["ok"] is True
    assert tasks.wait_task(cfg, after["task"]["id"], timeout_seconds=20)["task"]["status"] == "done"


def test_cancel_task_stops_runner_and_cli(tmp_path, monkeypatch, fake_clis):
    cfg = _make_cfg(tmp_path, fake_clis)
    pid_file = tmp_path / "child.pid"
    monkeypatch.setenv("FAKE_AGENT_DELAY", "30")
    monkeypatch.setenv("FAKE_PID_FILE", str(pid_file))
    monkeypatch.delenv("FAKE_AGENT_FAIL", raising=False)
    started = tasks.start_task(cfg, agent="codex", project="proj", prompt="slow")
    assert started["ok"] is True
    task_id = started["task"]["id"]
    runner_pid = int(started["task"]["pid"])

    child_pid = 0
    deadline = time.time() + 8
    while time.time() < deadline:
        if pid_file.is_file():
            content = pid_file.read_text(encoding="utf-8").strip()
            if content:
                child_pid = int(content.splitlines()[-1])
                break
        time.sleep(0.05)
    assert child_pid > 0
    try:
        cancelled = tasks.cancel_task(cfg, task_id)
        assert cancelled["ok"] is True
        assert cancelled["task"]["status"] == "cancelled"
        deadline = time.time() + 5
        while time.time() < deadline and pid_alive(child_pid):
            time.sleep(0.05)
        assert pid_alive(child_pid) is False
        assert pid_alive(runner_pid) is False
    finally:
        if pid_alive(child_pid):
            try:
                os.kill(child_pid, 9)
            except OSError:
                pass


def test_task_failure_reports_error(tmp_path, monkeypatch, fake_clis):
    cfg = _make_cfg(tmp_path, fake_clis)
    monkeypatch.setenv("FAKE_AGENT_FAIL", "1")
    monkeypatch.delenv("FAKE_AGENT_DELAY", raising=False)
    started = tasks.start_task(cfg, agent="codex", project="proj", prompt="fail")
    waited = tasks.wait_task(cfg, started["task"]["id"], timeout_seconds=20)
    assert waited["task"]["status"] == "failed"
    assert waited["task"]["result"] == ""
    assert waited["task"]["error"]


def test_mcp_server_registers_nine_tools(tmp_path, fake_clis):
    cfg = _make_cfg(tmp_path, fake_clis)
    app = build_hub_server(cfg)
    tools = asyncio.run(app.list_tools())
    assert [tool.name for tool in tools] == list(HUB_TOOL_NAMES)
    result = asyncio.run(app.call_tool("hub_list_projects", {}))
    assert "proj" in result.content[0].text
    missing = asyncio.run(app.call_tool("hub_task_status", {"task_id": "nope"}))
    assert "TASK_NOT_FOUND" in missing.content[0].text
    agents = json.loads(asyncio.run(app.call_tool("hub_list_agents", {})).content[0].text)
    assert agents["brain_permission"] == "request"
    by_name = {item["name"]: item for item in agents["agents"]}
    assert by_name["codex"]["permissions"] == ["request", "auto-review", "full-access"]
    assert by_name["claude"]["permissions"] == ["request", "full-access"]
    bad = asyncio.run(
        app.call_tool(
            "hub_start_task",
            {"agent": "codex", "project": "proj", "prompt": "x", "permission": "yolo"},
        )
    )
    assert "INVALID_PERMISSION" in bad.content[0].text
    unsupported = asyncio.run(
        app.call_tool(
            "hub_start_task",
            {
                "agent": "claude",
                "project": "proj",
                "prompt": "x",
                "permission": "auto-review",
            },
        )
    )
    assert "PERMISSION_UNSUPPORTED" in unsupported.content[0].text


def test_web_login_chat_history_and_logout(tmp_path, fake_clis):
    cfg = _make_cfg(tmp_path, fake_clis)
    hub = _FakeHub(cfg)
    server = HubWebServer(hub, cfg, host="127.0.0.1", port=0, users="admin:web-pass")
    port = server.start()
    base = f"http://127.0.0.1:{port}"
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    try:
        status, _ = _request(opener, base + "/api/status")
        assert status == 401
        for path in ("/api/conversations", "/api/conversations/x"):
            status, _ = _request(opener, base + path)
            assert status == 401
        status, _ = _request(opener, base + "/api/new", data={})
        assert status == 401
        field = "pass" + "word"
        status, _ = _request(opener, base + "/api/login", data={"username": "admin", field: "wrong"})
        assert status == 401
        status, _ = _request(
            opener, base + "/api/login", data={"username": "admin", field: "web-pass"}
        )
        assert status == 200
        status, body = _request(opener, base + "/api/status")
        assert status == 200
        assert json.loads(body)["agent"] == "codex"
        status, body = _request(opener, base + "/api/ask", data={"text": "你好"})
        assert status == 200
        assert json.loads(body)["answer"] == "收到：你好"
        assert hub.asked == ["你好"]
        status, body = _request(opener, base + "/api/history")
        assert status == 200
        messages = json.loads(body)["messages"]
        assert [item["role"] for item in messages] == ["user", "assistant"]
        assert [item["source"] for item in messages] == ["web", "web"]
        assert hub.sources == ["web"]
        status, body = _request(opener, base + "/api/conversations")
        assert status == 200
        listing = json.loads(body)
        assert listing["active_id"]
        assert len(listing["conversations"]) == 1
        summary = listing["conversations"][0]
        assert summary["title"] == "你好"
        assert summary["sources"] == ["web"]
        assert summary["message_count"] == 2
        status, body = _request(opener, base + "/api/conversations/" + summary["id"])
        assert status == 200
        detail = json.loads(body)["conversation"]
        assert [item["text"] for item in detail["messages"]] == ["你好", "收到：你好"]
        status, _ = _request(opener, base + "/api/conversations/nope")
        assert status == 404
        status, body = _request(opener, base + "/api/new", data={})
        assert status == 200
        assert hub.reset_count == 1
        status, body = _request(opener, base + "/api/conversations")
        assert json.loads(body)["active_id"] == ""
        assert len(json.loads(body)["conversations"]) == 1
        status, body = _request(opener, base + "/")
        assert status == 200 and "say-pilot" in body and "聊天记录" in body
        status, _ = _request(opener, base + "/api/logout", data={})
        assert status == 200
        status, _ = _request(opener, base + "/api/status")
        assert status == 401
    finally:
        server.stop()


def test_web_signed_cookie_survives_restart_and_rejects_tampering(tmp_path, fake_clis):
    base = _make_cfg(tmp_path, fake_clis)
    signing = "sign-key-for-test"
    cfg = replace(base, **{"web_" + "sec" + "ret": signing, "web_users": "admin:web-pass"})
    hub = _FakeHub(cfg)
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    first = HubWebServer(hub, cfg, host="127.0.0.1", port=0)
    port = first.start()
    try:
        field = "pass" + "word"
        status, _ = _request(
            opener,
            f"http://127.0.0.1:{port}/api/login",
            data={"username": "admin", field: "web-pass"},
        )
        assert status == 200
        cookie_value = next(item.value for item in jar if item.name == "say_pilot_session")
    finally:
        first.stop()

    header = {"Cookie": "say_pilot_session=" + cookie_value}
    second = HubWebServer(hub, cfg, host="127.0.0.1", port=0)
    port = second.start()
    try:
        status, _ = _request(
            urllib.request.build_opener(), f"http://127.0.0.1:{port}/api/status", headers=header
        )
        assert status == 200
        tampered = cookie_value[:-1] + ("0" if cookie_value[-1] != "0" else "1")
        status, _ = _request(
            urllib.request.build_opener(),
            f"http://127.0.0.1:{port}/api/status",
            headers={"Cookie": "say_pilot_session=" + tampered},
        )
        assert status == 401
        status, _ = _request(
            urllib.request.build_opener(),
            f"http://127.0.0.1:{port}/api/logout",
            data={},
            headers=header,
        )
        assert status == 200
        status, _ = _request(
            urllib.request.build_opener(), f"http://127.0.0.1:{port}/api/status", headers=header
        )
        assert status == 401
    finally:
        second.stop()


def test_web_logout_consumes_request_body_before_keepalive_reply(tmp_path, fake_clis):
    cfg = _make_cfg(tmp_path, fake_clis)
    server = HubWebServer(_FakeHub(cfg), cfg, host="127.0.0.1", port=0, users="admin:web-pass")
    port = server.start()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        body = json.dumps({"unused": "x" * 1024}).encode("utf-8")
        conn.request(
            "POST",
            "/api/logout",
            body=body,
            headers={"Content-Type": "application/json", "Content-Length": str(len(body))},
        )
        first = conn.getresponse()
        first.read()
        assert first.status == 200
        conn.request("GET", "/api/status")
        second = conn.getresponse()
        second.read()
        assert second.status == 401
    finally:
        conn.close()
        server.stop()


def test_web_server_bounds_public_connection_resources(tmp_path, fake_clis):
    from say_pilot.hub import web as web_module

    cfg = _make_cfg(tmp_path, fake_clis)
    server = HubWebServer(_FakeHub(cfg), cfg, host="127.0.0.1", port=0, users="admin:web-pass")
    server.start()
    try:
        assert isinstance(server._httpd, web_module._BoundedThreadingHTTPServer)
        assert server._httpd.request_queue_size == web_module.HTTP_MAX_WORKERS
        assert server._httpd._request_slots._value == web_module.HTTP_MAX_WORKERS
    finally:
        server.stop()


def test_telegram_whitelist_commands_and_replies(tmp_path, monkeypatch, fake_clis):
    cfg = _make_cfg(tmp_path, fake_clis)
    cfg = replace(cfg, **{"telegram_" + "tok" + "en": "tg-key", "telegram_allowed_users": "42"})
    hub = _FakeHub(cfg)
    bot = TelegramBot(hub, cfg)
    sent: list[tuple[int, str]] = []
    monkeypatch.setattr(bot, "send_message", lambda chat_id, text: sent.append((chat_id, text)))
    monkeypatch.setattr(bot, "send_typing", lambda chat_id: None)

    def update(update_id: int, chat_type: str, user_id: int, text: str) -> dict:
        return {
            "update_id": update_id,
            "message": {
                "chat": {"id": user_id, "type": chat_type},
                "from": {"id": user_id},
                "text": text,
            },
        }

    assert bot.handle_update(update(1, "group", 42, "hi")) is False
    assert bot.handle_update(update(2, "private", 7, "hi")) is False
    assert bot.handle_update(update(3, "private", 42, "/status")) is True
    assert any("大脑：codex" in text for _, text in sent)
    assert bot.handle_update(update(4, "private", 42, "你好")) is True
    assert hub.asked == ["你好"]
    assert hub.sources == ["telegram"]
    assert sent[-1] == (42, "收到：你好")
    assert bot.handle_update(update(5, "private", 42, "/new")) is True
    assert hub.reset_count == 1
    assert bot.handle_update(update(6, "private", 42, "/help")) is True
    assert "直接发消息" in sent[-1][1]
    assert bot._offset == 7


def test_telegram_helpers_and_missing_config(tmp_path, fake_clis):
    assert parse_allowed_users("1, 2 3") == {1, 2, 3}
    with pytest.raises(ConfigError):
        parse_allowed_users("abc")
    cfg = _make_cfg(tmp_path, fake_clis)
    with pytest.raises(ConfigError):
        TelegramBot(_FakeHub(cfg), cfg)
    cfg2 = replace(
        cfg, **{"telegram_" + "tok" + "en": "tg-key", "telegram_allowed_users": ""}
    )
    with pytest.raises(ConfigError):
        TelegramBot(_FakeHub(cfg2), cfg2)
    chunks = split_message("a" * 8000)
    assert all(len(chunk) <= 3900 for chunk in chunks)
    assert "".join(chunks) == "a" * 8000


def test_voice_loop_emits_events_and_speaks(tmp_path, monkeypatch, fake_clis):
    from say_pilot.hub import voice as hub_voice

    cfg = _make_cfg(tmp_path, fake_clis)
    hub = _FakeHub(cfg)
    asked_sources: list[str] = []

    def fake_ask(text: str, *, source: str = "desktop") -> dict:
        asked_sources.append(source)
        return {"ok": True, "answer": "**你好** `世界`", "elapsed_ms": 12}

    hub.ask = fake_ask
    responses = [
        {"ok": True, "transcript": "打个招呼"},
        {"ok": False, "error": "CANCELLED"},
    ]

    def fake_listen_once(*args, **kwargs):
        return responses.pop(0) if responses else {"ok": False, "error": "CANCELLED"}

    class DummySession:
        def close(self) -> None:
            return None

    spoken: list[str] = []
    monkeypatch.setattr(hub_voice, "listen_once", fake_listen_once)
    monkeypatch.setattr(hub_voice, "speak", lambda text, **kwargs: spoken.append(text))
    monkeypatch.setattr(hub_voice.HubVoiceLoop, "_make_session", lambda self: DummySession())
    events: list[dict] = []
    loop = hub_voice.HubVoiceLoop(hub, speak_reply=True, on_event=events.append)
    assert loop.start() is True
    loop.wait(5)
    kinds = [event["type"] for event in events]
    assert "transcript" in kinds and "thinking" in kinds and "answer" in kinds
    assert spoken == ["你好 世界"]
    assert asked_sources == ["desktop"]


def test_streaming_speech_cancel_skips_queued_chunks(monkeypatch):
    from say_pilot.hub import voice as hub_voice

    started = threading.Event()
    release = threading.Event()
    spoken: list[str] = []

    def fake_speak(text: str, **kwargs):
        spoken.append(text)
        started.set()
        release.wait(1)
        return True

    monkeypatch.setattr(hub_voice, "speak", fake_speak)
    monkeypatch.setattr(hub_voice.echo, "interrupt", lambda owner=None: 0.0)
    stream = hub_voice._StreamingSpeech("desktop")
    stream.feed("turn-1", "第一句。第二句。")
    assert started.wait(1)
    stream.cancel("turn-1")
    release.set()
    stream.wait_idle(2)

    assert spoken == ["第一句。"]
    assert "turn-1" not in stream._states


def test_cli_ask_check_and_task_commands(tmp_path, monkeypatch, fake_clis, capsys):
    project = tmp_path / "proj"
    project.mkdir(exist_ok=True)
    log_path = tmp_path / "agent.log"
    monkeypatch.setenv("SAY_PILOT_HUB_AGENT", "codex")
    monkeypatch.setenv("SAY_PILOT_HUB_PROJECT", str(project))
    monkeypatch.setenv("SAY_PILOT_HUB_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("SAY_PILOT_HUB_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("SAY_PILOT_HUB_CODEX_BIN", str(fake_clis["codex"]))
    monkeypatch.setenv("SAY_PILOT_HUB_CLAUDE_BIN", str(fake_clis["claude"]))
    monkeypatch.setenv("FAKE_AGENT_LOG", str(log_path))
    monkeypatch.setenv("FAKE_AGENT_DELAY", "0")
    monkeypatch.delenv("FAKE_AGENT_FAIL", raising=False)
    monkeypatch.delenv("FAKE_SESSION_LOST", raising=False)

    assert hub_cli.main(["ask", "你好"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["answer"] == "codex answer"
    recorded = conversations.list_conversations(tmp_path / "state")
    assert recorded["active_id"]
    detail = conversations.get_conversation(tmp_path / "state", recorded["active_id"])
    assert detail is not None and detail["sources"] == ["cli"]

    assert hub_cli.main(["check"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["hub"]["agent"] == "codex"
    assert payload["agents"]["codex"]["available"] is True
    assert payload["web"]["configured"] is False

    assert hub_cli.main(["tasks"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True

    assert hub_cli.main([
        "start",
        "--agent",
        "claude",
        "--project",
        "proj",
        "--permission",
        "full-access",
        "干活",
    ]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["task"]["permission"] == "full-access"
    task_id = payload["task"]["id"]
    cfg = HubConfig.load()
    waited = tasks.wait_task(cfg, task_id, timeout_seconds=20)
    assert waited["task"]["status"] == "done"
    assert waited["task"]["permission"] == "full-access"


def test_conversations_store_sources_and_legacy_migration(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    legacy = {
        "messages": [
            {"role": "user", "text": "旧问题", "at": 100.0},
            {"role": "assistant", "text": "旧回答", "at": 101.0},
        ]
    }
    (state / "web-chat.json").write_text(json.dumps(legacy), encoding="utf-8")

    listing = conversations.list_conversations(state)
    assert listing["active_id"] == ""
    assert len(listing["conversations"]) == 1
    legacy_summary = listing["conversations"][0]
    assert legacy_summary["id"] == "legacy-web"
    assert legacy_summary["title"] == "旧问题"
    assert legacy_summary["sources"] == ["web"]
    detail = conversations.get_conversation(state, "legacy-web")
    assert detail is not None
    assert [item["text"] for item in detail["messages"]] == ["旧问题", "旧回答"]
    assert {item["source"] for item in detail["messages"]} == {"web"}
    assert conversations.active_messages(state) == []

    first_id = conversations.record_exchange(
        state, "", source="telegram", user_text="第一句", answer="第一答"
    )
    assert first_id and first_id != "legacy-web"
    assert conversations.active_messages(state)[0]["text"] == "第一句"
    assert conversations.list_conversations(state)["active_id"] == first_id
    conversations.record_exchange(
        state, first_id, source="desktop", user_text="第二句", answer="第二答"
    )
    detail = conversations.get_conversation(state, first_id)
    assert detail is not None
    assert detail["sources"] == ["telegram", "desktop"]
    assert [item["source"] for item in detail["messages"]] == [
        "telegram",
        "telegram",
        "desktop",
        "desktop",
    ]
    assert len(conversations.list_conversations(state)["conversations"]) == 2

    failed_id = conversations.record_exchange(
        state, first_id, source="web", user_text="第三句", error="处理失败"
    )
    assert failed_id == first_id
    detail = conversations.get_conversation(state, first_id)
    assert detail is not None
    assert detail["sources"] == ["telegram", "desktop", "web"]
    assert detail["messages"][-1]["role"] == "error"

    conversations.clear_active(state)
    assert conversations.list_conversations(state)["active_id"] == ""
    assert conversations.get_conversation(state, "bad id!") is None
    assert conversations.get_conversation(state, "missing") is None


def test_brain_records_conversations_with_sources_and_reset(tmp_path, monkeypatch, fake_clis):
    cfg = _make_cfg(tmp_path, fake_clis)
    monkeypatch.setenv("FAKE_AGENT_LOG", str(tmp_path / "agent.log"))
    monkeypatch.delenv("FAKE_SESSION_LOST", raising=False)
    monkeypatch.delenv("FAKE_AGENT_DELAY", raising=False)
    monkeypatch.delenv("FAKE_AGENT_FAIL", raising=False)
    brain = HubBrain(cfg)

    first = brain.ask("来自 Telegram 的问题", source="telegram")
    assert first["ok"] is True
    conversation_id = first["conversation_id"]
    assert conversation_id
    detail = conversations.get_conversation(cfg.state_dir, conversation_id)
    assert detail is not None
    assert detail["sources"] == ["telegram"]
    assert [item["role"] for item in detail["messages"]] == ["user", "assistant"]
    assert detail["messages"][0]["source"] == "telegram"
    assert conversations.list_conversations(cfg.state_dir)["active_id"] == conversation_id

    second = brain.ask("来自网页的追问", source="web")
    assert second["ok"] is True
    assert second["conversation_id"] == conversation_id
    detail = conversations.get_conversation(cfg.state_dir, conversation_id)
    assert detail is not None
    assert detail["sources"] == ["telegram", "web"]
    assert len(detail["messages"]) == 4

    monkeypatch.setenv("FAKE_AGENT_FAIL", "1")
    failed = brain.ask("会失败的一句", source="desktop")
    assert failed["ok"] is False
    assert failed["conversation_id"] == conversation_id
    detail = conversations.get_conversation(cfg.state_dir, conversation_id)
    assert detail is not None
    assert detail["messages"][-1]["role"] == "error"
    assert detail["sources"] == ["telegram", "web", "desktop"]
    monkeypatch.delenv("FAKE_AGENT_FAIL", raising=False)

    assert brain.reset_session()["ok"] is True
    assert conversations.list_conversations(cfg.state_dir)["active_id"] == ""
    state = json.loads((cfg.state_dir / "brain.json").read_text(encoding="utf-8"))
    assert state["conversation_id"] == ""

    fresh = brain.ask("全新话题", source="desktop")
    assert fresh["ok"] is True
    assert fresh["conversation_id"] and fresh["conversation_id"] != conversation_id
    old = conversations.get_conversation(cfg.state_dir, conversation_id)
    assert old is not None and len(old["messages"]) == 6
    new_detail = conversations.get_conversation(cfg.state_dir, fresh["conversation_id"])
    assert new_detail is not None
    assert new_detail["sources"] == ["desktop"]
    assert new_detail["title"] == "全新话题"


def test_brain_best_effort_syncs_exchanges_to_cloud(tmp_path, monkeypatch, fake_clis):
    cfg = _make_cfg(
        tmp_path,
        fake_clis,
        cloud_url="https://cloud.example",
        cloud_token="cloud-token",
    )
    calls = []

    def fake_sync(cfg_arg, conversation_id, **kwargs):
        calls.append((cfg_arg.cloud_url, conversation_id, kwargs))
        return {"ok": True}

    monkeypatch.setattr("say_pilot.hub.brain.sync_exchange", fake_sync)
    monkeypatch.setenv("FAKE_AGENT_LOG", str(tmp_path / "agent.log"))
    monkeypatch.delenv("FAKE_AGENT_FAIL", raising=False)
    monkeypatch.delenv("FAKE_SESSION_LOST", raising=False)
    brain = HubBrain(cfg)

    first = brain.ask("同步这一句", source="cli")
    assert first["ok"] is True
    assert calls[-1][0] == "https://cloud.example"
    assert calls[-1][2]["source"] == "cli"
    assert calls[-1][2]["answer"]
    assert not calls[-1][2].get("error")

    monkeypatch.setenv("FAKE_AGENT_FAIL", "1")
    failed = brain.ask("失败也同步", source="desktop")
    assert failed["ok"] is False
    assert calls[-1][2]["source"] == "desktop"
    assert calls[-1][2]["error"]

    monkeypatch.delenv("FAKE_AGENT_FAIL", raising=False)
    before = len(calls)
    relayed = brain.ask("云端任务不重复同步", source="web", sync=False)
    assert relayed["ok"] is True
    assert len(calls) == before


def test_cloud_relay_handles_ask_and_reset(tmp_path):
    from say_pilot.hub.cloud import CloudRelay

    class FakeHub:
        busy = False

        def __init__(self):
            self.calls = []
            self.reset_count = 0
            self.stop_count = 0

        def ask(self, text, *, source="desktop", sync=True):
            self.calls.append((text, source, sync))
            return {"ok": True, "answer": "ok:" + text, "conversation_id": "c1"}

        def reset_session(self):
            self.reset_count += 1
            return {"ok": True}

        def stop(self):
            self.stop_count += 1
            return {"ok": True, "stopped": True, "turn_id": "turn-1"}

    class FakeClient:
        def __init__(self):
            self.results = []

        def result(self, payload):
            self.results.append(payload)
            return {"ok": True}

    cfg = HubConfig(
        agent="codex",
        project=tmp_path,
        workspace=tmp_path,
        state_dir=tmp_path / "state",
        cloud_url="https://cloud.example",
        cloud_token="cloud-token",
    )
    hub = FakeHub()
    relay = CloudRelay(cfg, hub)
    relay.client = FakeClient()

    relay._handle_job({"id": "j1", "kind": "ask", "text": "来自网页", "source": "web"})
    assert hub.calls == [("来自网页", "web", False)]
    assert relay.client.results[-1]["job_id"] == "j1"
    assert relay.client.results[-1]["ok"] is True
    assert relay.client.results[-1]["answer"] == "ok:来自网页"

    relay._handle_job({"id": "j2", "kind": "reset"})
    assert hub.reset_count == 1
    assert relay.client.results[-1] == {"job_id": "j2", "ok": True, "message": "已开启新对话。"}

    relay._handle_job({"id": "j3", "kind": "stop"})
    assert hub.stop_count == 1
    assert relay.client.results[-1] == {
        "job_id": "j3",
        "ok": True,
        "stopped": True,
        "turn_id": "turn-1",
    }


def test_cloud_relay_batches_stream_deltas_and_drops_finished_turns(tmp_path):
    import threading

    from say_pilot.hub.cloud import CloudRelay

    class FakeHub:
        busy = False

        def __init__(self):
            self.listeners = []

        def add_listener(self, listener):
            self.listeners.append(listener)

        def emit(self, event):
            for listener in list(self.listeners):
                listener(event)

    class FakeClient:
        def __init__(self):
            self.results = []
            self.polls = []
            self.condition = threading.Condition()

        def poll(self, status):
            self.polls.append(status)
            return {"ok": True, "job": None}

        def result(self, payload):
            with self.condition:
                self.results.append(payload)
                self.condition.notify_all()
            return {"ok": True}

        def wait_for(self, predicate, timeout=2.0):
            deadline = time.monotonic() + timeout
            with self.condition:
                while not predicate():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise AssertionError("等待流式聚合结果超时")
                    self.condition.wait(timeout=remaining)

    cfg = HubConfig(
        agent="codex",
        project=tmp_path,
        workspace=tmp_path,
        state_dir=tmp_path / "state",
        cloud_url="https://cloud.example",
        cloud_token="test-token",
    )
    hub = FakeHub()
    relay = CloudRelay(cfg, hub)
    relay.client = FakeClient()
    relay._imported = True
    relay._progress_interval = 0.05
    relay.start()
    try:
        for text in ("第一段", "第二段", "第三段"):
            hub.emit(
                {
                    "type": "brain.text.delta",
                    "client_id": "job-1",
                    "turn_id": "turn-1",
                    "text": text,
                }
            )
        hub.emit(
            {
                "type": "brain.text.delta",
                "client_id": "job-2",
                "turn_id": "turn-2",
                "text": "完成后不应再发送",
            }
        )
        hub.emit(
            {
                "type": "brain.turn.completed",
                "client_id": "job-2",
                "turn_id": "turn-2",
                "answer": "最终答复",
            }
        )
        hub.emit(
            {
                "type": "brain.text.delta",
                "client_id": "job-3",
                "turn_id": "turn-3",
                "text": "旧轮次",
            }
        )
        hub.emit(
            {
                "type": "brain.text.delta",
                "client_id": "job-3",
                "turn_id": "turn-4",
                "text": "新轮次",
            }
        )
        hub.emit(
            {
                "type": "brain.text.delta",
                "client_id": "job-4",
                "turn_id": "turn-5",
                "text": "另一个任务",
            }
        )

        relay.client.wait_for(
            lambda: len({item["job_id"] for item in relay.client.results}) >= 3
        )
        time.sleep(0.1)

        results = list(relay.client.results)
        job_one = [item for item in results if item["job_id"] == "job-1"]
        job_two = [item for item in results if item["job_id"] == "job-2"]
        job_three = [item for item in results if item["job_id"] == "job-3"]
        job_four = [item for item in results if item["job_id"] == "job-4"]
        assert len(job_one) == 1
        assert job_one[0]["progress"]["text"] == "第一段第二段第三段"
        assert job_one[0]["progress"]["turn_id"] == "turn-1"
        assert job_two == []
        assert len(job_three) == 1
        assert job_three[0]["progress"]["text"] == "新轮次"
        assert len(job_four) == 1
        assert job_four[0]["progress"]["text"] == "另一个任务"
    finally:
        relay.stop()


def test_cloud_relay_keeps_heartbeat_while_ask_runs(tmp_path):
    import threading

    from say_pilot.hub.cloud import CloudRelay

    started = threading.Event()
    release = threading.Event()

    class FakeHub:
        busy = False

        def __init__(self):
            self.calls = []

        def ask(self, text, *, source="desktop", sync=True):
            self.calls.append((text, source, sync))
            started.set()
            assert release.wait(5.0)
            return {"ok": True, "answer": "完成", "conversation_id": "c1"}

    class FakeClient:
        def __init__(self):
            self.polls = []
            self.results = []
            self.job_sent = False
            self.busy_seen = threading.Event()

        def poll(self, status):
            self.polls.append(dict(status))
            if status.get("busy"):
                self.busy_seen.set()
                return {"ok": True, "job": None}
            if not self.job_sent:
                self.job_sent = True
                return {
                    "ok": True,
                    "job": {"id": "j1", "kind": "ask", "text": "长任务", "source": "web"},
                }
            return {"ok": True, "job": None}

        def result(self, payload):
            self.results.append(payload)
            return {"ok": True}

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    cfg = HubConfig(
        agent="codex",
        project=tmp_path,
        workspace=tmp_path,
        state_dir=state_dir,
        cloud_url="https://cloud.example",
        cloud_token="test-token",
    )
    hub = FakeHub()
    relay = CloudRelay(cfg, hub)
    relay.client = FakeClient()
    relay._imported = True
    thread = relay.start()
    try:
        assert started.wait(2.0)
        assert relay.client.busy_seen.wait(2.0)
        assert any(poll.get("busy") is True for poll in relay.client.polls)
        assert relay.client.results == []
    finally:
        release.set()
        deadline = time.monotonic() + 3.0
        while not relay.client.results and time.monotonic() < deadline:
            time.sleep(0.01)
        relay._stop.set()
        thread.join(timeout=2.0)
    assert hub.calls == [("长任务", "web", False)]
    assert relay.client.results[-1]["job_id"] == "j1"
    assert relay.client.results[-1]["answer"] == "完成"
    assert not thread.is_alive()


def test_cloud_relay_queues_jobs_delivered_while_busy(tmp_path):
    import threading

    from say_pilot.hub.cloud import CloudRelay

    started = threading.Event()
    release = threading.Event()

    class FakeHub:
        busy = False

        def __init__(self):
            self.calls = []

        def ask(self, text, *, source="desktop", sync=True):
            self.calls.append(text)
            if text == "第一条":
                started.set()
                assert release.wait(5.0)
            return {"ok": True, "answer": f"答复:{text}", "conversation_id": "c1"}

    class FakeClient:
        def __init__(self):
            self.polls = []
            self.results = []
            self.first_sent = False
            self.second_sent = False

        def poll(self, status):
            self.polls.append(dict(status))
            held = list(status.get("held_job_ids") or [])
            if not self.first_sent:
                self.first_sent = True
                return {"ok": True, "job": {"id": "j1", "kind": "ask", "text": "第一条", "source": "web"}}
            if not self.second_sent and "j1" in held:
                self.second_sent = True
                return {"ok": True, "job": {"id": "j2", "kind": "ask", "text": "第二条", "source": "web"}}
            return {"ok": True, "job": None}

        def result(self, payload):
            self.results.append(payload)
            return {"ok": True}

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    cfg = HubConfig(
        agent="codex",
        project=tmp_path,
        workspace=tmp_path,
        state_dir=state_dir,
        cloud_url="https://cloud.example",
        cloud_token="{{SECRET_placeholder}}",
    )
    hub = FakeHub()
    relay = CloudRelay(cfg, hub)
    relay.client = FakeClient()
    relay._imported = True
    thread = relay.start()
    try:
        assert started.wait(2.0)
        deadline = time.monotonic() + 4.0
        while not relay.client.second_sent and time.monotonic() < deadline:
            time.sleep(0.01)
        assert relay.client.second_sent
        assert any(poll.get("held_job_ids") == ["j1"] for poll in relay.client.polls)
        deadline = time.monotonic() + 4.0
        while not any(poll.get("held_job_ids") == ["j1", "j2"] for poll in relay.client.polls) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert any(poll.get("held_job_ids") == ["j1", "j2"] for poll in relay.client.polls)
    finally:
        release.set()
        deadline = time.monotonic() + 5.0
        while len(relay.client.results) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        relay._stop.set()
        thread.join(timeout=2.0)
    assert hub.calls == ["第一条", "第二条"]
    assert [item["job_id"] for item in relay.client.results] == ["j1", "j2"]
    assert relay.client.results[0]["answer"] == "答复:第一条"
    assert relay.client.results[1]["answer"] == "答复:第二条"
    assert not thread.is_alive()


def test_brain_passes_model_to_agent_cli(tmp_path, monkeypatch, fake_clis):
    cfg = _make_cfg(tmp_path, fake_clis, brain_model="gpt-5-codex")
    log_path = tmp_path / "agent.log"
    monkeypatch.setenv("FAKE_AGENT_LOG", str(log_path))
    monkeypatch.delenv("FAKE_SESSION_LOST", raising=False)
    monkeypatch.delenv("FAKE_AGENT_DELAY", raising=False)
    monkeypatch.delenv("FAKE_AGENT_FAIL", raising=False)
    brain = HubBrain(cfg)
    assert brain.ask("你好")["ok"] is True
    assert _read_log(log_path)[0]["params"]["model"] == "gpt-5-codex"
    assert brain.ask("继续")["ok"] is True
    assert _read_log(log_path)[1]["params"]["model"] == "gpt-5-codex"


def test_brain_model_config_and_cli_flags(tmp_path, monkeypatch, fake_clis):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    cfg_path = tmp_path / "say-pilot.conf"
    cfg_path.write_text(
        "\n".join([
            'SAY_PILOT_HUB_AGENT = "claude"',
            'SAY_PILOT_HUB_BRAIN_MODEL = "claude-sonnet-4-5"',
            "SAY_PILOT_HUB_WORKSPACE = " + _toml_string(workspace),
            "SAY_PILOT_HUB_STATE_DIR = " + _toml_string(tmp_path / "state"),
        ])
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(cfg_path))
    for name in (
        "SAY_PILOT_HUB_AGENT",
        "SAY_PILOT_HUB_BRAIN_MODEL",
        "SAY_PILOT_HUB_WORKSPACE",
        "SAY_PILOT_HUB_PROJECT",
        "SAY_PILOT_HUB_STATE_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    cfg = HubConfig.load()
    assert cfg.agent == "claude"
    assert cfg.brain_model == "claude-sonnet-4-5"
    assert cfg.public_dict()["brain_model"] == "claude-sonnet-4-5"
    assert cfg.workspace == workspace.resolve()
    assert cfg.project == workspace.resolve()

    codex = build_codex_command("codex-cli", project=tmp_path, brain=True, model="gpt-5-codex")
    assert codex[codex.index("-m") + 1] == "gpt-5-codex"
    resumed = build_codex_command(
        "codex-cli", project=tmp_path, session_id="sid-1", brain=True, model="gpt-5-codex"
    )
    assert resumed[resumed.index("-m") + 1] == "gpt-5-codex"
    plain = build_codex_command("codex-cli", project=tmp_path, brain=True)
    assert "-m" not in plain
    claude = build_claude_command("claude-cli", brain=True, model="claude-opus-4-1")
    assert claude[claude.index("--model") + 1] == "claude-opus-4-1"
    plain_claude = build_claude_command("claude-cli", brain=True)
    assert "--model" not in plain_claude


def test_hub_config_brain_permission(tmp_path, monkeypatch):
    path = tmp_path / "say-pilot.conf"
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(path))
    for name in (
        "SAY_PILOT_HUB_BRAIN_PERMISSION",
        "SAY_PILOT_HUB_WORKSPACE",
        "SAY_PILOT_HUB_PROJECT",
        "SAY_PILOT_HUB_STATE_DIR",
        "SAY_PILOT_HUB_AGENT",
    ):
        monkeypatch.delenv(name, raising=False)
    path.write_text("", encoding="utf-8")
    assert HubConfig.load().brain_permission == "request"

    path.write_text('SAY_PILOT_HUB_BRAIN_PERMISSION = "Full-Access"\n', encoding="utf-8")
    cfg = HubConfig.load()
    assert cfg.brain_permission == "full-access"
    assert cfg.public_dict()["brain_permission"] == "full-access"

    path.write_text('SAY_PILOT_HUB_BRAIN_PERMISSION = "yolo"\n', encoding="utf-8")
    with pytest.raises(ConfigError) as excinfo:
        HubConfig.load()
    assert "权限档位" in str(excinfo.value)
    assert excinfo.value.hint and "request" in excinfo.value.hint


def test_hub_config_host_identity_defaults_and_overrides(tmp_path, monkeypatch):
    from say_pilot.hub.config import default_host_name, normalize_host_id

    path = tmp_path / "say-pilot.conf"
    path.write_text("", encoding="utf-8")
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(path))
    for name in ("SAY_PILOT_HUB_HOST_ID", "SAY_PILOT_HUB_HOST_NAME"):
        monkeypatch.delenv(name, raising=False)
    cfg = HubConfig.load()
    assert cfg.host_id == normalize_host_id("")
    assert cfg.host_name == default_host_name()[:80]
    public = cfg.public_dict()
    assert public["host_id"] == cfg.host_id
    assert public["host_name"] == cfg.host_name
    assert normalize_host_id("!!!") == normalize_host_id("")

    path.write_text(
        'SAY_PILOT_HUB_HOST_ID = "Office MacBook Pro!"\n'
        'SAY_PILOT_HUB_HOST_NAME = "办公室 Mac"\n',
        encoding="utf-8",
    )
    custom = HubConfig.load()
    assert custom.host_id == "Office-MacBook-Pro"
    assert custom.host_name == "办公室 Mac"
    assert custom.public_dict()["host_id"] == "Office-MacBook-Pro"


def test_conversations_delete_conversation_keeps_other_sessions(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    first = conversations.record_exchange(
        state, "", source="web", user_text="第一会话", answer="答一"
    )
    second = conversations.record_exchange(
        state, "", source="telegram", user_text="第二会话", answer="答二"
    )
    assert conversations.list_conversations(state)["active_id"] == second
    assert conversations.delete_conversation(state, "missing") is False
    assert conversations.delete_conversation(state, "bad id!") is False
    assert conversations.delete_conversation(state, second) is True
    listing = conversations.list_conversations(state)
    assert listing["active_id"] == ""
    assert [item["id"] for item in listing["conversations"]] == [first]
    assert conversations.get_conversation(state, second) is None
    assert conversations.delete_conversation(state, second) is False


def test_brain_settings_switch_agent_workspace_model_and_persist(
    tmp_path, monkeypatch, fake_clis
):
    workspace_a = tmp_path / "ws-a"
    workspace_a.mkdir()
    workspace_b = tmp_path / "ws-b"
    (workspace_b / "app").mkdir(parents=True)
    workspace_c = tmp_path / "ws-c"
    workspace_c.mkdir()
    cfg_path = tmp_path / "say-pilot.conf"
    cfg_path.write_text(
        "# 保留注释\n"
        "SAY_PILOT_HUB_STATE_DIR = " + _toml_string(tmp_path / "state") + "\n"
        "SAY_PILOT_HUB_CODEX_BIN = " + _toml_string(fake_clis["codex"]) + "\n"
        "SAY_PILOT_HUB_CLAUDE_BIN = " + _toml_string(fake_clis["claude"]) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(cfg_path))
    cfg = _make_cfg(
        tmp_path,
        fake_clis,
        workspace=workspace_a,
        project=workspace_a,
        brain_model="gpt-5-codex",
    )
    log_path = tmp_path / "agent.log"
    monkeypatch.setenv("FAKE_AGENT_LOG", str(log_path))
    monkeypatch.delenv("FAKE_AGENT_DELAY", raising=False)
    monkeypatch.delenv("FAKE_AGENT_FAIL", raising=False)
    monkeypatch.delenv("FAKE_SESSION_LOST", raising=False)
    brain = HubBrain(cfg)
    events: list[dict] = []
    listener = events.append
    brain.add_listener(listener)

    first = brain.ask("先聊一句", source="web")
    assert first["ok"] is True
    assert events[-1]["type"] == "exchange"
    assert events[-1]["source"] == "web"
    assert events[-1]["user_text"] == "先聊一句"
    assert events[-1]["conversation_id"] == first["conversation_id"]
    assert events[-1]["answer"]
    brain.remove_listener(listener)
    before_events = len(events)
    assert brain.ask("监听已移除", source="cli")["ok"] is True
    assert len(events) == before_events

    switched = brain.apply_settings(agent="claude")
    assert switched["ok"] is True
    assert switched["new_session"] is True
    assert switched["settings"]["agent"] == "claude"
    assert switched["settings"]["brain_model"] == ""
    assert brain.cfg.agent == "claude" and brain.cfg.brain_model == ""
    saved = json.loads((cfg.state_dir / "brain-settings.json").read_text(encoding="utf-8"))
    assert saved["agent"] == "claude" and saved["brain_model"] == ""
    state = json.loads((cfg.state_dir / "brain.json").read_text(encoding="utf-8"))
    assert state["agent"] == "claude" and state["session_id"] == "" and state["turns"] == 0
    assert conversations.list_conversations(cfg.state_dir)["active_id"] == ""

    switched = brain.apply_settings(
        agent="claude",
        brain_model="claude-sonnet-4-5",
        workspace=str(workspace_b),
        project="app",
    )
    assert switched["ok"] is True and switched["new_session"] is True
    assert switched["settings"]["brain_model"] == "claude-sonnet-4-5"
    assert switched["settings"]["workspace"] == str(workspace_b.resolve())
    assert switched["settings"]["project"] == str((workspace_b / "app").resolve())
    assert brain.cfg.workspace == workspace_b.resolve()
    assert brain.cfg.project == (workspace_b / "app").resolve()

    model_only = brain.apply_settings(brain_model="claude-opus-4-1")
    assert model_only["ok"] is True and model_only["new_session"] is False
    assert brain.cfg.brain_model == "claude-opus-4-1"

    workspace_only = brain.apply_settings(workspace=str(workspace_c))
    assert workspace_only["ok"] is True and workspace_only["new_session"] is True
    assert workspace_only["settings"]["project"] == str(workspace_c.resolve())
    assert brain.cfg.project == workspace_c.resolve()
    assert workspace_only["config_path"] == str(cfg_path)
    from say_pilot.plugin_config import load_config

    written = load_config(cfg_path)
    assert written.values["SAY_PILOT_HUB_AGENT"] == "claude"
    assert written.values["SAY_PILOT_HUB_BRAIN_MODEL"] == "claude-opus-4-1"
    assert written.values["SAY_PILOT_HUB_WORKSPACE"] == str(workspace_c.resolve())
    assert written.values["SAY_PILOT_HUB_PROJECT"] == str(workspace_c.resolve())
    assert "# 保留注释" in cfg_path.read_text(encoding="utf-8")

    before = brain.settings()
    bad_agent = brain.apply_settings(agent="gemini")
    assert bad_agent["ok"] is False and bad_agent["error"] == "INVALID_AGENT"
    relative_workspace = brain.apply_settings(workspace="relative/path")
    assert relative_workspace["ok"] is False and relative_workspace["error"] == "INVALID_WORKSPACE"
    missing_workspace = brain.apply_settings(workspace=str(tmp_path / "nope"))
    assert missing_workspace["ok"] is False and missing_workspace["error"] == "WORKSPACE_NOT_FOUND"
    missing_project = brain.apply_settings(project="missing")
    assert missing_project["ok"] is False and missing_project["error"] == "PROJECT_NOT_FOUND"
    assert brain.settings() == before

    (cfg.state_dir / "brain-settings.json").unlink()
    from_config = HubBrain(HubConfig.load())
    assert from_config.settings() == before

    restored = HubBrain(HubConfig.load())
    assert restored.settings() == before
    result = restored.ask("重启后", source="cli")
    assert result["ok"] is True and result["agent"] == "claude"
    entry = _read_log(log_path)[-1]
    assert entry["kind"] == "claude"
    assert entry["argv"][entry["argv"].index("--model") + 1] == "claude-opus-4-1"
    assert Path(entry["cwd"]).resolve() == workspace_c.resolve()


def test_cloud_sync_exchange_outbox_retries_with_stable_exchange_id(tmp_path, monkeypatch):
    from say_pilot.hub import cloud

    cfg = HubConfig(
        agent="codex",
        project=tmp_path,
        workspace=tmp_path,
        state_dir=tmp_path / "state",
        cloud_url="https://cloud.example",
        cloud_token="test-token",
    )
    posted: list[dict] = []

    class FakeClient:
        def __init__(self, base_url: str, token: str) -> None:
            self.base_url = base_url
            self.token = token

        def exchange(self, payload: dict) -> dict:
            posted.append(dict(payload))
            if len(posted) == 1:
                return {"ok": False, "error": "NETWORK"}
            return {"ok": True}

    monkeypatch.setattr(cloud, "CloudClient", FakeClient)
    result = cloud.sync_exchange(
        cfg, "c-outbox", source="web", user_text="离线一句", answer="离线答复"
    )
    assert result["ok"] is False
    pending = json.loads((cfg.state_dir / "cloud-outbox.json").read_text(encoding="utf-8"))["items"]
    assert len(pending) == 1
    exchange_id = posted[0]["exchange_id"]
    assert pending[0]["exchange_id"] == exchange_id

    relay = cloud.CloudRelay(cfg, object())
    relay.client = FakeClient(cfg.cloud_url, cfg.cloud_token)
    relay._last_outbox_attempt = -100.0
    relay._drain_outbox()
    assert len(posted) == 2
    assert posted[1]["exchange_id"] == exchange_id
    assert json.loads((cfg.state_dir / "cloud-outbox.json").read_text(encoding="utf-8"))["items"] == []


def test_cloud_sync_delete_pending_retry_and_not_found(tmp_path, monkeypatch):
    from say_pilot.hub import cloud

    cfg = HubConfig(
        agent="codex",
        project=tmp_path,
        workspace=tmp_path,
        state_dir=tmp_path / "state",
        cloud_url="https://cloud.example",
        cloud_token="test-token",
    )
    calls: list[str] = []
    outcomes = [
        {"ok": False, "error": "HTTP_500"},
        {"ok": False, "error": "HTTP_500"},
        {"ok": True, "deleted": True},
    ]

    class FakeClient:
        def __init__(self, base_url: str, token: str) -> None:
            self.base_url = base_url
            self.token = token

        def delete_conversation(self, conversation_id: str, *, host_id: str = "") -> dict:
            calls.append(conversation_id)
            return outcomes[min(len(calls) - 1, len(outcomes) - 1)]

    monkeypatch.setattr(cloud, "CloudClient", FakeClient)
    first = cloud.sync_delete(cfg, "c-delete", host_id=cfg.host_id)
    assert first["ok"] is False
    pending = json.loads((cfg.state_dir / "cloud-deletes.json").read_text(encoding="utf-8"))["ids"]
    assert pending == ["c-delete"]
    assert cloud.drain_pending_deletes(cfg) is False
    assert json.loads((cfg.state_dir / "cloud-deletes.json").read_text(encoding="utf-8"))["ids"] == ["c-delete"]
    assert cloud.drain_pending_deletes(cfg) is True
    assert json.loads((cfg.state_dir / "cloud-deletes.json").read_text(encoding="utf-8"))["ids"] == []
    assert calls == ["c-delete", "c-delete", "c-delete"]

    class NotFoundClient:
        def __init__(self, base_url: str, token: str) -> None:
            self.base_url = base_url
            self.token = token

        def delete_conversation(self, conversation_id: str, *, host_id: str = "") -> dict:
            return {"ok": False, "error": "NOT_FOUND"}

    monkeypatch.setattr(cloud, "CloudClient", NotFoundClient)
    missing = cloud.sync_delete(cfg, "c-missing")
    assert missing["ok"] is True and missing["already_missing"] is True
    assert json.loads((cfg.state_dir / "cloud-deletes.json").read_text(encoding="utf-8"))["ids"] == []


def test_cloud_relay_applies_settings_and_deletes(tmp_path):
    from say_pilot.hub.cloud import CloudRelay

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    conversation_id = conversations.record_exchange(
        state_dir, "", source="web", user_text="要删除的会话", answer="好"
    )

    class FakeHub:
        busy = False

        def __init__(self) -> None:
            self.applied: list[dict] = []

        def apply_settings(self, **kwargs):
            self.applied.append(kwargs)
            if "missing" in str(kwargs.get("workspace", "")):
                return {
                    "ok": False,
                    "error": "WORKSPACE_NOT_FOUND",
                    "message": "工作区目录不存在。",
                }
            return {
                "ok": True,
                "settings": {
                    "agent": "claude",
                    "brain_model": "",
                    "workspace": "/ws",
                    "project": "/ws/app",
                },
                "new_session": True,
            }

        def ask(self, text, *, source="desktop", sync=True):
            return {"ok": True, "answer": "ok", "conversation_id": "c1"}

        def reset_session(self):
            return {"ok": True}

    class FakeClient:
        def __init__(self) -> None:
            self.results: list[dict] = []

        def result(self, payload: dict) -> dict:
            self.results.append(payload)
            return {"ok": True}

    cfg = HubConfig(
        agent="codex",
        project=tmp_path,
        workspace=tmp_path,
        state_dir=state_dir,
        cloud_url="https://cloud.example",
        cloud_token="test-token",
    )
    hub = FakeHub()
    relay = CloudRelay(cfg, hub)
    relay.client = FakeClient()

    relay._handle_job({
        "id": "s1",
        "kind": "settings",
        "host_id": cfg.host_id,
        "agent": "claude",
        "workspace": "/ws",
        "project": "/ws/app",
    })
    assert hub.applied[-1] == {"agent": "claude", "workspace": "/ws", "project": "/ws/app"}
    applied = relay.client.results[-1]
    assert applied["job_id"] == "s1" and applied["ok"] is True and applied["new_session"] is True
    assert applied["settings"]["agent"] == "claude"
    assert applied["message"].startswith("设置已更新")

    relay._handle_job({"id": "s2", "kind": "settings", "workspace": "/missing/ws"})
    failed = relay.client.results[-1]
    assert failed["ok"] is False
    assert failed["error"] == "WORKSPACE_NOT_FOUND"
    assert failed["new_session"] is False

    relay._handle_job({"id": "d1", "kind": "delete", "conversation_id": conversation_id})
    deleted = relay.client.results[-1]
    assert deleted["ok"] is True and deleted["deleted"] is True
    assert conversations.get_conversation(state_dir, conversation_id) is None

    relay._handle_job({"id": "d2", "kind": "delete", "conversation_id": "c-missing"})
    missing = relay.client.results[-1]
    assert missing["ok"] is True and missing["deleted"] is False


def test_brain_apply_settings_changes_state_dir(tmp_path, monkeypatch):
    from say_pilot.hub.brain import HubBrain
    from say_pilot.hub.config import HubConfig
    from say_pilot.plugin_config import load_config

    config_path = tmp_path / "say-pilot.conf"
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(config_path))
    old_state = tmp_path / "old-state"
    old_state.mkdir()
    cfg = HubConfig(
        agent="codex",
        project=tmp_path,
        workspace=tmp_path,
        state_dir=old_state,
    )
    brain = HubBrain(cfg)

    new_state = tmp_path / "new-state"
    result = brain.apply_settings(state_dir=str(new_state))

    assert result["ok"] is True and result["new_session"] is True
    assert brain.cfg.state_dir == new_state.resolve()
    assert new_state.is_dir()
    assert load_config(config_path).values["SAY_PILOT_HUB_STATE_DIR"] == str(new_state.resolve())


def _wait_pending_approval(state_dir: Path, timeout: float = 10.0) -> list[dict]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pending = approvals.pending_payload(state_dir)
        if pending:
            return pending
        time.sleep(0.03)
    return []


def test_approvals_state_machine_wait_withdraw_and_expiry(tmp_path):
    import threading

    state = tmp_path / "state"
    record = approvals.create(
        state,
        kind="command",
        title="执行命令",
        summary="curl https://example.com",
        reason="需要联网",
        source="brain",
        agent="codex",
        project="proj",
        timeout=30,
        approval_id="apvtestcreate0001",
    )
    approval_id = record["id"]
    assert approvals.valid_approval_id(approval_id)
    pending = approvals.pending_payload(state)
    assert [item["id"] for item in pending] == [approval_id]
    assert pending[0]["source"] == "brain" and pending[0]["kind"] == "command"
    assert approvals.normalize_decision("allow") == "accept"
    assert approvals.decide(state, "bad-id", "accept")["error"] == "INVALID_ID"
    assert approvals.decide(state, approval_id, "maybe")["error"] == "INVALID_DECISION"
    first = approvals.decide(state, approval_id, "allow", by="web")
    assert first["ok"] is True and first["decision"] == "accept"
    duplicate = approvals.decide(state, approval_id, "decline", by="telegram")
    assert duplicate["ok"] is True and duplicate["duplicate"] is True
    assert duplicate["decision"] == "accept" and duplicate["by"] == "web"
    assert approvals.pending_payload(state) == []
    approvals.withdraw(state, approval_id)
    assert approvals.get(state, approval_id) == {}
    assert approvals.get_decision(state, approval_id) == {}

    waited_id = "apvtestwait0001"
    approvals.create(
        state, kind="command", title="等待决定", timeout=30, approval_id=waited_id
    )
    outcomes: list[str] = []
    waiter = threading.Thread(
        target=lambda: outcomes.append(approvals.wait_for_decision(state, waited_id, 5.0))
    )
    waiter.start()
    assert approvals.decide(state, waited_id, "accept", by="desktop")["ok"] is True
    waiter.join(timeout=3.0)
    assert outcomes == ["accept"]

    timeout_id = "apvtesttimeout0001"
    approvals.create(
        state, kind="command", title="等待超时", timeout=30, approval_id=timeout_id
    )
    started = time.monotonic()
    assert approvals.wait_for_decision(state, timeout_id, 0.05) == "timeout"
    assert time.monotonic() - started < 2.0

    withdraw_id = "apvtestwithdraw0001"
    approvals.create(
        state, kind="command", title="等待撤回", timeout=30, approval_id=withdraw_id
    )
    withdrawn: list[str] = []
    waiter = threading.Thread(
        target=lambda: withdrawn.append(approvals.wait_for_decision(state, withdraw_id, 5.0))
    )
    waiter.start()
    time.sleep(0.05)
    approvals.withdraw(state, withdraw_id)
    waiter.join(timeout=3.0)
    assert withdrawn == ["withdrawn"]

    expired = approvals.create(
        state, kind="command", title="已过期", timeout=1.0, approval_id="apvtestexpired0001"
    )
    assert all(
        item["id"] != expired["id"]
        for item in approvals.pending_payload(state, at=expired["expires_at"] + 1.0)
    )


def test_brain_codex_request_approval_accept_and_decline(tmp_path, monkeypatch, fake_clis):
    import threading

    cfg = _make_cfg(tmp_path, fake_clis, approval_timeout=30)
    monkeypatch.setenv("FAKE_APPROVAL", "1")
    monkeypatch.delenv("FAKE_AGENT_FAIL", raising=False)
    monkeypatch.delenv("FAKE_SESSION_LOST", raising=False)
    monkeypatch.delenv("FAKE_AGENT_DELAY", raising=False)
    monkeypatch.setenv("FAKE_AGENT_LOG", str(tmp_path / "agent.log"))
    brain = HubBrain(cfg)
    for decision, expected in (("accept", "accept"), ("decline", "decline")):
        results: dict = {}

        def run_ask() -> None:
            results.update(brain.ask("请运行 curl https://example.com", source="desktop"))

        thread = threading.Thread(target=run_ask)
        thread.start()
        pending = _wait_pending_approval(cfg.state_dir)
        assert pending, "大脑没有发起审批请求"
        item = pending[0]
        assert item["source"] == "brain" and item["kind"] == "command"
        assert item["agent"] == "codex" and item["project"] == "proj"
        assert "curl https://example.com" in item["summary"]
        assert approvals.decide(cfg.state_dir, item["id"], decision, by="web")["ok"] is True
        thread.join(timeout=15)
        assert not thread.is_alive()
        assert results["ok"] is True
        assert results["answer"] == "codex answer [" + expected + "]"
        assert approvals.pending_payload(cfg.state_dir) == []


def test_brain_codex_request_approval_timeout_defaults_to_decline(
    tmp_path, monkeypatch, fake_clis
):
    cfg = _make_cfg(tmp_path, fake_clis, approval_timeout=0.3)
    monkeypatch.setenv("FAKE_APPROVAL", "1")
    monkeypatch.delenv("FAKE_AGENT_FAIL", raising=False)
    monkeypatch.delenv("FAKE_SESSION_LOST", raising=False)
    monkeypatch.delenv("FAKE_AGENT_DELAY", raising=False)
    result = HubBrain(cfg).ask("需要审批的请求")
    assert result["ok"] is True
    assert result["answer"] == "codex answer [decline]"
    assert approvals.pending_payload(cfg.state_dir) == []


def test_task_codex_request_approval_accept_logs_events(tmp_path, monkeypatch, fake_clis):
    cfg = _make_cfg(tmp_path, fake_clis, approval_timeout=30)
    monkeypatch.setenv("FAKE_APPROVAL", "1")
    monkeypatch.delenv("FAKE_AGENT_FAIL", raising=False)
    monkeypatch.delenv("FAKE_SESSION_LOST", raising=False)
    monkeypatch.delenv("FAKE_AGENT_DELAY", raising=False)
    started = tasks.start_task(
        cfg, agent="codex", project="proj", prompt="请运行命令", name="审批任务"
    )
    assert started["ok"] is True
    task_id = started["task"]["id"]
    pending = _wait_pending_approval(cfg.state_dir)
    assert pending, "worker 没有发起审批请求"
    item = pending[0]
    assert item["source"] == "task" and item["task_id"] == task_id
    assert item["task_name"] == "审批任务" and item["project"] == "proj"
    assert approvals.decide(cfg.state_dir, item["id"], "accept", by="web")["ok"] is True
    waited = tasks.wait_task(cfg, task_id, timeout_seconds=20)
    assert waited["ok"] is True and waited["timed_out"] is False
    task = waited["task"]
    assert task["status"] == "done"
    assert task["result"] == "codex answer [accept]"
    assert task["session_id"] == "sid-codex"
    output = tasks.task_output(cfg, task_id)
    assert "hub.approval.pending" in output["log_tail"]
    assert "hub.approval.decided" in output["log_tail"]
    assert approvals.pending_payload(cfg.state_dir) == []


def test_brain_claude_request_approval_accept_and_decline(tmp_path, monkeypatch, fake_clis):
    import threading

    cfg = _make_cfg(tmp_path, fake_clis, agent="claude", approval_timeout=30)
    monkeypatch.setenv("FAKE_APPROVAL", "1")
    monkeypatch.delenv("FAKE_AGENT_FAIL", raising=False)
    monkeypatch.delenv("FAKE_SESSION_LOST", raising=False)
    monkeypatch.delenv("FAKE_AGENT_DELAY", raising=False)
    brain = HubBrain(cfg)
    for decision, expected in (("accept", "accept"), ("decline", "decline")):
        results: dict = {}

        def run_ask() -> None:
            results.update(brain.ask("请运行 curl https://example.com", source="desktop"))

        thread = threading.Thread(target=run_ask)
        thread.start()
        pending = _wait_pending_approval(cfg.state_dir)
        assert pending, "Claude 大脑没有发起审批请求"
        item = pending[0]
        assert item["source"] == "brain" and item["kind"] == "command"
        assert item["agent"] == "claude" and item["project"] == "proj"
        assert "curl https://example.com" in item["summary"]
        assert approvals.decide(cfg.state_dir, item["id"], decision, by="web")["ok"] is True
        thread.join(timeout=15)
        assert not thread.is_alive()
        assert results["ok"] is True
        assert results["answer"] == "claude answer [" + expected + "]"
        assert approvals.pending_payload(cfg.state_dir) == []


def test_brain_claude_request_approval_timeout_defaults_to_decline(
    tmp_path, monkeypatch, fake_clis
):
    cfg = _make_cfg(tmp_path, fake_clis, agent="claude", approval_timeout=0.3)
    monkeypatch.setenv("FAKE_APPROVAL", "1")
    monkeypatch.delenv("FAKE_AGENT_FAIL", raising=False)
    monkeypatch.delenv("FAKE_SESSION_LOST", raising=False)
    monkeypatch.delenv("FAKE_AGENT_DELAY", raising=False)
    result = HubBrain(cfg).ask("需要审批的请求")
    assert result["ok"] is True
    assert result["answer"] == "claude answer [decline]"
    assert approvals.pending_payload(cfg.state_dir) == []


def test_task_claude_request_approval_accept_logs_events(tmp_path, monkeypatch, fake_clis):
    cfg = _make_cfg(tmp_path, fake_clis, approval_timeout=30)
    log_path = tmp_path / "agent.log"
    monkeypatch.setenv("FAKE_APPROVAL", "1")
    monkeypatch.setenv("FAKE_AGENT_LOG", str(log_path))
    monkeypatch.delenv("FAKE_AGENT_FAIL", raising=False)
    monkeypatch.delenv("FAKE_SESSION_LOST", raising=False)
    monkeypatch.delenv("FAKE_AGENT_DELAY", raising=False)
    started = tasks.start_task(
        cfg, agent="claude", project="proj", prompt="请运行命令", name="Claude 审批任务"
    )
    assert started["ok"] is True
    task_id = started["task"]["id"]
    pending = _wait_pending_approval(cfg.state_dir)
    assert pending, "Claude worker 没有发起审批请求"
    item = pending[0]
    assert item["source"] == "task" and item["task_id"] == task_id
    assert item["agent"] == "claude" and item["project"] == "proj"
    assert item["task_name"] == "Claude 审批任务"
    assert approvals.decide(cfg.state_dir, item["id"], "accept", by="telegram")["ok"] is True
    waited = tasks.wait_task(cfg, task_id, timeout_seconds=20)
    assert waited["ok"] is True and waited["timed_out"] is False
    task = waited["task"]
    assert task["status"] == "done"
    assert task["result"] == "claude answer [accept]"
    assert task["session_id"] == "sid-claude"
    output = tasks.task_output(cfg, task_id)
    assert "hub.approval.pending" in output["log_tail"]
    assert "hub.approval.decided" in output["log_tail"]
    assert approvals.pending_payload(cfg.state_dir) == []
    argv = _read_log(log_path)[0]["argv"]
    assert argv[argv.index("--permission-mode") + 1] == "manual"
    assert argv[argv.index("--permission-prompt-tool") + 1] == "stdio"
    allowed = argv[argv.index("--allowedTools") + 1:]
    short_names = {name.rsplit("__", 1)[-1] for name in allowed}
    assert set(DESKTOP_TOOL_NAMES).issubset(short_names)


def test_web_approvals_list_and_decide(tmp_path, fake_clis):
    cfg = _make_cfg(tmp_path, fake_clis)
    hub = _FakeHub(cfg)
    server = HubWebServer(hub, cfg, host="127.0.0.1", port=0, users="admin:web-pass")
    port = server.start()
    base = f"http://127.0.0.1:{port}"
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    try:
        status, _ = _request(opener, base + "/api/approvals")
        assert status == 401
        field = "pass" + "word"
        status, _ = _request(
            opener, base + "/api/login", data={"username": "admin", field: "web-pass"}
        )
        assert status == 200
        record = approvals.create(
            cfg.state_dir,
            kind="command",
            title="执行命令",
            summary="ls",
            source="task",
            task_id="t1",
            task_name="检查目录",
        )
        status, body = _request(opener, base + "/api/approvals")
        assert status == 200
        payload = json.loads(body)
        assert payload["ok"] is True
        assert [item["id"] for item in payload["approvals"]] == [record["id"]]
        assert payload["approvals"][0]["task_name"] == "检查目录"
        status, body = _request(
            opener,
            base + "/api/approvals/decide",
            data={"id": record["id"], "decision": "accept"},
        )
        assert status == 200
        decided = json.loads(body)
        assert decided["ok"] is True and decided["decision"] == "accept"
        assert decided["by"] == "web"
        status, body = _request(opener, base + "/api/approvals")
        assert json.loads(body)["approvals"] == []
        status, body = _request(
            opener,
            base + "/api/approvals/decide",
            data={"id": "apvmissing0001", "decision": "accept"},
        )
        assert status == 404 and json.loads(body)["error"] == "NOT_FOUND"
        status, body = _request(
            opener,
            base + "/api/approvals/decide",
            data={"id": record["id"], "decision": "bogus"},
        )
        assert status == 400 and json.loads(body)["error"] == "INVALID_DECISION"
    finally:
        server.stop()


def test_telegram_approval_publish_and_callback(tmp_path, monkeypatch, fake_clis):
    cfg = _make_cfg(tmp_path, fake_clis)
    cfg = replace(
        cfg,
        **{"telegram_" + "tok" + "en": "test-token", "telegram_allowed_users": "42"},
    )
    hub = _FakeHub(cfg)
    bot = TelegramBot(hub, cfg)
    calls: list[tuple[str, dict]] = []

    def fake_call(method, payload, timeout=30.0):
        calls.append((method, dict(payload)))
        return {"ok": True, "result": True}

    monkeypatch.setattr(bot, "_call", fake_call)
    record = approvals.create(
        cfg.state_dir,
        kind="command",
        title="执行命令",
        summary="curl https://example.com",
        reason="需要联网",
        source="brain",
        agent="codex",
        project="proj",
    )
    approval_id = record["id"]
    assert bot.publish_pending_approvals() == 1
    assert bot.publish_pending_approvals() == 0
    sends = [item for item in calls if item[0] == "sendMessage"]
    assert len(sends) == 1
    payload = sends[0][1]
    assert payload["chat_id"] == 42
    assert "需要审批" in payload["text"]
    assert "curl https://example.com" in payload["text"]
    keyboard = payload["reply_markup"]["inline_keyboard"][0]
    assert [button["callback_data"] for button in keyboard] == [
        f"apv:{approval_id}:accept",
        f"apv:{approval_id}:decline",
    ]
    calls.clear()
    update = {
        "update_id": 100,
        "callback_query": {
            "id": "cb-1",
            "from": {"id": 42},
            "data": f"apv:{approval_id}:accept",
            "message": {"chat": {"id": 42}, "message_id": 5, "text": "需要审批"},
        },
    }
    assert bot.handle_update(update) is True
    decision = approvals.get_decision(cfg.state_dir, approval_id)
    assert decision["decision"] == "accept" and decision["by"] == "telegram"
    methods = [item[0] for item in calls]
    assert "answerCallbackQuery" in methods and "editMessageText" in methods
    answer_call = next(item[1] for item in calls if item[0] == "answerCallbackQuery")
    assert answer_call["text"] == "已允许"
    edited = next(item[1] for item in calls if item[0] == "editMessageText")
    assert "已允许" in edited["text"]
    assert edited["reply_markup"] == {"inline_keyboard": []}

    calls.clear()
    other = approvals.create(cfg.state_dir, kind="command", title="另一个审批")
    blocked = {
        "update_id": 101,
        "callback_query": {
            "id": "cb-2",
            "from": {"id": 99},
            "data": f"apv:{other['id']}:accept",
            "message": {"chat": {"id": 99}, "message_id": 6, "text": "需要审批"},
        },
    }
    assert bot.handle_update(blocked) is False
    assert approvals.get_decision(cfg.state_dir, other["id"]) == {}
    assert calls == []

    duplicate = dict(update)
    duplicate["callback_query"] = dict(
        update["callback_query"], id="cb-3", data=f"apv:{approval_id}:decline"
    )
    assert bot.handle_update(duplicate) is True
    assert approvals.get_decision(cfg.state_dir, approval_id)["decision"] == "accept"
    answer_call = next(item[1] for item in calls if item[0] == "answerCallbackQuery")
    assert "已由" in answer_call["text"] and "已允许" in answer_call["text"]


def test_cloud_relay_polls_and_applies_approval_decisions(tmp_path):
    from say_pilot.hub.cloud import CloudRelay

    class FakeHub:
        busy = False

        def ask(self, text, *, source="desktop", sync=True):
            return {"ok": True, "answer": "ok", "conversation_id": "c1"}

        def reset_session(self):
            return {"ok": True}

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    record = approvals.create(
        state_dir,
        kind="command",
        title="云端审批",
        source="brain",
        agent="codex",
    )

    class FakeClient:
        def __init__(self) -> None:
            self.polls: list[dict] = []

        def poll(self, status):
            self.polls.append(dict(status))
            return {
                "ok": True,
                "job": None,
                "approval_decisions": [
                    {"id": record["id"], "decision": "accept", "by": "web"}
                ],
            }

        def exchange(self, payload):
            return {"ok": True}

    cfg = HubConfig(
        agent="codex",
        project=tmp_path,
        workspace=tmp_path,
        state_dir=state_dir,
        cloud_url="https://cloud.example",
        cloud_token="test-token",
    )
    hub = FakeHub()
    relay = CloudRelay(cfg, hub)
    relay.client = FakeClient()
    relay._imported = True
    thread = relay.start()
    try:
        deadline = time.monotonic() + 4.0
        while (
            not approvals.get_decision(state_dir, record["id"])
            and time.monotonic() < deadline
        ):
            time.sleep(0.02)
        decision = approvals.get_decision(state_dir, record["id"])
        assert decision["decision"] == "accept" and decision["by"] == "web"
        assert relay.client.polls
        assert [item["id"] for item in relay.client.polls[0]["approvals"]] == [record["id"]]
    finally:
        relay._stop.set()
        thread.join(timeout=2.0)
    assert not thread.is_alive()
