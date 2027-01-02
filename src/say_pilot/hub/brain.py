"""独立 hub 的大脑：把用户消息交给默认 agent，并通过 MCP 工具协调任务。"""

from __future__ import annotations

import secrets
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from . import attachments as attachment_store
from . import conversations
from .appserver import run_codex_appserver
from .claude_appserver import run_claude_appserver
from .backends import (
    build_claude_command,
    child_env,
    find_claude_cli,
    find_codex_cli,
    mcp_passthrough_env,
    run_once,
)
from .cloud import sync_exchange
from .config import HUB_AGENTS, HubConfig
from .state import brain_state_path, now, read_json, write_json
from ..plugin_config import ConfigError, config_path, load_config, update_config

BRAIN_INSTRUCTIONS = """你是 say-pilot hub 的协调大脑，负责理解用户需求，并把工作分配给 Codex / Claude。

你可以调用 say_pilot_hub 提供的工具：
- hub_list_agents：查看可用的 agent 与默认配置
- hub_list_projects：列出工作区里的项目
- hub_start_task：把任务交给指定 agent 在指定项目里执行（可并行启动多个），可用 permission 为这个任务指定权限档位
- hub_task_status / hub_wait_task / hub_list_tasks：查询任务状态与结果
- hub_send_task_message：向已有会话的任务续发指令
- hub_cancel_task：取消正在运行的任务
- hub_task_output：查看任务结果与日志尾部

你还有一套只有大脑能用的 say_pilot_brain 专用工具，worker 没有这些工具：
- brain_computer_status：查看本机 CPU、负载、内存、磁盘、运行时间、hub 当前配置、活跃任务和待审批数量；用户问电脑状态或排查环境时先查这里
- brain_list_projects：列出工作区项目，并补充当前仍有 Codex 会话的外部项目，包含 Git 分支、更新时间、活跃任务数和运行中会话数
- brain_create_project：在工作区新建项目目录，可初始化 Git；只有用户明确要求新建项目时才调用
- brain_list_sessions：列出 Codex / Claude 的历史会话，可按 engine、project、query 筛选
- brain_session_status：查看某个会话的状态、消息数、token 用量、最近活动和关联任务，也支持传 hub 任务 id
- brain_token_usage：按日期范围、engine、project 统计 token 用量，返回总量、每日趋势、分引擎与分项目统计
- brain_create_session：用当前默认的 agent 和项目为 worker 新建会话并下发任务；适合用户说“在当前项目新开一个会话做 xx”时省去重复参数，也可显式指定 agent、project、permission
- brain_list_approvals：查看当前等待用户处理的审批

你还可以直接调用 say_pilot 提供的桌面与手机控制工具（list_windows、get_ui_tree、quick、act、act_sequence、screenshot、open_target、phone_* 等）操作本机电脑和手机；用户要求直接操作界面或设备时直接使用，不必再开任务。你派出的 worker 同样具备这些工具，可处理独立的项目或写代码任务。

工作方式：
1. 用户说“打开 codex 的 xx 项目继续完成 xx”时，先用 hub_list_projects 找到项目目录，再用 hub_start_task 把任务交给对应 agent。
2. 多个独立任务可以连续调用 hub_start_task 并行启动。不要为了等待 worker 而长时间阻塞大脑，优先用 hub_task_status 查看状态，并继续处理用户的新消息。
3. hub_start_task 的 permission 按任务指定 worker 权限档位：request（请求批准，默认；需要审批的提权操作会推送到本地悬浮窗、网页与 Telegram，由用户点击允许或拒绝，超时视为拒绝）、auto-review（帮我批准，由自动评审批准；仅 Codex 支持）、full-access（完全访问）。用户没有特别要求时按任务风险自行选择，默认用 request；不要给 Claude 任务指定 auto-review。
4. 用户要追加要求时用 hub_send_task_message；要停止时用 hub_cancel_task。
5. 回复用户时使用简体中文，简洁说明分配了哪些任务、任务 id、当前状态和最终结果；不要复述工具调用细节。
6. 不确定项目名时先查询，不要猜测路径；任务失败时说明原因并给出下一步建议。
7. 如果 say_pilot 工具返回 PERMISSION_DENIED，或 permissions 显示缺少辅助功能/屏幕录制权限，直接告诉用户缺哪项权限以及去「系统设置 → 隐私与安全性」哪里授权，等用户处理后再继续；不要改用 osascript、open 或直接启动应用二进制等方式绕过权限，也不要反复重试同一个失败调用。
8. 需要打开应用、文件或网页时，调用 say_pilot 的 open_target 工具（可用 app 参数指定 Chrome 等应用）；不要用 shell 的 open、osascript 或直接运行应用二进制——大脑的 shell 受权限档位沙箱限制（默认 request 档只允许在工作区内操作），访问不了 LaunchServices，直接运行 GUI 二进制还可能让应用崩溃。
9. 用户问电脑状态、项目列表、会话列表或 token 用量时，优先用 brain_* 工具查询，不要凭记忆猜测；需要新建项目或新开 worker 会话时分别用 brain_create_project / brain_create_session，并把返回的路径或任务 id 告诉用户。
"""

_SESSION_LOST_MARKERS = (
    "session not found",
    "no conversation found",
    "thread not found",
    "no rollout",
    "is archived",
    "archived session",
    "run codex unarchive",
    "conversation not found",
    "session does not exist",
    "session id not found",
    "invalid session",
    "could not find session",
    "找不到会话",
    "会话不存在",
)


def _session_lost(result: dict[str, Any]) -> bool:
    # 已提交 turn/start 后，报错可能来自实际操作，重新投递会重复执行。
    if "turn_start" in (result.get("timings") or {}):
        return False
    text = f"{result.get('message', '')}\n{result.get('stderr_tail', '')}".lower()
    return any(marker in text for marker in _SESSION_LOST_MARKERS)


