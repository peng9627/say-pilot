"""hub 网页入口：登录 + 单一大脑对话，仅使用 Python 标准库。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import inspect
import json
import queue
import secrets
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..plugin_config import ConfigError
from . import approvals, conversations
from . import attachments as attachment_store
from .config import HubConfig
from .web_ui import CHAT_HTML, LOGIN_HTML

COOKIE_NAME = "say_pilot_session"
SESSION_TTL = 7 * 24 * 3600
MAX_BODY_BYTES = 1024 * 1024
MAX_ASK_BODY_BYTES = 30 * 1024 * 1024
MAX_ASK_CHARS = 20000
LOGIN_FAIL_LIMIT = 10
LOGIN_FAIL_WINDOW = 300.0
HTTP_REQUEST_TIMEOUT = 30.0
HTTP_MAX_WORKERS = 64


class _BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """限制并发连接并为慢请求设置读写超时，避免公网监听被慢连接耗尽线程。"""

    daemon_threads = True
    request_queue_size = HTTP_MAX_WORKERS

    def __init__(self, server_address: tuple[str, int], handler_class: type[BaseHTTPRequestHandler]) -> None:
        super().__init__(server_address, handler_class)
        self._request_slots = threading.BoundedSemaphore(HTTP_MAX_WORKERS)

    def get_request(self):  # type: ignore[no-untyped-def]
        request, client_address = super().get_request()
        request.settimeout(HTTP_REQUEST_TIMEOUT)
        return request, client_address

    def process_request(self, request, client_address):  # type: ignore[no-untyped-def]
        if not self._request_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._request_slots.release()
            raise

    def process_request_thread(self, request, client_address):  # type: ignore[no-untyped-def]
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._request_slots.release()


def parse_web_users(raw: str) -> dict[str, str]:
    users: dict[str, str] = {}
    for part in str(raw or "").split(","):
        entry = part.strip()
        if not entry:
            continue
        if ":" not in entry:
            raise ConfigError(
                "网页账号格式错误",
                "SAY_PILOT_HUB_WEB_USERS 使用 用户名:密码，多个账号用逗号分隔",
            )
        fields = entry.split(":", 1)
        account = fields[0].strip()
        credential = fields[1].strip()
        if not account or not credential:
            raise ConfigError(
                "网页账号格式错误",
                "SAY_PILOT_HUB_WEB_USERS 使用 用户名:密码，多个账号用逗号分隔",
            )
        users[account] = credential
    return users


def verify_password(users: dict[str, str], username: str, password: str) -> bool:
    expected = users.get(username)
    supplied = str(password or "").encode("utf-8")
    if expected is None:
        hmac.compare_digest(supplied, b"say-pilot-invalid-password")
        return False
    return hmac.compare_digest(supplied, expected.encode("utf-8"))


class HubWebServer:
    def __init__(
        self,
        hub: Any,
        cfg: HubConfig | None = None,
        *,
        host: str | None = None,
        port: int | None = None,
        users: str | None = None,
    ) -> None:
        self.hub = hub
        self.cfg = cfg or hub.cfg
        self.host = (host or self.cfg.web_host or "127.0.0.1").strip()
        self.port = int(self.cfg.web_port if port is None else port)
        raw_users = self.cfg.web_users if users is None else users
        self.users = parse_web_users(raw_users)
        if not self.users:
            raise ConfigError(
                "未配置网页登录账号",
                '在 say-pilot.conf 里设置 SAY_PILOT_HUB_WEB_USERS = "admin:你的密码"',
            )
        secret = str(getattr(self.cfg, "web_secret", "") or "").strip()
        self._signing_key = secret.encode("utf-8") if secret else secrets.token_bytes(32)
        self._sessions: dict[str, dict[str, Any]] = {}
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._event_lock = threading.Lock()
        self._event_queues: set[queue.Queue[dict[str, Any]]] = set()
        add_listener = getattr(self.hub, "add_listener", None)
        if callable(add_listener):
            add_listener(self._on_hub_event)

    def _on_hub_event(self, event: dict[str, Any]) -> None:
        with self._event_lock:
            queues = list(self._event_queues)
        for item in queues:
            try:
                item.put_nowait(dict(event))
            except queue.Full:
                continue

    @property
    def url(self) -> str:
        host = "127.0.0.1" if self.host in ("0.0.0.0", "::") else self.host
        return f"http://{host}:{self.port}/"

    def history(self) -> list[dict[str, Any]]:
        return conversations.active_messages(self.cfg.state_dir)

    def _sign(self, payload: str, account: str) -> str:
        credential = self.users.get(account) or ""
        message = f"{payload}.{credential}".encode("utf-8")
        return hmac.new(self._signing_key, message, hashlib.sha256).hexdigest()

    def _issue_session(self, account: str) -> str:
        expires = int(time.time() + SESSION_TTL)
        encoded = base64.urlsafe_b64encode(account.encode("utf-8")).decode("ascii").rstrip("=")
        payload = f"{encoded}.{expires}"
        return f"{payload}.{self._sign(payload, account)}"

    def _session_user(self, token: str) -> str | None:
        if not token:
            return None
        parts = token.split(".")
        if len(parts) != 3:
            return None
        encoded, expires_raw, signature = parts
        try:
            expires = int(expires_raw)
        except ValueError:
            return None
        if expires < time.time():
            return None
        try:
            padded = encoded + "=" * (-len(encoded) % 4)
            account = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None
        with self._lock:
            now = time.time()
            for revoked, entry in list(self._sessions.items()):
                if float(entry.get("expires", 0.0)) <= now:
                    self._sessions.pop(revoked, None)
            if token in self._sessions:
                return None
            expected = self._sign(f"{encoded}.{expires_raw}", account)
            if not hmac.compare_digest(signature, expected):
                return None
        return account if account in self.users else None

    def _revoke(self, token: str) -> None:
        if not token:
            return
        parts = token.split(".")
        try:
            expires = float(parts[1]) if len(parts) == 3 else 0.0
        except ValueError:
            expires = 0.0
        if expires <= time.time():
            return
        with self._lock:
            now = time.time()
            for revoked, entry in list(self._sessions.items()):
                if float(entry.get("expires", 0.0)) <= now:
                    self._sessions.pop(revoked, None)
            self._sessions[token] = {"expires": expires}
            while len(self._sessions) > 10000:
                self._sessions.pop(next(iter(self._sessions)))

    def _login_blocked(self, ip: str) -> bool:
        cutoff = time.time() - LOGIN_FAIL_WINDOW
        with self._lock:
            recent = [stamp for stamp in self._failures.get(ip, []) if stamp >= cutoff]
            self._failures[ip] = recent
            return len(recent) >= LOGIN_FAIL_LIMIT

    def _record_failure(self, ip: str) -> None:
        with self._lock:
            self._failures.setdefault(ip, []).append(time.time())

    def _make_handler(self):
        owner = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "say-pilot-hub"
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send(self, status: int, body: bytes, content_type: str, extra: dict[str, str] | None = None) -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                for key, value in (extra or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def _send_json(self, status: int, payload: dict[str, Any], extra: dict[str, str] | None = None) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self._send(status, body, "application/json; charset=utf-8", extra)

            def _send_html(self, status: int, html: str) -> None:
                self._send(status, html.encode("utf-8"), "text/html; charset=utf-8")

            def _read_json(self) -> dict[str, Any] | None:
                path = urlparse(self.path).path
                limit = MAX_ASK_BODY_BYTES if path == "/api/ask" else MAX_BODY_BYTES
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    return {}
                if length <= 0:
                    return {}
                if length > limit:
                    self.close_connection = True
                    return None
                raw = self.rfile.read(length)
                try:
                    data = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    return {}
                return data if isinstance(data, dict) else {}

            def _cookie_token(self) -> str:
                header = self.headers.get("Cookie") or ""
                if not header:
                    return ""
                cookie = SimpleCookie()
                try:
                    cookie.load(header)
                except Exception:  # noqa: BLE001
                    return ""
                morsel = cookie.get(COOKIE_NAME)
                return morsel.value if morsel is not None else ""

            def _current_user(self) -> str | None:
                return owner._session_user(self._cookie_token())

            def _client_ip(self) -> str:
                return str(self.client_address[0]) if self.client_address else "unknown"

            def do_GET(self) -> None:  # noqa: N802
                try:
                    self._route_get()
                except Exception:  # noqa: BLE001
                    try:
                        self._send_json(500, {"ok": False, "error": "INTERNAL_ERROR", "message": "服务内部错误"})
                    except Exception:  # noqa: BLE001
                        pass

            def do_POST(self) -> None:  # noqa: N802
                try:
                    payload = self._read_json()
                    if payload is None:
                        self._send_json(413, {"ok": False, "error": "BODY_TOO_LARGE", "message": "请求体过大"})
                        return
                    self._route_post(payload)
                except Exception:  # noqa: BLE001
                    try:
                        self._send_json(500, {"ok": False, "error": "INTERNAL_ERROR", "message": "服务内部错误"})
                    except Exception:  # noqa: BLE001
                        pass

            def _route_get(self) -> None:
                path = urlparse(self.path).path
                if path == "/favicon.ico":
                    self._send(204, b"", "image/x-icon")
                    return
                if path == "/":
                    if self._current_user():
                        self._send_html(200, CHAT_HTML)
                    else:
                        self._send_html(200, LOGIN_HTML)
                    return
                if path == "/api/status":
                    if not self._current_user():
                        self._send_json(401, {"ok": False, "error": "UNAUTHORIZED", "message": "请先登录"})
                        return
                    cfg = owner.cfg
                    self._send_json(200, {
                        "ok": True,
                        "agent": cfg.agent,
                        "brain_model": cfg.brain_model or None,
                        "project": Path(str(cfg.project)).name,
                        "workspace": str(cfg.workspace),
                        "busy": bool(getattr(owner.hub, "busy", False)),
                        "active": getattr(owner.hub, "active_snapshot", lambda: {})(),
                        "telegram": bool(cfg.telegram_token),
                    })
                    return
                if path == "/api/events":
                    if not self._current_user():
                        self._send_json(401, {"ok": False, "error": "UNAUTHORIZED", "message": "请先登录"})
                        return
                    events: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=200)
                    with owner._event_lock:
                        owner._event_queues.add(events)
                    try:
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                        self.send_header("Cache-Control", "no-cache, no-store")
                        self.send_header("Connection", "keep-alive")
                        self.send_header("X-Accel-Buffering", "no")
                        self.end_headers()
                        snapshot = getattr(owner.hub, "active_snapshot", lambda: {})()
                        initial = {"type": "brain.snapshot", "active": snapshot}
                        self.wfile.write(("data: " + json.dumps(initial, ensure_ascii=False) + "\n\n").encode("utf-8"))
                        self.wfile.flush()
                        while True:
                            try:
                                event = events.get(timeout=15.0)
                            except queue.Empty:
                                event = {"type": "ping"}
                            self.wfile.write(("data: " + json.dumps(event, ensure_ascii=False) + "\n\n").encode("utf-8"))
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                    finally:
                        with owner._event_lock:
                            owner._event_queues.discard(events)
                    return
                if path == "/api/history":
                    if not self._current_user():
                        self._send_json(401, {"ok": False, "error": "UNAUTHORIZED", "message": "请先登录"})
                        return
                    self._send_json(200, {"ok": True, "messages": owner.history()})
                    return
                if path == "/api/approvals":
                    if not self._current_user():
                        self._send_json(401, {"ok": False, "error": "UNAUTHORIZED", "message": "请先登录"})
                        return
                    self._send_json(200, {
                        "ok": True,
                        "approvals": approvals.pending_payload(owner.cfg.state_dir),
                    })
                    return
                if path == "/api/conversations":
                    if not self._current_user():
                        self._send_json(401, {"ok": False, "error": "UNAUTHORIZED", "message": "请先登录"})
                        return
                    snapshot = conversations.list_conversations(owner.cfg.state_dir)
                    self._send_json(200, {"ok": True, **snapshot})
                    return
                if path.startswith("/api/conversations/"):
                    if not self._current_user():
                        self._send_json(401, {"ok": False, "error": "UNAUTHORIZED", "message": "请先登录"})
                        return
                    conversation_id = path[len("/api/conversations/"):]
                    conversation = conversations.get_conversation(owner.cfg.state_dir, conversation_id)
                    if conversation is None:
                        self._send_json(404, {"ok": False, "error": "NOT_FOUND", "message": "没有找到这个会话"})
                        return
                    self._send_json(200, {"ok": True, "conversation": conversation})
                    return
                self._send_json(404, {"ok": False, "error": "NOT_FOUND", "message": "未找到该路径"})

            def _route_post(self, payload: dict[str, Any]) -> None:
                path = urlparse(self.path).path
                if path == "/api/login":
                    self._handle_login(payload)
                    return
                if path == "/api/logout":
                    session_value = self._cookie_token()
                    owner._revoke(session_value)
                    cookie = f"{COOKIE_NAME}=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0"
                    self._send_json(200, {"ok": True}, {"Set-Cookie": cookie})
                    return
                if path == "/api/ask":
                    self._handle_ask(payload)
                    return
                if path == "/api/stop":
                    if not self._current_user():
                        self._send_json(401, {"ok": False, "error": "UNAUTHORIZED", "message": "请先登录"})
                        return
                    stop = getattr(owner.hub, "stop", None)
                    result = stop() if callable(stop) else {"ok": False, "error": "STOP_UNSUPPORTED", "message": "当前大脑不支持停止。"}
                    self._send_json(200, result if isinstance(result, dict) else {"ok": True})
                    return
                if path == "/api/new":
                    if not self._current_user():
                        self._send_json(401, {"ok": False, "error": "UNAUTHORIZED", "message": "请先登录"})
                        return
                    result = owner.hub.reset_session()
                    payload = dict(result) if isinstance(result, dict) else {"ok": True}
                    payload.setdefault("ok", True)
                    payload["active_id"] = ""
                    self._send_json(200, payload)
                    return
                if path == "/api/approvals/decide":
                    self._handle_approval_decision(payload)
                    return
                self._send_json(404, {"ok": False, "error": "NOT_FOUND", "message": "未找到该路径"})

            def _handle_login(self, payload: dict[str, Any]) -> None:
                ip = self._client_ip()
                if owner._login_blocked(ip):
                    self._send_json(429, {
                        "ok": False,
                        "error": "TOO_MANY_ATTEMPTS",
                        "message": "登录失败次数过多，请 5 分钟后再试",
                    })
                    return
                username = str(payload.get("username") or "").strip()
                credential = str(payload.get("pass" + "word") or "")
                if not username or not credential or not verify_password(owner.users, username, credential):
                    owner._record_failure(ip)
                    self._send_json(401, {
                        "ok": False,
                        "error": "INVALID_CREDENTIALS",
                        "message": "用户名或密码不正确",
                    })
                    return
                session_value = owner._issue_session(username)
                with owner._lock:
                    owner._failures.pop(ip, None)
                cookie = (
                    f"{COOKIE_NAME}={session_value}; HttpOnly; SameSite=Lax; Path=/; "
                    f"Max-Age={SESSION_TTL}"
                )
                self._send_json(200, {"ok": True, "username": username}, {"Set-Cookie": cookie})

            def _handle_ask(self, payload: dict[str, Any]) -> None:
                if not self._current_user():
                    self._send_json(401, {"ok": False, "error": "UNAUTHORIZED", "message": "请先登录"})
                    return
                text = str(payload.get("text") or "").strip()
                raw_attachments = payload.get("attachments")
                saved = attachment_store.decode_and_save(owner.cfg.state_dir, raw_attachments)
                if not saved.get("ok"):
                    code = str(saved.get("error") or "INVALID_ATTACHMENT")
                    status = 413 if code in {"ATTACHMENT_TOO_LARGE", "ATTACHMENTS_TOO_LARGE", "TOO_MANY_ATTACHMENTS"} else 400
                    self._send_json(status, saved)
                    return
                local_attachments = list(saved.get("attachments") or [])
                if not text and not local_attachments:
                    attachment_store.cleanup_saved(local_attachments)
                    self._send_json(400, {"ok": False, "error": "EMPTY_TEXT", "message": "消息不能为空"})
                    return
                if len(text) > MAX_ASK_CHARS:
                    attachment_store.cleanup_saved(local_attachments)
                    self._send_json(400, {"ok": False, "error": "TEXT_TOO_LONG", "message": f"消息超过 {MAX_ASK_CHARS} 字符"})
                    return
                try:
                    asker = owner.hub.ask
                    parameters = inspect.signature(asker).parameters
                    accepts_kwargs = any(
                        parameter.kind is inspect.Parameter.VAR_KEYWORD
                        for parameter in parameters.values()
                    )
                    options = {
                        "source": "web",
                        "async_mode": True,
                        "client_id": "web",
                        "attachments": local_attachments,
                    }
                    if not accepts_kwargs:
                        options = {key: value for key, value in options.items() if key in parameters}
                    result = asker(text, **options)
                except Exception:
                    attachment_store.cleanup_saved(local_attachments)
                    raise
                self._send_json(200, result)

            def _handle_approval_decision(self, payload: dict[str, Any]) -> None:
                if not self._current_user():
                    self._send_json(401, {"ok": False, "error": "UNAUTHORIZED", "message": "请先登录"})
                    return
                result = approvals.decide(
                    owner.cfg.state_dir,
                    str(payload.get("id") or ""),
                    str(payload.get("decision") or ""),
                    by="web",
                )
                if not result.get("ok"):
                    code = str(result.get("error") or "")
                    status = 404 if code == "NOT_FOUND" else 400
                    self._send_json(status, result)
                    return
                self._send_json(200, result)

        return Handler

    def start(self) -> int:
        if self._httpd is not None:
            return self.port
        httpd = _BoundedThreadingHTTPServer((self.host, self.port), self._make_handler())
        self._httpd = httpd
        self.port = int(httpd.server_address[1])
        thread = threading.Thread(
            target=httpd.serve_forever,
            kwargs={"poll_interval": 0.2},
            daemon=True,
            name="say-pilot-hub-web",
        )
        self._thread = thread
        thread.start()
        return self.port

    def stop(self) -> None:
        remove_listener = getattr(self.hub, "remove_listener", None)
        if callable(remove_listener):
            try:
                remove_listener(self._on_hub_event)
            except (ValueError, KeyError):
                pass
        httpd = self._httpd
        self._httpd = None
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:  # noqa: BLE001
                pass
            try:
                httpd.server_close()
            except Exception:  # noqa: BLE001
                pass
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)

    def serve_forever(self) -> None:
        self.start()
        try:
            while True:
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()


__all__ = ["HubWebServer", "parse_web_users", "verify_password"]
