"""为跨平台桌面界面提供本机 JSONL 控制通道。

桥接进程承载默认桌面会话、Hub 大脑和云端中继，并通过标准输入输出与界面通信。
"""

from __future__ import annotations

import argparse
import inspect
import json
import sys
import threading
import time
import webbrowser
from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
from typing import Any

from ..hub import approvals, conversations
from ..hub import attachments as attachment_store
from ..hub.brain import HubBrain
from ..hub.backends import find_claude_cli, find_codex_cli
from ..hub.cloud import CloudRelay, sync_delete_background
from ..hub.config import HubConfig
from ..hub.state import read_json
from ..hub.voice import HubVoiceLoop
from . import auto, barge_in, echo, full_duplex, registry

DESKTOP_SESSION_KEY = "desktop"


def _history_version(state_dir: Path) -> tuple[Path, tuple[int, ...] | None]:
    # 原子替换可以保留文件大小和修改时间。新版历史不存在时仍需检测旧版迁移。
    current = conversations.conversations_path(state_dir)
    for path in (current, conversations.legacy_history_path(state_dir)):
        try:
            info = path.stat()
        except FileNotFoundError:
            continue
        return path, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    return current, None


def _call_hub_ask(
    asker: Any,
    text: str,
    *,
    source: str,
    sync: bool,
    async_mode: bool,
    client_id: str,
    attachments: list[dict[str, Any]],
) -> dict[str, Any]:
    """按 ask 的签名传参，避免执行期 TypeError 触发重复提交。"""
    kwargs: dict[str, Any] = {"source": source}
    try:
        parameters = inspect.signature(asker).parameters
    except (TypeError, ValueError):
        parameters = {}
    accepts_kwargs = any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values())
    optional = {
        "sync": sync,
        "async_mode": async_mode,
        "client_id": client_id,
        "attachments": attachments,
    }
    for key, value in optional.items():
        if accepts_kwargs or key in parameters:
            kwargs[key] = value
    result = asker(text, **kwargs)
    return result if isinstance(result, dict) else {"ok": bool(result)}
DESKTOP_SESSION_LABEL = "桌面语音"


