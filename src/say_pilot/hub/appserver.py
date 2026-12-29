"""通过 codex app-server 的 JSON-RPC 驱动 Codex，并把审批请求交给 hub 的审批中心。"""

from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import approvals
from .backends import (
    AgentRunResult,
    BRAIN_MCP_SERVER_NAME,
    DESKTOP_MCP_SERVER_NAME,
    MCP_SERVER_NAME,
    brain_codex_mcp_args,
    cli_argv,
    codex_mcp_args,
    desktop_codex_mcp_args,
)

APPROVAL_POLICY = "on-request"
APPROVALS_REVIEWER = "user"
APPROVAL_SANDBOX = "workspace-write"
CLIENT_INFO = {"name": "say-pilot-hub", "version": "0.1.0"}


def build_appserver_command(
    cli: str,
    *,
    brain: bool = False,
    mcp_env: dict[str, str] | None = None,
) -> list[str]:
    """构造 codex app-server 命令，并注入与 exec 模式相同的 MCP 配置。"""
    args: list[str] = ["app-server"]
    servers = [DESKTOP_MCP_SERVER_NAME]
    if brain and mcp_env is not None:
        servers = [MCP_SERVER_NAME, BRAIN_MCP_SERVER_NAME, DESKTOP_MCP_SERVER_NAME]
    for name in servers:
        args += ["-c", f'mcp_servers.{name}.default_tools_approval_mode="approve"']
    if brain and mcp_env is not None:
        args += codex_mcp_args(mcp_env)
        args += brain_codex_mcp_args(mcp_env)
    args += desktop_codex_mcp_args()
    return cli_argv(cli, args)


def _stop_process(proc: subprocess.Popen, *, own_session: bool, grace: float = 1.5) -> None:
    if proc.poll() is not None:
        return
    try:
        if own_session and os.name == "posix":
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    except OSError:
        pass
    try:
        proc.wait(timeout=grace)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        if own_session and os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        pass


class _Transport:
    def __init__(self, proc: subprocess.Popen) -> None:
        self.proc = proc
        self.messages: queue.Queue = queue.Queue()
        self._stderr: list[str] = []
        self._write_lock = threading.Lock()
        self._reader = threading.Thread(target=self._pump_stdout, daemon=True)
        self._err_reader = threading.Thread(target=self._pump_stderr, daemon=True)
        self._reader.start()
        self._err_reader.start()

    def _pump_stdout(self) -> None:
        try:
            for raw in self.proc.stdout:
                text = raw.strip()
                if not text:
                    continue
                try:
                    message = json.loads(text)
                except ValueError:
                    continue
                if isinstance(message, dict):
                    self.messages.put(message)
        except (OSError, ValueError):
            return

    def _pump_stderr(self) -> None:
        try:
            for raw in self.proc.stderr:
                self._stderr.append(raw.rstrip())
                if len(self._stderr) > 400:
                    del self._stderr[:200]
        except (OSError, ValueError):
            return

    def stderr_tail(self) -> str:
        return "\n".join(self._stderr)[-2000:]

    def send(self, payload: dict[str, Any]) -> bool:
        data = json.dumps(payload, ensure_ascii=False)
        with self._write_lock:
            try:
                assert self.proc.stdin is not None
                self.proc.stdin.write(data + "\n")
                self.proc.stdin.flush()
                return True
            except (BrokenPipeError, OSError, ValueError, AssertionError):
                return False

    def respond(self, request_id: Any, *, result: Any = None, error: dict[str, Any] | None = None) -> bool:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id}
        if error is not None:
            payload["error"] = error
        else:
            payload["result"] = result if result is not None else {}
        return self.send(payload)

    def drain_after_exit(self) -> None:
        self._reader.join(timeout=0.5)


