"""用打包入口运行真实子进程，但不启动麦克风、桌面操作或外部服务。"""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from say_pilot.hub import tasks
from say_pilot.voice import widget_host


ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "packaging" / "voice_ui_entry.py"


@pytest.fixture
def launch(tmp_path):
    def run(*args, data=b"", encoding="utf-8"):
        env = {key: value for key, value in os.environ.items() if not key.startswith("SAY_PILOT_")}
        env.update(
            HOME=str(tmp_path),
            USERPROFILE=str(tmp_path),
            LOCALAPPDATA=str(tmp_path),
            SAY_PILOT_CONFIG=str(tmp_path / "say-pilot.conf"),
            SAY_PILOT_HOME=str(tmp_path),
            SAY_PILOT_HUB_STATE_DIR=str(tmp_path / "state"),
            PYTHONIOENCODING=encoding,
            PYTHONPATH=str(ROOT / "src"),
        )
        return subprocess.run(
            [sys.executable, str(ENTRY), *args], cwd=tmp_path, env=env,
            input=data, capture_output=True, timeout=15,
        )
    return run


def test_bridge_jsonl_always_uses_utf8(launch):
    request = {"action": "get_settings", "id": "设置🎙"}
    result = launch(data=(json.dumps(request, ensure_ascii=False) + "\n").encode(), encoding="ascii")
    assert result.returncode == 0, result.stderr
    messages = [json.loads(line) for line in result.stdout.splitlines()]
    assert any(m.get("id") == request["id"] and m.get("ok") for m in messages)


def test_frozen_task_reaches_runner(launch, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    result = launch(*tasks._runner_command("t12345678")[1:])
    # 任务文件不存在，runner 应返回 1。若被桥接参数解析器拒绝则会返回 2。
    assert result.returncode == 1 and b"t12345678" in result.stderr


@pytest.mark.parametrize("command", ["widget", "auto"])
def test_frozen_voice_subcommands_reach_cli(launch, command):
    args = widget_host.widget_command(panel=False)[1:3]
    result = launch(*args, command, "--help")
    assert result.returncode == 0, result.stderr
    assert b"--language" in result.stdout
