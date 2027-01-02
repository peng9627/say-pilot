"""hub 的 Telegram 入口：白名单私聊 + 长轮询，把消息交给大脑处理。"""

from __future__ import annotations

import inspect
import json
import queue
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from ..plugin_config import ConfigError
from . import approvals, tasks
from .config import HubConfig

MAX_MESSAGE_CHARS = 3900
POLL_TIMEOUT_SECONDS = 25
BACKOFF_START = 3.0
BACKOFF_MAX = 60.0

HELP_TEXT = (
    "我是 say-pilot hub 的大脑入口，直接发消息告诉我要做什么即可。\n\n"
    "/status 查看大脑与任务状态\n"
    "/stop 停止当前大脑轮次\n"
    "/new 开启新对话\n"
    "/help 查看本说明"
)


class TelegramError(RuntimeError):
    def __init__(self, message: str, *, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


def parse_allowed_users(raw: str) -> set[int]:
    ids: set[int] = set()
    for part in re.split(r"[,\s]+", str(raw or "").strip()):
        if not part:
            continue
        try:
            value = int(part)
        except ValueError as exc:
            raise ConfigError(
                "Telegram 白名单格式错误",
                "SAY_PILOT_HUB_TELEGRAM_ALLOWED_USERS 使用数字用户 id，多个用逗号分隔",
            ) from exc
        if value <= 0:
            raise ConfigError(
                "Telegram 白名单格式错误",
                "SAY_PILOT_HUB_TELEGRAM_ALLOWED_USERS 使用正整数用户 id",
            )
        ids.add(value)
    return ids


def split_message(text: str, limit: int = MAX_MESSAGE_CHARS) -> list[str]:
    content = str(text or "").strip()
    if not content:
        return []
    chunks: list[str] = []
    while len(content) > limit:
        cut = content.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(content[:cut].rstrip())
        content = content[cut:].lstrip()
    if content:
        chunks.append(content)
    return chunks


class TelegramBot:
    def __init__(
        self,
        hub: Any,
        cfg: HubConfig | None = None,
        *,
        allowed_users: str | None = None,
        proxy: str | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> None:
        self.hub = hub
        self.cfg = cfg or hub.cfg
        credential = str(getattr(self.cfg, "telegram_token", "") or "").strip()
        if not credential:
            raise ConfigError(
                "未配置 Telegram bot",
                '在 say-pilot.conf 里设置 SAY_PILOT_HUB_TELEGRAM_TOKEN = "你的 bot token"',
            )
        self._credential = credential
        raw_allowed = (
            self.cfg.telegram_allowed_users if allowed_users is None else allowed_users
        )
        self.allowed = parse_allowed_users(raw_allowed)
        if not self.allowed:
            raise ConfigError(
                "未配置 Telegram 白名单",
                '在 say-pilot.conf 里设置 SAY_PILOT_HUB_TELEGRAM_ALLOWED_USERS = "你的数字用户 id"',
            )
        proxy_value = str(
            self.cfg.telegram_proxy if proxy is None else proxy
        ).strip()
        handlers = []
        if proxy_value:
            handlers.append(urllib.request.ProxyHandler({"http": proxy_value, "https": proxy_value}))
        self._opener = urllib.request.build_opener(*handlers)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._offset = 0
        self.last_error = ""
        self.on_error = on_error
        self._dispatch_queue: queue.Queue[tuple[int, str] | None] = queue.Queue()
        self._worker: threading.Thread | None = None
        self._event_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._event_worker: threading.Thread | None = None
        self._published_approvals: set[str] = set()
        self._turn_lock = threading.Lock()
        self._turn_messages: dict[str, dict[int, dict[str, Any]]] = {}

    def _call(self, method: str, payload: dict[str, Any], timeout: float = 30.0) -> Any:
        data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{self._credential}/{method}",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self._opener.open(request, timeout=timeout) as response:
                body = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            description = ""
            try:
                error_body = exc.read().decode("utf-8", errors="replace")
                description = str(json.loads(error_body).get("description") or "")
            except Exception:  # noqa: BLE001
                description = ""
            suffix = f"：{description}" if description else ""
            raise TelegramError(
                f"Telegram API {method} 返回 {exc.code}{suffix}", status=int(exc.code)
            ) from None
        except (urllib.error.URLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise TelegramError(
                f"Telegram API {method} 网络错误：{type(reason).__name__}"
            ) from None
        try:
            parsed = json.loads(body)
        except ValueError:
            raise TelegramError(f"Telegram API {method} 返回无法解析的数据") from None
        if not isinstance(parsed, dict) or not parsed.get("ok"):
            description = str(parsed.get("description") or "") if isinstance(parsed, dict) else ""
            code = int(parsed.get("error_code") or 0) if isinstance(parsed, dict) else 0
            suffix = f"：{description}" if description else ""
            raise TelegramError(f"Telegram API {method} 失败{suffix}", status=code)
        return parsed.get("result")

    def get_updates(self, timeout: int = POLL_TIMEOUT_SECONDS) -> list[dict[str, Any]]:
        result = self._call(
            "getUpdates",
            {
                "offset": self._offset,
                "timeout": int(timeout),
                "allowed_updates": ["message", "callback_query"],
            },
            timeout=float(timeout) + 15.0,
        )
        if not isinstance(result, list):
            return []
        return [item for item in result if isinstance(item, dict)]

    def send_message(self, chat_id: int, text: str) -> int | None:
        first_message_id: int | None = None
        for chunk in split_message(text):
            result = self._call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": chunk,
                    "disable_web_page_preview": True,
                },
                timeout=20.0,
            )
            if first_message_id is None and isinstance(result, dict):
                try:
                    first_message_id = int(result.get("message_id") or 0) or None
                except (TypeError, ValueError):
                    first_message_id = None
        return first_message_id

    def edit_message(self, chat_id: int, message_id: int, text: str) -> bool:
        value = str(text or "").strip()
        if not value or not message_id:
            return False
        try:
            self._call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": message_id,
                    "text": value[:MAX_MESSAGE_CHARS],
                    "disable_web_page_preview": True,
                },
                timeout=15.0,
            )
            return True
        except TelegramError:
            return False

    def _on_hub_event(self, event: dict[str, Any]) -> None:
        if self._stop.is_set():
            return
        try:
            self._event_queue.put_nowait(dict(event))
        except queue.Full:
            return

    def _event_loop(self) -> None:
        while True:
            event = self._event_queue.get()
            if event is None:
                return
            try:
                self._handle_brain_event(event)
            except Exception as exc:  # noqa: BLE001 - 事件线程不能退出
                self._emit_error(f"{type(exc).__name__}: {exc}")

    def _handle_brain_event(self, event: dict[str, Any]) -> None:
        kind = str(event.get("type") or "")
        if kind not in {
            "brain.turn.started", "brain.turn.queued", "brain.steer",
            "brain.text.delta", "brain.turn.completed", "brain.stopped",
        }:
            return
        turn_id = str(event.get("turn_id") or "")
        with self._turn_lock:
            if kind == "brain.turn.completed":
                recipients = self._turn_messages.pop(turn_id, {})
            else:
                recipients = self._turn_messages.get(turn_id, {}).copy()
        # 网络请求不占用注册锁，同一轮插话的多个聊天各自更新自己的消息。
        for state in recipients.values():
            try:
                self._deliver_event(state, kind, event)
            except TelegramError as exc:
                self._emit_error(str(exc))

    def _deliver_event(self, state: dict[str, Any], kind: str, event: dict[str, Any]) -> None:
        if kind in {"brain.turn.started", "brain.turn.queued", "brain.steer"}:
            if not state.get("message_id"):
                placeholder = "⏳ 已排队…" if kind == "brain.turn.queued" else "⏳ 大脑思考中…"
                state["message_id"] = self.send_message(state["chat_id"], placeholder)
            return
        if kind == "brain.text.delta":
            state["text"] = str(state.get("text") or "") + str(event.get("text") or "")
            self._edit_stream(state, final=False)
            return
        if kind == "brain.stopped":
            state["stopped"] = True
            self._edit_stream(state, final=False, prefix="已停止当前大脑轮次。")
            return
        answer = str(event.get("answer") or state.get("text") or "").strip()
        if event.get("ok"):
            state["text"] = answer or "（大脑没有返回文字）"
        else:
            message = str(event.get("error") or "处理失败").strip()
            state["text"] = "已停止当前大脑轮次。" if message == "已停止当前大脑轮次" else f"处理失败：{message}"
        self._edit_stream(state, final=True)

    def _edit_stream(self, state: dict[str, Any], *, final: bool, prefix: str = "") -> None:
        message_id = int(state.get("message_id") or 0)
        now = time.monotonic()
        if not final and now - float(state.get("last_edit") or 0.0) < 0.45:
            return
        text = str(state.get("text") or "").strip()
        if prefix:
            text = prefix + ("\n\n" + text if text else "")
        if not text:
            text = "⏳ 大脑思考中…"
        chat_id = int(state["chat_id"])
        if not message_id:
            if final:
                self.send_message(chat_id, text)
            return
        chunks = split_message(text) if final else [text[:MAX_MESSAGE_CHARS]]
        if chunks[0] != state.get("last_text"):
            if not self.edit_message(chat_id, message_id, chunks[0]):
                if final:
                    self.send_message(chat_id, text)
                return
            state["last_text"] = chunks[0]
            state["last_edit"] = now
        for chunk in chunks[1:]:
            self.send_message(chat_id, chunk)

    def send_typing(self, chat_id: int) -> None:
        try:
            self._call(
                "sendChatAction",
                {"chat_id": chat_id, "action": "typing"},
                timeout=10.0,
            )
        except TelegramError:
            pass

    def _status_text(self) -> str:
        cfg = self.hub.cfg
        snapshot = tasks.list_tasks(cfg, include_finished=False, limit=20)
        active = int(snapshot.get("active") or 0)
        busy = bool(getattr(self.hub, "busy", False))
        lines = [
            f"大脑：{cfg.agent}",
            f"项目：{Path(str(cfg.project)).name}",
            f"状态：{'思考中' if busy else '空闲'}",
            f"运行中任务：{active}/{cfg.max_concurrent}",
        ]
        for task in snapshot.get("tasks") or []:
            label = task.get("name") or task.get("project_name") or ""
            lines.append(
                f"- {task.get('id')} {task.get('agent')} {task.get('status')} {label}".rstrip()
            )
        return "\n".join(lines)

    def _dispatch(self, chat_id: int, text: str) -> None:
        head = text.split(maxsplit=1)[0].split("@")[0].lower()
        if head in ("/start", "/help"):
            self.send_message(chat_id, HELP_TEXT)
            return
        if head == "/status":
            self.send_message(chat_id, self._status_text())
            return
        if head == "/stop":
            stop = getattr(self.hub, "stop", None)
            result = stop() if callable(stop) else {"ok": False, "message": "当前大脑不支持停止。"}
            if isinstance(result, dict) and result.get("stopped"):
                self.send_message(chat_id, "已停止当前大脑轮次。worker 仍会由大脑工具自行管理。")
            else:
                self.send_message(chat_id, str((result or {}).get("message") or "当前没有运行中的大脑轮次。"))
            return
        if head == "/new":
            self.hub.reset_session()
            project = Path(str(self.cfg.project)).name
            self.send_message(chat_id, f"已开启新对话（大脑 {self.cfg.agent} · 项目 {project}）。")
            return
        if head.startswith("/"):
            self.send_message(chat_id, "未知命令。\n\n" + HELP_TEXT)
            return
        self.send_typing(chat_id)
        if self._stop.is_set():
            return
        ask = self.hub.ask
        parameters = inspect.signature(ask).parameters
        options = {"source": "telegram", "async_mode": True, "client_id": f"telegram:{chat_id}"}
        if not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
            options = {key: value for key, value in options.items() if key in parameters}
        # ask 返回前事件可能已经入队。让事件线程在注册完成后再查找收件人。
        with self._turn_lock:
            result = ask(text, **options)
            if not isinstance(result, dict):
                result = {"ok": False, "error": "BRAIN_FAILED", "message": "大脑返回格式错误"}
            turn_id = str(result.get("turn_id") or "")
            if turn_id and (result.get("running") or result.get("queued")):
                recipients = self._turn_messages.setdefault(turn_id, {})
                recipients.setdefault(chat_id, {"chat_id": chat_id})
                return
        if result.get("ok"):
            answer = str(result.get("answer") or "").strip() or "（大脑没有返回文字）"
            self.send_message(chat_id, answer)
            return
        message = str(result.get("message") or result.get("error") or "处理失败")
        self.send_message(chat_id, f"处理失败：{message}")

    def _approval_text(self, item: dict[str, Any]) -> str:
        title = str(item.get("title") or item.get("kind") or "需要审批")
        if str(item.get("source") or "") == "task" or item.get("task_id"):
            task_name = str(item.get("task_name") or item.get("task_id") or "")
            source = "任务" + ("：" + task_name if task_name else "")
        else:
            source = "大脑"
        lines = ["需要审批 · " + title]
        agent = str(item.get("agent") or "")
        lines.append("来源：" + source + ("（" + agent + "）" if agent else ""))
        if item.get("project"):
            lines.append("项目：" + str(item.get("project")))
        if item.get("summary"):
            lines.append(str(item.get("summary"))[:800])
        if item.get("reason"):
            lines.append("原因：" + str(item.get("reason"))[:300])
        return "\n".join(lines)

    def publish_pending_approvals(self) -> int:
        state_dir = getattr(self.cfg, "state_dir", "")
        if not state_dir:
            return 0
        pending = approvals.pending_payload(state_dir)
        pending_ids = {str(item.get("id") or "") for item in pending}
        self._published_approvals &= pending_ids
        sent = 0
        for item in pending:
            approval_id = str(item.get("id") or "")
            if not approval_id or approval_id in self._published_approvals:
                continue
            markup = {
                "inline_keyboard": [[
                    {"text": "允许", "callback_data": f"apv:{approval_id}:accept"},
                    {"text": "拒绝", "callback_data": f"apv:{approval_id}:decline"},
                ]]
            }
            for user_id in sorted(self.allowed):
                self._call(
                    "sendMessage",
                    {
                        "chat_id": user_id,
                        "text": self._approval_text(item),
                        "disable_web_page_preview": True,
                        "reply_markup": markup,
                    },
                    timeout=20.0,
                )
            self._published_approvals.add(approval_id)
            sent += 1
        return sent

    def _answer_callback(self, callback_id: str, text: str) -> None:
        if not callback_id:
            return
        try:
            self._call(
                "answerCallbackQuery",
                {"callback_query_id": callback_id, "text": text[:200]},
                timeout=10.0,
            )
        except TelegramError:
            pass

    def _handle_callback(self, query: dict[str, Any]) -> bool:
        sender = query.get("from")
        if not isinstance(sender, dict):
            return False
        try:
            user_id = int(sender.get("id") or 0)
        except (TypeError, ValueError):
            return False
        if user_id not in self.allowed:
            return False
        data = str(query.get("data") or "").strip()
        match = re.match(r"^apv:([A-Za-z0-9_-]{1,48}):(accept|decline)$", data)
        callback_id = str(query.get("id") or "")
        if not match:
            self._answer_callback(callback_id, "无效的审批操作")
            return False
        approval_id = match.group(1)
        decision = match.group(2)
        result = approvals.decide(self.cfg.state_dir, approval_id, decision, by="telegram")
        ok = bool(result.get("ok"))
        label = "已允许" if decision == "accept" else "已拒绝"
        if ok and result.get("duplicate"):
            actual = str(result.get("decision") or "")
            label = "已允许" if actual == "accept" else "已拒绝"
            text = f"已由 {result.get('by') or '其他入口'} 处理：{label}"
        elif ok:
            text = label
        else:
            text = str(result.get("message") or "审批不存在或已结束")
        self._answer_callback(callback_id, text)
        message = query.get("message")
        if isinstance(message, dict):
            chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
            try:
                chat_id = int(chat.get("id") or 0)
                message_id = int(message.get("message_id") or 0)
            except (TypeError, ValueError):
                chat_id = message_id = 0
            original = str(message.get("text") or "").strip()
            if chat_id and message_id:
                suffix = label if ok else text
                try:
                    self._call(
                        "editMessageText",
                        {
                            "chat_id": chat_id,
                            "message_id": message_id,
                            "text": (original + "\n\n" + suffix).strip()[:3900],
                            "reply_markup": {"inline_keyboard": []},
                        },
                        timeout=10.0,
                    )
                except TelegramError:
                    pass
        return True

    def handle_update(self, update: dict[str, Any], *, background: bool = False) -> bool:
        if not isinstance(update, dict):
            return False
        try:
            update_id = int(update.get("update_id") or 0)
        except (TypeError, ValueError):
            update_id = 0
        if update_id >= self._offset:
            self._offset = update_id + 1
        query = update.get("callback_query")
        if isinstance(query, dict):
            return self._handle_callback(query)
        message = update.get("message")
        if not isinstance(message, dict):
            return False
        chat = message.get("chat")
        sender = message.get("from")
        if not isinstance(chat, dict) or not isinstance(sender, dict):
            return False
        if str(chat.get("type") or "") != "private":
            return False
        try:
            user_id = int(sender.get("id") or 0)
            chat_id = int(chat.get("id") or 0)
        except (TypeError, ValueError):
            return False
        if user_id not in self.allowed or chat_id == 0:
            return False
        text = str(message.get("text") or "").strip()
        if not text:
            return False
        if background and self._worker is not None and self._worker.is_alive():
            self._dispatch_queue.put((chat_id, text))
        else:
            self._dispatch(chat_id, text)
        return True

    def poll_once(self, timeout: int = POLL_TIMEOUT_SECONDS) -> int:
        handled = 0
        for update in self.get_updates(timeout=timeout):
            # 切换项目时，旧实例阻塞中的长轮询可能在新实例启动后才返回。
            if self._stop.is_set():
                return handled
            if self.handle_update(update, background=True):
                handled += 1
        if not self._stop.is_set():
            self.publish_pending_approvals()
        return handled

    def _work_loop(self) -> None:
        while True:
            item = self._dispatch_queue.get()
            if item is None:
                return
            if self._stop.is_set():
                continue
            chat_id, text = item
            try:
                self._dispatch(chat_id, text)
            except Exception as exc:  # noqa: BLE001 - 工作线程不能退出
                self._emit_error(f"{type(exc).__name__}: {exc}")

    def _emit_error(self, message: str) -> None:
        self.last_error = message
        if self.on_error is not None:
            try:
                self.on_error(message)
            except Exception:  # noqa: BLE001
                pass

    def _run(self) -> None:
        delay = BACKOFF_START
        while not self._stop.is_set():
            try:
                self.poll_once()
                delay = BACKOFF_START
                self.last_error = ""
            except TelegramError as exc:
                self._emit_error(str(exc))
                if exc.status in (401, 403, 409):
                    break
                if self._stop.wait(delay):
                    break
                delay = min(delay * 2, BACKOFF_MAX)
            except Exception as exc:  # noqa: BLE001 - 长轮询线程不能退出
                self._emit_error(f"{type(exc).__name__}: {exc}")
                if self._stop.wait(delay):
                    break
                delay = min(delay * 2, BACKOFF_MAX)

    def start(self) -> bool:
        if self._thread is not None and self._thread.is_alive():
            return False
        self._stop.clear()
        add_listener = getattr(self.hub, "add_listener", None)
        if callable(add_listener):
            add_listener(self._on_hub_event)
        event_worker = threading.Thread(
            target=self._event_loop, daemon=True, name="say-pilot-hub-telegram-events"
        )
        self._event_worker = event_worker
        event_worker.start()
        worker = threading.Thread(
            target=self._work_loop, daemon=True, name="say-pilot-hub-telegram-worker"
        )
        self._worker = worker
        worker.start()
        thread = threading.Thread(
            target=self._run, daemon=True, name="say-pilot-hub-telegram"
        )
        self._thread = thread
        thread.start()
        return True

    def stop(self) -> None:
        if self._stop.is_set():
            return
        self._stop.set()
        remove_listener = getattr(self.hub, "remove_listener", None)
        if callable(remove_listener):
            remove_listener(self._on_hub_event)
        worker = self._worker
        self._worker = None
        if worker is not None and worker.is_alive():
            self._dispatch_queue.put(None)
            worker.join(timeout=1.0)
        event_worker = self._event_worker
        self._event_worker = None
        if event_worker is not None and event_worker.is_alive():
            self._event_queue.put(None)
            event_worker.join(timeout=1.0)

    def wait(self, timeout: float | None = None) -> None:
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)


__all__ = [
    "HELP_TEXT",
    "TelegramBot",
    "TelegramError",
    "parse_allowed_users",
    "split_message",
]