def _truncate(value: Any, limit: int = 300) -> str:
    text = str(value or "").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _codex_activity(item: dict[str, Any], completed: bool) -> dict[str, Any] | None:
    item_type = str(item.get("type") or "")
    if item_type not in {
        "commandExecution",
        "fileChange",
        "mcpToolCall",
        "dynamicToolCall",
        "webSearch",
        "reasoning",
        "plan",
    }:
        return None
    raw_status = str(item.get("status") or "").strip().lower()
    if raw_status in {"failed", "error", "declined", "aborted", "cancelled"}:
        status = "failed"
    elif raw_status in {"completed", "complete", "done", "success"} or completed:
        status = "completed"
    else:
        status = "running"
    item_id = str(item.get("id") or item.get("callId") or item.get("call_id") or "")
    detail: dict[str, Any] = {}
    if item_type == "commandExecution":
        command = str(item.get("command") or "").strip()
        kind, title, summary = "command", "执行命令", _truncate(command, 400) or "（空命令）"
        output = item.get("aggregatedOutput") or item.get("output") or item.get("stdout") or ""
        detail = {
            "command": command,
            "cwd": str(item.get("cwd") or ""),
            "exit_code": item.get("exitCode"),
            "output": str(output)[-1400:],
        }
    elif item_type == "fileChange":
        paths: list[str] = []
        changes = item.get("changes") if isinstance(item.get("changes"), list) else []
        for change in changes[:30]:
            if isinstance(change, dict):
                path = str(change.get("path") or change.get("file") or "").strip()
                if path:
                    paths.append(path)
        kind, title = "file_change", "修改文件"
        summary = _truncate("、".join(paths), 400) or "更新工作区文件"
        detail = {"paths": paths, "changes": changes[:20]}
    elif item_type in {"mcpToolCall", "dynamicToolCall"}:
        server = str(item.get("server") or "").strip()
        tool = str(item.get("tool") or item.get("name") or "").strip()
        arguments = item.get("arguments") if item.get("arguments") is not None else item.get("input")
        try:
            arguments_text = json.dumps(arguments, ensure_ascii=False)
        except (TypeError, ValueError):
            arguments_text = str(arguments or "")
        kind = "tool"
        title = "调用工具" + (f" {tool}" if tool else "")
        summary = _truncate(arguments_text, 400)
        detail = {"server": server, "tool": tool, "arguments": arguments}
        result = item.get("result") if item.get("result") is not None else item.get("output")
        if result is not None:
            detail["result"] = result
        error = item.get("error")
        if error is not None:
            detail["error"] = error
    elif item_type == "webSearch":
        query = str(item.get("query") or "").strip()
        kind, title, summary = "web_search", "搜索网页", _truncate(query, 400)
        detail = {"query": query}
    elif item_type == "reasoning":
        text = str(item.get("text") or item.get("summary") or "").strip()
        kind, title, summary = "reasoning", "分析问题", _truncate(text, 400)
        detail = {"text": text}
    else:
        text = str(item.get("text") or item.get("summary") or "").strip()
        kind, title, summary = "plan", "制定计划", _truncate(text, 400)
        detail = {"text": text}
    return {
        "type": "brain.activity",
        "activity_id": item_id,
        "kind": kind,
        "title": title,
        "summary": summary,
        "status": status,
        "detail": detail,
        "at": time.time(),
    }


def _extract_error(response: dict[str, Any]) -> str:
    error = response.get("error")
    if isinstance(error, dict):
        message = str(error.get("message") or "").strip()
        if message:
            return message
        data = error.get("data")
        if data:
            return str(data)[:500]
    if error:
        return str(error)[:500]
    return ""


