"""全局测试隔离。

最重要的一条：**测试绝不许写用户的真实审计日志**。

`dispatcher.dispatch` 现在每次动作都会落一行审计记录，而审计默认路径是平台缓存目录
（macOS `~/Library/Caches/say-pilot/audit.jsonl`，Windows `%LOCALAPPDATA%`）。不加隔离的话，
跑一次测试就往用户的
取证文件里塞几百行假记录，真实的操作痕迹被淹没，等于把审计做废了。
"""

from __future__ import annotations

import os

import pytest

from say_pilot import audit
from say_pilot import platform as plat_mod


@pytest.fixture(autouse=True)
def _fake_macos_capabilities(monkeypatch):
    """把平台能力裁决钉在 macOS 上。

    这套单测最初是给 macOS 写的：它们用假的 Quartz / ApplicationServices
    替换真依赖，验证的是「事件序列、降级链、错误码」这些跨平台契约。
    但真实的 ``sys.platform`` 在 Windows 上是 win32，于是：

    * ``coords`` / ``capture`` 会分派到 SendInput / PrintWindow，替身一次都收不到事件；
    * ``platform.require_*`` 会以「平台不支持」提前拦下，根本走不到被测代码。

    这里只替换**能力判定**（能不能做），不替换实现层；用例仍然自己决定
    用哪个替身。想验证真实的 Windows 分支时，用例可以再用 monkeypatch 覆盖。
    """
    monkeypatch.setattr(plat_mod, "WINDOWS", False, raising=False)
    monkeypatch.setattr(plat_mod, "MACOS", True, raising=False)
    for cap in ("accessibility", "screenshot", "input", "observer", "window_enum"):
        monkeypatch.setattr(plat_mod, f"can_{cap}", lambda: True)

    from say_pilot import interaction, mcp_server, windows
    from say_pilot.vision import capture, coords

    monkeypatch.setattr(coords, "_PLATFORM_OVERRIDE", "mac", raising=False)
    monkeypatch.setattr(capture, "_PLATFORM_OVERRIDE", "mac", raising=False)
    monkeypatch.setattr(windows, "_IMPL_OVERRIDE", "mac", raising=False)
    # 测试使用虚构窗口 ID。前台窗口探测必须显式替换，否则会读到运行测试的
    # 真实桌面窗口，把无关的宿主窗口切换误判成任务接管。
    monkeypatch.setattr(windows, "frontmost_window", lambda: None)
    # 虚构桌面不能混入宿主机的键鼠序号，前一个测试的合成输入宽限期也不能
    # 隐藏本例的接管事件。接管测试自行注入可控的序号变化。
    monkeypatch.setattr(mcp_server, "sample_input_serial", lambda: 0)
    monkeypatch.setattr(interaction, "_synthetic_grace_until", 0.0)


@pytest.fixture(autouse=True, scope="session")
def _isolate_audit_file(tmp_path_factory):
    """把审计输出重定向到会话级临时目录。

    用 session 作用域 + 直接改 ``os.environ``：``audit_path()`` 每次调用都会
    重新读环境变量，因此这个改动对全部用例生效，也让「审计是否真的写盘」
    这类断言可以在自己的用例里用 monkeypatch 再覆盖一次。
    """
    target = tmp_path_factory.mktemp("audit") / "audit.jsonl"
    old = os.environ.get(audit.ENV_PATH)
    os.environ[audit.ENV_PATH] = str(target)
    yield target
    if old is None:
        os.environ.pop(audit.ENV_PATH, None)
    else:
        os.environ[audit.ENV_PATH] = old


@pytest.fixture(autouse=True)
def _isolate_plugin_config(monkeypatch, tmp_path):
    """测试不读取用户真实的 ``say-pilot.conf``。"""
    monkeypatch.setenv("SAY_PILOT_CONFIG", str(tmp_path / "missing-say-pilot.conf"))


@pytest.fixture(autouse=True)
def _isolate_speech_authorization(monkeypatch):
    """模拟转写的会话也会预热，不能让它们排队申请系统语音权限。"""
    from say_pilot.voice.stt import TranscriptionClient

    # 原生客户端的预热和授权协议由各平台专项测试直接验证。
    monkeypatch.setattr(TranscriptionClient, "warm_up", lambda self: None)


@pytest.fixture(autouse=True)
def _isolate_task_state(monkeypatch):
    """单测默认关闭任务状态落盘；持久化用例会显式指向 tmp_path。"""
    monkeypatch.setenv("SAY_PILOT_STATE_FILE", "off")


@pytest.fixture(autouse=True)
def _fake_macos_typing_focus(monkeypatch):
    """默认把 macOS 键盘焦点桩成「正好在可编辑目标上」。

    与 _fake_macos_capabilities 同一约定：单测不在真机上跑，也不依赖
    pyobjc。需要验证拒绝路径的用例会自己覆盖 typing_focus_state，
    这里的默认值只让无关用例走通注入路径。
    """
    from say_pilot.ax import provider

    monkeypatch.setattr(
        provider,
        "typing_focus_state",
        lambda window_id, target=None: {
            "ok": True, "has_focus": True, "in_window": True, "is_edit": True,
            "is_readonly": False, "is_password": False, "writable": True,
            "editable_count": 1, "editable_count_complete": True,
            "role": "AXTextField", "subrole": "", "title": "", "identifier": "",
            "target_identity_known": False, "matches_target": True,
        },
    )
