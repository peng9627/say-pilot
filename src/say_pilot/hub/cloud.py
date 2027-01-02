"""Cloudflare Worker 中心的本机轮询与聊天记录同步。"""

from __future__ import annotations

import hashlib
import inspect
import json
import threading
import time
import urllib.error
import urllib.request
from http.client import HTTPException
from pathlib import Path
from typing import Any

from . import approvals, conversations
from . import attachments as attachment_store
from .config import HubConfig
from .job_receipts import JobReceipts
from .state import brain_state_path, read_json, write_json

OUTBOX_LIMIT = 200
_OUTBOX_LOCK = threading.Lock()
_DELETE_LOCK = threading.Lock()
_PROGRESS_FLUSH_INTERVAL = 2.0
_PROGRESS_TEXT_LIMIT = 20000
_PROGRESS_PENDING_LIMIT = 20000
_MAX_CLOUD_RESPONSE_BYTES = 8 * 1024 * 1024
# 附件响应包含 base64 编码后的文件和少量 JSON 元数据。
_MAX_ATTACHMENT_RESPONSE_BYTES = 4 * ((attachment_store.MAX_ATTACHMENT_BYTES + 2) // 3) + 16 * 1024


class CloudClient:
    def __init__(self, base_url: str, token: str, *, timeout: float = 12.0) -> None:
        self.base_url = str(base_url or "").rstrip("/")
        self.token = str(token or "")
        self.timeout = float(timeout)

    def post(self, path: str, payload: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        if not self.base_url or not self.token:
            return {"ok": False, "error": "CLOUD_NOT_CONFIGURED"}
        limit = _MAX_ATTACHMENT_RESPONSE_BYTES if path == "/agent/attachment" else _MAX_CLOUD_RESPONSE_BYTES
        request = urllib.request.Request(
            self.base_url + path,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json; charset=utf-8",
                "User-Agent": "say-pilot-hub",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout if timeout is None else timeout) as response:
                declared_length = int(response.headers.get("Content-Length") or 0)
                if declared_length > limit:
                    return {"ok": False, "error": "CLOUD_RESPONSE_TOO_LARGE"}
                chunks: list[bytes] = []
                total = 0
                while True:
                    chunk = response.read(min(64 * 1024, limit - total + 1))
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > limit:
                        return {"ok": False, "error": "CLOUD_RESPONSE_TOO_LARGE"}
                    chunks.append(chunk)
                raw = b"".join(chunks).decode("utf-8", errors="replace")
            data = json.loads(raw)
            return data if isinstance(data, dict) else {"ok": False, "error": "CLOUD_BAD_RESPONSE"}
        except (OSError, ValueError, HTTPException, urllib.error.URLError) as exc:
            return {"ok": False, "error": type(exc).__name__, "message": str(exc)}

    def poll(self, status: dict[str, Any]) -> dict[str, Any]:
        return self.post("/agent/poll", {"agent": status})

    def result(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.post("/agent/result", payload, timeout=30.0)

    def stop(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.post("/agent/stop", payload, timeout=15.0)

    def exchange(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.post("/agent/exchange", payload, timeout=10.0)

    def attachment(self, token: str) -> dict[str, Any]:
        return self.post("/agent/attachment", {"token": str(token or "")}, timeout=30.0)

    def import_conversations(
        self,
        items: list[dict[str, Any]],
        *,
        host_id: str = "",
        host_name: str = "",
        active_id: str = "",
    ) -> dict[str, Any]:
        return self.post(
            "/agent/import",
            {
                "conversations": items,
                "host_id": host_id,
                "host_name": host_name,
                "active_id": active_id,
            },
            timeout=30.0,
        )

    def delete_conversation(self, conversation_id: str, *, host_id: str = "") -> dict[str, Any]:
        return self.post(
            "/agent/delete",
            {
                "conversation_id": conversation_id,
                "host_id": host_id,
                "origin": "host",
            },
            timeout=15.0,
        )


def _exchange_id(
    conversation_id: str,
    source: str,
    user_text: str,
    answer: str,
    error: str,
    at: float | None = None,
    attachments: list[dict[str, Any]] | None = None,
) -> str:
    raw = json.dumps(
        [
            conversation_id,
            source,
            user_text,
            answer,
            error,
            round(float(at if at is not None else 0.0), 6),
            attachments or [],
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _outbox_path(cfg: HubConfig) -> Path:
    return Path(cfg.state_dir) / "cloud-outbox.json"


def _read_outbox(cfg: HubConfig) -> list[dict[str, Any]]:
    raw = read_json(_outbox_path(cfg)).get("items")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)][-OUTBOX_LIMIT:]


def _write_outbox(cfg: HubConfig, items: list[dict[str, Any]]) -> None:
    write_json(_outbox_path(cfg), {"version": 1, "items": items[-OUTBOX_LIMIT:]})


def _enqueue_outbox(cfg: HubConfig, payload: dict[str, Any]) -> None:
    exchange_id = str(payload.get("exchange_id") or "")
    if not exchange_id:
        return
    with _OUTBOX_LOCK:
        items = _read_outbox(cfg)
        if any(str(item.get("exchange_id") or "") == exchange_id for item in items):
            return
        items.append(dict(payload))
        _write_outbox(cfg, items)


def _deletes_path(cfg: HubConfig) -> Path:
    return Path(cfg.state_dir) / "cloud-deletes.json"


def _read_pending_deletes(cfg: HubConfig) -> list[str]:
    raw = read_json(_deletes_path(cfg)).get("ids")
    if not isinstance(raw, list):
        return []
    ids: list[str] = []
    for item in raw:
        conversation_id = str(item or "")
        if conversations.valid_conversation_id(conversation_id) and conversation_id not in ids:
            ids.append(conversation_id)
    return ids[-OUTBOX_LIMIT:]


def _write_pending_deletes(cfg: HubConfig, ids: list[str]) -> None:
    write_json(_deletes_path(cfg), {"version": 1, "ids": ids[-OUTBOX_LIMIT:]})


def _remember_delete(cfg: HubConfig, conversation_id: str) -> None:
    if not conversations.valid_conversation_id(conversation_id):
        return
    with _DELETE_LOCK:
        ids = _read_pending_deletes(cfg)
        if conversation_id not in ids:
            ids.append(conversation_id)
        _write_pending_deletes(cfg, ids)


def _forget_deletes(cfg: HubConfig, conversation_ids: list[str]) -> None:
    wanted = set(conversation_ids)
    if not wanted:
        return
    with _DELETE_LOCK:
        remaining = [item for item in _read_pending_deletes(cfg) if item not in wanted]
        _write_pending_deletes(cfg, remaining)


def sync_delete(
    cfg: HubConfig,
    conversation_id: str,
    *,
    host_id: str = "",
) -> dict[str, Any]:
    if not cfg.cloud_url or not cfg.cloud_token:
        return {"ok": False, "error": "CLOUD_NOT_CONFIGURED"}
    if not conversations.valid_conversation_id(conversation_id):
        return {"ok": False, "error": "NOT_FOUND", "message": "没有找到这个会话"}
    client = CloudClient(cfg.cloud_url, cfg.cloud_token)
    try:
        result = client.delete_conversation(conversation_id, host_id=host_id or cfg.host_id)
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "error": type(exc).__name__, "message": str(exc)}
    if result.get("ok") or result.get("error") == "NOT_FOUND":
        _forget_deletes(cfg, [conversation_id])
        if not result.get("ok"):
            return {"ok": True, "already_missing": True}
        return result
    _remember_delete(cfg, conversation_id)
    return result


def sync_delete_background(cfg: HubConfig, conversation_id: str) -> dict[str, Any]:
    """本地删除不等待慢连接，失败的云端删除由 sync_delete 加入重试队列。"""
    result: dict[str, Any] = {}

    def worker() -> None:
        nonlocal result
        try:
            result = sync_delete(cfg, conversation_id, host_id=str(getattr(cfg, "host_id", "") or ""))
        except Exception as exc:  # noqa: BLE001 - 本地记录已删除，单独报告同步失败
            result = {"ok": False, "error": type(exc).__name__, "message": str(exc)}

    thread = threading.Thread(target=worker, name="say-pilot-cloud-delete", daemon=True)
    thread.start()
    thread.join(timeout=0.1)
    if thread.is_alive():
        return {"ok": True, "pending": True, "message": "云端删除将在后台同步"}
    return result or {"ok": False, "error": "CLOUD_DELETE_FAILED"}


def drain_pending_deletes(cfg: HubConfig) -> bool:
    if not (cfg.cloud_url and cfg.cloud_token):
        return False
    pending = _read_pending_deletes(cfg)
    if not pending:
        return False
    client = CloudClient(cfg.cloud_url, cfg.cloud_token)
    delivered: list[str] = []
    for conversation_id in pending:
        try:
            result = client.delete_conversation(conversation_id, host_id=cfg.host_id)
        except Exception:  # noqa: BLE001
            break
        if result.get("ok") or result.get("error") == "NOT_FOUND":
            delivered.append(conversation_id)
            continue
        break
    _forget_deletes(cfg, delivered)
    return bool(delivered)


def sync_exchange(
    cfg: HubConfig,
    conversation_id: str,
    *,
    source: str,
    user_text: str,
    answer: str = "",
    error: str = "",
    user_at: float | None = None,
    answer_at: float | None = None,
    attachments: list[dict[str, Any]] | None = None,
    activities: list[dict[str, Any]] | None = None,
    inputs: list[dict[str, Any]] | None = None,
    turn_id: str = "",
) -> dict[str, Any]:
    if not cfg.cloud_url or not cfg.cloud_token:
        return {"ok": False, "error": "CLOUD_NOT_CONFIGURED"}
    stamp = time.time()
    user_stamp = float(user_at or stamp)
    answer_stamp = float(answer_at or stamp)
    public_attachments = attachment_store.public_metadata(attachments)
    payload = {
        "host_id": cfg.host_id,
        "host_name": cfg.host_name,
        "conversation_id": conversation_id,
        "source": source,
        "user_text": user_text,
        "answer": answer,
        "error": error,
        "exchange_id": _exchange_id(
            conversation_id,
            source,
            user_text,
            answer,
            error,
            user_stamp,
            public_attachments,
        ),
        "at": answer_stamp,
        "user_at": user_stamp,
        "answer_at": answer_stamp,
        "attachments": public_attachments,
        "activities": list(activities or [])[-60:],
        "inputs": list(inputs or []),
        "turn_id": turn_id,
    }
    client = CloudClient(cfg.cloud_url, cfg.cloud_token)
    try:
        result = client.exchange(payload)
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "error": type(exc).__name__, "message": str(exc)}
    if not result.get("ok"):
        _enqueue_outbox(cfg, payload)
    return result


def _format_settings(settings: dict[str, Any]) -> str:
    project = str(settings.get("project") or "")
    return "设置已更新｜大脑：" + str(settings.get("agent") or "codex") + "；模型：" + (
        str(settings.get("brain_model") or "默认")
    ) + "；项目：" + (Path(project).name if project else "未设置") + "；工作区：" + str(
        settings.get("workspace") or ""
    )


class CloudRelay:
    def __init__(self, cfg: HubConfig, hub: Any) -> None:
        self.cfg = cfg
        self.hub = hub
        self.client = CloudClient(cfg.cloud_url, cfg.cloud_token)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._worker: threading.Thread | None = None
        self._workers: dict[str, threading.Thread] = {}
        self._recent_jobs: dict[str, float] = {}
        self._job_order: list[str] = []
        self._receipts = JobReceipts(cfg)
        self._last_receipt_attempt = 0.0
        self._result_condition = threading.Condition()
        self._progress_condition = threading.Condition()
        self._pending_progress: dict[str, dict[str, Any]] = {}
        self._progress_running = False
        self._progress_interval = _PROGRESS_FLUSH_INTERVAL
        self._progress_thread: threading.Thread | None = None
        self._current_job_id = ""
        self._deferred_jobs: list[dict[str, Any]] = []
        self._imported = False
        self._last_import_attempt = 0.0
        self._last_outbox_attempt = 0.0
        self._last_delete_attempt = 0.0
        self._projects_cache: tuple[str, float, list[str]] | None = None

    def _on_hub_event(self, event: dict[str, Any]) -> None:
        event_type = str(event.get("type") or "")
        if event_type not in ("brain.text.delta", "brain.activity", "brain.turn.completed", "brain.stopped"):
            return
        with self._progress_condition:
            if not self._progress_running:
                return
            client_id = str(event.get("client_id") or "")
            turn_id = str(event.get("turn_id") or "")
            if client_id == "web":
                return
            if event_type in ("brain.text.delta", "brain.activity"):
                if not client_id:
                    return
                text = str(event.get("text") or "") if event_type == "brain.text.delta" else ""
                if event_type == "brain.text.delta" and not text:
                    return
                pending = self._pending_progress.get(client_id)
                if pending is None or (
                    turn_id
                    and pending.get("turn_id")
                    and pending.get("turn_id") != turn_id
                ):
                    pending = {
                        "text": "",
                        "activities": [],
                        "turn_id": turn_id,
                        "first_at": time.monotonic(),
                        "truncated": False,
                        "dirty": True,
                    }
                    self._pending_progress[client_id] = pending
                elif turn_id and not pending.get("turn_id"):
                    pending["turn_id"] = turn_id
                if not pending.get("dirty"):
                    pending["first_at"] = time.monotonic()
                    pending["dirty"] = True
                if event_type == "brain.text.delta":
                    room = _PROGRESS_PENDING_LIMIT - len(pending["text"])
                    if room > 0:
                        pending["text"] += text[:room]
                    if len(text) > max(room, 0):
                        pending["truncated"] = True
                else:
                    activity = {
                        "activity_id": str(event.get("activity_id") or event.get("id") or "")[:80],
                        "kind": str(event.get("kind") or "tool")[:24],
                        "title": str(event.get("title") or "处理中")[:120],
                        "summary": str(event.get("summary") or "")[:800],
                        "status": str(event.get("status") or "running")[:16],
                        "detail": event.get("detail") if isinstance(event.get("detail"), dict) else {},
                        "at": float(event.get("at") or time.time()),
                    }
                    activities = list(pending.get("activities") or [])
                    if not activity["activity_id"]:
                        activity["activity_id"] = f"activity-{len(activities) + 1}"
                    for index, existing in enumerate(activities):
                        if existing.get("activity_id") == activity["activity_id"]:
                            activities[index] = activity
                            break
                    else:
                        activities.append(activity)
                    pending["activities"] = activities[-60:]
                self._progress_condition.notify()
                return
            # 轮次结束或停止后结果消息已包含全文，丢弃尚未发送的流式进度。
            if client_id and client_id in self._pending_progress:
                pending = self._pending_progress[client_id]
                if not turn_id or pending.get("turn_id") in ("", turn_id):
                    self._pending_progress.pop(client_id, None)
            if turn_id:
                for key, pending in list(self._pending_progress.items()):
                    if pending.get("turn_id") == turn_id:
                        self._pending_progress.pop(key, None)
            self._progress_condition.notify()

    def _progress_loop(self) -> None:
        while True:
            batch: dict[str, dict[str, Any]] = {}
            with self._progress_condition:
                while True:
                    if not self._progress_running or self._stop.is_set():
                        return
                    dirty_items = [
                        item for item in self._pending_progress.values()
                        if item.get("dirty")
                    ]
                    if not dirty_items:
                        self._progress_condition.wait()
                        continue
                    first_at = min(
                        float(item.get("first_at") or 0.0)
                        for item in dirty_items
                    )
                    remaining = first_at + self._progress_interval - time.monotonic()
                    if remaining <= 0:
                        for job_id, item in self._pending_progress.items():
                            if not item.get("dirty"):
                                continue
                            batch[job_id] = {
                                **item,
                                "activities": [dict(activity) for activity in (item.get("activities") or [])],
                            }
                            item["dirty"] = False
                            item["first_at"] = 0.0
                        break
                    self._progress_condition.wait(timeout=remaining)
            for job_id, item in batch.items():
                self._send_progress(job_id, item)

    def _send_progress(self, job_id: str, item: dict[str, Any]) -> None:
        text = str(item.get("text") or "")
        activities = list(item.get("activities") or [])[-60:]
        if not text and not activities:
            return
        turn_id = str(item.get("turn_id") or "")
        progress: dict[str, Any] = {
            "snapshot": True,
            "text": text,
            "turn_id": turn_id,
            "activities": activities,
        }
        if item.get("truncated"):
            progress["truncated"] = True
        try:
            self.client.result({"job_id": job_id, "progress": progress})
        except Exception:  # noqa: BLE001 - 流式输出尽力而为，失败静默丢弃
            return

    def start(self) -> threading.Thread:
        if self._thread and self._thread.is_alive():
            return self._thread
        self._stop.clear()
        add_listener = getattr(self.hub, "add_listener", None)
        if callable(add_listener):
            add_listener(self._on_hub_event)
        with self._progress_condition:
            self._pending_progress.clear()
            self._progress_running = True
        self._progress_thread = threading.Thread(
            target=self._progress_loop,
            name="say-pilot-cloud-progress",
            daemon=True,
        )
        self._progress_thread.start()
        self._thread = threading.Thread(target=self._run, name="say-pilot-cloud-relay", daemon=True)
        self._thread.start()
        return self._thread

    def stop(self) -> None:
        self._stop.set()
        remove_listener = getattr(self.hub, "remove_listener", None)
        if callable(remove_listener):
            remove_listener(self._on_hub_event)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        with self._progress_condition:
            self._progress_running = False
            self._pending_progress.clear()
            self._progress_condition.notify_all()
        progress_thread = self._progress_thread
        self._progress_thread = None
        if progress_thread is not None and progress_thread.is_alive():
            progress_thread.join(timeout=2.0)

    def _hub_cfg(self) -> HubConfig:
        current = getattr(self.hub, "cfg", None)
        return current if isinstance(current, HubConfig) else self.cfg

    def _list_projects(self, workspace: Path) -> list[str]:
        key = str(workspace)
        current = time.monotonic()
        if self._projects_cache and self._projects_cache[0] == key and current - self._projects_cache[1] < 30.0:
            return list(self._projects_cache[2])
        try:
            names = sorted(
                item.name
                for item in workspace.iterdir()
                if item.is_dir() and not item.name.startswith(".")
            )[:80]
        except OSError:
            names = []
        self._projects_cache = (key, current, names)
        return list(names)

    def _status(self) -> dict[str, Any]:
        cfg = self._hub_cfg()
        state = read_json(brain_state_path(cfg.state_dir))
        matches_session = (
            state.get("agent") == cfg.agent
            and state.get("project") == str(cfg.project)
        )
        reset_id = state.get("reset_conversation_id") if matches_session and not state.get("conversation_id") else ""
        return {
            "host_id": cfg.host_id,
            "host_name": cfg.host_name,
            "agent": cfg.agent,
            "brain_model": cfg.brain_model,
            "project": Path(str(cfg.project)).name,
            "project_path": str(cfg.project),
            "workspace": str(cfg.workspace),
            "projects": self._list_projects(Path(cfg.workspace)),
            "busy": bool(getattr(self.hub, "busy", False)) or self._worker_alive(),
            "held_job_ids": self._held_job_ids(),
            "approvals": approvals.pending_payload(cfg.state_dir),
            "conversation_id": str(state.get("conversation_id") or "") if matches_session else "",
            **({"reset_conversation_id": reset_id} if reset_id else {}),
        }

    def _worker_alive(self) -> bool:
        self._reap_workers()
        return bool(self._workers) or bool(self._worker is not None and self._worker.is_alive())

    def _held_job_ids(self) -> list[str]:
        ids: list[str] = []
        self._reap_workers()
        ids.extend(job_id for job_id, worker in self._workers.items() if worker.is_alive())
        ids.extend(
            str(job.get("id") or "")
            for job in self._deferred_jobs
            if str(job.get("id") or "")
        )
        now = time.monotonic()
        for job_id, expires_at in list(self._recent_jobs.items()):
            if expires_at <= now:
                self._recent_jobs.pop(job_id, None)
                continue
            ids.append(job_id)
        return list(dict.fromkeys(ids))

    def _reap_worker(self) -> None:
        self._reap_workers()
        if self._worker is not None and self._worker.is_alive():
            return
        self._worker = None
        self._current_job_id = ""
        for job_id, worker in self._workers.items():
            if worker.is_alive():
                self._worker = worker
                self._current_job_id = job_id
                return

    def _reap_workers(self) -> None:
        for job_id, worker in list(self._workers.items()):
            if worker.is_alive():
                continue
            worker.join(timeout=0)
            self._workers.pop(job_id, None)

    def _start_job(self, job: dict[str, Any]) -> None:
        worker = threading.Thread(
            target=self._handle_job,
            args=(job,),
            name="say-pilot-cloud-job",
            daemon=True,
        )
        job_id = str(job.get("id") or "")
        if not job_id or job_id in self._workers:
            return
        with self._result_condition:
            self._job_order.append(job_id)
        self._workers[job_id] = worker
        if self._worker is None or not self._worker.is_alive():
            self._worker = worker
            self._current_job_id = job_id
        worker.start()

    def _import_once(self) -> None:
        if self._imported or time.monotonic() - self._last_import_attempt < 30.0:
            return
        self._last_import_attempt = time.monotonic()
        cfg = self._hub_cfg()
        snapshot = conversations.conversation_batch(cfg.state_dir, limit=50)
        items = snapshot["conversations"]
        if not items:
            self._imported = True
            return
        result = self.client.import_conversations(
            items,
            host_id=cfg.host_id,
            host_name=cfg.host_name,
            active_id=str(snapshot.get("active_id") or ""),
        )
        if result.get("ok"):
            self._imported = True

    def _handle_job(self, job: dict[str, Any]) -> None:
        job_id = str(job.get("id") or "")
        if not job_id:
            return
        try:
            claimed, saved = self._receipts.claim(job_id)
            if saved is not None:
                self._send_job_result(job_id, saved)
            elif claimed:
                try:
                    self._process_job(job)
                except Exception as exc:  # noqa: BLE001 - 任意工作异常都要回报并释放队列
                    self._send_job_result(
                        job_id,
                        {
                            "job_id": job_id,
                            "ok": False,
                            "error": type(exc).__name__,
                            "message": f"任务处理异常，请核实执行结果。{exc}",
                        },
                    )
        finally:
            with self._result_condition:
                self._recent_jobs[job_id] = time.monotonic() + 2.0
                if job_id in self._job_order:
                    self._job_order.remove(job_id)
                self._result_condition.notify_all()

    def _deliver_result(self, payload: dict[str, Any]) -> bool:
        try:
            response = self.client.result(payload)
        except (OSError, ValueError):
            return False
        if not response or not response.get("ok"):
            return False
        self._receipts.acknowledge(payload["job_id"])
        return True

    def _retry_results(self) -> None:
        current = time.monotonic()
        if current - self._last_receipt_attempt < 5.0:
            return
        self._last_receipt_attempt = current
        for payload in self._receipts.pending():
            if payload["job_id"] not in self._workers and not self._deliver_result(payload):
                break

    def _send_job_result(
        self,
        job_id: str,
        payload: dict[str, Any],
        *,
        ordered: bool = True,
    ) -> None:
        self._receipts.save(payload)
        if ordered:
            with self._result_condition:
                if job_id in self._job_order:
                    index = self._job_order.index(job_id)
                    predecessors = list(self._job_order[:index])
                    deadline = time.monotonic() + 30.0
                    while any(item in self._job_order for item in predecessors):
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        self._result_condition.wait(timeout=min(0.5, remaining))
        self._deliver_result(payload)

    def _process_job(self, job: dict[str, Any]) -> None:
        job_id = str(job.get("id") or "")
        if not job_id:
            return
        kind = str(job.get("kind") or "")
        if kind == "reset":
            try:
                reset = self.hub.reset_session()
                payload = {"job_id": job_id, "ok": True, "message": "已开启新对话。"}
                if isinstance(reset, dict) and reset.get("ok") is False:
                    payload.update(ok=False, error=reset.get("error") or "RESET_FAILED",
                                   message=reset.get("message") or "无法开启新对话。")
                elif isinstance(reset, dict) and "reset_conversation_id" in reset:
                    payload["reset_conversation_id"] = reset["reset_conversation_id"]
                self._send_job_result(job_id, payload)
            except Exception as exc:  # noqa: BLE001
                self._send_job_result(job_id, {"job_id": job_id, "ok": False, "error": type(exc).__name__, "message": str(exc)})
            return
        if kind == "delete":
            conversation_id = str(job.get("conversation_id") or "")
            try:
                deleted = conversations.delete_conversation(self._hub_cfg().state_dir, conversation_id)
                self._send_job_result(job_id, {
                    "job_id": job_id,
                    "ok": True,
                    "deleted": bool(deleted),
                    "message": "会话已删除。" if deleted else "本机没有这个会话，已完成同步。",
                })
            except Exception as exc:  # noqa: BLE001
                self._send_job_result(job_id, {
                    "job_id": job_id,
                    "ok": False,
                    "error": type(exc).__name__,
                    "message": str(exc),
                })
            return
        if kind == "settings":
            apply_settings = getattr(self.hub, "apply_settings", None)
            if not callable(apply_settings):
                self._send_job_result(job_id, {
                    "job_id": job_id,
                    "ok": False,
                    "error": "SETTINGS_UNSUPPORTED",
                    "message": "当前大脑不支持在线修改设置。",
                })
                return
            kwargs: dict[str, Any] = {}
            for key in ("agent", "brain_model", "workspace", "project"):
                if key in job:
                    kwargs[key] = job[key]
            try:
                applied = apply_settings(**kwargs)
            except Exception as exc:  # noqa: BLE001
                applied = {"ok": False, "error": type(exc).__name__, "message": str(exc)}
            ok = bool(applied.get("ok"))
            settings = applied.get("settings") if isinstance(applied.get("settings"), dict) else {}
            self._send_job_result(job_id, {
                "job_id": job_id,
                "ok": ok,
                "error": "" if ok else str(applied.get("error") or "SETTINGS_FAILED"),
                "message": _format_settings(settings) if ok else str(applied.get("message") or "应用设置失败。"),
                "settings": settings,
                "new_session": bool(applied.get("new_session")),
            })
            return
        if kind == "stop":
            stop = getattr(self.hub, "stop", None)
            try:
                result = stop() if callable(stop) else {
                    "ok": False,
                    "error": "STOP_UNSUPPORTED",
                    "message": "当前大脑不支持停止。",
                }
            except Exception as exc:  # noqa: BLE001
                result = {"ok": False, "error": type(exc).__name__, "message": str(exc)}
            payload = dict(result) if isinstance(result, dict) else {"ok": True}
            payload["job_id"] = job_id
            self._send_job_result(job_id, payload, ordered=False)
            return
        local_attachments: list[dict[str, Any]] = []
        raw_attachments = job.get("attachments")
        if isinstance(raw_attachments, list) and raw_attachments:
            decoded: list[dict[str, Any]] = []
            for item in raw_attachments[: attachment_store.MAX_ATTACHMENT_COUNT]:
                if not isinstance(item, dict):
                    continue
                token = str(item.get("token") or "")
                if not token:
                    self._send_job_result(job_id, {
                        "job_id": job_id,
                        "ok": False,
                        "error": "INVALID_ATTACHMENT",
                        "message": "附件缺少下载凭证。",
                    })
                    return
                try:
                    response = self.client.attachment(token)
                except Exception as exc:  # noqa: BLE001
                    response = {"ok": False, "error": type(exc).__name__, "message": str(exc)}
                attachment = response.get("attachment") if isinstance(response, dict) else None
                if not response.get("ok") or not isinstance(attachment, dict):
                    self._send_job_result(job_id, {
                        "job_id": job_id,
                        "ok": False,
                        "error": "ATTACHMENT_DOWNLOAD_FAILED",
                        "message": str(response.get("message") or "下载附件失败。"),
                    })
                    return
                decoded.append({
                    "name": str(attachment.get("name") or ""),
                    "mime": str(attachment.get("mime") or "application/octet-stream"),
                    "data": str(attachment.get("data") or ""),
                })
            saved = attachment_store.decode_and_save(self._hub_cfg().state_dir, decoded)
            if not saved.get("ok"):
                self._send_job_result(job_id, {
                    "job_id": job_id,
                    "ok": False,
                    "error": str(saved.get("error") or "ATTACHMENT_FAILED"),
                    "message": str(saved.get("message") or "保存附件失败。"),
                })
                return
            local_attachments = list(saved.get("attachments") or [])
        try:
            ask_options: dict[str, Any] = {
                "source": str(job.get("source") or "web"),
                "sync": False,
                "async_mode": True,
                "client_id": job_id,
            }
            if local_attachments:
                ask_options["attachments"] = local_attachments
            ask = self.hub.ask
            params = inspect.signature(ask).parameters
            if not any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()):
                ask_options = {key: value for key, value in ask_options.items() if key in params}
            result = ask(str(job.get("text") or ""), **ask_options)
        except Exception as exc:  # noqa: BLE001
            attachment_store.cleanup_saved(local_attachments)
            result = {"ok": False, "error": type(exc).__name__, "message": str(exc)}
        if result.get("steered"):
            self._send_job_result(
                job_id,
                {"job_id": job_id, "ok": True, "steered": True, "turn_id": result.get("turn_id", "")},
                ordered=False,
            )
            return
        if (result.get("running") or result.get("queued")) and result.get("turn_id"):
            wait_turn = getattr(self.hub, "wait_turn", None)
            if callable(wait_turn):
                final = wait_turn(str(result.get("turn_id")))
                if not final.get("ok") and not final.get("conversation_id"):
                    attachment_store.cleanup_saved(local_attachments)
                self._send_job_result(job_id, {
                    "job_id": job_id,
                    "ok": bool(final.get("ok")),
                    "answer": str(final.get("answer") or ""),
                    "error": str(final.get("error") or ""),
                    "message": str(final.get("message") or ""),
                    "conversation_id": str(final.get("conversation_id") or ""),
                    "user_at": final.get("user_at"),
                    "answer_at": final.get("answer_at"),
                    "activities": list(final.get("activities") or [])[-60:],
                    "inputs": list(final.get("inputs") or []),
                    "turn_id": str(final.get("turn_id") or result.get("turn_id") or ""),
                })
                return
        if not result.get("ok"):
            attachment_store.cleanup_saved(local_attachments)
        self._send_job_result(job_id, {
            "job_id": job_id,
            "ok": bool(result.get("ok")),
            "answer": str(result.get("answer") or ""),
            "error": str(result.get("error") or ""),
            "message": str(result.get("message") or ""),
            "conversation_id": str(result.get("conversation_id") or ""),
            "user_at": result.get("user_at"),
            "answer_at": result.get("answer_at"),
            "activities": list(result.get("activities") or [])[-60:],
            "inputs": list(result.get("inputs") or []),
            "turn_id": str(result.get("turn_id") or ""),
        })

    def _drain_outbox(self) -> None:
        cfg = self._hub_cfg()
        if not (cfg.cloud_url and cfg.cloud_token):
            return
        current = time.monotonic()
        if current - self._last_outbox_attempt < 5.0:
            return
        self._last_outbox_attempt = current
        with _OUTBOX_LOCK:
            pending = _read_outbox(cfg)
        if not pending:
            return
        delivered: set[str] = set()
        for payload in pending:
            try:
                result = self.client.exchange(payload)
            except Exception:  # noqa: BLE001
                break
            if not result.get("ok"):
                break
            exchange_id = str(payload.get("exchange_id") or "")
            if exchange_id:
                delivered.add(exchange_id)
        if not delivered:
            return
        with _OUTBOX_LOCK:
            remaining = [
                item
                for item in _read_outbox(cfg)
                if str(item.get("exchange_id") or "") not in delivered
            ]
            _write_outbox(cfg, remaining)

    def _drain_deletes(self) -> None:
        cfg = self._hub_cfg()
        if not (cfg.cloud_url and cfg.cloud_token):
            return
        current = time.monotonic()
        if current - self._last_delete_attempt < 5.0:
            return
        self._last_delete_attempt = current
        drain_pending_deletes(self._hub_cfg())

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._reap_worker()
                self._retry_results()
                self._drain_outbox()
                self._drain_deletes()
                self._import_once()
                response = self.client.poll(self._status())
                # 切换项目后旧连接可能才返回，不再向新项目投递旧任务或审批。
                if self._stop.is_set():
                    break
                if not response.get("ok"):
                    self._stop.wait(2.0)
                    continue
                decisions = response.get("approval_decisions")
                if isinstance(decisions, list):
                    state_dir = self._hub_cfg().state_dir
                    for item in decisions:
                        if not isinstance(item, dict):
                            continue
                        approvals.decide(
                            state_dir,
                            str(item.get("id") or ""),
                            str(item.get("decision") or ""),
                            by=str(item.get("by") or "cloud"),
                        )
                job = response.get("job")
                if job:
                    self._start_job(job)
                self._reap_worker()
                if self._worker is None and self._deferred_jobs:
                    self._start_job(self._deferred_jobs.pop(0))
                    continue
                self._stop.wait(1.0 if self._worker_alive() else 2.0)
            except Exception:  # noqa: BLE001
                self._stop.wait(2.0)


__all__ = [
    "CloudClient",
    "CloudRelay",
    "OUTBOX_LIMIT",
    "drain_pending_deletes",
    "sync_delete",
    "sync_delete_background",
    "sync_exchange",
]
