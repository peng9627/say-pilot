"""Hub 任务、回执与轮次在失败和并发时的行为。"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier, BrokenBarrierError, Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from say_pilot.hub import brain, conversations, runner, tasks
from say_pilot.hub.cloud import CloudRelay
from say_pilot.hub.config import HubConfig
from say_pilot.hub.state import new_task_id, now, read_json, task_path, write_json


@pytest.fixture
def cfg(tmp_path):
    return HubConfig(
        workspace=tmp_path, project=tmp_path, state_dir=tmp_path / "state",
        host_id="host", max_concurrent=1,
    )


def test_redelivery_after_relay_restart_resends_only_result(cfg):
    hub = Mock()
    hub.ask.return_value = {"ok": True, "answer": "任务已完成", "conversation_id": "c1"}
    job = {"id": "j1", "kind": "ask", "text": "执行一次", "source": "web"}
    client = Mock()
    client.result.side_effect = [{"ok": False, "error": "TimeoutError"}, {"ok": True}]
    for _ in range(2):
        relay = CloudRelay(cfg, hub)
        relay.client = client
        relay._handle_job(job)

    hub.ask.assert_called_once()
    first, retry = client.result.call_args_list
    assert first == retry
    assert first.args[0]["answer"] == "任务已完成"


def test_cancelled_queued_task_is_never_launched(cfg, monkeypatch):
    task_id = new_task_id()
    path = task_path(cfg.state_dir, task_id)
    write_json(path, {
        "id": task_id, "status": "queued", "agent": "codex", "pid": 0,
        "created_at": now(), "project": str(cfg.project), "prompt": "执行任务",
    })
    execute = Mock(return_value=SimpleNamespace(ok=True, answer="已执行", exit_code=0, session_id="s1"))
    monkeypatch.setattr(runner, "_state_dir_from_env", lambda: cfg.state_dir)
    monkeypatch.setattr(runner, "child_env", lambda *args, **kwargs: {})
    monkeypatch.setattr(runner, "run_codex_appserver", execute)
    monkeypatch.setattr(tasks, "_stop_process", Mock())

    assert tasks.cancel_task(cfg, task_id)["task"]["status"] == "cancelled"
    runner.run_task(task_id)
    execute.assert_not_called()
    assert read_json(path)["status"] == "cancelled"


def test_stop_before_run_registration_interrupts_late_run(cfg, monkeypatch):
    hub = brain.HubBrain(cfg)
    started, release = Event(), Event()
    run = Mock()

    def execute(text, session_id, *, on_run, **kwargs):
        started.set()
        assert release.wait(3)
        on_run(run)
        return {"ok": True, "answer": "旧回复"}

    monkeypatch.setattr(hub, "_run", execute)
    turn = hub.ask("任务", async_mode=True, sync=False)
    try:
        assert started.wait(2)
        hub.stop()
    finally:
        release.set()
    assert hub.wait_turn(turn["turn_id"], timeout=3)["error"] == "BRAIN_STOPPED"
    assert run.interrupt.called or run.stop_process.called


def test_history_write_failure_unblocks_next_turn(cfg, monkeypatch):
    hub = brain.HubBrain(cfg)
    execute = Mock(return_value={"ok": True, "answer": "已执行"})
    monkeypatch.setattr(hub, "_run", execute)
    with monkeypatch.context() as temporary:
        temporary.setattr(conversations, "record_exchange", Mock(side_effect=OSError("磁盘已满")))
        first = hub.ask("首次", async_mode=True, sync=False)
        result = hub.wait_turn(first["turn_id"], timeout=2)

    assert not hub.busy
    assert not result["ok"] and result["error"] != "TURN_NOT_FOUND"
    second = hub.ask("继续", async_mode=True, sync=False)
    assert second["turn_id"] != first["turn_id"]
    assert hub.wait_turn(second["turn_id"], timeout=2)["ok"]
    assert execute.call_count == 2


@pytest.mark.parametrize("change_project", [False, True], ids=["reset", "project"])
def test_late_response_cannot_restore_old_session(cfg, monkeypatch, change_project):
    hub = brain.HubBrain(cfg)
    started, release = Event(), Event()

    def execute(*args, **kwargs):
        started.set()
        assert release.wait(3)
        return {"ok": True, "session_id": "old", "answer": "过时回复"}

    monkeypatch.setattr(hub, "_run", execute)
    monkeypatch.setattr(brain, "update_config", lambda values: cfg.workspace / "test.conf")
    turn = hub.ask("第一轮", async_mode=True, sync=False)
    try:
        assert started.wait(2)
        if change_project:
            project = cfg.workspace / "second"
            project.mkdir()
            assert hub.apply_settings(project=project)["new_session"]
            assert hub.cfg.project == project.resolve()
        else:
            assert hub.reset_session()["ok"]
    finally:
        release.set()
    result = hub.wait_turn(turn["turn_id"], timeout=2)
    assert result.get("error") != "TURN_NOT_FOUND"
    assert hub._load_session() == ("", 0, "")
    assert not conversations.list_conversations(cfg.state_dir)["active_id"]


def test_claude_non_streaming_follow_up_runs_in_next_turn(cfg, monkeypatch):
    hub = brain.HubBrain(replace(cfg, agent="claude", brain_permission="full-access"))
    started, release, finished = Event(), Event(), Event()
    prompts, completed = [], []

    def execute(command, *, prompt, **kwargs):
        prompts.append(prompt)
        if len(prompts) == 1:
            started.set()
            assert release.wait(3)
        return SimpleNamespace(ok=True, answer="已执行", session_id="s1", elapsed_ms=5)

    def track(event):
        if event["type"] == "brain.turn.completed":
            completed.append(event["turn_id"])
            if len(completed) == 2:
                finished.set()

    hub.add_listener(track)
    monkeypatch.setattr(hub, "_mcp_env", lambda: {})
    monkeypatch.setattr(brain, "find_claude_cli", lambda path: "mock")
    monkeypatch.setattr(brain, "build_claude_command", lambda *args, **kwargs: ["mock"])
    monkeypatch.setattr(brain, "child_env", lambda agent: {})
    monkeypatch.setattr(brain, "run_once", execute)
    hub.ask("第一条", async_mode=True, sync=False)
    try:
        assert started.wait(2)
        assert hub.ask("补充内容", async_mode=True, sync=False)["ok"]
    finally:
        release.set()
    assert finished.wait(3)
    assert hub.wait_turn(completed[-1], timeout=2)["ok"]
    assert len(prompts) == 2 and "补充内容" in prompts[1]
    history = conversations.active_messages(cfg.state_dir)
    assert [item["text"] for item in history if item["role"] == "user"] == ["第一条", "补充内容"]


def test_concurrent_submissions_share_one_slot(cfg, monkeypatch):
    start = Barrier(2, timeout=3)
    after_read = Barrier(2, timeout=0.5)
    read_tasks = tasks._iter_tasks

    def read_snapshot(config):
        snapshot = read_tasks(config)
        try:
            after_read.wait()
        except BrokenBarrierError:
            # 串行访问时，第二个请求只能在第一个写入后读取。
            pass
        return snapshot

    def submit(prompt):
        start.wait()
        return tasks.start_task(cfg, agent="codex", project=cfg.project, prompt=prompt)

    monkeypatch.setattr(tasks, "_iter_tasks", read_snapshot)
    monkeypatch.setattr(tasks, "_resolve_cli", lambda *args: ("mock", None))
    monkeypatch.setattr(tasks, "pid_alive", lambda pid: True)
    spawn = Mock(return_value=101)
    monkeypatch.setattr(tasks, "_spawn_runner", spawn)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, ["首次", "同时提交"]))
    assert sum(result["ok"] for result in results) == 1
    assert any(result.get("error") == "TOO_MANY_TASKS" for result in results)
    spawn.assert_called_once()


@pytest.mark.parametrize("cancel", ["stop", "reset_session"])
def test_cancel_publishes_terminal_event_for_every_turn(cfg, monkeypatch, cancel):
    hub = brain.HubBrain(cfg)
    started, release = Event(), Event()
    events = []
    hub.add_listener(events.append)

    def execute(*args, **kwargs):
        started.set()
        assert release.wait(4)
        return {"ok": True, "answer": "已取消"}

    monkeypatch.setattr(hub, "_run", execute)
    first = hub.ask("第一条", async_mode=True, sync=False)
    try:
        assert started.wait(2)
        second = hub.ask("第二条", async_mode=True, sync=False, source="telegram", client_id="chat")
        assert second["queued"]
        getattr(hub, cancel)()
    finally:
        release.set()
    for turn in (first, second):
        result = hub.wait_turn(turn["turn_id"], timeout=2)
        assert result["error"] in {"BRAIN_STOPPED", "SESSION_RESET"}
    # wait_turn 可能在通知发布前被唤醒，读取 busy 以等待本轮释放锁。
    assert not hub.busy
    done = [e for e in events if e["type"] == "brain.turn.completed"]
    assert sorted(e["turn_id"] for e in done) == sorted([first["turn_id"], second["turn_id"]])
    assert all(not e["ok"] and e["error"] for e in done)
    queued = next(e for e in done if e["turn_id"] == second["turn_id"])
    assert (queued["source"], queued["client_id"]) == ("telegram", "chat")


def test_queue_order_survives_slow_sync(cfg, monkeypatch):
    hub = brain.HubBrain(cfg)
    started, release, syncing, synced = Event(), Event(), Event(), Event()
    prompts = []

    def execute(text, *args, **kwargs):
        prompts.append(text)
        if text == "A":
            started.set()
            assert release.wait(4)
        return {"ok": True, "answer": text, "session_id": "s1"}

    def sync(**kwargs):
        syncing.set()
        assert synced.wait(4)

    monkeypatch.setattr(hub, "_run", execute)
    monkeypatch.setattr(hub, "_sync_exchange", sync)
    hub.ask("A", async_mode=True)
    try:
        assert started.wait(2)
        second = hub.ask("B", async_mode=True, sync=False)
        release.set()
        assert syncing.wait(2)
        third = hub.ask("C", async_mode=True, sync=False)
    finally:
        release.set()
        synced.set()
    for turn in (second, third):
        assert hub.wait_turn(turn["turn_id"], timeout=2)["ok"]
    assert prompts == ["A", "B", "C"]


def test_error_after_turn_start_does_not_replay_user_command(cfg, monkeypatch):
    hub = brain.HubBrain(cfg)
    hub._save_session("existing", 1, "")
    execute = Mock(return_value={
        "ok": False, "message": "project is archived",
        "timings": {"turn_start": {"sent_at": 1}},
    })
    monkeypatch.setattr(hub, "_run", execute)
    result = hub.ask("提交一次", sync=False)
    assert not result["ok"]
    execute.assert_called_once()


def test_only_deleting_current_conversation_detaches_session(cfg, monkeypatch):
    hub = brain.HubBrain(cfg)
    execute = Mock(return_value={"ok": True, "answer": "答复", "session_id": "sid"})
    monkeypatch.setattr(hub, "_run", execute)
    older = hub.ask("历史", sync=False)
    hub.reset_session()
    current = hub.ask("当前", sync=False)
    assert conversations.delete_conversation(cfg.state_dir, older["conversation_id"])
    assert hub._load_session() == ("sid", 1, current["conversation_id"])
    assert conversations.delete_conversation(cfg.state_dir, current["conversation_id"])
    assert hub._load_session() == ("", 0, "")
    hub.ask("新话题", sync=False)
    assert execute.call_args.args == ("新话题", "")


def test_codex_uses_most_specific_project_across_pages(tmp_path):
    from say_pilot.hub.appserver import _CodexRun

    def page(name, root, cursor):
        return {"result": {
            "data": [{"id": name, "roots": [{"path": str(root)}]}],
            "nextCursor": cursor,
        }}, ""

    run = _CodexRun.__new__(_CodexRun)
    run.brain = True
    run.cwd = str(tmp_path / "project")
    run._request = Mock(side_effect=[page("parent", tmp_path, "next"), page("child", run.cwd, "")])
    assert run._project_id_for_brain() == "child"
    assert run._request.call_args.args == ("project/list", {"limit": 200, "cursor": "next"})
