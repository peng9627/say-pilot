"""hub 聊天记录：按会话保存桌面版、网页、Telegram 与命令行入口的对话。"""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import Any

from ..voice._state import updating, write_atomic
from .attachments import normalize_metadata
from .state import brain_state_path, now, read_json

SOURCES = ("desktop", "web", "telegram", "cli")
SOURCE_LABELS = {
    "desktop": "桌面版",
    "web": "网页",
    "telegram": "Telegram",
    "cli": "命令行",
}
MAX_CONVERSATIONS = 200
MAX_MESSAGES = 1000
MAX_MESSAGE_CHARS = 20000
MAX_ACTIVITY_ITEMS = 60
TITLE_CHARS = 40
_ROLES = ("user", "assistant", "error")
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


def conversations_path(state_dir: Path) -> Path:
    return Path(state_dir) / "conversations.json"


def legacy_history_path(state_dir: Path) -> Path:
    return Path(state_dir) / "web-chat.json"


def new_conversation_id() -> str:
    return "c" + uuid.uuid4().hex[:12]


def valid_conversation_id(conversation_id: str) -> bool:
    return bool(_ID_RE.match(str(conversation_id or "")))


def normalize_source(source: str) -> str:
    value = str(source or "").strip().lower()
    return value if value in SOURCES else "desktop"


def _title_from(text: str) -> str:
    value = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(value) > TITLE_CHARS:
        value = value[:TITLE_CHARS].rstrip() + "…"
    return value or "新对话"


def _valid_stamp(value: Any) -> float:
    try:
        stamp = float(value)
    except (TypeError, ValueError):
        return 0.0
    return stamp if stamp > 0 else 0.0


def _clean_activity_detail(value: Any, depth: int = 0) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        return value[:1500]
    if depth >= 3:
        return "…"
    if isinstance(value, list):
        return [_clean_activity_detail(item, depth + 1) for item in value[:20]]
    if isinstance(value, dict):
        return {
            str(key)[:60]: _clean_activity_detail(item, depth + 1)
            for key, item in list(value.items())[:20]
        }
    return str(value)[:200]


