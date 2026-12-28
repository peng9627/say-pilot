"""open_target 的启动命令构造与错误处理。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

pytest.importorskip("mcp.server.mcpserver")

from say_pilot import mcp_server  # noqa: E402
from say_pilot.types import SayPilotError  # noqa: E402


class _Proc:
    def __init__(self, returncode: int = 0, stderr: str = "", stdout: str = ""):
        self.returncode = returncode
        self.stderr = stderr
        self.stdout = stdout


@pytest.fixture
def cu(tmp_path):
    return mcp_server.SayPilot(screenshot_dir=tmp_path, session_key="alpha")


@pytest.fixture(autouse=True)
def _darwin(monkeypatch):
    monkeypatch.setattr(mcp_server.plat, "MACOS", True)
    monkeypatch.setattr(mcp_server.plat, "WINDOWS", False)


def _capture(monkeypatch, calls: list):
    monkeypatch.setattr(
        mcp_server.subprocess,
        "run",
        lambda command, **kw: calls.append(command) or _Proc(),
    )


def test_open_url_uses_default_browser(monkeypatch, cu):
    calls: list = []
    _capture(monkeypatch, calls)
    out = cu.open_target("https://example.com")
    assert out == {"ok": True, "target": "https://example.com", "app": None}
    assert calls == [["/usr/bin/open", "https://example.com"]]


def test_open_url_with_named_app(monkeypatch, cu):
    calls: list = []
    _capture(monkeypatch, calls)
    cu.open_target("https://example.com", "Google Chrome")
    assert calls == [["/usr/bin/open", "-a", "Google Chrome", "https://example.com"]]


def test_open_app_name(monkeypatch, cu):
    calls: list = []
    _capture(monkeypatch, calls)
    cu.open_target("Google Chrome")
    assert calls == [["/usr/bin/open", "-a", "Google Chrome"]]


def test_open_existing_app_path(monkeypatch, tmp_path, cu):
    calls: list = []
    _capture(monkeypatch, calls)
    app = tmp_path / "Demo.app"
    app.mkdir()
    cu.open_target(str(app))
    assert calls == [["/usr/bin/open", str(app)]]


def test_open_failure_reports_stderr(monkeypatch, cu):
    monkeypatch.setattr(
        mcp_server.subprocess,
        "run",
        lambda command, **kw: _Proc(1, "boom"),
    )
    with pytest.raises(SayPilotError) as err:
        cu.open_target("https://example.com")
    assert "boom" in err.value.message
