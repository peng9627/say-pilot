"""用隔离状态文件和模拟消息检查 Hub 的并发续发及回信。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import Mock

import pytest

from say_pilot.hub import tasks
from say_pilot.hub.config import HubConfig
from say_pilot.hub.state import new_task_id, read_json, task_path, write_json
from say_pilot.hub.telegram import MAX_MESSAGE_CHARS, TelegramBot


def test_concurrent_followups_do_not_overwrite_running_turn(tmp_path, monkeypatch):
    cfg = HubConfig(state_dir=tmp_path)
    task_id = new_task_id()
    path = task_path(tmp_path, task_id)
    write_json(path, {
        "id": task_id, "status": "done", "session_id": "session", "turns": 1,
        "history": [{"prompt": "第一轮"}],
    })
    # 两个请求同时到达准入锁，持锁后必须根据最新状态决定能否续发。
    rendezvous = Barrier(2, timeout=3)
    lock = tasks.lifecycle_lock

    def enter(target):
        rendezvous.wait()
        return lock(target)

    spawn = Mock(return_value=101)
    monkeypatch.setattr(tasks, "lifecycle_lock", enter)
    monkeypatch.setattr(tasks, "_spawn_runner", spawn)
    monkeypatch.setattr(tasks, "pid_alive", lambda pid: True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda text: tasks.send_task_message(cfg, task_id, text), ["甲", "乙"]))

    spawn.assert_called_once()
    assert [r["error"] for r in results if not r["ok"]] == ["TASK_RUNNING"]
    accepted = next(r["task"] for r in results if r["ok"])
    saved = read_json(path)
    assert saved["turns"] == 2
    assert [item["prompt"] for item in saved["history"]] == ["第一轮", accepted["prompt"]]


@pytest.fixture
def bot(tmp_path, monkeypatch):
    cfg = HubConfig(state_dir=tmp_path, telegram_token="test", telegram_allowed_users="42,43")
    hub = Mock(cfg=cfg)
    telegram = TelegramBot(hub)
    sent = []

    def fake_call(method, payload, timeout):
        if method in {"sendMessage", "editMessageText"}:
            sent.append((payload["chat_id"], payload.get("message_id", len(sent) + 1), payload["text"]))
        return {"message_id": len(sent)}

    monkeypatch.setattr(telegram, "_call", fake_call)
    return telegram, sent


def test_telegram_queued_turn_keeps_its_own_placeholder(bot):
    telegram, sent = bot
    for turn_id, queued in [("a", False), ("b", True)]:
        telegram.hub.ask.return_value = {"ok": True, "turn_id": turn_id, "running": not queued, "queued": queued}
        telegram._dispatch(42, "问题" + turn_id)
        telegram._handle_brain_event({"type": "brain.turn.queued" if queued else "brain.turn.started", "turn_id": turn_id})
    for turn_id in ("a", "b"):
        telegram._handle_brain_event({"type": "brain.turn.completed", "ok": True, "answer": "回复" + turn_id, "turn_id": turn_id})
    assert sent[-2:] == [(42, 1, "回复a"), (42, 2, "回复b")]
    assert not telegram._turn_messages


@pytest.mark.parametrize("stream", [True, False])
def test_telegram_delivers_long_answer_in_full(bot, stream):
    telegram, sent = bot
    answer = "答" * MAX_MESSAGE_CHARS + "最后一段"
    telegram.hub.ask.return_value = {"ok": True, "turn_id": "t1", "running": stream, "answer": answer}
    telegram._dispatch(42, "问题")
    if stream:
        telegram._handle_brain_event({"type": "brain.turn.started", "turn_id": "t1"})
        telegram._handle_brain_event({"type": "brain.turn.completed", "turn_id": "t1", "ok": True, "answer": answer})
    assert "".join(text for _, _, text in sent[-2:]) == answer
    assert all(len(text) <= MAX_MESSAGE_CHARS for _, _, text in sent)


def test_telegram_failed_final_edit_sends_a_new_reply(bot, monkeypatch):
    telegram, sent = bot
    telegram.hub.ask.return_value = {"ok": True, "turn_id": "t1", "running": True}
    telegram._dispatch(42, "问题")
    telegram._handle_brain_event({"type": "brain.turn.started", "turn_id": "t1"})
    monkeypatch.setattr(telegram, "edit_message", Mock(return_value=False))
    telegram._handle_brain_event({"type": "brain.turn.completed", "turn_id": "t1", "ok": True, "answer": "回复"})
    assert sent[-1] == (42, 2, "回复")


def test_telegram_stop_unsubscribes_and_ignores_late_poll(bot, monkeypatch):
    telegram, sent = bot
    polling, release = Event(), Event()

    def delayed_updates(**kwargs):
        polling.set()
        assert release.wait(4)
        return [{"update_id": 1, "message": {
            "chat": {"type": "private", "id": 42}, "from": {"id": 42}, "text": "迟到的任务",
        }}]

    monkeypatch.setattr(telegram, "get_updates", delayed_updates)
    assert telegram.start()
    try:
        assert polling.wait(2)
        telegram.hub.add_listener.assert_called_once_with(telegram._on_hub_event)
    finally:
        telegram.stop()
        release.set()
        telegram.wait(2)
    telegram.hub.remove_listener.assert_called_once_with(telegram._on_hub_event)
    telegram.hub.ask.assert_not_called()
    assert sent == []