def _clean_activities(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    items: list[dict[str, Any]] = []
    for index, raw in enumerate(value[-MAX_ACTIVITY_ITEMS:]):
        if not isinstance(raw, dict):
            continue
        status = str(raw.get("status") or "running").lower()
        if status not in ("running", "completed", "failed"):
            status = "running"
        items.append({
            "activity_id": str(raw.get("activity_id") or raw.get("id") or f"activity-{index + 1}")[:80],
            "kind": str(raw.get("kind") or "tool")[:24],
            "title": str(raw.get("title") or "处理中")[:120],
            "summary": str(raw.get("summary") or "")[:800],
            "status": status,
            "detail": _clean_activity_detail(raw.get("detail") or {}),
            "at": _valid_stamp(raw.get("at")) or now(),
        })
    return items


def _clean_message(item: Any, default_source: str = "desktop") -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    role = str(item.get("role") or "")
    text = str(item.get("text") or "")
    attachments = normalize_metadata(item.get("attachments"))
    if role not in _ROLES or (not text and not attachments):
        return None
    message = {
        "role": role,
        "text": text[:MAX_MESSAGE_CHARS],
        "at": float(item.get("at") or 0),
        "source": normalize_source(str(item.get("source") or default_source)),
    }
    if attachments:
        message["attachments"] = attachments
    activities = _clean_activities(item.get("activities"))
    if activities:
        message["activities"] = activities
    return message


def _clean_conversation(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    conversation_id = str(item.get("id") or "")
    if not valid_conversation_id(conversation_id):
        return None
    raw_messages = item.get("messages")
    messages = [
        message
        for message in (
            _clean_message(raw) for raw in (raw_messages if isinstance(raw_messages, list) else [])
        )
        if message is not None
    ][-MAX_MESSAGES:]
    sources: list[str] = []
    raw_sources = item.get("sources")
    for raw in list(raw_sources) if isinstance(raw_sources, list) else []:
        source = normalize_source(str(raw))
        if source not in sources:
            sources.append(source)
    for message in messages:
        if message["source"] not in sources:
            sources.append(message["source"])
    if not sources:
        sources = ["desktop"]
    created = float(item.get("created_at") or (messages[0]["at"] if messages else 0) or now())
    updated = float(item.get("updated_at") or (messages[-1]["at"] if messages else created))
    title = str(item.get("title") or "")
    if not title:
        first_user = next(
            (message["text"] or "、".join(part.get("name", "") for part in message.get("attachments", []))
             for message in messages if message["role"] == "user"),
            "",
        )
        title = _title_from(first_user)
    return {
        "id": conversation_id,
        "title": title,
        "sources": sources,
        "created_at": created,
        "updated_at": updated,
        "messages": messages,
    }


def _normalize_state(raw: dict[str, Any]) -> dict[str, Any]:
    items = raw.get("conversations")
    conversations: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in items if isinstance(items, list) else []:
        conversation = _clean_conversation(item)
        if conversation is None or conversation["id"] in seen:
            continue
        seen.add(conversation["id"])
        conversations.append(conversation)
    conversations = conversations[-MAX_CONVERSATIONS:]
    active_id = str(raw.get("active_id") or "")
    if active_id not in seen:
        active_id = ""
    return {"version": 1, "active_id": active_id, "conversations": conversations}


def _migrate_legacy(state_dir: Path) -> dict[str, Any]:
    legacy = read_json(legacy_history_path(state_dir))
    raw_items = legacy.get("messages")
    messages = [
        message
        for message in (
            _clean_message(raw, "web") for raw in (raw_items if isinstance(raw_items, list) else [])
        )
        if message is not None
    ][-MAX_MESSAGES:]
    if not messages:
        return {"version": 1, "active_id": "", "conversations": []}
    created = messages[0]["at"] or now()
    updated = messages[-1]["at"] or created
    first_user = next((message["text"] for message in messages if message["role"] == "user"), "")
    return {
        "version": 1,
        "active_id": "",
        "conversations": [
            {
                "id": "legacy-web",
                "title": _title_from(first_user),
                "sources": ["web"],
                "created_at": created,
                "updated_at": updated,
                "messages": messages,
            }
        ],
    }


def _has_state(raw: dict[str, Any]) -> bool:
    return "conversations" in raw or "active_id" in raw


def _load(state_dir: Path) -> tuple[dict[str, Any], bool]:
    raw = read_json(conversations_path(state_dir))
    if _has_state(raw):
        return _normalize_state(raw), False
    return _migrate_legacy(state_dir), True


def _ensure_state(state_dir: Path) -> dict[str, Any]:
    state, migrated = _load(state_dir)
    if not migrated or not state["conversations"]:
        return state
    path = conversations_path(state_dir)
    with updating(path):
        raw = read_json(path)
        if _has_state(raw):
            return _normalize_state(raw)
        write_atomic(path, state)
    return state


def conversation_batch(state_dir: Path, limit: int = MAX_CONVERSATIONS) -> dict[str, Any]:
    """一次读出同一版本的活动会话编号和最近的会话详情。"""
    state = _ensure_state(state_dir)
    ordered = sorted(state["conversations"], key=lambda item: item["updated_at"], reverse=True)
    return {"active_id": state["active_id"], "conversations": ordered[: max(1, int(limit))]}


def referenced_attachment_ids(state_dir: Path) -> set[str] | None:
    """清理前扫描全部原始引用。历史不可读或结构不完整时，不能认定附件已无引用。"""
    items = read_json(conversations_path(state_dir)).get("conversations")
    if not isinstance(items, list):
        return None
    referenced: set[str] = set()
    for conversation in items:
        if not isinstance(conversation, dict) or not isinstance(conversation.get("messages"), list):
            return None
        for message in conversation["messages"]:
            if not isinstance(message, dict):
                return None
            attachments = message.get("attachments", [])
            if not isinstance(attachments, list):
                return None
            for attachment in attachments:
                if not isinstance(attachment, dict) or not attachment.get("id"):
                    return None
                referenced.add(str(attachment["id"]))
    return referenced


def list_conversations(state_dir: Path, limit: int = MAX_CONVERSATIONS) -> dict[str, Any]:
    state = conversation_batch(state_dir, limit)
    summaries: list[dict[str, Any]] = []
    for conversation in state["conversations"]:
        summaries.append({
            "id": conversation["id"],
            "title": conversation["title"],
            "sources": list(conversation["sources"]),
            "created_at": conversation["created_at"],
            "updated_at": conversation["updated_at"],
            "message_count": len(conversation["messages"]),
        })
    return {"active_id": state["active_id"], "conversations": summaries}


def get_conversation(state_dir: Path, conversation_id: str) -> dict[str, Any] | None:
    if not valid_conversation_id(conversation_id):
        return None
    state = _ensure_state(state_dir)
    for conversation in state["conversations"]:
        if conversation["id"] == conversation_id:
            return conversation
    return None


def active_messages(state_dir: Path) -> list[dict[str, Any]]:
    state = _ensure_state(state_dir)
    active_id = state["active_id"]
    for conversation in state["conversations"]:
        if conversation["id"] == active_id:
            return list(conversation["messages"])
    return []


def clear_active(state_dir: Path) -> None:
    path = conversations_path(state_dir)
    with updating(path):
        raw = read_json(path)
        state = _normalize_state(raw) if _has_state(raw) else _migrate_legacy(state_dir)
        state["active_id"] = ""
        write_atomic(path, state)


def delete_conversation(state_dir: Path, conversation_id: str) -> bool:
    if not valid_conversation_id(conversation_id):
        return False
    path = conversations_path(state_dir)
    with updating(path):
        raw = read_json(path)
        state = _normalize_state(raw) if _has_state(raw) else _migrate_legacy(state_dir)
        items = state["conversations"]
        remaining = [item for item in items if item["id"] != conversation_id]
        if len(remaining) == len(items):
            return False
        state["conversations"] = remaining
        if state["active_id"] == conversation_id:
            state["active_id"] = ""
        write_atomic(path, state)
    # 列表和大脑各自保存了当前会话。仅在大脑仍指向被删记录时断开续聊，
    # 避免界面显示空会话，下一条消息却带着旧上下文。
    brain_path = brain_state_path(state_dir)
    with updating(brain_path):
        brain = read_json(brain_path)
        if brain.get("conversation_id") == conversation_id:
            brain.update(session_id="", turns=0, conversation_id="", updated_at=now())
            write_atomic(brain_path, brain)
    return True


def record_exchange(
    state_dir: Path,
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
) -> str:
    content = str(user_text or "").strip()[:MAX_MESSAGE_CHARS]
    cleaned_attachments = normalize_metadata(attachments)
    if not content and not cleaned_attachments:
        return str(conversation_id or "")
    title_text = content or "、".join(part["name"] for part in cleaned_attachments)
    normalized_source = normalize_source(source)
    user_stamp = _valid_stamp(user_at) or now()
    reply_stamp = _valid_stamp(answer_at) or now()
    path = conversations_path(state_dir)
    with updating(path):
        raw = read_json(path)
        state = _normalize_state(raw) if _has_state(raw) else _migrate_legacy(state_dir)
        items = state["conversations"]
        wanted = str(conversation_id or "")
        target = next((item for item in items if item["id"] == wanted), None) if valid_conversation_id(wanted) else None
        if target is None:
            target = {
                "id": new_conversation_id(),
                "title": _title_from(title_text),
                "sources": [normalized_source],
                "created_at": user_stamp,
                "updated_at": 0.0,
                "messages": [],
            }
            items.append(target)
        if not target["messages"]:
            target["title"] = _title_from(title_text)
        user_message = {
            "role": "user",
            "text": content,
            "at": user_stamp,
            "source": normalized_source,
        }
        if cleaned_attachments:
            user_message["attachments"] = cleaned_attachments
        target["messages"].append(user_message)
        reply = str(answer or "").strip()[:MAX_MESSAGE_CHARS]
        failure = str(error or "").strip()[:MAX_MESSAGE_CHARS]
        if reply:
            assistant_message = {
                "role": "assistant",
                "text": reply,
                "at": reply_stamp,
                "source": normalized_source,
            }
            cleaned_activities = _clean_activities(activities)
            if cleaned_activities:
                assistant_message["activities"] = cleaned_activities
            target["messages"].append(assistant_message)
        elif failure:
            error_message = {
                "role": "error",
                "text": failure,
                "at": reply_stamp,
                "source": normalized_source,
            }
            cleaned_activities = _clean_activities(activities)
            if cleaned_activities:
                error_message["activities"] = cleaned_activities
            target["messages"].append(error_message)
        if normalized_source not in target["sources"]:
            target["sources"].append(normalized_source)
        target["messages"] = target["messages"][-MAX_MESSAGES:]
        target["updated_at"] = reply_stamp if (reply or failure) else user_stamp
        state["active_id"] = target["id"]
        if len(items) > MAX_CONVERSATIONS:
            keep = sorted(
                items,
                key=lambda item: (item["id"] == target["id"], item["updated_at"]),
                reverse=True,
            )[:MAX_CONVERSATIONS]
            state["conversations"] = sorted(keep, key=lambda item: item["created_at"])
        write_atomic(path, state)
    return target["id"]


__all__ = [
    "MAX_CONVERSATIONS",
    "MAX_MESSAGES",
    "MAX_MESSAGE_CHARS",
    "SOURCES",
    "SOURCE_LABELS",
    "active_messages",
    "clear_active",
    "conversation_batch",
    "conversations_path",
    "delete_conversation",
    "get_conversation",
    "legacy_history_path",
    "list_conversations",
    "new_conversation_id",
    "normalize_source",
    "record_exchange",
    "referenced_attachment_ids",
    "valid_conversation_id",
]