class _CodexRun:
    def __init__(
        self,
        *,
        proc: subprocess.Popen,
        transport: _Transport,
        cwd: str,
        prompt: str,
        session_id: str,
        model: str,
        deadline: float,
        timeout: float,
        state_dir: str | Path,
        approval_timeout: float,
        context: dict[str, Any],
        own_session: bool,
        approval_policy: str,
        approvals_reviewer: str,
        sandbox: str,
        on_event: Callable[[dict[str, Any]], None] | None,
        on_session: Callable[[str], None] | None,
    ) -> None:
        self.proc = proc
        self.transport = transport
        self.cwd = cwd
        self.prompt = prompt
        self.session_id = session_id
        self.model = model
        self.deadline = deadline
        self.timeout = timeout
        self.state_dir = state_dir
        self.approval_timeout = approval_timeout
        self.context = context
        self.own_session = own_session
        self.approval_policy = approval_policy
        self.approvals_reviewer = approvals_reviewer
        self.sandbox = sandbox
        self.on_event = on_event
        self.on_session = on_session
        self._next_id = 1
        self.thread_id = session_id
        self.turn_id = ""
        self.turn_status = ""
        self.turn_error = ""
        self.notice_error = ""
        self.answer = ""
        self._agent_messages: dict[str, str] = {}
        self._item_deltas: dict[str, str] = {}
        self._saw_delta = False
        self.completed = False
        self.timed_out = False
        self.items: dict[str, dict[str, Any]] = {}
        self._control_lock = threading.Lock()
        self._rpc_lock = threading.Lock()
        self._control_request_ids: set[Any] = set()
        self._control_methods: dict[Any, str] = {}
        self._control_errors: dict[Any, str] = {}
        self._rpc_responses: dict[Any, dict[str, Any]] = {}
        self._pending_controls: list[tuple[str, str]] = []
        self._stopped = False

    def _emit(self, event: dict[str, Any]) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event(event)
        except Exception:  # noqa: BLE001 - 事件回调失败不影响审批流程
            return

    def _notify_session(self, thread_id: str) -> None:
        if self.on_session is None or not thread_id:
            return
        try:
            self.on_session(thread_id)
        except Exception:  # noqa: BLE001
            return

    def _remaining(self) -> float:
        return self.deadline - time.monotonic()

    def _handle_notification(self, message: dict[str, Any]) -> None:
        method = str(message.get("method") or "")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if method == "item/agentMessage/delta":
            delta = str(params.get("delta") or params.get("text") or "")
            if delta:
                item_id = str(params.get("itemId") or params.get("item_id") or "")
                if item_id:
                    self._item_deltas[item_id] = self._item_deltas.get(item_id, "") + delta
                self._saw_delta = True
                self.answer += delta
                self._emit({"type": "brain.text.delta", "text": delta, "turn_id": self.turn_id})
            return
        if method in ("item/started", "item/completed"):
            item = params.get("item")
            if isinstance(item, dict):
                item_id = str(item.get("id") or "")
                if item_id:
                    self.items[item_id] = item
                completed = method == "item/completed"
                if item.get("type") == "agentMessage":
                    if completed:
                        self._merge_agent_message(item_id, str(item.get("text") or ""))
                else:
                    activity = _codex_activity(item, completed)
                    if activity is not None:
                        activity["turn_id"] = self.turn_id
                        self._emit(activity)
            return
        if method == "turn/completed":
            turn = params.get("turn") if isinstance(params.get("turn"), dict) else {}
            self.turn_status = str(turn.get("status") or "")
            self.completed = True
            error = turn.get("error")
            if isinstance(error, dict):
                detail = str(error.get("message") or "").strip()
                if detail:
                    self.turn_error = detail
            elif error:
                self.turn_error = str(error)
            items = turn.get("items")
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    item_id = str(item.get("id") or "")
                    if item_id:
                        self.items[item_id] = item
                    if item.get("type") == "agentMessage":
                        self._merge_agent_message(item_id, str(item.get("text") or ""))
            return
        if method == "error":
            error = params.get("error") if isinstance(params.get("error"), dict) else {}
            detail = str(error.get("message") or params.get("message") or "").strip()
            if detail and not params.get("willRetry"):
                self.notice_error = detail

    def _merge_agent_message(self, item_id: str, text: str) -> None:
        text = text.strip()
        if not text:
            return
        key = item_id or f"anonymous-{len(self._agent_messages) + 1}"
        previous = self._agent_messages.get(key)
        if previous is not None:
            if text.startswith(previous) and len(text) > len(previous):
                self.answer += text[len(previous):]
                self._agent_messages[key] = text
            return
        prior = self._item_deltas.get(item_id, "") if item_id else ""
        if prior:
            if text.startswith(prior):
                self.answer += text[len(prior):]
            elif text not in self.answer and text not in prior:
                self.answer = f"{self.answer.rstrip()}\n\n{text}".strip()
        elif not (self._saw_delta and text in self.answer):
            self.answer = text if not self.answer.strip() else f"{self.answer.rstrip()}\n\n{text}"
        self._agent_messages[key] = text

    def _route_response(self, message: dict[str, Any]) -> None:
        request_id = message.get("id")
        error = _extract_error(message)
        with self._rpc_lock:
            if request_id in self._control_request_ids:
                self._control_request_ids.discard(request_id)
                method = self._control_methods.pop(request_id, "")
                if error:
                    self._control_errors[request_id] = error
            else:
                self._rpc_responses[request_id] = message
                method = ""
        if error and method:
            self._emit({
                "type": "brain.control.error",
                "method": method,
                "message": error,
                "turn_id": self.turn_id,
            })

    def _command_approval(self, params: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        command = str(params.get("command") or "").strip()
        cwd = str(params.get("cwd") or "").strip()
        reason = str(params.get("reason") or "").strip()
        info = {
            "kind": "command",
            "title": "执行命令",
            "summary": _truncate(command, 400) or "（空命令）",
            "reason": reason,
            "detail": {
                "command": command,
                "cwd": cwd,
                "actions": params.get("commandActions"),
                "amendment": params.get("proposedExecpolicyAmendment"),
            },
        }
        return info, {"decision": "accept"}, {"decision": "decline"}

    def _file_change_approval(self, params: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        item_id = str(params.get("itemId") or "")
        item = self.items.get(item_id) if item_id else None
        changes = item.get("changes") if isinstance(item, dict) and isinstance(item.get("changes"), list) else []
        paths: list[str] = []
        for change in changes[:30]:
            if isinstance(change, dict):
                path = str(change.get("path") or change.get("file") or "").strip()
                if path:
                    paths.append(path)
        reason = str(params.get("reason") or "").strip()
        summary = "、".join(paths) if paths else (reason or "修改工作区文件")
        info = {
            "kind": "file_change",
            "title": "修改文件",
            "summary": _truncate(summary, 400),
            "reason": reason,
            "detail": {
                "paths": paths,
                "item_id": item_id,
                "grant_root": params.get("grantRoot"),
            },
        }
        return info, {"decision": "accept"}, {"decision": "decline"}

    def _permissions_approval(self, params: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        permissions = params.get("permissions") if isinstance(params.get("permissions"), dict) else {}
        reason = str(params.get("reason") or "").strip()
        summary = json.dumps(permissions, ensure_ascii=False)
        info = {
            "kind": "permissions",
            "title": "授予额外权限",
            "summary": _truncate(summary, 400),
            "reason": reason,
            "detail": {"permissions": permissions, "cwd": params.get("cwd")},
        }
        accept = {"permissions": permissions, "scope": "turn"}
        decline = {"permissions": {}, "scope": "turn"}
        return info, accept, decline

    def _mcp_approval(self, params: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None:
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        if str(meta.get("codex_approval_kind") or "") != "mcp_tool_call":
            return None
        server = str(params.get("serverName") or "")
        tool = str(meta.get("tool_name") or "")
        arguments = meta.get("tool_params")
        message = str(params.get("message") or "").strip()
        tail = ""
        if arguments is not None:
            try:
                tail = json.dumps(arguments, ensure_ascii=False)
            except (TypeError, ValueError):
                tail = str(arguments)
        summary = f"{server} · {tool}".strip(" ·")
        if tail:
            summary = f"{summary} {tail}"
        info = {
            "kind": "mcp_tool",
            "title": f"调用工具 {tool or server or 'MCP'}",
            "summary": _truncate(summary, 400),
            "reason": message,
            "detail": {"server": server, "tool": tool, "params": arguments, "message": message},
        }
        accept = {"action": "accept", "content": {}}
        decline = {"action": "decline"}
        return info, accept, decline

    def _ask_user(self, info: dict[str, Any]) -> str:
        context = self.context
        record = approvals.create(
            self.state_dir,
            kind=str(info.get("kind") or "unknown"),
            title=str(info.get("title") or "需要审批"),
            summary=str(info.get("summary") or ""),
            reason=str(info.get("reason") or ""),
            detail=info.get("detail") if isinstance(info.get("detail"), dict) else {},
            source=str(context.get("source") or "brain"),
            agent=str(context.get("agent") or "codex"),
            project=str(context.get("project") or ""),
            task_id=str(context.get("task_id") or ""),
            task_name=str(context.get("task_name") or ""),
            timeout=self.approval_timeout,
        )
        approval_id = str(record["id"])
        summary = approvals.summary_payload(record)
        self._emit({"type": "hub.approval.pending", "approval": summary})
        outcome = approvals.wait_for_decision(
            self.state_dir, approval_id, self.approval_timeout, deadline=self.deadline
        )
        decided = outcome if outcome in ("accept", "decline") else "decline"
        self._emit({
            "type": "hub.approval.decided",
            "id": approval_id,
            "decision": decided,
            "outcome": outcome,
        })
        approvals.withdraw(self.state_dir, approval_id)
        return decided

    def _handle_server_request(self, message: dict[str, Any]) -> None:
        request_id = message.get("id")
        method = str(message.get("method") or "")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        built: tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None = None
        if method == "item/commandExecution/requestApproval":
            built = self._command_approval(params)
        elif method == "item/fileChange/requestApproval":
            built = self._file_change_approval(params)
        elif method == "item/permissions/requestApproval":
            built = self._permissions_approval(params)
        elif method == "mcpServer/elicitation/request":
            built = self._mcp_approval(params)
            if built is None:
                self.transport.respond(request_id, result={"action": "decline"})
                return
        else:
            self.transport.respond(
                request_id,
                error={"code": -32601, "message": f"say-pilot 不支持该请求：{method}"},
            )
            return
        info, accept, decline = built
        decision = self._ask_user(info)
        self.transport.respond(request_id, result=accept if decision == "accept" else decline)

    def _next_request_id(self) -> int:
        with self._rpc_lock:
            value = self._next_id
            self._next_id += 1
        return value

    def _send_control(self, method: str, params: dict[str, Any]) -> bool:
        with self._control_lock:
            if self.completed or self._stopped:
                return False
            if not self.thread_id or not self.turn_id:
                self._pending_controls.append((method, json.dumps(params, ensure_ascii=False)))
                return True
            request_id = self._next_request_id()
            payload = {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": method,
                "params": params,
            }
            with self._rpc_lock:
                self._control_request_ids.add(request_id)
                self._control_methods[request_id] = method
            if self.transport.send(payload):
                return True
            with self._rpc_lock:
                self._control_request_ids.discard(request_id)
                self._control_methods.pop(request_id, None)
            return False

    def _flush_controls(self) -> None:
        with self._control_lock:
            pending = list(self._pending_controls)
            self._pending_controls.clear()
            if not self.thread_id or not self.turn_id or self.completed or self._stopped:
                self._pending_controls.extend(pending)
                return
            for method, raw_params in pending:
                try:
                    params = json.loads(raw_params)
                except (TypeError, ValueError):
                    continue
                if method == "turn/steer":
                    params["threadId"] = self.thread_id
                    params["expectedTurnId"] = self.turn_id
                elif method == "turn/interrupt":
                    params["threadId"] = self.thread_id
                    params["turnId"] = self.turn_id
                request_id = self._next_request_id()
                with self._rpc_lock:
                    self._control_request_ids.add(request_id)
                    self._control_methods[request_id] = method
                sent = self.transport.send({
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": method,
                    "params": params,
                })
                if not sent:
                    with self._rpc_lock:
                        self._control_request_ids.discard(request_id)
                        self._control_methods.pop(request_id, None)

    def steer(self, text: str) -> bool:
        content = str(text or "").strip()
        if not content:
            return False
        return self._send_control(
            "turn/steer",
            {
                "threadId": self.thread_id,
                "expectedTurnId": self.turn_id,
                "input": [{"type": "text", "text": content}],
            },
        )

    def interrupt(self) -> bool:
        return self._send_control(
            "turn/interrupt",
            {"threadId": self.thread_id, "turnId": self.turn_id},
        )

    def stop_process(self) -> None:
        self._stopped = True
        _stop_process(self.proc, own_session=self.own_session)

    def _request(self, method: str, params: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        request_id = self._next_request_id()
        if not self.transport.send({
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params,
        }):
            return None, "closed"
        while True:
            with self._rpc_lock:
                cached = self._rpc_responses.pop(request_id, None)
            if cached is not None:
                return cached, ""
            remaining = self._remaining()
            if remaining <= 0:
                self.timed_out = True
                return None, "timeout"
            try:
                message = self.transport.messages.get(timeout=min(0.4, remaining))
            except queue.Empty:
                if self.proc.poll() is not None:
                    self.transport.drain_after_exit()
                    try:
                        message = self.transport.messages.get_nowait()
                    except queue.Empty:
                        return None, "closed"
                else:
                    continue
            if "method" in message and message.get("id") is not None:
                self._handle_server_request(message)
                continue
            if message.get("id") == request_id and ("result" in message or "error" in message):
                return message, ""
            if message.get("id") is not None and ("result" in message or "error" in message):
                self._route_response(message)
                continue
            if "method" in message:
                self._handle_notification(message)

    def _pump_turn(self) -> None:
        while not self.completed:
            remaining = self._remaining()
            if remaining <= 0:
                self.timed_out = True
                return
            try:
                message = self.transport.messages.get(timeout=min(0.4, remaining))
            except queue.Empty:
                if self.proc.poll() is not None:
                    self.transport.drain_after_exit()
                    try:
                        message = self.transport.messages.get_nowait()
                    except queue.Empty:
                        return
                else:
                    continue
            if "method" in message and message.get("id") is not None:
                self._handle_server_request(message)
                continue
            if message.get("id") is not None and ("result" in message or "error" in message):
                self._route_response(message)
                continue
            if "method" in message:
                self._handle_notification(message)

    def run(self) -> AgentRunResult:
        started = time.monotonic()
        response, failure = self._request("initialize", {"clientInfo": CLIENT_INFO})
        if response is None:
            return self._fail(failure, started)
        error = _extract_error(response)
        if error:
            return self._fail(error, started)
        self.transport.send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        base_params: dict[str, Any] = {
            "cwd": self.cwd,
            "approvalPolicy": self.approval_policy,
            "approvalsReviewer": self.approvals_reviewer,
            "sandbox": self.sandbox,
        }
        if self.model:
            base_params["model"] = self.model
        if self.session_id:
            response, failure = self._request(
                "thread/resume", {"threadId": self.session_id, **base_params}
            )
        else:
            response, failure = self._request("thread/start", base_params)
        if response is None:
            return self._fail(failure, started, preserve_session=True)
        error = _extract_error(response)
        if error:
            return self._fail(error, started, preserve_session=True)
        result = response.get("result") if isinstance(response.get("result"), dict) else {}
        thread = result.get("thread") if isinstance(result.get("thread"), dict) else {}
        thread_id = str(thread.get("id") or thread.get("sessionId") or self.session_id)
        if not thread_id:
            return self._fail("codex app-server 没有返回会话 id", started, preserve_session=True)
        self.thread_id = thread_id
        self._notify_session(thread_id)
        response, failure = self._request(
            "turn/start",
            {"threadId": thread_id, "input": [{"type": "text", "text": self.prompt}]},
        )
        if response is None:
            return self._fail(failure, started)
        error = _extract_error(response)
        if error:
            return self._fail(error, started)
        result = response.get("result") if isinstance(response.get("result"), dict) else {}
        turn = result.get("turn") if isinstance(result.get("turn"), dict) else {}
        self.turn_id = str(turn.get("id") or "")
        self._flush_controls()
        if str(turn.get("status") or "") == "failed":
            detail = turn.get("error")
            if isinstance(detail, dict):
                self.turn_error = str(detail.get("message") or "").strip()
            self.completed = True
        if not self.completed:
            self._pump_turn()
        return self._result(started)

    def _reason(self, failure: str) -> str:
        if failure == "timeout" or self.timed_out:
            return f"codex app-server 超时（{int(self.timeout)} 秒）"
        if failure == "closed":
            tail = self.transport.stderr_tail()
            code = self.proc.poll()
            if tail:
                return tail
            return f"codex app-server 提前退出（退出码 {code}）"
        return failure or "codex app-server 失败"

    def _fail(
        self,
        reason: str,
        started: float,
        *,
        preserve_session: bool = False,
    ) -> AgentRunResult:
        _stop_process(self.proc, own_session=self.own_session)
        exit_code = self.proc.poll()
        message = self._reason(reason)
        return AgentRunResult(
            ok=False,
            answer=self.answer,
            session_id=self.session_id if preserve_session else (self.thread_id or self.session_id),
            exit_code=exit_code,
            error=message,
            stderr_tail=self.transport.stderr_tail(),
            elapsed_ms=int((time.monotonic() - started) * 1000),
            timed_out=self.timed_out or reason == "timeout",
        )

    def _result(self, started: float) -> AgentRunResult:
        _stop_process(self.proc, own_session=self.own_session)
        exit_code = self.proc.poll()
        elapsed_ms = int((time.monotonic() - started) * 1000)
        stderr_tail = self.transport.stderr_tail()
        answer = self.answer.strip()
        if self.timed_out or not self.completed:
            error = (
                f"codex app-server 超时（{int(self.timeout)} 秒）"
                if self.timed_out
                else (self.turn_error or self.notice_error or "codex app-server 没有完成本轮")
            )
            return AgentRunResult(
                ok=False,
                answer=answer,
                session_id=self.thread_id or self.session_id,
                exit_code=exit_code,
                error=error,
                stderr_tail=stderr_tail,
                elapsed_ms=elapsed_ms,
                timed_out=self.timed_out,
            )
        if self.turn_status != "completed":
            error = self.turn_error or (
                "本轮已中断" if self.turn_status == "interrupted" else f"codex 返回状态 {self.turn_status or '未知'}"
            )
            return AgentRunResult(
                ok=False,
                answer=answer,
                session_id=self.thread_id or self.session_id,
                exit_code=exit_code,
                error=error,
                stderr_tail=stderr_tail,
                elapsed_ms=elapsed_ms,
            )
        if not answer:
            return AgentRunResult(
                ok=False,
                answer="",
                session_id=self.thread_id or self.session_id,
                exit_code=exit_code,
                error=self.turn_error or self.notice_error or "codex 没有返回内容",
                stderr_tail=stderr_tail,
                elapsed_ms=elapsed_ms,
            )
        return AgentRunResult(
            ok=True,
            answer=answer,
            session_id=self.thread_id or self.session_id,
            exit_code=exit_code,
            error="",
            stderr_tail=stderr_tail,
            elapsed_ms=elapsed_ms,
        )


def run_codex_appserver(
    cli: str,
    *,
    prompt: str,
    cwd: str | Path,
    session_id: str = "",
    model: str = "",
    timeout: float = 600.0,
    approval_timeout: float = approvals.DEFAULT_APPROVAL_TIMEOUT,
    state_dir: str | Path,
    context: dict[str, Any] | None = None,
    env: dict[str, str] | None = None,
    own_session: bool = True,
    brain: bool = False,
    mcp_env: dict[str, str] | None = None,
    approval_policy: str = APPROVAL_POLICY,
    approvals_reviewer: str = APPROVALS_REVIEWER,
    sandbox: str = APPROVAL_SANDBOX,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    on_session: Callable[[str], None] | None = None,
    on_run: Callable[[_CodexRun], None] | None = None,
) -> AgentRunResult:
    started = time.monotonic()
    command = build_appserver_command(cli, brain=brain, mcp_env=mcp_env)
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "env": env,
        "bufsize": 1,
    }
    if own_session and os.name == "posix":
        kwargs["start_new_session"] = True
    elif os.name != "posix":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.Popen(command, **kwargs)
    except OSError as exc:
        return AgentRunResult(
            ok=False,
            error=f"无法启动 codex app-server：{exc}",
            elapsed_ms=int((time.monotonic() - started) * 1000),
        )
    transport = _Transport(proc)
    run = _CodexRun(
        proc=proc,
        transport=transport,
        cwd=str(cwd),
        prompt=prompt,
        session_id=session_id,
        model=model,
        deadline=started + max(float(timeout or 0.0), 1.0),
        timeout=float(timeout or 0.0),
        state_dir=state_dir,
        approval_timeout=float(approval_timeout or approvals.DEFAULT_APPROVAL_TIMEOUT),
        context=dict(context or {}),
        own_session=own_session,
        approval_policy=approval_policy,
        approvals_reviewer=approvals_reviewer,
        sandbox=sandbox,
        on_event=on_event,
        on_session=on_session,
    )
    if on_run is not None:
        try:
            on_run(run)
        except Exception:  # noqa: BLE001
            pass
    return run.run()


__all__ = [
    "APPROVAL_POLICY",
    "APPROVALS_REVIEWER",
    "APPROVAL_SANDBOX",
    "build_appserver_command",
    "run_codex_appserver",
]
