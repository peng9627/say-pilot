"""通过 Claude CLI 的 stream-json 协议驱动 Claude，并把工具审批接入 hub。"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import approvals
from .appserver import _stop_process, _truncate, _Transport
from .backends import (
    AgentRunResult,
    CLAUDE_BRAIN_TOOLS,
    CLAUDE_DESKTOP_TOOLS,
    CLAUDE_HUB_TOOLS,
    child_env,
    claude_desktop_mcp_json,
    claude_mcp_json,
    cli_argv,
)

_FILE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
_NETWORK_TOOLS = {"WebFetch", "WebSearch"}


def build_claude_appserver_command(
    cli: str,
    *,
    brain: bool = False,
    session_id: str = "",
    model: str = "",
    mcp_env: dict[str, str] | None = None,
    allowed_tools: tuple[str, ...] | list[str] | None = None,
) -> list[str]:
    """构造交互式 Claude 命令，权限请求通过 stdio 发回 hub。"""
    args: list[str] = [
        "-p",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--verbose",
        "--permission-mode",
        "manual",
        "--permission-prompt-tool",
        "stdio",
    ]
    if session_id:
        args += ["--resume", session_id]
    if model:
        args += ["--model", model]
    if brain and mcp_env is not None:
        args += ["--mcp-config", claude_mcp_json(mcp_env)]
    else:
        args += ["--mcp-config", claude_desktop_mcp_json()]
    if allowed_tools is None:
        allowed_tools = (
            (*CLAUDE_HUB_TOOLS, *CLAUDE_BRAIN_TOOLS, *CLAUDE_DESKTOP_TOOLS)
            if brain
            else CLAUDE_DESKTOP_TOOLS
        )
    tools = [str(name).strip() for name in allowed_tools if str(name).strip()]
    if tools:
        args += ["--allowedTools", *tools]
    return cli_argv(cli, args)


def _json_text(value: Any, limit: int = 400) -> str:
    try:
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        raw = str(value or "")
    return _truncate(raw, limit)


class _ClaudeRun:
    def __init__(
        self,
        *,
        proc: subprocess.Popen,
        transport: _Transport,
        started: float,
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
        on_event: Callable[[dict[str, Any]], None] | None,
        on_session: Callable[[str], None] | None,
    ) -> None:
        self.proc = proc
        self.transport = transport
        self.started = started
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
        self.on_event = on_event
        self.on_session = on_session
        self.answer = ""
        self._tool_activities: dict[str, dict[str, Any]] = {}
        self.completed = False
        self.is_error = False
        self.result_error = ""
        self.timed_out = False
        self._stopped = False
        self._control_lock = threading.Lock()

    def _emit(self, event: dict[str, Any]) -> None:
        if self.on_event is None:
            return
        try:
            self.on_event(event)
        except Exception:  # noqa: BLE001 - 事件回调失败不影响审批流程
            return

    def _set_session(self, session_id: str) -> None:
        if not session_id or session_id == self.session_id:
            return
        self.session_id = session_id
        if self.on_session is None:
            return
        try:
            self.on_session(session_id)
        except Exception:  # noqa: BLE001
            return

    def _remaining(self) -> float:
        return self.deadline - time.monotonic()

    def _approval_info(self, request: dict[str, Any]) -> dict[str, Any]:
        tool_name = str(request.get("tool_name") or "").strip()
        display_name = str(request.get("display_name") or tool_name or "Claude 工具").strip()
        raw_input = request.get("input")
        tool_input = raw_input if isinstance(raw_input, dict) else {}
        description = str(
            request.get("description") or tool_input.get("description") or ""
        ).strip()
        tool_use_id = str(request.get("tool_use_id") or "")
        blocked_path = str(request.get("blocked_path") or "")
        detail: dict[str, Any] = {
            "tool": tool_name or display_name,
            "input": tool_input,
            "tool_use_id": tool_use_id,
            "blocked_path": blocked_path,
            "permission_suggestions": request.get("permission_suggestions"),
        }
        if tool_name == "Bash":
            command = str(tool_input.get("command") or "").strip()
            cwd = str(tool_input.get("cwd") or self.cwd).strip()
            detail.update({"command": command, "cwd": cwd})
            return {
                "kind": "command",
                "title": "执行命令",
                "summary": _truncate(command, 400) or "（空命令）",
                "reason": description or (f"路径受限：{blocked_path}" if blocked_path else ""),
                "detail": detail,
            }
        if tool_name in _FILE_TOOLS or any(
            name in tool_input for name in ("file_path", "notebook_path")
        ):
            path = str(
                tool_input.get("file_path")
                or tool_input.get("notebook_path")
                or tool_input.get("path")
                or ""
            ).strip()
            detail["paths"] = [path] if path else []
            return {
                "kind": "file_change",
                "title": "修改文件",
                "summary": _truncate(path or description or display_name, 400),
                "reason": description or (f"路径受限：{blocked_path}" if blocked_path else ""),
                "detail": detail,
            }
        if tool_name in _NETWORK_TOOLS or "url" in tool_input:
            url = str(tool_input.get("url") or "").strip()
            query = str(tool_input.get("query") or "").strip()
            return {
                "kind": "network",
                "title": "访问网络",
                "summary": _truncate(url or query or description or display_name, 400),
                "reason": description,
                "detail": detail,
            }
        if tool_name.startswith("mcp__"):
            parts = tool_name.split("__")
            server = parts[1] if len(parts) > 1 else ""
            name = "__".join(parts[2:]) if len(parts) > 2 else tool_name
            detail.update({"server": server, "mcp_tool": name, "params": tool_input})
            summary = f"{server} · {name}".strip(" ·")
            args_text = _json_text(tool_input, 240)
            if args_text and args_text != "{}":
                summary = f"{summary} {args_text}"
            return {
                "kind": "mcp_tool",
                "title": f"调用工具 {name or display_name or 'MCP'}",
                "summary": _truncate(summary, 400),
                "reason": description,
                "detail": detail,
            }
        return {
            "kind": "tool",
            "title": f"调用工具 {display_name}",
            "summary": _truncate(description or _json_text(tool_input, 360) or display_name, 400),
            "reason": description or (f"路径受限：{blocked_path}" if blocked_path else ""),
            "detail": detail,
        }

    def _wait_for_decision(self, approval_id: str) -> str:
        limit = time.monotonic() + max(float(self.approval_timeout or 0.0), 0.0)
        limit = min(limit, self.deadline)
        while True:
            decision = approvals.get_decision(self.state_dir, approval_id)
            if decision:
                value = approvals.normalize_decision(
                    str(decision.get("decision") or "")
                )
                return value or "decline"
            if not approvals.get(self.state_dir, approval_id):
                return "withdrawn"
            if self.proc.poll() is not None:
                return "process_exit"
            if time.monotonic() >= limit:
                if time.monotonic() >= self.deadline:
                    self.timed_out = True
                return "timeout"
            time.sleep(approvals.WAIT_INTERVAL)

    def _ask_user(self, info: dict[str, Any]) -> str:
        record = approvals.create(
            self.state_dir,
            kind=str(info.get("kind") or "unknown"),
            title=str(info.get("title") or "需要审批"),
            summary=str(info.get("summary") or ""),
            reason=str(info.get("reason") or ""),
            detail=info.get("detail") if isinstance(info.get("detail"), dict) else {},
            source=str(self.context.get("source") or "brain"),
            agent=str(self.context.get("agent") or "claude"),
            project=str(self.context.get("project") or ""),
            task_id=str(self.context.get("task_id") or ""),
            task_name=str(self.context.get("task_name") or ""),
            timeout=self.approval_timeout,
        )
        approval_id = str(record["id"])
        summary = approvals.summary_payload(record)
        self._emit({"type": "hub.approval.pending", "approval": summary})
        try:
            outcome = self._wait_for_decision(approval_id)
        finally:
            approvals.withdraw(self.state_dir, approval_id)
        decided = outcome if outcome in ("accept", "decline") else "decline"
        self._emit(
            {
                "type": "hub.approval.decided",
                "id": approval_id,
                "decision": decided,
                "outcome": outcome,
            }
        )
        return decided

    def _send_control_success(self, request_id: Any, response: dict[str, Any]) -> bool:
        return self.transport.send(
            {
                "type": "control_response",
                "response": {
                    "subtype": "success",
                    "request_id": request_id,
                    "response": response,
                },
            }
        )

    def _send_control_error(self, request_id: Any, message: str) -> bool:
        return self.transport.send(
            {
                "type": "control_response",
                "response": {
                    "subtype": "error",
                    "request_id": request_id,
                    "error": message,
                },
            }
        )

    def _handle_control_request(self, message: dict[str, Any]) -> None:
        request_id = message.get("request_id")
        request = message.get("request")
        if request_id is None or not isinstance(request, dict):
            return
        subtype = str(request.get("subtype") or "")
        if subtype != "can_use_tool":
            self._send_control_error(
                request_id, f"say-pilot 不支持该控制请求：{subtype or 'unknown'}"
            )
            return
        decision = self._ask_user(self._approval_info(request))
        raw_input = request.get("input")
        if decision == "accept":
            result: dict[str, Any] = {
                "behavior": "allow",
                "updatedInput": raw_input if isinstance(raw_input, dict) else {},
            }
        else:
            result = {"behavior": "deny", "message": "用户拒绝了该操作"}
        self._send_control_success(request_id, result)

    def _handle_event(self, message: dict[str, Any]) -> None:
        kind = str(message.get("type") or "")
        if kind == "system" and message.get("subtype") == "init":
            self._set_session(str(message.get("session_id") or ""))
            return
        if kind == "assistant":
            payload = message.get("message")
            content = payload.get("content") if isinstance(payload, dict) else None
            pieces: list[str] = []
            if isinstance(content, str) and content.strip():
                pieces.append(content.strip())
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        text = str(block.get("text") or "").strip()
                        if text:
                            pieces.append(text)
                    elif isinstance(block, dict) and block.get("type") == "tool_use":
                        tool_id = str(block.get("id") or "")
                        tool_name = str(block.get("name") or "").strip()
                        tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
                        info = self._approval_info({
                            "tool_name": tool_name,
                            "input": tool_input,
                            "tool_use_id": tool_id,
                        })
                        activity = {
                            "type": "brain.activity",
                            "activity_id": tool_id or f"tool-{len(self._tool_activities) + 1}",
                            "kind": str(info.get("kind") or "tool"),
                            "title": str(info.get("title") or "调用工具"),
                            "summary": str(info.get("summary") or ""),
                            "status": "running",
                            "detail": info.get("detail") if isinstance(info.get("detail"), dict) else {},
                            "at": time.time(),
                        }
                        self._tool_activities[activity["activity_id"]] = activity
                        self._emit(activity)
            if pieces:
                current = "\n".join(pieces).strip()
                if current.startswith(self.answer):
                    delta = current[len(self.answer):]
                    self.answer = current
                elif self.answer.startswith(current):
                    delta = ""
                else:
                    delta = ("\n\n" if self.answer.strip() else "") + current
                    self.answer = (self.answer.rstrip() + "\n\n" + current) if self.answer.strip() else current
                if delta:
                    self._emit({"type": "brain.text.delta", "text": delta})
            return
        if kind == "user":
            payload = message.get("message")
            content = payload.get("content") if isinstance(payload, dict) else None
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict) or block.get("type") != "tool_result":
                        continue
                    tool_id = str(block.get("tool_use_id") or "")
                    previous = self._tool_activities.get(tool_id)
                    raw_result = block.get("content")
                    if isinstance(raw_result, str):
                        result_text = raw_result
                    else:
                        result_text = _json_text(raw_result, 1400)
                    failed = bool(block.get("is_error"))
                    activity = dict(previous or {
                        "type": "brain.activity",
                        "activity_id": tool_id or f"tool-result-{len(self._tool_activities) + 1}",
                        "kind": "tool",
                        "title": "工具结果",
                        "summary": _truncate(result_text, 400),
                        "detail": {},
                    })
                    activity["status"] = "failed" if failed else "completed"
                    activity["at"] = time.time()
                    detail = dict(activity.get("detail") or {}) if isinstance(activity.get("detail"), dict) else {}
                    detail["error" if failed else "result"] = result_text[:1500]
                    activity["detail"] = detail
                    if tool_id:
                        self._tool_activities[tool_id] = activity
                    self._emit(activity)
            return
        if kind == "result":
            self._set_session(str(message.get("session_id") or ""))
            result_text = message.get("result")
            if isinstance(result_text, str) and result_text.strip():
                final_text = result_text.strip()
                current = self.answer.strip()
                if not current:
                    self.answer = final_text
                    self._emit({"type": "brain.text.delta", "text": final_text})
                elif final_text.startswith(current) and len(final_text) > len(current):
                    suffix = final_text[len(current):]
                    self.answer = final_text
                    self._emit({"type": "brain.text.delta", "text": suffix})
                elif len(final_text) > len(current) and current in final_text:
                    self.answer = final_text
            self.completed = True
            if message.get("is_error"):
                self.is_error = True
                self.result_error = (
                    result_text.strip()
                    if isinstance(result_text, str) and result_text.strip()
                    else str(message.get("subtype") or "Claude CLI 返回错误").strip()
                )
            return
        if kind == "control_request":
            self._handle_control_request(message)

    def _close_stdin(self) -> None:
        try:
            if self.proc.stdin is not None and not self.proc.stdin.closed:
                self.proc.stdin.close()
        except (OSError, ValueError):
            pass

    def stop_process(self) -> None:
        self._stopped = True
        _stop_process(self.proc, own_session=self.own_session)

    def steer(self, text: str) -> bool:
        content = str(text or "").strip()
        if not content or self.completed or self._stopped:
            return False
        with self._control_lock:
            return self.transport.send(
                {
                    "type": "user",
                    "message": {"role": "user", "content": content},
                    "parent_tool_use_id": None,
                }
            )

    def _finish_process(self) -> None:
        self._close_stdin()
        if self.proc.poll() is None:
            try:
                self.proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                pass
        _stop_process(self.proc, own_session=self.own_session)

    def _reason(self, failure: str) -> str:
        if failure == "timeout" or self.timed_out:
            return f"Claude CLI 超时（{int(self.timeout)} 秒）"
        if failure == "closed":
            tail = self.transport.stderr_tail()
            if tail:
                return tail
            return f"Claude CLI 提前退出（退出码 {self.proc.poll()}）"
        return failure or "Claude CLI 执行失败"

    def _fail(self, reason: str) -> AgentRunResult:
        self._finish_process()
        return AgentRunResult(
            ok=False,
            answer=self.answer,
            session_id=self.session_id,
            exit_code=self.proc.poll(),
            error=self._reason(reason),
            stderr_tail=self.transport.stderr_tail(),
            elapsed_ms=int((time.monotonic() - self.started) * 1000),
            timed_out=self.timed_out or reason == "timeout",
        )

    def _result(self) -> AgentRunResult:
        self._finish_process()
        elapsed_ms = int((time.monotonic() - self.started) * 1000)
        stderr_tail = self.transport.stderr_tail()
        answer = self.answer.strip()
        exit_code = self.proc.poll()
        if self.timed_out or not self.completed:
            error = (
                f"Claude CLI 超时（{int(self.timeout)} 秒）"
                if self.timed_out
                else (
                    self.result_error
                    or stderr_tail
                    or "Claude CLI 没有完成本轮"
                )
            )
            return AgentRunResult(
                ok=False,
                answer=answer,
                session_id=self.session_id,
                exit_code=exit_code,
                error=error,
                stderr_tail=stderr_tail,
                elapsed_ms=elapsed_ms,
                timed_out=self.timed_out,
            )
        if self.is_error:
            return AgentRunResult(
                ok=False,
                answer=answer,
                session_id=self.session_id,
                exit_code=exit_code,
                error=self.result_error or answer or "Claude CLI 返回错误",
                stderr_tail=stderr_tail,
                elapsed_ms=elapsed_ms,
            )
        if not answer:
            return AgentRunResult(
                ok=False,
                answer="",
                session_id=self.session_id,
                exit_code=exit_code,
                error="Claude 没有返回内容",
                stderr_tail=stderr_tail,
                elapsed_ms=elapsed_ms,
            )
        return AgentRunResult(
            ok=True,
            answer=answer,
            session_id=self.session_id,
            exit_code=exit_code,
            error="",
            stderr_tail=stderr_tail,
            elapsed_ms=elapsed_ms,
        )

    def run(self) -> AgentRunResult:
        if not self.transport.send(
            {
                "type": "user",
                "message": {"role": "user", "content": self.prompt},
                "parent_tool_use_id": None,
            }
        ):
            return self._fail("无法向 Claude CLI 发送消息")
        while not self.completed:
            remaining = self._remaining()
            if remaining <= 0:
                self.timed_out = True
                break
            try:
                message = self.transport.messages.get(timeout=min(0.4, remaining))
            except queue.Empty:
                if self.proc.poll() is None:
                    continue
                self.transport.drain_after_exit()
                try:
                    message = self.transport.messages.get_nowait()
                except queue.Empty:
                    break
            try:
                self._handle_event(message)
            except Exception as exc:  # noqa: BLE001 - 协议处理异常统一转为执行失败
                return self._fail(f"处理 Claude CLI 事件失败：{exc}")
        return self._result()


def run_claude_appserver(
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
    allowed_tools: tuple[str, ...] | list[str] | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    on_session: Callable[[str], None] | None = None,
    on_run: Callable[[_ClaudeRun], None] | None = None,
) -> AgentRunResult:
    started = time.monotonic()
    command = build_claude_appserver_command(
        cli,
        brain=brain,
        session_id=session_id,
        model=model,
        mcp_env=mcp_env,
        allowed_tools=allowed_tools,
    )
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "env": env if env is not None else child_env("claude"),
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
            error=f"无法启动 Claude CLI：{exc}",
            elapsed_ms=int((time.monotonic() - started) * 1000),
        )
    transport = _Transport(proc)
    run = _ClaudeRun(
        proc=proc,
        transport=transport,
        started=started,
        cwd=str(cwd),
        prompt=prompt,
        session_id=session_id,
        model=model,
        deadline=started + max(float(timeout or 0.0), 1.0),
        timeout=float(timeout or 0.0),
        state_dir=state_dir,
        approval_timeout=float(
            approval_timeout or approvals.DEFAULT_APPROVAL_TIMEOUT
        ),
        context=dict(context or {}),
        own_session=own_session,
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
    "build_claude_appserver_command",
    "run_claude_appserver",
]