class VoiceUiBridge:
    def __init__(
        self,
        *,
        interval: float = 0.2,
        start_services: bool = True,
        hub: Any | None = None,
        voice_loop_factory: Any | None = None,
        cloud_relay_factory: Any | None = None,
    ) -> None:
        self.interval = max(0.05, float(interval))
        self._stop = threading.Event()
        self._write_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._snapshot_lock = threading.RLock()
        self._shutdown_lock = threading.Lock()
        self._last_snapshot: dict[str, Any] | None = None
        self._cached_history_version: tuple[Path, tuple[int, ...] | None] | None = None
        self._cached_history: dict[str, Any] = {}
        self._last_attachment_cleanup = 0.0
        self._shutdown_started = False
        self._hub = hub
        self._service_config: HubConfig | None = None
        self._service_error = ""
        self._voice_loop: Any | None = None
        self._voice_loop_factory = voice_loop_factory or HubVoiceLoop
        self._cloud: Any | None = None
        self._cloud_thread: Any | None = None
        self._telegram: Any | None = None
        self._hub_listener: Any | None = None
        self._cloud_relay_factory = cloud_relay_factory or CloudRelay
        self._cloud_status: dict[str, Any] = {
            "configured": False,
            "started": False,
            "url": "",
            "error": "",
        }
        self._telegram_status: dict[str, Any] = {
            "configured": False,
            "started": False,
            "running": False,
            "error": "",
        }
        self._desktop_state: dict[str, Any] = {
            "running": False,
            "transcribing": False,
            "sending": False,
            "last_transcript": "",
            "last_result": None,
            "last_error": "",
            "last_event": "",
            "message": "",
            "stt_provider": "",
            "activities": [],
        }
        if hub is None and start_services:
            self._start_services()

    def emit(self, payload: Mapping[str, Any]) -> None:
        line = json.dumps(dict(payload), ensure_ascii=False, separators=(",", ":"))
        with self._write_lock:
            try:
                sys.stdout.write(line + "\n")
                sys.stdout.flush()
            except (BrokenPipeError, OSError):
                self._stop.set()

    def _configure_hub(self, cfg: HubConfig, hub: Any) -> None:
        with self._state_lock:
            self._service_config = cfg
            self._hub = hub
            cloud_configured = bool(cfg.cloud_url and cfg.cloud_token)
            self._cloud_status.update({
                "configured": cloud_configured,
                "started": False,
                "url": cfg.cloud_url or "",
                "error": "",
            })
        telegram_configured = bool(getattr(cfg, "telegram_token", ""))
        with self._state_lock:
            self._telegram_status.update({
                "configured": telegram_configured,
                "started": False,
                "running": False,
                "error": "",
            })
        if not cloud_configured and telegram_configured:
            try:
                from ..hub.telegram import TelegramBot

                telegram = TelegramBot(hub, cfg, on_error=self._on_telegram_error)
                started = bool(telegram.start())
                with self._state_lock:
                    self._telegram = telegram
                    self._telegram_status.update({"started": started, "running": started})
            except Exception as exc:  # noqa: BLE001 - Telegram 失败不能拖垮桌面语音
                with self._state_lock:
                    self._telegram = None
                    self._telegram_status["error"] = str(exc) or type(exc).__name__
        self._add_hub_listener(hub)
        if not cloud_configured:
            return
        try:
            relay = self._cloud_relay_factory(cfg, hub)
            thread = relay.start()
        except Exception as exc:  # noqa: BLE001 - 云端失败不能拖垮本地语音
            with self._state_lock:
                self._cloud_status["error"] = str(exc)
            return
        with self._state_lock:
            self._cloud = relay
            self._cloud_thread = thread
            self._cloud_status["started"] = True

    def _on_telegram_error(self, message: str) -> None:
        with self._state_lock:
            self._telegram_status["error"] = str(message or "Telegram 服务失败")

    def _add_hub_listener(self, hub: Any) -> None:
        if self._hub_listener is hub:
            return
        add_listener = getattr(hub, "add_listener", None)
        if callable(add_listener):
            add_listener(self._on_hub_event)
            self._hub_listener = hub

    def _start_services(self) -> None:
        try:
            cfg = HubConfig.load()
            hub = HubBrain(cfg)
        except Exception as exc:  # noqa: BLE001 - 配置错误通过界面提示
            self._service_error = f"桌面语音服务不可用：{exc}"
            return
        self._configure_hub(cfg, hub)

    def _refresh_integrations(self) -> None:
        with self._state_lock:
            hub = self._hub
            relay = self._cloud
            telegram = self._telegram
        for service in (relay, telegram):
            if service is None:
                continue
            try:
                service.stop()
            except Exception:  # noqa: BLE001 - 设置切换后尽力释放旧服务
                pass
        with self._state_lock:
            self._cloud = None
            self._cloud_thread = None
            self._telegram = None
            cfg = getattr(hub, "cfg", None)
        if hub is not None and cfg is not None:
            self._configure_hub(cfg, hub)

    def _services_snapshot(self) -> dict[str, Any]:
        with self._state_lock:
            cloud = dict(self._cloud_status)
            service_error = self._service_error
            telegram = dict(self._telegram_status)
            cfg = self._service_config
        thread = self._cloud_thread
        if cloud.get("started") and thread is not None:
            cloud["running"] = bool(getattr(thread, "is_alive", lambda: False)())
        else:
            cloud["running"] = bool(cloud.get("started"))
        telegram_thread = getattr(self._telegram, "_thread", None)
        if telegram.get("started") and telegram_thread is not None:
            telegram["running"] = bool(getattr(telegram_thread, "is_alive", lambda: False)())
        codex = find_codex_cli(str(getattr(cfg, "codex_bin", "") or "")) if cfg else None
        claude = find_claude_cli(str(getattr(cfg, "claude_bin", "") or "")) if cfg else None
        return {
            "cloud": cloud,
            "telegram": telegram,
            "agents": {
                "selected": str(getattr(cfg, "agent", "") or "") if cfg else "",
                "codex": {"available": bool(codex), "path": codex or ""},
                "claude": {"available": bool(claude), "path": claude or ""},
            },
            "error": service_error,
        }

    def _on_hub_event(self, event: Mapping[str, Any]) -> None:
        kind = str(event.get("type") or "")
        if kind not in {
            "exchange",
            "brain.steer",
            "brain.turn.queued",
            "brain.turn.started",
            "brain.text.delta",
            "brain.activity",
            "brain.turn.completed",
            "brain.stopped",
        }:
            return
        source = str(event.get("source") or "")
        client_id = str(event.get("client_id") or "")
        if source and source != "desktop" and client_id not in {"desktop-ui", "voice:desktop"}:
            # 聊天窗口也接收 Web 和 Telegram 的实时轮次，避免恢复时停在“思考中”。
            # 悬浮窗仍只在完成时展示来自其他入口的往来。
            if kind == "exchange":
                self.emit({**event, "type": "external.exchange", "session_key": "external"})
            else:
                self.emit({"type": "chat.event", "event": dict(event)})
            return
        with self._state_lock:
            state = self._desktop_state
            if kind in {"brain.turn.started", "brain.turn.queued", "brain.steer"}:
                text = str(event.get("text") or "").strip()
                attachments = event.get("attachments")
                if isinstance(attachments, list) and attachments:
                    names = [
                        str(item.get("name") or "附件")
                        for item in attachments
                        if isinstance(item, Mapping)
                    ]
                    attachment_text = "附件：" + "、".join(name for name in names if name)
                    text = " · ".join(part for part in (text, attachment_text) if part)
                if text:
                    state["last_transcript"] = text
                state.update({"sending": True, "last_event": kind, "last_error": "", "message": ""})
                if kind == "brain.turn.started":
                    state["activities"] = []
            elif kind == "exchange":
                user_text = str(event.get("user_text") or "").strip()
                attachments = event.get("attachments")
                if isinstance(attachments, list) and attachments:
                    names = [
                        str(item.get("name") or "附件")
                        for item in attachments
                        if isinstance(item, Mapping)
                    ]
                    attachment_text = "附件：" + "、".join(name for name in names if name)
                    user_text = " · ".join(part for part in (user_text, attachment_text) if part)
                state.update({
                    "sending": False,
                    "transcribing": False,
                    "last_event": "error" if event.get("error") else "answer",
                    "last_result": {"ok": not bool(event.get("error")), "message": str(event.get("answer") or event.get("error") or "")},
                    "last_error": str(event.get("error") or ""),
                    "message": str(event.get("error") or ""),
                })
                if user_text:
                    state["last_transcript"] = user_text
            elif kind == "brain.text.delta":
                delta = str(event.get("text") or "")
                if delta:
                    stream = str(state.get("stream_text") or "") + delta
                    state.update({
                        "stream_text": stream,
                        "sending": True,
                        "last_event": "delta",
                        "last_result": {"ok": True, "message": stream, "streaming": True},
                    })
            elif kind == "brain.activity":
                activity = dict(event)
                activity_id = str(activity.get("activity_id") or activity.get("id") or "")
                activities = [
                    item for item in state.get("activities", [])
                    if str(item.get("activity_id") or item.get("id") or "") != activity_id
                ]
                activities.append(activity)
                state.update({"activities": activities[-60:], "sending": True, "last_event": "activity"})
            elif kind == "brain.turn.completed":
                answer = str(event.get("answer") or "")
                error = str(event.get("error") or "")
                state.update({
                    "sending": False,
                    "last_event": "answer" if not error else "error",
                    "last_result": {"ok": not bool(error), "message": answer or error},
                    "last_error": error,
                    "message": error,
                })
                state.pop("stream_text", None)
            elif kind == "brain.stopped":
                state.update({
                    "sending": False,
                    "last_event": "stopped",
                    "last_error": "",
                    "message": "已停止当前大脑轮次",
                })
        forwarded = dict(event)
        forwarded.setdefault("session_key", DESKTOP_SESSION_KEY)
        self.emit(forwarded)

    def _conversation_state_dir(self):
        with self._state_lock:
            cfg = self._service_config
            hub = self._hub
        state_dir = getattr(getattr(hub, "cfg", None), "state_dir", None)
        if state_dir is None:
            state_dir = getattr(cfg, "state_dir", None)
        return state_dir

    def _conversation_snapshot(self, *, limit: int = 50) -> dict[str, Any]:
        empty = {"active_id": "", "conversations": []}
        with self._snapshot_lock:
            # 只保留一份摘要。读盘过程中切换目录、迁移或写入时重读，持续写入则等下一轮。
            for _ in range(3):
                state_dir = self._conversation_state_dir()
                if state_dir is None:
                    return empty
                try:
                    version = _history_version(state_dir)
                    if version != self._cached_history_version:
                        path, stamp = version
                        summary = conversations.list_conversations(state_dir) if stamp else empty
                        if state_dir != self._conversation_state_dir() or version != _history_version(state_dir):
                            continue
                        # read_json 会把临时读取失败也表示成空历史，不能一直缓存该结果。
                        if stamp and not summary["conversations"] and read_json(path).get("conversations") != []:
                            return empty
                        self._cached_history_version = version
                        self._cached_history = summary
                    return {
                        "active_id": self._cached_history["active_id"],
                        "conversations": [
                            {**item, "sources": list(item["sources"])}
                            for item in self._cached_history["conversations"][:max(1, int(limit))]
                        ],
                    }
                except (OSError, TypeError, ValueError):
                    return empty
            return empty

    def _cleanup_expired_attachments(self) -> None:
        now = time.monotonic()
        if now - self._last_attachment_cleanup < 60.0:
            return
        self._last_attachment_cleanup = now
        state_dir = self._conversation_state_dir()
        if state_dir is None:
            return
        try:
            referenced = conversations.referenced_attachment_ids(state_dir)
            if referenced is not None:
                attachment_store.cleanup_expired(Path(state_dir), referenced)
        except (OSError, TypeError, ValueError):
            return

    def _conversation_detail(self, conversation_id: str) -> dict[str, Any] | None:
        state_dir = self._conversation_state_dir()
        if state_dir is None:
            return None
        try:
            return conversations.get_conversation(state_dir, conversation_id)
        except (OSError, TypeError, ValueError):
            return None

    def _approval_snapshot(self) -> list[dict[str, Any]]:
        state_dir = self._conversation_state_dir()
        if state_dir is None:
            return []
        try:
            return approvals.pending_payload(state_dir)
        except (OSError, TypeError, ValueError):
            return []

    def _settings_snapshot(self) -> dict[str, Any]:
        with self._state_lock:
            hub = self._hub
            cfg = self._service_config
        getter = getattr(hub, "settings", None)
        settings: dict[str, Any] = {}
        if callable(getter):
            try:
                raw = getter()
            except Exception:  # noqa: BLE001 - 设置读取不能拖垮桥接
                raw = {}
            if isinstance(raw, Mapping):
                settings.update(dict(raw))
        state_dir = settings.get("state_dir") or getattr(cfg, "state_dir", None)
        if state_dir is not None:
            settings["state_dir"] = str(state_dir)
        return settings

    def _desktop_row(self) -> dict[str, Any]:
        with self._state_lock:
            state = dict(self._desktop_state)
            loop = self._voice_loop
            hub = self._hub
            cfg = self._service_config or getattr(hub, "cfg", None)
            service_error = self._service_error if self._hub is None else ""
        loop_running = bool(loop is not None and getattr(loop, "running", False))
        state["running"] = bool(state.get("running") and loop_running)
        if service_error:
            state["last_error"] = service_error
            state["message"] = service_error
        agent = str(getattr(cfg, "agent", "") or "").strip()
        project_path = str(getattr(cfg, "project", "") or "").strip()
        project_name = Path(project_path).name if project_path else ""
        project_label = " · ".join(part for part in (agent, project_name) if part) or DESKTOP_SESSION_LABEL
        return {
            "session_key": DESKTOP_SESSION_KEY,
            "thread_id": None,
            "project": project_label,
            "agent": agent,
            "project_path": project_path,
            "created_at": "",
            "pinned": True,
            "kind": "desktop",
            **state,
            "status": "listening" if state["running"] else "stopped",
        }

    @staticmethod
    def _session_rows() -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for entry in registry.visible_sessions():
            key = str(entry.get("session_key") or "")
            if not key:
                continue
            state = entry.get("state")
            if not isinstance(state, dict):
                state = auto.status(key, thread_id=entry.get("thread_id"))
            row = {
                "session_key": key,
                "thread_id": entry.get("thread_id"),
                "project": entry.get("project"),
                "created_at": entry.get("created_at"),
                **state,
            }
            rows.append(row)
        rows.sort(key=lambda item: str(item.get("created_at") or item.get("updated_at") or ""))
        return rows

    def snapshot(self, *, force: bool = False) -> list[dict[str, Any]]:
        # 轮询和命令刷新按同一顺序采集并发送，慢轮询不会在新快照之后发出旧内容。
        with self._snapshot_lock:
            rows = [self._desktop_row(), *self._session_rows()]
            payload = {
                "type": "snapshot",
                "sessions": rows,
                "services": self._services_snapshot(),
                "history": self._conversation_snapshot(),
                "approvals": self._approval_snapshot(),
                "settings": self._settings_snapshot(),
            }
            if force or payload != self._last_snapshot:
                self._last_snapshot = deepcopy(payload)
                self.emit(payload)
        return rows

    def _on_voice_event(self, event: Mapping[str, Any]) -> None:
        kind = str(event.get("type") or "")
        text = str(event.get("text") or "")
        with self._state_lock:
            state = self._desktop_state
            if kind == "transcript":
                state.update({
                    "transcribing": False,
                    "sending": False,
                    "last_transcript": text,
                    "last_error": "",
                    "message": "",
                    "last_event": "transcript",
                })
                state.pop("stream_text", None)
            elif kind == "thinking":
                state.update({
                    "transcribing": False,
                    "sending": True,
                    "last_error": "",
                    "message": "",
                    "last_event": "thinking",
                })
                state.pop("stream_text", None)
            elif kind == "brain.turn.started":
                state.update({"sending": True, "activities": []})
            elif kind == "brain.text.delta":
                if text:
                    stream = str(state.get("stream_text") or "") + text
                    state.update({
                        "stream_text": stream,
                        "sending": True,
                        "last_error": "",
                        "message": "",
                        "last_event": "delta",
                        "last_result": {"ok": True, "message": stream, "streaming": True},
                    })
            elif kind == "brain.activity":
                activity = dict(event)
                activity_id = str(activity.get("activity_id") or activity.get("id") or "")
                activities = [
                    item for item in state.get("activities", [])
                    if str(item.get("activity_id") or item.get("id") or "") != activity_id
                ]
                activities.append(activity)
                state.update({
                    "activities": activities[-60:],
                    "sending": True,
                    "last_event": "activity",
                })
            elif kind == "answer":
                state.update({
                    "sending": False,
                    "transcribing": False,
                    "last_result": {"ok": True, "message": text},
                    "last_error": "",
                    "message": "",
                    "last_event": "answer",
                })
                state.pop("stream_text", None)
            elif kind == "brain.stopped":
                state["sending"] = False
            elif kind == "error":
                message = str(event.get("message") or event.get("error") or "语音处理失败")
                hint = str(event.get("hint") or "").strip()
                if hint and hint not in message:
                    message = f"{message}。{hint}"
                state.update({
                    "sending": False,
                    "transcribing": False,
                    "last_error": message,
                    "message": message,
                    "last_event": "error",
                })
            elif kind == "stopped":
                state.update({
                    "running": False,
                    "sending": False,
                    "transcribing": False,
                    "message": "",
                    "last_event": "stopped",
                })

    def _desktop_loop(self) -> Any | None:
        with self._state_lock:
            if self._voice_loop is not None:
                return self._voice_loop
            if self._hub is None:
                return None
            self._voice_loop = self._voice_loop_factory(
                self._hub,
                speak_reply=True,
                on_event=self._on_voice_event,
                session_key=DESKTOP_SESSION_KEY,
                source="desktop",
                forward_brain_events=False,
            )
            return self._voice_loop

    def _toggle_desktop(self, starting: bool | None = None) -> dict[str, Any]:
        with self._state_lock:
            was_running = bool(self._desktop_state.get("running"))
            loop = self._voice_loop
        running = was_running and bool(getattr(loop, "running", False))
        if starting is False or (starting is None and running):
            self._stop_desktop()
            self.snapshot(force=True)
            return {"ok": True, "running": False, "status": "stopped"}
        if starting is True and running:
            return {"ok": True, "running": True, "status": "listening", "session_key": DESKTOP_SESSION_KEY}
        loop = self._desktop_loop()
        if loop is None:
            message = self._service_error or "Hub 大脑没有启动"
            return {"ok": False, "error": "HUB_UNAVAILABLE", "message": message}
        if getattr(loop, "running", False):
            wait = getattr(loop, "wait", None)
            if callable(wait):
                wait(0.5)
            if getattr(loop, "running", False):
                return {"ok": False, "error": "VOICE_STOPPING", "message": "监听正在停止，请稍后再试"}
        started = bool(loop.start())
        if not started:
            wait = getattr(loop, "wait", None)
            if callable(wait):
                wait(0.5)
            started = bool(loop.start())
        if not started:
            return {"ok": False, "error": "VOICE_START_FAILED", "message": "无法开始监听，请稍后再试"}
        with self._state_lock:
            self._desktop_state.update({
                "running": True,
                "sending": False,
                "transcribing": False,
                "last_transcript": "",
                "last_result": None,
                "last_error": "",
                "last_event": "listening",
                "message": "",
            })
            self._desktop_state.pop("stream_text", None)
        self.snapshot(force=True)
        return {
            "ok": True,
            "running": True,
            "status": "listening",
            "session_key": DESKTOP_SESSION_KEY,
        }

    def _stop_desktop(self, *, clear: bool = False) -> None:
        with self._state_lock:
            loop = self._voice_loop
        if loop is not None and getattr(loop, "running", False):
            loop.stop()
        with self._state_lock:
            self._desktop_state.update({
                "running": False,
                "sending": False,
                "transcribing": False,
            })
            if clear:
                self._clear_chat_state()

    def _clear_chat_state(self) -> None:
        with self._state_lock:
            self._desktop_state.update({
                "last_transcript": "", "last_result": None, "last_error": "",
                "last_event": "", "message": "", "activities": [], "sending": False,
            })
            self._desktop_state.pop("stream_text", None)

    @staticmethod
    def _entry_for(payload: Mapping[str, Any]) -> dict[str, Any]:
        key = str(payload.get("session_key") or "").strip()
        if key:
            return registry.read_entry(key)
        thread_id = str(payload.get("thread_id") or "").strip()
        if thread_id:
            for entry in registry.entries():
                if str(entry.get("thread_id") or "") == thread_id:
                    return entry
        visible = registry.visible_sessions()
        return visible[0] if visible else {}

    @staticmethod
    def _interrupt(session_key: str | None) -> bool:
        key = session_key or full_duplex.DEFAULT_SESSION_KEY
        try:
            barge_in.arm(session_key)
        except OSError:
            pass
        try:
            full_duplex.interrupt_listener(key)
        except OSError:
            pass
        try:
            return bool(echo.interrupt(session_key))
        except OSError:
            return False

    def _shutdown_services(self, *, wait: bool = False) -> None:
        with self._shutdown_lock:
            if self._shutdown_started:
                return
            self._shutdown_started = True
            loop = self._voice_loop
            relay = self._cloud
            telegram = self._telegram
        if loop is not None:
            try:
                loop.stop()
            except Exception:  # noqa: BLE001 - 退出时尽力释放后台资源
                pass
            try:
                close_loop = getattr(loop, "close", None)
                if callable(close_loop):
                    close_loop()
            except Exception:  # noqa: BLE001 - 退出时尽力释放语音监听资源
                pass

        def stop_relay() -> None:
            if relay is None:
                return
            try:
                relay.stop()
            except Exception:  # noqa: BLE001
                pass

        def stop_telegram() -> None:
            if telegram is None:
                return
            try:
                telegram.stop()
            except Exception:  # noqa: BLE001 - 退出时尽力释放 Telegram
                pass

        if wait:
            if loop is not None:
                waiter = getattr(loop, "wait", None)
                if callable(waiter):
                    waiter(0.5)
            stop_relay()
            stop_telegram()
        elif relay is not None:
            threading.Thread(target=stop_relay, daemon=True, name="say-pilot-ui-stop-cloud").start()
            threading.Thread(target=stop_telegram, daemon=True, name="say-pilot-ui-stop-telegram").start()
        else:
            threading.Thread(target=stop_telegram, daemon=True, name="say-pilot-ui-stop-telegram").start()

    def _desktop_command(self, action: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        if action == "toggle":
            return self._toggle_desktop(payload.get("starting"))
        if action == "interrupt":
            interrupted = self._interrupt(DESKTOP_SESSION_KEY)
            return {"ok": interrupted, "interrupted": interrupted}
        if action == "close_session":
            self._interrupt(DESKTOP_SESSION_KEY)
            self._stop_desktop(clear=True)
            self.snapshot(force=True)
            return {
                "ok": True,
                "pinned": True,
                "message": "桌面会话已清空，固定入口会保留",
            }
        return {"ok": False, "error": "UNKNOWN_ACTION", "message": f"未知界面命令：{action}"}

    def _hub_ask(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        with self._state_lock:
            hub = self._hub
        asker = getattr(hub, "ask", None)
        if not callable(asker):
            return {"ok": False, "error": "HUB_UNAVAILABLE", "message": "Hub 大脑没有启动"}
        text = str(payload.get("text") or payload.get("user_text") or "").strip()
        raw_attachments = payload.get("attachments")
        attachments: list[dict[str, Any]] = []
        if raw_attachments:
            state_dir = self._conversation_state_dir()
            if state_dir is None:
                return {"ok": False, "error": "HUB_UNAVAILABLE", "message": "Hub 状态目录不可用"}
            saved = attachment_store.decode_and_save(Path(state_dir), raw_attachments)
            if not saved.get("ok"):
                return saved
            attachments = list(saved.get("attachments") or [])
        if not text and not attachments:
            return {"ok": False, "error": "EMPTY_TEXT", "message": "内容不能为空"}
        source = str(payload.get("source") or "desktop").strip()[:64] or "desktop"
        client_id = str(payload.get("client_id") or "desktop-ui").strip()[:120]
        try:
            return _call_hub_ask(
                asker,
                text,
                source=source,
                sync=bool(payload.get("sync", True)),
                async_mode=bool(payload.get("async_mode", True)),
                client_id=client_id,
                attachments=attachments,
            )
        except Exception:
            if attachments:
                attachment_store.cleanup_saved(attachments)
            raise

    def _open_cloud_web(self) -> dict[str, Any]:
        with self._state_lock:
            cfg = self._service_config or getattr(self._hub, "cfg", None)
        url = str(getattr(cfg, "cloud_url", "") or "").strip()
        token = str(getattr(cfg, "cloud_token", "") or "").strip()
        if not url or not token:
            return {"ok": False, "error": "CLOUD_NOT_CONFIGURED", "message": "未配置云端网页"}
        try:
            opened = bool(webbrowser.open(url))
        except Exception as exc:  # noqa: BLE001 - 浏览器失败只提示界面
            return {"ok": False, "error": "CLOUD_WEB_FAILED", "message": str(exc) or type(exc).__name__}
        return {"ok": opened, "opened": opened, "url": url}

    def command(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        action = str(payload.get("action") or "").strip()
        if action == "get_chat_state":
            # 独立聊天窗首次打开或恢复时重建进行中的轮次，后续直接消费事件。
            with self._state_lock:
                hub = self._hub
                error = self._service_error
            if hub is None:
                return {"ok": False, "error": "HUB_UNAVAILABLE", "message": error or "Hub 大脑没有启动"}
            active = getattr(hub, "active_snapshot", lambda: {})()
            return {
                "ok": True,
                "active": active,
                "busy": bool(active or getattr(hub, "busy", False)),
                "host_name": str(getattr(getattr(hub, "cfg", None), "host_name", "") or "本机"),
                "history": self._conversation_snapshot(limit=200),
                "approvals": self._approval_snapshot(),
                "settings": self._settings_snapshot(),
            }
        if action == "snapshot":
            rows = self.snapshot(force=True)
            return {
                "ok": True,
                "sessions": rows,
                "history": self._conversation_snapshot(),
                "approvals": self._approval_snapshot(),
                "settings": self._settings_snapshot(),
            }

        if action in {"get_settings", "settings"}:
            return {"ok": True, "settings": self._settings_snapshot()}

        if action in {"apply_settings", "save_settings"}:
            with self._state_lock:
                hub = self._hub
            apply_settings = getattr(hub, "apply_settings", None)
            if not callable(apply_settings):
                return {
                    "ok": False,
                    "error": "HUB_UNAVAILABLE",
                    "message": "当前大脑不支持修改设置。",
                }
            kwargs = {
                key: payload[key]
                for key in ("agent", "brain_model", "workspace", "project", "state_dir")
                if key in payload
            }
            if not kwargs:
                return {
                    "ok": False,
                    "error": "SETTINGS_EMPTY",
                    "message": "没有可保存的设置。",
                }
            result = apply_settings(**kwargs)
            if not isinstance(result, dict):
                result = {"ok": bool(result)}
            if result.get("ok"):
                if result.get("new_session"):
                    self._clear_chat_state()
                    self._refresh_integrations()
                self.snapshot(force=True)
            return result

        if action in {"ask", "send_exchange", "exchange", "steer", "brain_steer"}:
            return self._hub_ask(payload)

        if action == "open_cloud_web":
            return self._open_cloud_web()

        if action in {"reset_session", "new_conversation", "new_session"}:
            with self._state_lock:
                hub = self._hub
            resetter = getattr(hub, "reset_session", None)
            if not callable(resetter):
                return {"ok": False, "error": "HUB_UNAVAILABLE", "message": "Hub 大脑没有启动"}
            result = resetter()
            payload_result = dict(result) if isinstance(result, dict) else {"ok": bool(result)}
            if payload_result.setdefault("ok", True):
                self._clear_chat_state()
                payload_result["history"] = self._conversation_snapshot()
            self.snapshot(force=True)
            return payload_result

        if action == "stop_brain":
            with self._state_lock:
                hub = self._hub
            stopper = getattr(hub, "stop", None)
            if not callable(stopper):
                return {"ok": False, "error": "HUB_UNAVAILABLE", "message": "Hub 大脑没有启动"}
            result = stopper()
            self.snapshot(force=True)
            return result if isinstance(result, dict) else {"ok": True, "stopped": bool(result)}

        if action in {"list_conversations", "conversation_list"}:
            raw_limit = payload.get("limit", 50)
            try:
                limit = max(1, min(200, int(raw_limit)))
            except (TypeError, ValueError):
                limit = 50
            return {"ok": True, "history": self._conversation_snapshot(limit=limit)}

        if action in {"get_conversation", "conversation_detail"}:
            conversation_id = str(payload.get("conversation_id") or payload.get("id") or "")
            conversation = self._conversation_detail(conversation_id)
            if conversation is None:
                return {
                    "ok": False,
                    "error": "CONVERSATION_NOT_FOUND",
                    "message": "没有找到聊天记录",
                }
            return {"ok": True, "conversation": conversation}

        if action == "delete_conversation":
            conversation_id = str(payload.get("conversation_id") or payload.get("id") or "")
            state_dir = self._conversation_state_dir()
            if state_dir is None or not conversations.delete_conversation(state_dir, conversation_id):
                return {
                    "ok": False,
                    "error": "CONVERSATION_NOT_FOUND",
                    "message": "没有找到聊天记录",
                }
            cloud_sync: dict[str, Any] | None = None
            with self._state_lock:
                cfg = self._service_config or getattr(self._hub, "cfg", None)
            if getattr(cfg, "cloud_url", "") and getattr(cfg, "cloud_token", ""):
                cloud_sync = sync_delete_background(cfg, conversation_id)
            self.snapshot(force=True)
            return {
                "ok": True,
                "history": self._conversation_snapshot(),
                "cloud_sync": cloud_sync,
            }

        if action in {"decide_approval", "approval_decide"}:
            approval_id = str(payload.get("approval_id") or payload.get("id") or "")
            decision = str(payload.get("decision") or "")
            state_dir = self._conversation_state_dir()
            if state_dir is None:
                return {"ok": False, "error": "HUB_UNAVAILABLE", "message": "Hub 大脑没有启动"}
            result = approvals.decide(state_dir, approval_id, decision, by="desktop")
            self.snapshot(force=True)
            return result

        if action == "close_window":
            self._shutdown_services()
            registry.mark_panel_closed()
            registry.mark_all_closed()
            interrupted = self._interrupt(None)
            result = auto.stop_all()
            self.snapshot(force=True)
            self._stop.set()
            return {"ok": bool(result.get("ok", True)), "interrupted": interrupted, **result}

        requested_key = str(payload.get("session_key") or "").strip()
        if requested_key == DESKTOP_SESSION_KEY or (
            not requested_key and action in {"toggle", "interrupt", "close_session"}
        ):
            return self._desktop_command(action, payload)

        entry = self._entry_for(payload)
        key = str(payload.get("session_key") or entry.get("session_key") or "").strip() or None
        thread_id = str(payload.get("thread_id") or entry.get("thread_id") or "").strip() or None

        if action == "toggle":
            if not key or not thread_id:
                return {"ok": False, "error": "SESSION_NOT_FOUND", "message": "没有找到语音会话"}
            current = auto.status(key, thread_id=thread_id)
            starting = payload.get("starting")
            if isinstance(starting, bool) and starting == bool(current.get("running")):
                result = current
            elif current.get("running"):
                result = auto.stop(key, thread_id=thread_id)
            else:
                result = auto.start(
                    thread_id=thread_id,
                    language=payload.get("language"),
                    session_key=key,
                    project=entry.get("project"),
                    wait_until_ready=False,
                )
            self.snapshot(force=True)
            return result

        if action == "interrupt":
            interrupted = self._interrupt(key)
            return {"ok": interrupted, "interrupted": interrupted}

        if action == "close_session":
            if not key:
                return {"ok": False, "error": "SESSION_NOT_FOUND", "message": "没有找到语音会话"}
            registry.mark_closed(key)
            self._interrupt(key)
            result = auto.stop(key, thread_id=thread_id)
            self.snapshot(force=True)
            return {"ok": bool(result.get("ok")), **result}

        return {"ok": False, "error": "UNKNOWN_ACTION", "message": f"未知界面命令：{action}"}

    def poll(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self._cleanup_expired_attachments()
                self.snapshot()
            except Exception as exc:  # noqa: BLE001 - 界面桥接不能静默退出
                self.emit({"type": "error", "message": f"读取语音状态失败：{exc}"})

    def run(self) -> int:
        poller = threading.Thread(target=self.poll, name="say-pilot-ui-state", daemon=True)
        poller.start()
        self.snapshot(force=True)
        try:
            for line in sys.stdin:
                if self._stop.is_set():
                    break
                raw = line.strip()
                if not raw:
                    continue
                try:
                    payload = json.loads(raw)
                except json.JSONDecodeError as exc:
                    self.emit({"type": "error", "message": f"界面命令不是有效 JSON：{exc}"})
                    continue
                if not isinstance(payload, dict):
                    self.emit({"type": "error", "message": "界面命令必须是 JSON 对象"})
                    continue
                try:
                    result = self.command(payload)
                except Exception as exc:  # noqa: BLE001 - 把桥接错误显示给用户
                    result = {"ok": False, "error": type(exc).__name__, "message": str(exc)}
                    self.emit({"type": "error", "message": result["message"]})
                self.emit({
                    "type": "command_result",
                    "id": payload.get("id"),
                    "action": payload.get("action"),
                    **result,
                })
                if self._stop.is_set():
                    break
        except (KeyboardInterrupt, BrokenPipeError, OSError):
            pass
        finally:
            self._stop.set()
            self._shutdown_services()
        return 0


def main(argv: list[str] | None = None) -> int:
    # Electron 的 JSONL 管道固定收发 UTF-8，与 Windows 本地代码页无关。
    for stream in (sys.stdin, sys.stdout):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="say-pilot 跨平台桌面 UI 桥接进程")
    parser.add_argument("--interval", type=float, default=0.2, help="状态轮询间隔秒数")
    args = parser.parse_args(argv)
    return VoiceUiBridge(interval=args.interval).run()


if __name__ == "__main__":
    raise SystemExit(main())