def _normalize_input(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        record = dict(value)
    else:
        record = {"text": str(value or "")}
    record["text"] = str(record.get("text") or "")
    try:
        record["at"] = float(record.get("at") or 0.0)
    except (TypeError, ValueError):
        record["at"] = 0.0
    record["attachments"] = list(record.get("attachments") or [])
    return record


def _public_input(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "text": str(record.get("text") or ""),
        "source": str(record.get("source") or ""),
        "at": float(record.get("at") or 0.0),
        "attachments": attachment_store.public_metadata(record.get("attachments")),
    }


def _with_attachments(text: str, items: Any) -> str:
    detail = attachment_store.describe_for_prompt(items)
    if not detail:
        return text
    return f"{text}\n\n{detail}" if text else detail


def _clamp_detail(value: Any, depth: int = 0) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        return value[:1500]
    if depth >= 3:
        return "…"
    if isinstance(value, list):
        return [_clamp_detail(item, depth + 1) for item in value[:20]]
    if isinstance(value, dict):
        return {
            str(key)[:60]: _clamp_detail(item, depth + 1)
            for key, item in list(value.items())[:20]
        }
    return str(value)[:200]


def _activity_entry(payload: dict[str, Any], previous: dict[str, Any] | None = None) -> dict[str, Any]:
    old = previous or {}
    status = str(payload.get("status") or "running").strip().lower()
    if status not in ("running", "completed", "failed"):
        status = "completed" if status in ("complete", "done", "success") else "running"
    try:
        stamp = float(payload.get("at") or time.time())
    except (TypeError, ValueError):
        stamp = time.time()
    entry = {
        "activity_id": str(payload.get("activity_id") or payload.get("id") or old.get("activity_id") or "")[:80],
        "kind": str(payload.get("kind") or old.get("kind") or "tool")[:24],
        "title": str(payload.get("title") or old.get("title") or "处理中")[:120],
        "summary": str(payload.get("summary") or old.get("summary") or "")[:800],
        "status": status,
        "detail": _clamp_detail(payload.get("detail") if payload.get("detail") is not None else old.get("detail") or {}),
        "at": stamp,
    }
    return entry


class HubBrain:
    def __init__(
        self,
        cfg: HubConfig | None = None,
        *,
        agent: str | None = None,
        project: str | None = None,
    ) -> None:
        self.cfg = cfg or HubConfig.load(agent=agent, project=project)
        self._active_lock = threading.RLock()
        self._active: dict[str, Any] | None = None
        self._queued: list[dict[str, Any]] = []
        self._finished: dict[str, dict[str, Any]] = {}
        self._listeners: list[Callable[[dict[str, Any]], None]] = []
        self._restore_saved_settings()
        self._config_signature = self._read_config_signature()

    @property
    def busy(self) -> bool:
        with self._active_lock:
            return self._active is not None or bool(self._queued)

    def active_snapshot(self) -> dict[str, Any]:
        with self._active_lock:
            current = self._active
            if not current:
                return {}
            snapshot = {
                key: value
                for key, value in current.items()
                if key not in ("run", "done", "result", "thread", "pending_steers", "fallback_steers")
            }
        snapshot["inputs"] = [
            _public_input(item)
            for item in (_normalize_input(raw) for raw in (snapshot.get("inputs") or []))
        ]
        snapshot["stream_text"] = str(snapshot.get("stream_text") or "")
        snapshot["activities"] = [dict(item) for item in (snapshot.get("activities") or [])]
        return snapshot

    def wait_turn(self, turn_id: str, timeout: float | None = None) -> dict[str, Any]:
        with self._active_lock:
            active = self._active if self._active and self._active.get("turn_id") == str(turn_id) else None
            if active is None:
                active = next(
                    (item for item in self._queued if item.get("turn_id") == str(turn_id)),
                    None,
                )
            done = active.get("done") if active else None
            result = active.get("result") if active else None
            if active is None:
                result = getattr(self, "_finished", {}).get(str(turn_id))
        if done is not None:
            done.wait(timeout)
            with self._active_lock:
                if self._active and self._active.get("turn_id") == str(turn_id):
                    result = self._active.get("result")
                else:
                    result = getattr(self, "_finished", {}).get(str(turn_id), result)
        return dict(result or {"ok": False, "error": "TURN_NOT_FOUND", "message": "大脑轮次不存在"})

    def stop(self) -> dict[str, Any]:
        with self._active_lock:
            active = self._active
            queued = list(self._queued)
            if not active and not queued:
                return {"ok": True, "stopped": False, "message": "当前没有运行中的大脑轮次。"}
            for item in queued:
                self._cancel_locked(item, "BRAIN_STOPPED", "已停止当前大脑轮次")
            if active is not None and active.get("stop_requested"):
                return {"ok": True, "stopped": True, "turn_id": active["turn_id"]}
            if active is not None:
                active["stop_requested"] = True
                run = active.get("run")
            else:
                run = None
        self._notify({
            "type": "brain.stopped",
            "turn_id": active["turn_id"] if active else "",
            "source": active.get("source", "") if active else "",
            "at": now(),
        })
        if run is not None:
            self._interrupt_run(active, run)
        return {
            "ok": True,
            "stopped": True,
            "turn_id": active["turn_id"] if active else "",
        }

    def _interrupt_run(self, active: dict[str, Any], run: Any) -> None:
        stopped = False
        if run is not None:
            interrupt = getattr(run, "interrupt", None)
            # 切换会话后旧轮次已不在 self._active，延时清理不会再处理它。
            if callable(interrupt) and not active["done"].is_set():
                try:
                    stopped = bool(interrupt())
                except Exception:  # noqa: BLE001
                    stopped = False
            if not stopped:
                stop_process = getattr(run, "stop_process", None)
                if callable(stop_process):
                    try:
                        stop_process()
                        stopped = True
                    except Exception:  # noqa: BLE001
                        pass
        if run is not None and stopped:
            def force_stop() -> None:
                time.sleep(0.8)
                with self._active_lock:
                    current = self._active
                    done = current.get("done") if current is not None else None
                    if current is None or current.get("turn_id") != active.get("turn_id") or done is None or done.is_set():
                        return
                try:
                    run.stop_process()
                except Exception:  # noqa: BLE001
                    return

            threading.Thread(
                target=force_stop,
                daemon=True,
                name="say-pilot-brain-stop-watch",
            ).start()

    def _state_path(self) -> Path:
        return brain_state_path(self.cfg.state_dir)

    def _settings_path(self) -> Path:
        return Path(self.cfg.state_dir) / "brain-settings.json"

    @staticmethod
    def _read_config_signature() -> tuple[int, int] | None:
        try:
            stat = config_path().stat()
        except OSError:
            return None
        return (int(stat.st_mtime_ns), int(stat.st_size))

    def add_listener(self, callback: Callable[[dict[str, Any]], None]) -> None:
        if callback not in self._listeners:
            self._listeners.append(callback)

    def remove_listener(self, callback: Callable[[dict[str, Any]], None]) -> None:
        try:
            self._listeners.remove(callback)
        except ValueError:
            return

    def _notify(self, event: dict[str, Any]) -> None:
        for callback in list(self._listeners):
            try:
                callback(event)
            except Exception:  # noqa: BLE001 - 界面监听失败不能影响大脑回复
                continue

    def _restore_saved_settings(self) -> None:
        # The configuration file is authoritative. The sidecar only exists for
        # compatibility with older installs that had no config file yet.
        try:
            if load_config().exists:
                return
        except ConfigError:
            return
        saved = read_json(self._settings_path())
        if not saved:
            return
        changes: dict[str, Any] = {}
        agent = str(saved.get("agent") or "").strip().lower()
        if agent in HUB_AGENTS:
            changes["agent"] = agent
        model = saved.get("brain_model")
        if isinstance(model, str):
            changes["brain_model"] = model.strip()[:120]
        workspace = self.cfg.workspace
        raw_workspace = saved.get("workspace")
        if isinstance(raw_workspace, str) and raw_workspace.strip():
            candidate = Path(raw_workspace).expanduser()
            if candidate.is_absolute() and candidate.is_dir():
                workspace = candidate.resolve()
                changes["workspace"] = workspace
        raw_project = saved.get("project")
        if isinstance(raw_project, str):
            if not raw_project.strip():
                candidate = workspace
            else:
                candidate = Path(raw_project).expanduser()
                if not candidate.is_absolute():
                    candidate = workspace / candidate
            if candidate.is_dir():
                changes["project"] = candidate.resolve()
        if not changes:
            return
        try:
            self.cfg = replace(self.cfg, **changes)
        except Exception:  # noqa: BLE001 - 损坏的设置文件按原配置启动
            return

    def settings(self) -> dict[str, str]:
        return {
            "agent": self.cfg.agent,
            "brain_model": self.cfg.brain_model,
            "workspace": str(self.cfg.workspace),
            "project": str(self.cfg.project),
            "state_dir": str(self.cfg.state_dir),
        }

    def apply_settings(
        self,
        *,
        agent: Any = None,
        brain_model: Any = None,
        workspace: Any = None,
        project: Any = None,
        state_dir: Any = None,
    ) -> dict[str, Any]:
        with self._active_lock:
            changes: dict[str, Any] = {}
            new_session = False
            if agent is not None:
                selected = str(agent).strip().lower()
                if selected not in HUB_AGENTS:
                    return {"ok": False, "error": "INVALID_AGENT", "message": "agent 只能是 codex 或 claude。"}
                if selected != self.cfg.agent:
                    changes["agent"] = selected
                    new_session = True
                    if brain_model is None:
                        changes["brain_model"] = ""
            if brain_model is not None:
                changes["brain_model"] = str(brain_model).strip()[:120]
            target_workspace = self.cfg.workspace
            if workspace is not None:
                raw_workspace = str(workspace).strip()
                if not raw_workspace:
                    return {"ok": False, "error": "INVALID_WORKSPACE", "message": "工作区路径不能为空。"}
                candidate = Path(raw_workspace).expanduser()
                if not candidate.is_absolute():
                    return {"ok": False, "error": "INVALID_WORKSPACE", "message": "工作区必须是绝对路径。"}
                if not candidate.is_dir():
                    return {"ok": False, "error": "WORKSPACE_NOT_FOUND", "message": "工作区目录不存在。"}
                target_workspace = candidate.resolve()
                if target_workspace != self.cfg.workspace:
                    changes["workspace"] = target_workspace
                    new_session = True
            if project is not None:
                raw_project = str(project).strip()
                if not raw_project:
                    candidate = target_workspace
                else:
                    candidate = Path(raw_project).expanduser()
                    if not candidate.is_absolute():
                        candidate = target_workspace / candidate
                if not candidate.is_dir():
                    return {"ok": False, "error": "PROJECT_NOT_FOUND", "message": "项目目录不存在。"}
                resolved = candidate.resolve()
                if resolved != self.cfg.project:
                    changes["project"] = resolved
                    new_session = True
            elif "workspace" in changes:
                if target_workspace != self.cfg.project:
                    changes["project"] = target_workspace
                    new_session = True
            if state_dir is not None:
                raw_state_dir = str(state_dir).strip()
                if not raw_state_dir:
                    return {
                        "ok": False,
                        "error": "INVALID_STATE_DIR",
                        "message": "状态目录路径不能为空。",
                    }
                candidate_state = Path(raw_state_dir).expanduser()
                if not candidate_state.is_absolute():
                    return {
                        "ok": False,
                        "error": "INVALID_STATE_DIR",
                        "message": "状态目录必须是绝对路径。",
                    }
                try:
                    candidate_state.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    return {
                        "ok": False,
                        "error": "STATE_DIR_NOT_WRITABLE",
                        "message": f"无法创建状态目录：{exc}",
                    }
                resolved_state = candidate_state.resolve()
                if resolved_state != self.cfg.state_dir:
                    changes["state_dir"] = resolved_state
                    new_session = True
            if not changes:
                return {"ok": True, "settings": self.settings(), "new_session": False}
            updated = replace(self.cfg, **changes)
            saved = {
                "agent": updated.agent,
                "brain_model": updated.brain_model,
                "workspace": str(updated.workspace),
                "project": str(updated.project),
                "state_dir": str(updated.state_dir),
            }
            try:
                written = update_config({
                    "SAY_PILOT_HUB_AGENT": updated.agent,
                    "SAY_PILOT_HUB_BRAIN_MODEL": updated.brain_model,
                    "SAY_PILOT_HUB_WORKSPACE": str(updated.workspace),
                    "SAY_PILOT_HUB_PROJECT": str(updated.project),
                    "SAY_PILOT_HUB_STATE_DIR": str(updated.state_dir),
                })
            except ConfigError as exc:
                message = str(exc)
                if exc.hint:
                    message = f"{message}。{exc.hint}"
                return {"ok": False, "error": "CONFIG_WRITE_FAILED", "message": message}
            write_json(Path(updated.state_dir) / "brain-settings.json", saved)
            if new_session:
                target_state_path = brain_state_path(updated.state_dir)
                state = read_json(target_state_path)
                state.update({
                    "agent": updated.agent,
                    "project": str(updated.project),
                    "session_id": "",
                    "turns": 0,
                    "conversation_id": "",
                    "updated_at": now(),
                })
                write_json(target_state_path, state)
                conversations.clear_active(updated.state_dir)
                self._invalidate_active()
            self.cfg = updated
            self._config_signature = self._read_config_signature()
            return {
                "ok": True,
                "settings": saved,
                "new_session": new_session,
                "config_path": str(written),
            }

    def reset_session(self) -> dict[str, Any]:
        with self._active_lock:
            path = self._state_path()
            state = read_json(path)
            # 重复点击或轮询失败重试时仍指向原会话。下一轮 _save_session 会替换整个状态。
            previous = ""
            if state.get("agent") == self.cfg.agent and state.get("project") == str(self.cfg.project):
                previous = str(state.get("conversation_id") or state.get("reset_conversation_id") or "")
            elif not state:
                # 恢复出的历史可能早于 brain.json；只关闭桌面实际显示的那条会话。
                previous = conversations.list_conversations(self.cfg.state_dir, limit=1)["active_id"]
            state.update({
                "agent": self.cfg.agent,
                "project": str(self.cfg.project),
                "session_id": "",
                "turns": 0,
                "conversation_id": "",
                "reset_conversation_id": previous,
                "updated_at": now(),
            })
            write_json(path, state)
            conversations.clear_active(self.cfg.state_dir)
            self._invalidate_active()
        return {
            "ok": True,
            "reset": True,
            "reset_conversation_id": previous,
            "agent": self.cfg.agent,
            "project": str(self.cfg.project),
        }

    def _refresh_external_config_locked(self) -> None:
        signature = self._read_config_signature()
        if signature == self._config_signature:
            return
        self._config_signature = signature
        try:
            loaded = HubConfig.load()
        except (ConfigError, OSError):
            return
        if loaded == self.cfg:
            return
        changed_session_scope = any(
            getattr(loaded, name) != getattr(self.cfg, name)
            for name in ("agent", "workspace", "project", "state_dir")
        )
        self.cfg = loaded
        if not changed_session_scope:
            return
        path = self._state_path()
        state = read_json(path)
        state.update({
            "agent": loaded.agent,
            "project": str(loaded.project),
            "session_id": "",
            "turns": 0,
            "conversation_id": "",
            "updated_at": now(),
        })
        write_json(path, state)
        conversations.clear_active(loaded.state_dir)

    def _load_session(self) -> tuple[str, int, str]:
        state = read_json(self._state_path())
        if state.get("agent") != self.cfg.agent or state.get("project") != str(self.cfg.project):
            return "", 0, ""
        return (
            str(state.get("session_id") or ""),
            int(state.get("turns") or 0),
            str(state.get("conversation_id") or ""),
        )

    def _save_session(self, session_id: str, turns: int, conversation_id: str) -> None:
        write_json(self._state_path(), {
            "agent": self.cfg.agent,
            "project": str(self.cfg.project),
            "session_id": session_id,
            "turns": turns,
            "conversation_id": conversation_id,
            "updated_at": now(),
        })

    def _mcp_env(self) -> dict[str, str]:
        env = mcp_passthrough_env()
        env.update({
            "SAY_PILOT_HUB_STATE_DIR": str(self.cfg.state_dir),
            "SAY_PILOT_HUB_WORKSPACE": str(self.cfg.workspace),
            "SAY_PILOT_HUB_PROJECT": str(self.cfg.project),
            "SAY_PILOT_HUB_AGENT": self.cfg.agent,
            "SAY_PILOT_HUB_BRAIN_MODEL": self.cfg.brain_model,
            "SAY_PILOT_HUB_MAX_CONCURRENT": str(self.cfg.max_concurrent),
            "SAY_PILOT_HUB_CODEX_BIN": self.cfg.codex_bin,
            "SAY_PILOT_HUB_CLAUDE_BIN": self.cfg.claude_bin,
            "SAY_PILOT_HUB_CODEX_SANDBOX": self.cfg.codex_sandbox,
            "SAY_PILOT_HUB_CLAUDE_PERMISSION_MODE": self.cfg.claude_permission_mode,
            "SAY_PILOT_HUB_BRAIN_PERMISSION": self.cfg.brain_permission,
            "SAY_PILOT_HUB_BRAIN_TIMEOUT": str(self.cfg.brain_timeout),
            "SAY_PILOT_HUB_APPROVAL_TIMEOUT": str(self.cfg.approval_timeout),
        })
        return env

    def _run(
        self,
        text: str,
        session_id: str,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        on_run: Callable[[Any], None] | None = None,
        attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        with self._active_lock:
            if self._active is None or self._active.get("thread") is not threading.current_thread():
                return {"ok": False, "error": "SESSION_RESET", "message": "会话已切换"}
            cfg = self.cfg
            mcp_env = self._mcp_env()
        cfg.state_dir.mkdir(parents=True, exist_ok=True)
        if cfg.agent == "claude" and cfg.brain_permission == "auto-review":
            return {
                "ok": False,
                "error": "BRAIN_PERMISSION_UNSUPPORTED",
                "message": "Claude 大脑不支持「帮我批准」：Claude CLI 没有自动评审子代理。请把 SAY_PILOT_HUB_BRAIN_PERMISSION 改为 request 或 full-access，或把大脑切成 codex。",
                "elapsed_ms": 0,
            }
        content = _with_attachments(text, attachments)
        prompt = content if session_id else f"{BRAIN_INSTRUCTIONS}\n\n用户消息：\n{content}"
        if cfg.agent == "codex":
            cli = find_codex_cli(cfg.codex_bin)
            if not cli:
                return {
                    "ok": False,
                    "error": "CODEX_CLI_NOT_FOUND",
                    "message": "找不到 codex 命令行",
                    "elapsed_ms": 0,
                }
            permission = cfg.brain_permission
            approval_policy = "never" if permission == "full-access" else "on-request"
            approvals_reviewer = "auto_review" if permission == "auto-review" else "user"
            sandbox = "danger-full-access" if permission == "full-access" else "workspace-write"
            child_environment = child_env("codex")
            child_environment["CODEX_INTERNAL_ORIGINATOR_OVERRIDE"] = "Codex"
            run = run_codex_appserver(
                cli,
                prompt=prompt,
                cwd=cfg.project,
                session_id=session_id,
                model=cfg.brain_model,
                timeout=cfg.brain_timeout,
                approval_timeout=cfg.approval_timeout,
                state_dir=cfg.state_dir,
                context={
                    "source": "brain",
                    "agent": "codex",
                    "project": cfg.project.name,
                    "project_path": str(cfg.project),
                },
                env=child_environment,
                own_session=True,
                brain=True,
                mcp_env=mcp_env,
                approval_policy=approval_policy,
                approvals_reviewer=approvals_reviewer,
                sandbox=sandbox,
                on_event=on_event,
                on_run=on_run,
            )
        else:
            cli = find_claude_cli(cfg.claude_bin)
            if not cli:
                return {
                    "ok": False,
                    "error": "CLAUDE_CLI_NOT_FOUND",
                    "message": "找不到 Claude 桌面应用内置 CLI",
                    "elapsed_ms": 0,
                }
            if cfg.brain_permission == "request":
                run = run_claude_appserver(
                    cli,
                    prompt=prompt,
                    cwd=cfg.project,
                    session_id=session_id,
                    model=cfg.brain_model,
                    timeout=cfg.brain_timeout,
                    approval_timeout=cfg.approval_timeout,
                    state_dir=cfg.state_dir,
                    context={
                        "source": "brain",
                        "agent": "claude",
                        "project": cfg.project.name,
                        "project_path": str(cfg.project),
                    },
                    env=child_env("claude"),
                    own_session=True,
                    brain=True,
                    mcp_env=mcp_env,
                    on_event=on_event,
                    on_run=on_run,
                )
            else:
                command = build_claude_command(
                    cli,
                    session_id=session_id,
                    brain=True,
                    permission=cfg.brain_permission,
                    model=cfg.brain_model,
                    mcp_env=mcp_env,
                )
                run = run_once(
                    command,
                    prompt=prompt,
                    cwd=cfg.project,
                    agent="claude",
                    timeout=cfg.brain_timeout,
                    env=child_env("claude"),
                    on_run=on_run,
                )
        if run.ok:
            return {
                "ok": True,
                "answer": run.answer,
                "session_id": run.session_id or session_id,
                "elapsed_ms": run.elapsed_ms,
                "timings": getattr(run, "timings", {}),
            }
        return {
            "ok": False,
            "error": "BRAIN_TIMEOUT" if run.timed_out else "BRAIN_FAILED",
            "message": run.error or f"{cfg.agent} 没有返回内容",
            "stderr_tail": run.stderr_tail,
            "exit_code": run.exit_code,
            "session_id": run.session_id or session_id,
            "elapsed_ms": run.elapsed_ms,
            "timings": getattr(run, "timings", {}),
        }

    def _sync_exchange(
        self,
        conversation_id: str,
        source: str,
        user_text: str,
        *,
        answer: str = "",
        error: str = "",
        user_at: float | None = None,
        answer_at: float | None = None,
        attachments: list[dict[str, Any]] | None = None,
        activities: list[dict[str, Any]] | None = None,
        inputs: list[dict[str, Any]] | None = None,
        turn_id: str = "",
    ) -> None:
        if not (self.cfg.cloud_url and self.cfg.cloud_token):
            return
        try:
            sync_exchange(
                self.cfg,
                conversation_id,
                source=source,
                user_text=user_text,
                answer=answer,
                error=error,
                user_at=user_at,
                answer_at=answer_at,
                attachments=attachments,
                activities=activities,
                inputs=inputs,
                turn_id=turn_id,
            )
        except Exception:  # noqa: BLE001 - 云端同步是尽力而为，不影响本地大脑结果
            return

    def _complete_active(self, active: dict[str, Any], result: dict[str, Any], session_reset: bool = False) -> dict[str, Any]:
        content_items = [_normalize_input(item) for item in (active.get("inputs") or [])]
        source = str(active.get("source") or "desktop")
        session_id = str(active.get("session_id") or "")
        turns = int(active.get("turns") or 0)
        conversation_id = "" if session_reset else str(active.get("conversation_id") or "")
        backend_answer = str(result.get("answer") or "").strip()
        streamed_answer = str(active.get("stream_text") or "").strip()
        if streamed_answer and backend_answer:
            if streamed_answer in backend_answer:
                answer = backend_answer
            elif backend_answer in streamed_answer:
                answer = streamed_answer
            else:
                answer = f"{streamed_answer}\n\n{backend_answer}".strip()
        else:
            answer = streamed_answer or backend_answer
        completed_at = now()
        activities = [dict(item) for item in (active.get("activities") or [])][-60:]
        timings = result.get("timings") if isinstance(result.get("timings"), dict) else {}
        if timings:
            activities.append({
                "type": "brain.appserver_timing",
                "activity_id": f"appserver-timing-{active.get('turn_id') or 'turn'}",
                "kind": "timing",
                "title": "app-server 时间线",
                "summary": "记录 initialize、thread、turn 和首次响应时间",
                "status": "completed",
                "detail": {"timings": timings},
                "at": completed_at,
                "turn_id": active.get("turn_id", ""),
            })
        message = str(result.get("message") or result.get("error") or "处理失败")
        first_at = next((float(item.get("at") or 0.0) for item in content_items if float(item.get("at") or 0.0) > 0), completed_at)
        all_attachments: list[dict[str, Any]] = []
        for item in content_items:
            for attachment in attachment_store.public_metadata(item.get("attachments")):
                if not any(existing.get("id") == attachment.get("id") for existing in all_attachments):
                    all_attachments.append(attachment)
        combined_text = "\n".join(str(item.get("text") or "") for item in content_items).strip()
        if result.get("ok"):
            new_session = str(result.get("session_id") or session_id)
            new_turns = 1 if session_reset or not session_id else turns + 1
            for index, item in enumerate(content_items):
                conversation_id = conversations.record_exchange(
                    self.cfg.state_dir,
                    conversation_id,
                    source=str(item.get("source") or source),
                    user_text=str(item.get("text") or ""),
                    answer=answer if index == len(content_items) - 1 else "",
                    user_at=float(item.get("at") or 0.0) or first_at,
                    answer_at=completed_at,
                    attachments=attachment_store.public_metadata(item.get("attachments")),
                    activities=activities if index == len(content_items) - 1 else None,
                )
            self._save_session(new_session, new_turns, conversation_id)
            out: dict[str, Any] = {
                "ok": True,
                "agent": self.cfg.agent,
                "project": str(self.cfg.project),
                "answer": answer,
                "session_id": new_session,
                "turns": new_turns,
                "conversation_id": conversation_id,
                "session_reset": session_reset,
                "elapsed_ms": result.get("elapsed_ms", 0),
                "timings": timings,
                "user_at": first_at,
                "answer_at": completed_at,
                "activities": activities,
                "inputs": [_public_input(item) for item in content_items],
                "turn_id": active.get("turn_id", ""),
            }
            sync_payload = {
                "conversation_id": conversation_id,
                "source": source,
                "user_text": combined_text,
                "answer": answer,
                "user_at": first_at,
                "answer_at": completed_at,
                "attachments": all_attachments,
                "activities": activities,
                "inputs": [_public_input(item) for item in content_items],
                "turn_id": active.get("turn_id", ""),
            }
            event_payload = {
                "type": "exchange",
                "source": source,
                "user_text": combined_text,
                "answer": answer,
                "error": "",
                "conversation_id": conversation_id,
                "at": completed_at,
                "user_at": first_at,
                "answer_at": completed_at,
                "attachments": all_attachments,
            }
        else:
            recorded_id = ""
            for index, item in enumerate(content_items):
                recorded_id = conversations.record_exchange(
                    self.cfg.state_dir,
                    conversation_id,
                    source=str(item.get("source") or source),
                    user_text=str(item.get("text") or ""),
                    error=message if index == len(content_items) - 1 else "",
                    user_at=float(item.get("at") or 0.0) or first_at,
                    answer_at=completed_at,
                    attachments=attachment_store.public_metadata(item.get("attachments")),
                    activities=activities if index == len(content_items) - 1 else None,
                )
                conversation_id = recorded_id or conversation_id
            if recorded_id:
                self._save_session(session_id, turns, conversation_id)
            out = {
                "ok": False,
                "agent": self.cfg.agent,
                "project": str(self.cfg.project),
                "error": result.get("error", "BRAIN_FAILED"),
                "message": message,
                "conversation_id": conversation_id,
                "session_reset": session_reset,
                "elapsed_ms": result.get("elapsed_ms", 0),
                "timings": timings,
                "user_at": first_at,
                "answer_at": completed_at,
                "activities": activities,
                "inputs": [_public_input(item) for item in content_items],
                "turn_id": active.get("turn_id", ""),
            }
            for key in ("exit_code", "stderr_tail"):
                if result.get(key) not in (None, ""):
                    out[key] = result[key]
            sync_payload = {
                "conversation_id": conversation_id,
                "source": source,
                "user_text": combined_text,
                "error": message,
                "user_at": first_at,
                "answer_at": completed_at,
                "attachments": all_attachments,
                "activities": activities,
                "inputs": [_public_input(item) for item in content_items],
                "turn_id": active.get("turn_id", ""),
            }
            event_payload = {
                "type": "exchange",
                "source": source,
                "user_text": combined_text,
                "answer": "",
                "error": message,
                "conversation_id": conversation_id,
                "at": completed_at,
                "user_at": first_at,
                "answer_at": completed_at,
                "attachments": all_attachments,
            }
        # Publish the completion only after wait_turn can observe the result.
        # Listeners commonly call wait_turn immediately from this callback.
        self._finish_locked(active, out)
        self._notify({
            "type": "brain.turn.completed",
            "turn_id": active.get("turn_id", ""),
            "source": source,
            "client_id": active.get("client_id", ""),
            "ok": bool(out.get("ok")),
            "answer": answer,
            "error": out.get("message", "") if not out.get("ok") else "",
            "conversation_id": conversation_id,
            "at": completed_at,
            "user_at": first_at,
            "answer_at": completed_at,
            "activities": activities,
            "timings": timings,
        })
        self._notify(event_payload)
        return sync_payload

    def _activate_next_locked(self) -> threading.Thread | None:
        if self._active is not None or not self._queued:
            return None
        active = self._queued.pop(0)
        session_id, turns, conversation_id = self._load_session()
        active.update({
            "session_id": session_id,
            "turns": turns,
            "conversation_id": conversation_id,
        })
        self._active = active
        thread = threading.Thread(
            target=self._execute_active,
            args=(active,),
            daemon=True,
            name="say-pilot-brain-turn",
        )
        active["thread"] = thread
        self._notify({
            "type": "brain.turn.started",
            "turn_id": active["turn_id"],
            "source": active.get("source", ""),
            "client_id": active.get("client_id", ""),
            "text": str(active.get("inputs", [{}])[0].get("text") or ""),
            "at": active.get("started_at", now()),
            "attachments": attachment_store.public_metadata(
                active.get("inputs", [{}])[0].get("attachments")
            ),
        })
        return thread

    def _start_next(self) -> None:
        with self._active_lock:
            thread = self._activate_next_locked()
        if thread is not None:
            thread.start()

    def _finish_locked(self, active: dict[str, Any], out: dict[str, Any]) -> None:
        active["result"] = out
        self._finished[active["turn_id"]] = out
        while len(self._finished) > 100:
            self._finished.pop(next(iter(self._finished)))
        if self._active is active:
            self._active = None
        else:
            try:
                self._queued.remove(active)
            except ValueError:
                pass
        active["done"].set()

    def _cancel_locked(self, turn: dict[str, Any], code: str, message: str) -> None:
        self._finish_locked(turn, {"ok": False, "error": code, "message": message})
        self._notify({
            "type": "brain.turn.completed", "turn_id": turn["turn_id"],
            "source": turn["source"], "client_id": turn["client_id"],
            "ok": False, "error": message, "at": now(),
        })

    def _invalidate_active(self) -> None:
        active = self._active
        queued = list(self._queued)
        if active is not None:
            active["stop_requested"] = True
            self._cancel_locked(active, "SESSION_RESET", "会话已切换，已丢弃旧轮次。")
            run = active.get("run")
            if run is not None:
                threading.Thread(target=self._interrupt_run, args=(active, run), daemon=True).start()
        for item in queued:
            self._cancel_locked(item, "SESSION_RESET", "会话已切换，已丢弃旧轮次。")

    def _execute_active(self, active: dict[str, Any]) -> None:
        try:
            self._run_turn(active)
        except Exception as exc:  # 后端或本地存储失败也必须唤醒所有等待方。
            with self._active_lock:
                if self._active is not active:
                    return
                message = f"轮次异常结束，请核实执行结果。{type(exc).__name__}: {exc}"
                self._finish_locked(active, {"ok": False, "error": "TURN_FAILED", "message": message})
            self._notify({
                "type": "brain.turn.completed", "turn_id": active["turn_id"],
                "source": active["source"], "client_id": active["client_id"],
                "ok": False, "error": message, "at": now(),
            })
            self._start_next()

    def _run_turn(self, active: dict[str, Any]) -> None:
        session_id = str(active.get("session_id") or "")

        def emit(event: dict[str, Any]) -> None:
            if active["done"].is_set():
                return
            payload = dict(event)
            backend_turn_id = str(payload.get("turn_id") or "")
            if backend_turn_id and backend_turn_id != active.get("turn_id", ""):
                payload["backend_turn_id"] = backend_turn_id
            payload["turn_id"] = active.get("turn_id", "")
            payload.setdefault("source", active.get("source", ""))
            payload.setdefault("client_id", active.get("client_id", ""))
            event_type = payload.get("type")
            if event_type == "brain.text.delta":
                with self._active_lock:
                    if self._active is active:
                        active["stream_text"] = str(active.get("stream_text") or "") + str(payload.get("text") or "")
            elif event_type == "brain.activity":
                with self._active_lock:
                    if self._active is active:
                        activities = [dict(item) for item in (active.get("activities") or [])]
                        activity = _activity_entry(payload)
                        if not activity["activity_id"]:
                            activity["activity_id"] = f"activity-{len(activities) + 1}"
                        replaced = False
                        for index, existing in enumerate(activities):
                            if existing.get("activity_id") == activity["activity_id"]:
                                activities[index] = activity
                                replaced = True
                                break
                        if not replaced:
                            activities.append(activity)
                        active["activities"] = activities[-60:]
                        payload.update(activity)
            self._notify(payload)

        def on_run(run: Any) -> None:
            with self._active_lock:
                active["run"] = run
                stopping = active.get("stop_requested")
                pending = list(active.get("pending_steers") or [])
                active["pending_steers"] = []
            if stopping:
                self._interrupt_run(active, run)
                return
            for item in pending:
                record = _normalize_input(item)
                try:
                    if not run.steer(_with_attachments(record["text"], record.get("attachments"))):
                        with self._active_lock:
                            active.setdefault("fallback_steers", []).append(record)
                except Exception:  # noqa: BLE001
                    with self._active_lock:
                        active.setdefault("fallback_steers", []).append(record)

        first = _normalize_input(active["inputs"][0])
        run_options: dict[str, Any] = {"on_event": emit, "on_run": on_run}
        if first.get("attachments"):
            run_options["attachments"] = first["attachments"]
        result = {} if active.get("stop_requested") else self._run(first["text"], session_id, **run_options)
        session_reset = False
        if not active.get("stop_requested") and not result.get("ok") and session_id and _session_lost(result):
            session_reset = True
            result = self._run(first["text"], "", **run_options)
        if active.get("stop_requested"):
            result = dict(result)
            result["ok"] = False
            result["error"] = "BRAIN_STOPPED"
            result["message"] = "已停止当前大脑轮次"
        with self._active_lock:
            if self._active is not active:
                return
            sync_payload = self._complete_active(active, result, session_reset)
        if active.get("sync", True):
            self._sync_exchange(**sync_payload)
        self._start_next()

    def ask(
        self,
        text: str,
        *,
        source: str = "desktop",
        sync: bool = True,
        async_mode: bool = False,
        client_id: str = "",
        attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        content = str(text or "").strip()
        items = [dict(item) for item in (attachments or []) if isinstance(item, dict)]
        if not content and not items:
            return {"ok": False, "error": "EMPTY_TEXT", "message": "内容不能为空"}
        stamp = now()
        record = {"text": content, "source": source, "at": stamp, "attachments": items}
        public_items = attachment_store.public_metadata(items)
        with self._active_lock:
            if self._active is None and not self._queued:
                self._refresh_external_config_locked()
            active = self._active
            # 同步上一轮时 _active 可能暂时为空，已有排队消息仍须先执行。
            if active is not None or self._queued:
                previous = self._queued[-1] if self._queued else active
                run = None if self._queued or active.get("stop_requested") else active.get("run")
                steered = False
                if run is not None and callable(getattr(run, "steer", None)):
                    try:
                        steered = bool(run.steer(_with_attachments(content, items)))
                    except Exception:  # noqa: BLE001
                        steered = False
                if steered:
                    active.setdefault("inputs", []).append(record)
                    self._notify({
                        "type": "brain.steer",
                        "turn_id": active.get("turn_id", ""),
                        "source": source,
                        "text": content,
                        "at": stamp,
                        "attachments": public_items,
                        "client_id": client_id or active.get("client_id", ""),
                        "accepted": True,
                        "sent": True,
                    })
                    return {
                        "ok": True,
                        "accepted": True,
                        "steered": True,
                        "running": True,
                        "turn_id": active.get("turn_id", ""),
                        "conversation_id": active.get("conversation_id", ""),
                    }
                queued_id = "t" + secrets.token_hex(10)
                queued = {
                    "turn_id": queued_id,
                    "source": source,
                    "client_id": client_id,
                    "inputs": [record],
                    "session_id": "",
                    "turns": 0,
                    "conversation_id": "",
                    "sync": sync,
                    "pending_steers": [],
                    "fallback_steers": [],
                    "stream_text": "",
                    "activities": [],
                    "done": threading.Event(),
                    "started_at": stamp,
                }
                self._queued.append(queued)
                self._notify({
                    "type": "brain.turn.queued",
                    "turn_id": queued_id,
                    "after_turn_id": previous["turn_id"],
                    "source": source,
                    "client_id": client_id,
                    "text": content,
                    "at": stamp,
                    "attachments": public_items,
                })
                return {
                    "ok": True,
                    "accepted": True,
                    "queued": True,
                    "running": False,
                    "steered": False,
                    "turn_id": queued_id,
                    "conversation_id": "",
                }
            session_id, turns, conversation_id = self._load_session()
            turn_id = "t" + secrets.token_hex(10)
            active = {
                "turn_id": turn_id,
                "source": source,
                "client_id": client_id,
                "inputs": [record],
                "session_id": session_id,
                "turns": turns,
                "conversation_id": conversation_id,
                "sync": sync,
                "pending_steers": [],
                "fallback_steers": [],
                "stream_text": "",
                "activities": [],
                "done": threading.Event(),
                "started_at": stamp,
            }
            self._active = active
            self._finished = getattr(self, "_finished", {})
            self._notify({
                "type": "brain.turn.started",
                "turn_id": turn_id,
                "source": source,
                "client_id": client_id,
                "text": content,
                "at": stamp,
                "attachments": public_items,
            })
        thread = threading.Thread(target=self._execute_active, args=(active,), daemon=True, name="say-pilot-brain-turn")
        active["thread"] = thread
        thread.start()
        if async_mode:
            return {
                "ok": True,
                "accepted": True,
                "running": True,
                "turn_id": turn_id,
                "conversation_id": conversation_id,
                "agent": self.cfg.agent,
                "project": str(self.cfg.project),
            }
        active["done"].wait()
        return self.wait_turn(turn_id)


__all__ = ["BRAIN_INSTRUCTIONS", "HubBrain"]
