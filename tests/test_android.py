"""Android 手机控制面：设备选择、截图证据、确认票据、幂等、审计与 MCP 工具面。"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import hashlib
import inspect
import json
import struct
import sys
import zlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from say_pilot.android import (  # noqa: E402
    ADBBackend,
    AndroidDeviceManager,
    AndroidDeviceState,
    AndroidError,
    AndroidState,
    AndroidTarget,
    PhoneService,
)
from say_pilot.task_runtime import TaskRuntime  # noqa: E402
from say_pilot.types import ErrorCode, SayPilotError  # noqa: E402

SERIAL = "emulator-5554"
SESSION = "sess-1"


def _chunk(kind: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data)) + kind + data
        + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    )


def _png(
    width: int = 40, height: int = 30, rgb: tuple[int, int, int] = (120, 180, 240),
) -> bytes:
    row = b"\x00" + bytes(rgb) * width
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(row * height))
        + _chunk(b"IEND", b"")
    )


class FakeBackend:
    def __init__(self, serial: str = SERIAL) -> None:
        self.targets = [AndroidTarget(serial, AndroidState.DEVICE, "Pixel", "usb")]
        self.state = AndroidDeviceState(
            width=1080, height=1920, rotation=0,
            foreground_package="com.example.app",
        )
        self.describe_queue: list[AndroidDeviceState] = []
        self.frame = _png()
        self.calls: list[tuple[Any, ...]] = []
        self.fail: dict[str, Exception] = {}

    def list_devices(self) -> list[AndroidTarget]:
        return list(self.targets)

    def describe(self, serial: str) -> AndroidDeviceState:
        self.calls.append(("describe", serial))
        if self.describe_queue:
            return self.describe_queue.pop(0)
        return self.state

    def screenshot(self, serial: str) -> bytes:
        self.calls.append(("screenshot", serial))
        return self.frame

    def _raise_if(self, name: str) -> None:
        exc = self.fail.get(name)
        if exc is not None:
            raise exc

    def tap(self, serial: str, x: int, y: int) -> None:
        self.calls.append(("tap", serial, x, y))
        self._raise_if("tap")

    def swipe(self, serial: str, x1: int, y1: int, x2: int, y2: int, duration_ms: int) -> None:
        self.calls.append(("swipe", serial, x1, y1, x2, y2, duration_ms))
        self._raise_if("swipe")

    def input_text(self, serial: str, text: str) -> None:
        self.calls.append(("input_text", serial, text))
        self._raise_if("input_text")

    def nav(self, serial: str, action: str) -> None:
        self.calls.append(("nav", serial, action))
        self._raise_if("nav")

    def launch_app(self, serial: str, package: str) -> None:
        self.calls.append(("launch_app", serial, package))
        self._raise_if("launch_app")

    def names(self) -> list[str]:
        return [call[0] for call in self.calls]

    def of(self, name: str) -> list[tuple[Any, ...]]:
        return [call for call in self.calls if call[0] == name]


@pytest.fixture
def phone(monkeypatch, tmp_path):
    monkeypatch.setenv("SAY_PILOT_AUDIT_FILE", str(tmp_path / "audit.jsonl"))
    monkeypatch.delenv("SAY_PILOT_AUDIT_OFF", raising=False)
    backend = FakeBackend()
    runtime = TaskRuntime()
    manager = AndroidDeviceManager(
        backend, allowed_packages={"com.example.app"}, evidence_ttl=30.0,
        runtime=runtime,
    )
    service = PhoneService(runtime, SESSION, manager=manager)
    return SimpleNamespace(
        backend=backend, runtime=runtime, manager=manager, service=service,
        audit=tmp_path / "audit.jsonl",
    )


def _begin(phone, goal: str = "打开设置") -> Any:
    return phone.runtime.begin_task(SESSION, goal)


def _shot(phone) -> dict[str, Any]:
    return phone.service.screenshot(SERIAL)


def _tap_ticket(phone, shot: dict[str, Any], x: int = 5, y: int = 6, **kwargs: Any) -> dict[str, Any]:
    return phone.service.confirm(
        SERIAL, "phone_tap", capture_id=shot["capture_id"], x=x, y=y, **kwargs,
    )


def _raised_code(fn) -> ErrorCode:
    with pytest.raises(AndroidError) as exc:
        fn()
    return exc.value.code


# ---------------------------------------------------------------------------
# 设备选择：多设备、未授权、离线、设备不存在
# ---------------------------------------------------------------------------


def test_select_requires_explicit_serial(phone):
    assert _raised_code(lambda: phone.manager.select(None)) is ErrorCode.ANDROID_DEVICE_REQUIRED
    assert _raised_code(lambda: phone.manager.select("  ")) is ErrorCode.ANDROID_DEVICE_REQUIRED


def test_unknown_unauthorized_and_offline_devices_have_stable_codes(phone):
    assert _raised_code(lambda: phone.manager.select("missing")) is ErrorCode.ANDROID_DEVICE_NOT_FOUND

    phone.backend.targets = [AndroidTarget(SERIAL, AndroidState.UNAUTHORIZED)]
    assert _raised_code(lambda: phone.manager.select(SERIAL)) is ErrorCode.ANDROID_UNAUTHORIZED

    phone.backend.targets = [AndroidTarget(SERIAL, AndroidState.OFFLINE)]
    assert _raised_code(lambda: phone.manager.select(SERIAL)) is ErrorCode.ANDROID_OFFLINE


def test_multiple_devices_never_auto_select(phone):
    phone.backend.targets.append(
        AndroidTarget("R58M123", AndroidState.DEVICE, "Galaxy", "wireless"),
    )
    assert _raised_code(lambda: phone.service.screenshot(None)) is ErrorCode.ANDROID_DEVICE_REQUIRED
    assert phone.manager.select("R58M123").serial == "R58M123"
    shot = phone.service.screenshot("R58M123")
    assert shot["device_serial"] == "R58M123"


def test_list_devices_returns_serial_state_and_connection(phone):
    result = phone.service.list_devices()
    assert result["ok"] is True and result["count"] == 1
    assert result["devices"][0]["serial"] == SERIAL
    assert result["devices"][0]["state"] == "device"


# ---------------------------------------------------------------------------
# 截图证据：绑定、TTL、状态变化、黑屏与非法 PNG
# ---------------------------------------------------------------------------


def test_screenshot_returns_evidence_bound_to_task_and_generation(phone):
    task = _begin(phone)
    shot = _shot(phone)
    assert shot["platform"] == "android"
    assert shot["device_serial"] == SERIAL
    assert shot["capture_id"].startswith("phone-")
    assert (shot["width"], shot["height"]) == (40, 30)
    assert (shot["rotation"], shot["foreground_package"]) == (0, "com.example.app")
    assert shot["task_id"] == task.task_id and shot["generation"] == task.generation
    assert shot["sha256"] == hashlib.sha256(shot["bytes"]).hexdigest()
    evidence = phone.manager.validate_evidence(SERIAL, shot["capture_id"], session=SESSION)
    assert evidence["task_id"] == task.task_id
    assert evidence["epoch"] == task.epoch


def test_screenshot_evidence_has_ttl(phone, monkeypatch):
    clock = {"now": 1_700_000_000.0}
    monkeypatch.setattr("say_pilot.android.device.time.time", lambda: clock["now"])
    _begin(phone)
    shot = _shot(phone)
    clock["now"] += 31.0
    code = _raised_code(
        lambda: phone.manager.validate_evidence(SERIAL, shot["capture_id"], session=SESSION),
    )
    assert code is ErrorCode.ANDROID_STALE_EVIDENCE


def test_screenshot_rejects_locked_screen_off_and_secure_window(phone):
    base = phone.backend.state
    cases = (
        (dataclasses.replace(base, screen_on=False), ErrorCode.ANDROID_SCREEN_OFF),
        (dataclasses.replace(base, locked=True), ErrorCode.ANDROID_LOCKED),
        (dataclasses.replace(base, secure=True), ErrorCode.ANDROID_SCREEN_PROTECTED),
    )
    for state, code in cases:
        phone.backend.state = state
        assert _raised_code(lambda: phone.service.screenshot(SERIAL)) is code


def test_screenshot_rejects_black_or_invalid_png(phone):
    phone.backend.frame = _png(rgb=(0, 0, 0))
    assert _raised_code(lambda: phone.service.screenshot(SERIAL)) is ErrorCode.ANDROID_SCREEN_PROTECTED

    phone.backend.frame = b"not a png"
    assert _raised_code(lambda: phone.service.screenshot(SERIAL)) is ErrorCode.ANDROID_SCREENSHOT_INVALID

    phone.backend.frame = b"\x89PNG\r\n\x1a\n" + b"garbage"
    assert _raised_code(lambda: phone.service.screenshot(SERIAL)) is ErrorCode.ANDROID_SCREENSHOT_INVALID


def test_screenshot_detects_state_change_during_capture(phone):
    before = phone.backend.state
    phone.backend.describe_queue = [before, dataclasses.replace(before, rotation=1)]
    assert _raised_code(lambda: phone.service.screenshot(SERIAL)) is ErrorCode.ANDROID_STALE_EVIDENCE


def test_evidence_detects_rotation_and_foreground_change(phone):
    _begin(phone)
    shot = _shot(phone)
    phone.backend.state = dataclasses.replace(phone.backend.state, rotation=1)
    code = _raised_code(
        lambda: phone.manager.validate_evidence(SERIAL, shot["capture_id"], session=SESSION),
    )
    assert code is ErrorCode.ANDROID_STALE_EVIDENCE
    # 失效后的证据不能被“恢复状态”复活。
    phone.backend.state = dataclasses.replace(phone.backend.state, rotation=0)
    assert _raised_code(
        lambda: phone.manager.validate_evidence(SERIAL, shot["capture_id"], session=SESSION),
    ) is ErrorCode.ANDROID_STALE_EVIDENCE
    shot = _shot(phone)
    phone.backend.state = dataclasses.replace(phone.backend.state, foreground_package="com.other.app")
    assert _raised_code(
        lambda: phone.manager.validate_evidence(SERIAL, shot["capture_id"], session=SESSION),
    ) is ErrorCode.ANDROID_STALE_EVIDENCE


def test_state_change_invalidates_all_captures_for_the_session(phone):
    _begin(phone)
    first = _shot(phone)
    phone.backend.frame = _png(rgb=(80, 160, 220))
    second = _shot(phone)
    phone.backend.state = dataclasses.replace(phone.backend.state, rotation=1)

    assert _raised_code(
        lambda: phone.manager.validate_evidence(SERIAL, first["capture_id"], session=SESSION),
    ) is ErrorCode.ANDROID_STALE_EVIDENCE
    assert _raised_code(
        lambda: phone.manager.validate_evidence(SERIAL, second["capture_id"], session=SESSION),
    ) is ErrorCode.ANDROID_STALE_EVIDENCE


def test_evidence_detects_lock_screen_off_and_secure(phone):
    _begin(phone)
    base = phone.backend.state
    for state, code in (
        (dataclasses.replace(base, locked=True), ErrorCode.ANDROID_LOCKED),
        (dataclasses.replace(base, screen_on=False), ErrorCode.ANDROID_SCREEN_OFF),
        (dataclasses.replace(base, secure=True), ErrorCode.ANDROID_SCREEN_PROTECTED),
    ):
        phone.backend.state = base
        shot = _shot(phone)
        phone.backend.state = state
        assert _raised_code(
            lambda: phone.manager.validate_evidence(SERIAL, shot["capture_id"], session=SESSION),
        ) is code
        phone.backend.state = base
        assert _raised_code(
            lambda: phone.manager.validate_evidence(SERIAL, shot["capture_id"], session=SESSION),
        ) is ErrorCode.ANDROID_STALE_EVIDENCE


def test_evidence_is_bound_to_session_task_and_epoch(phone):
    _begin(phone)
    shot = _shot(phone)
    assert _raised_code(
        lambda: phone.manager.validate_evidence(SERIAL, shot["capture_id"], session="other"),
    ) is ErrorCode.ANDROID_STALE_EVIDENCE
    assert phone.manager.validate_evidence(
        SERIAL, shot["capture_id"], session=SESSION,
    )["capture_id"] == shot["capture_id"]

    shot = _shot(phone)
    _begin(phone, "新任务")
    assert _raised_code(
        lambda: phone.manager.validate_evidence(SERIAL, shot["capture_id"], session=SESSION),
    ) is ErrorCode.ANDROID_STALE_EVIDENCE

    shot = _shot(phone)
    phone.runtime.ledger.advance(SESSION, "test_reset")
    assert _raised_code(
        lambda: phone.manager.validate_evidence(SERIAL, shot["capture_id"], session=SESSION),
    ) is ErrorCode.ANDROID_STALE_EVIDENCE


def test_identical_frames_do_not_overwrite_evidence_of_another_session(phone):
    _begin(phone)
    shot = _shot(phone)
    grant = _tap_ticket(phone, shot)
    phone.runtime.begin_task("other", "第二个任务")
    other = phone.manager.screenshot(SERIAL, session="other")
    assert shot["sha256"] == other["sha256"]
    assert shot["capture_id"] != other["capture_id"]
    assert phone.service.tap(
        SERIAL, shot["capture_id"], 5, 6, confirmation_id=grant["confirmation_id"],
    )["ok"]
    assert _raised_code(
        lambda: phone.manager.validate_evidence(SERIAL, other["capture_id"], session="other"),
    ) is ErrorCode.ANDROID_STALE_EVIDENCE


@pytest.mark.parametrize("offline", [True, False])
def test_unusable_screenshot_invalidates_old_capture(phone, offline):
    _begin(phone)
    shot = _shot(phone)
    if offline:
        phone.backend.targets = []
    else:
        phone.backend.frame = _png(rgb=(0, 0, 0))
    with pytest.raises(AndroidError):
        _shot(phone)
    phone.backend.targets = [AndroidTarget(SERIAL, AndroidState.DEVICE)]
    phone.backend.frame = _png()
    assert _raised_code(
        lambda: phone.manager.validate_evidence(SERIAL, shot["capture_id"], session=SESSION),
    ) is ErrorCode.ANDROID_STALE_EVIDENCE


# ---------------------------------------------------------------------------
# 确认票据与动作执行
# ---------------------------------------------------------------------------


def test_confirm_requires_active_task_and_known_action(phone):
    with pytest.raises(SayPilotError) as exc:
        phone.service.confirm(SERIAL, "phone_tap", capture_id="phone-x", x=1, y=1)
    assert exc.value.code is ErrorCode.UNRESOLVABLE

    _begin(phone)
    with pytest.raises(SayPilotError) as exc:
        phone.service.confirm(SERIAL, "phone_reboot")
    assert exc.value.code is ErrorCode.UNRESOLVABLE


def test_tap_without_confirmation_is_rejected_before_backend(phone):
    _begin(phone)
    shot = _shot(phone)
    assert _raised_code(
        lambda: phone.service.tap(SERIAL, shot["capture_id"], 5, 6),
    ) is ErrorCode.ANDROID_CONFIRM_REQUIRED
    assert phone.backend.of("tap") == []


def test_write_actions_do_not_accept_a_confirmed_boolean(phone):
    for name in ("tap", "swipe", "input_text", "nav", "launch_app", "confirm"):
        params = inspect.signature(getattr(phone.service, name)).parameters
        assert "confirmed" not in params, name


def test_tap_confirm_and_execute_completes_and_invalidates_evidence(phone):
    task = _begin(phone)
    shot = _shot(phone)
    grant = _tap_ticket(phone, shot)
    assert grant["ok"] is True and grant["action"] == "phone_tap"
    assert grant["confirmation_id"] and grant["target_fingerprint"]

    out = phone.service.tap(
        SERIAL, shot["capture_id"], 5, 6, action_id="tap-1",
        confirmation_id=grant["confirmation_id"],
    )
    assert out["ok"] is True
    assert out["task_id"] == task.task_id
    assert out["receipt"]["stage"] == "completed"
    assert phone.backend.of("tap") == [("tap", SERIAL, 5, 6)]
    assert _raised_code(
        lambda: phone.manager.validate_evidence(SERIAL, shot["capture_id"], session=SESSION),
    ) is ErrorCode.ANDROID_STALE_EVIDENCE


def test_android_action_invalidates_other_sessions_on_same_device(phone):
    _begin(phone)
    first = phone.service.screenshot(SERIAL)
    phone.runtime.begin_task("other", "另一个任务")
    phone.backend.frame = _png(rgb=(80, 160, 220))
    second = phone.manager.screenshot(SERIAL, session="other")

    phone.manager.invalidate_evidence(SERIAL, session=SESSION)

    assert _raised_code(
        lambda: phone.manager.validate_evidence(SERIAL, first["capture_id"], session=SESSION),
    ) is ErrorCode.ANDROID_STALE_EVIDENCE
    assert phone.manager.validate_evidence(
        SERIAL, second["capture_id"], session="other",
    )["capture_id"] == second["capture_id"]

    phone.manager.tap(
        SERIAL, second["capture_id"], 5, 6, session="other",
    )
    assert _raised_code(
        lambda: phone.manager.validate_evidence(SERIAL, second["capture_id"], session="other"),
    ) is ErrorCode.ANDROID_STALE_EVIDENCE


def test_confirmation_is_bound_to_coordinates(phone):
    _begin(phone)
    shot = _shot(phone)
    grant = _tap_ticket(phone, shot, 5, 6)
    with pytest.raises(SayPilotError) as exc:
        phone.service.tap(
            SERIAL, shot["capture_id"], 5, 7, confirmation_id=grant["confirmation_id"],
        )
    assert exc.value.code is ErrorCode.RISKY_BLOCKED
    assert phone.backend.of("tap") == []


def test_confirmation_is_bound_to_swipe_parameters(phone):
    _begin(phone)
    shot = _shot(phone)
    grant = phone.service.confirm(
        SERIAL, "phone_swipe", capture_id=shot["capture_id"], x=1, y=2, x2=3, y2=4,
        duration_ms=300,
    )
    with pytest.raises(SayPilotError) as exc:
        phone.service.swipe(
            SERIAL, shot["capture_id"], 1, 2, 3, 4, 500,
            confirmation_id=grant["confirmation_id"],
        )
    assert exc.value.code is ErrorCode.RISKY_BLOCKED
    out = phone.service.swipe(
        SERIAL, shot["capture_id"], 1, 2, 3, 4, 300, action_id="swipe-1",
        confirmation_id=grant["confirmation_id"],
    )
    assert out["ok"] is True
    assert phone.backend.of("swipe") == [("swipe", SERIAL, 1, 2, 3, 4, 300)]


def test_confirmation_is_bound_to_input_text(phone):
    _begin(phone)
    shot = _shot(phone)
    grant = phone.service.confirm(
        SERIAL, "phone_input_text", capture_id=shot["capture_id"], text="hello",
    )
    with pytest.raises(SayPilotError) as exc:
        phone.service.input_text(
            SERIAL, shot["capture_id"], "hellO", confirmation_id=grant["confirmation_id"],
        )
    assert exc.value.code is ErrorCode.RISKY_BLOCKED
    out = phone.service.input_text(
        SERIAL, shot["capture_id"], "hello", action_id="type-1",
        confirmation_id=grant["confirmation_id"],
    )
    assert out["ok"] is True
    assert phone.backend.of("input_text") == [("input_text", SERIAL, "hello")]


def test_confirmation_is_bound_to_device(phone):
    phone.backend.targets.append(AndroidTarget("second-device", AndroidState.DEVICE))
    _begin(phone)
    shot = _shot(phone)
    grant = _tap_ticket(phone, shot)
    assert _raised_code(
        lambda: phone.service.tap(
            "second-device", shot["capture_id"], 5, 6,
            confirmation_id=grant["confirmation_id"],
        ),
    ) is ErrorCode.ANDROID_STALE_EVIDENCE
    assert phone.backend.of("tap") == []


def test_confirmation_from_old_task_or_epoch_is_rejected(phone):
    _begin(phone)
    shot = _shot(phone)
    grant = _tap_ticket(phone, shot)
    _begin(phone, "新任务")
    # 旧截图先因任务变化失效。
    assert _raised_code(
        lambda: phone.service.tap(
            SERIAL, shot["capture_id"], 5, 6, confirmation_id=grant["confirmation_id"],
        ),
    ) is ErrorCode.ANDROID_STALE_EVIDENCE

    fresh = _shot(phone)
    with pytest.raises(SayPilotError) as exc:
        phone.service.tap(
            SERIAL, fresh["capture_id"], 5, 6, confirmation_id=grant["confirmation_id"],
        )
    assert exc.value.code is ErrorCode.RISKY_BLOCKED
    assert phone.backend.of("tap") == []


def test_nav_confirmation_rejects_state_change_after_confirm(phone):
    _begin(phone)
    grant = phone.service.confirm(SERIAL, "phone_nav", nav="back")
    phone.backend.state = dataclasses.replace(
        phone.backend.state, foreground_package="com.other.app",
    )
    with pytest.raises(SayPilotError) as exc:
        phone.service.nav(SERIAL, "back", confirmation_id=grant["confirmation_id"])
    assert exc.value.code is ErrorCode.RISKY_BLOCKED
    assert phone.backend.of("nav") == []


@pytest.mark.parametrize(("action", "params"), [
    ("nav", {"nav": "back"}),
    ("launch_app", {"package": "com.example.app"}),
])
def test_state_change_at_last_check_rejects_before_dispatch(phone, action, params):
    _begin(phone)
    grant = phone.service.confirm(SERIAL, f"phone_{action}", **params)
    before = phone.backend.state
    phone.backend.describe_queue = [
        before, dataclasses.replace(before, foreground_package="com.other.app"),
    ]
    with pytest.raises(AndroidError) as exc:
        getattr(phone.service, action)(
            SERIAL, **params, action_id="state-change", confirmation_id=grant["confirmation_id"],
        )
    assert exc.value.code is ErrorCode.ANDROID_STATE_CHANGED
    assert exc.value.details["receipt"]["stage"] == "rejected"
    assert phone.backend.of(action) == []


def test_lock_at_last_check_rejects_tap_before_dispatch(phone):
    _begin(phone)
    shot = _shot(phone)
    grant = _tap_ticket(phone, shot)
    before = phone.backend.state
    phone.backend.describe_queue = [before, dataclasses.replace(before, locked=True)]
    with pytest.raises(AndroidError) as exc:
        phone.service.tap(
            SERIAL, shot["capture_id"], 5, 6, action_id="locked",
            confirmation_id=grant["confirmation_id"],
        )
    assert exc.value.code is ErrorCode.ANDROID_LOCKED
    assert exc.value.details["receipt"]["stage"] == "rejected"
    assert phone.backend.of("tap") == []


def test_nav_validates_action_and_ready_state(phone):
    _begin(phone)
    assert _raised_code(
        lambda: phone.service.nav(SERIAL, "power", confirmation_id="x"),
    ) is ErrorCode.ANDROID_COMMAND_FAILED

    phone.backend.state = dataclasses.replace(phone.backend.state, locked=True)
    assert _raised_code(
        lambda: phone.service.confirm(SERIAL, "phone_nav", nav="home"),
    ) is ErrorCode.ANDROID_LOCKED

    phone.backend.state = dataclasses.replace(phone.backend.state, locked=False, screen_on=False)
    assert _raised_code(
        lambda: phone.service.confirm(SERIAL, "phone_nav", nav="home"),
    ) is ErrorCode.ANDROID_SCREEN_OFF


def test_nav_confirm_then_execute(phone):
    _begin(phone)
    grant = phone.service.confirm(SERIAL, "phone_nav", nav="home")
    out = phone.service.nav(
        SERIAL, "home", action_id="nav-1", confirmation_id=grant["confirmation_id"],
    )
    assert out["ok"] is True and out["receipt"]["stage"] == "completed"
    assert phone.backend.of("nav") == [("nav", SERIAL, "home")]


def test_launch_app_requires_whitelist_and_valid_package(phone):
    _begin(phone)
    assert _raised_code(
        lambda: phone.service.confirm(SERIAL, "phone_launch_app", package="com.evil.app"),
    ) is ErrorCode.ANDROID_PACKAGE_NOT_ALLOWED
    assert _raised_code(
        lambda: phone.service.confirm(SERIAL, "phone_launch_app", package="com..bad"),
    ) is ErrorCode.ANDROID_PACKAGE_NOT_ALLOWED

    grant = phone.service.confirm(SERIAL, "phone_launch_app", package="com.example.app")
    out = phone.service.launch_app(
        SERIAL, "com.example.app", action_id="launch-1",
        confirmation_id=grant["confirmation_id"],
    )
    assert out["ok"] is True
    assert phone.backend.of("launch_app") == [("launch_app", SERIAL, "com.example.app")]


def test_launch_app_whitelist_defaults_to_empty_and_reads_env(monkeypatch):
    monkeypatch.delenv("SAY_PILOT_ANDROID_ALLOWED_PACKAGES", raising=False)
    assert AndroidDeviceManager.from_env().allowed_packages == frozenset()
    monkeypatch.setenv("SAY_PILOT_ANDROID_ALLOWED_PACKAGES", "com.a.app, com.b.app ,")
    monkeypatch.setenv("SAY_PILOT_ANDROID_EVIDENCE_TTL_S", "45")
    manager = AndroidDeviceManager.from_env()
    assert manager.allowed_packages == frozenset({"com.a.app", "com.b.app"})
    assert manager.evidence_ttl == 45.0


def test_coordinate_validation_rejects_bool_non_int_and_out_of_bounds(phone):
    _begin(phone)
    shot = _shot(phone)
    for x, y in ((True, 1), (1.5, 1), (40, 0), (0, 30), (-1, 0)):
        assert _raised_code(
            lambda x=x, y=y: phone.service.confirm(
                SERIAL, "phone_tap", capture_id=shot["capture_id"], x=x, y=y,
            ),
        ) is ErrorCode.ANDROID_OUT_OF_BOUNDS

    assert _raised_code(
        lambda: phone.service.swipe(
            SERIAL, shot["capture_id"], 1, 2, 3, 4, 10001, confirmation_id="x",
        ),
    ) is ErrorCode.ANDROID_OUT_OF_BOUNDS
    assert _raised_code(
        lambda: phone.service.confirm(
            SERIAL, "phone_swipe", capture_id=shot["capture_id"],
            x=0, y=0, x2=40, y2=0, duration_ms=300,
        ),
    ) is ErrorCode.ANDROID_OUT_OF_BOUNDS


@pytest.mark.parametrize("text", ["", "中文", "line\nbreak", "tab\there", "x" * 501, "a\x00b"])
def test_text_input_rejects_unsupported_text(phone, text):
    _begin(phone)
    shot = _shot(phone)
    assert _raised_code(
        lambda: phone.service.input_text(SERIAL, shot["capture_id"], text),
    ) is ErrorCode.ANDROID_TEXT_UNSUPPORTED


def test_text_input_passes_shell_metacharacters_verbatim_without_auditing_content(phone):
    _begin(phone)
    shot = _shot(phone)
    text = "echo $(whoami) && rm -rf / | cat; `id`"
    grant = phone.service.confirm(
        SERIAL, "phone_input_text", capture_id=shot["capture_id"], text=text,
    )
    out = phone.service.input_text(
        SERIAL, shot["capture_id"], text, action_id="type-1",
        confirmation_id=grant["confirmation_id"],
    )
    assert out["ok"] is True
    assert out["text_length"] == len(text)
    assert out["text_sha256"] == hashlib.sha256(text.encode("utf-8")).hexdigest()
    assert phone.backend.of("input_text") == [("input_text", SERIAL, text)]
    assert text not in json.dumps(out)
    if phone.audit.exists():
        assert text not in phone.audit.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 幂等、uncertain 与危险动作账本
# ---------------------------------------------------------------------------


def test_same_action_id_replays_without_second_side_effect(phone):
    _begin(phone)
    shot = _shot(phone)
    grant = _tap_ticket(phone, shot, 1, 1)
    first = phone.service.tap(
        SERIAL, shot["capture_id"], 1, 1, action_id="act-1",
        confirmation_id=grant["confirmation_id"],
    )
    assert first["ok"] is True
    again = phone.service.tap(
        SERIAL, shot["capture_id"], 1, 1, action_id="act-1",
        confirmation_id=grant["confirmation_id"],
    )
    assert again["idempotent_replay"] is True
    assert again["receipt"]["stage"] == "completed"
    assert len(phone.backend.of("tap")) == 1

    with pytest.raises(SayPilotError) as exc:
        phone.service.tap(
            SERIAL, shot["capture_id"], 2, 2, action_id="act-1",
            confirmation_id=grant["confirmation_id"],
        )
    assert exc.value.code is ErrorCode.IDEMPOTENCY_CONFLICT


def test_backend_exception_becomes_uncertain_and_is_not_retried(phone):
    _begin(phone)
    shot = _shot(phone)
    grant = _tap_ticket(phone, shot, 1, 1)
    phone.runtime.begin_task("other", "另一个任务")
    phone.backend.frame = _png(rgb=(80, 160, 220))
    other = phone.manager.screenshot(SERIAL, session="other")
    phone.backend.fail["tap"] = RuntimeError("adb connection lost")

    out = phone.service.tap(
        SERIAL, shot["capture_id"], 1, 1, action_id="act-boom",
        confirmation_id=grant["confirmation_id"],
    )
    assert out["ok"] is False and out["uncertain"] is True
    assert out["error"] == "ANDROID_RESULT_UNCERTAIN"
    assert out["receipt"]["stage"] == "uncertain"
    assert phone.runtime.status(SESSION)["state"] == "uncertain"
    assert _raised_code(
        lambda: phone.manager.validate_evidence(SERIAL, other["capture_id"], session="other"),
    ) is ErrorCode.ANDROID_STALE_EVIDENCE
    assert _raised_code(
        lambda: phone.manager.validate_evidence(SERIAL, shot["capture_id"], session=SESSION),
    ) is ErrorCode.ANDROID_STALE_EVIDENCE

    again = phone.service.tap(
        SERIAL, shot["capture_id"], 1, 1, action_id="act-boom",
        confirmation_id=grant["confirmation_id"],
    )
    assert again["idempotent_replay"] is True and again["uncertain"] is True
    assert len(phone.backend.of("tap")) == 1


def test_uncertain_path_completes_the_same_execution_once(phone, monkeypatch):
    _begin(phone)
    shot = _shot(phone)
    grant = _tap_ticket(phone, shot, 1, 1)
    phone.backend.fail["tap"] = RuntimeError("adb connection lost")
    calls = {"count": 0}
    complete_action = phone.runtime.complete_action

    def counted_complete(execution, result):
        calls["count"] += 1
        return complete_action(execution, result)

    monkeypatch.setattr(phone.runtime, "complete_action", counted_complete)
    phone.service.tap(
        SERIAL, shot["capture_id"], 1, 1, action_id="act-once",
        confirmation_id=grant["confirmation_id"],
    )

    assert calls["count"] == 1


def test_dispatch_persistence_failure_never_calls_android_backend(phone, monkeypatch):
    _begin(phone)
    shot = _shot(phone)
    grant = _tap_ticket(phone, shot, 1, 1)

    def fail_dispatch(_execution):
        raise OSError("state write failed")

    monkeypatch.setattr(phone.runtime, "mark_dispatched", fail_dispatch)
    with pytest.raises(OSError):
        phone.service.tap(
            SERIAL, shot["capture_id"], 1, 1, action_id="act-no-send",
            confirmation_id=grant["confirmation_id"],
        )

    assert phone.backend.of("tap") == []


def test_same_grant_uncertain_retry_blocked_but_new_confirmation_allowed(phone):
    _begin(phone)
    phone.backend.fail["nav"] = RuntimeError("adb transport dropped")
    grant = phone.service.confirm(SERIAL, "phone_nav", nav="home", uses=2)
    first = phone.service.nav(
        SERIAL, "home", action_id="nav-1", confirmation_id=grant["confirmation_id"],
    )
    assert first["uncertain"] is True

    with pytest.raises(SayPilotError) as exc:
        phone.service.nav(
            SERIAL, "home", action_id="nav-2", confirmation_id=grant["confirmation_id"],
        )
    assert exc.value.code is ErrorCode.NEEDS_USER
    assert len(phone.backend.of("nav")) == 1

    # 用户重新发起任务并重新确认：新票据是新决定，允许在重新观察后继续。
    phone.backend.fail.pop("nav")
    _begin(phone, "重新尝试导航")
    fresh = phone.service.confirm(SERIAL, "phone_nav", nav="home")
    out = phone.service.nav(
        SERIAL, "home", action_id="nav-3", confirmation_id=fresh["confirmation_id"],
    )
    assert out["ok"] is True and out["receipt"]["stage"] == "completed"
    assert len(phone.backend.of("nav")) == 2


# ---------------------------------------------------------------------------
# 审计
# ---------------------------------------------------------------------------


def test_audit_records_android_actions_and_blocks(phone):
    task = _begin(phone)
    shot = _shot(phone)
    grant = _tap_ticket(phone, shot)
    phone.service.tap(
        SERIAL, shot["capture_id"], 5, 6, action_id="audit-1",
        confirmation_id=grant["confirmation_id"],
    )
    shot2 = _shot(phone)
    assert _raised_code(
        lambda: phone.service.tap(SERIAL, shot2["capture_id"], 1, 1, action_id="audit-2"),
    ) is ErrorCode.ANDROID_CONFIRM_REQUIRED

    lines = [json.loads(line) for line in phone.audit.read_text(encoding="utf-8").splitlines() if line]
    events = [item for item in lines if item.get("platform") == "android"]
    assert {"attempt", "done", "blocked"} <= {item["event"] for item in events}
    attempt = next(item for item in events if item["event"] == "attempt")
    assert attempt["device_serial"] == SERIAL and attempt["action"] == "phone_tap"
    assert attempt["task_id"] == task.task_id and attempt["action_id"] == "audit-1"
    assert attempt["capture_id"] == shot["capture_id"]
    blocked = next(item for item in events if item["event"] == "blocked")
    assert blocked["error"] == "ANDROID_CONFIRM_REQUIRED"
    assert shot["bytes"] not in phone.audit.read_bytes()


# ---------------------------------------------------------------------------
# ADB 适配器解析与命令构造
# ---------------------------------------------------------------------------


def _adb_with(outputs: dict[str, str]) -> tuple[ADBBackend, list[tuple[str, ...]]]:
    backend = ADBBackend("/usr/bin/adb")
    calls: list[tuple[str, ...]] = []

    def fake_run(*args: str, binary: bool = False) -> bytes | str:
        calls.append(args)
        joined = " ".join(args)
        for key, value in outputs.items():
            if key in joined:
                return value if not binary else value.encode()
        if binary:
            return b""
        return ""

    backend._run = fake_run  # type: ignore[method-assign]
    return backend, calls


def _describe_outputs(*, secure: bool = True) -> dict[str, str]:
    flags = "0x2000" if secure else "0x800000"
    return {
        "shell wm size": "Physical size: 1080x2400\nOverride size: 720x1600\n",
        "dumpsys window displays": "  mDisplayInfo rotation=1\n  rot=1\n",
        "dumpsys power": "mWakefulness=Awake\n",
        "dumpsys window policy": "mKeyguardShowing=false\n",
        "dumpsys window windows": (
            "  Window #0 Window{1 u0 com.example.app/com.example.app.MainActivity}:\n"
            f"    fl={flags} pfl=0x0 sysui=0\n"
            "  Window #1 Window{2 u0 com.android.systemui/StatusBar}:\n"
            "    fl=0x800000 pfl=0x0 sysui=0\n"
        ),
        "dumpsys activity activities": (
            "  mResumedActivity: ActivityRecord{1 u0 com.example.app/.MainActivity t1}\n"
        ),
    }


def test_adb_describe_parses_size_rotation_lock_foreground_and_secure_flag():
    backend, _ = _adb_with(_describe_outputs(secure=True))
    state = backend.describe(SERIAL)
    assert (state.width, state.height, state.rotation) == (720, 1600, 1)
    assert state.foreground_package == "com.example.app"
    assert state.screen_on is True and state.locked is False
    assert state.secure is True

    backend, _ = _adb_with(_describe_outputs(secure=False))
    assert backend.describe(SERIAL).secure is False


def test_adb_describe_parses_android_16_rotation_labels():
    outputs = _describe_outputs(secure=False)
    for label, expected in (
        ("ROTATION_0", 0),
        ("ROTATION_90", 1),
        ("ROTATION_180", 2),
        ("ROTATION_270", 3),
        ("ROTATION_1", 1),
        ("ROTATION_2", 2),
        ("ROTATION_3", 3),
    ):
        outputs["dumpsys window displays"] = (
            f"  mDisplayRotation={label}\n  mRotation={label}\n"
        )
        backend, _ = _adb_with(outputs)
        assert backend.describe(SERIAL).rotation == expected

    outputs["dumpsys window displays"] = ""
    outputs["dumpsys input"] = "  InputDeviceOrientation: Rotation3\n"
    backend, _ = _adb_with(outputs)
    assert backend.describe(SERIAL).rotation == 3


def test_adb_list_devices_parses_states_model_and_connection():
    backend, _ = _adb_with({
        "devices -l": (
            "List of devices attached\n"
            "emulator-5554 device product:sdk model:Pixel_7 device:emu transport_id:1\n"
            "R58M unauthorized usb:1-1\n"
            "192.168.1.9:5555 device model:Wireless\n"
            "deadbeef offline transport_id:2\n"
        ),
    })
    targets = backend.list_devices()
    assert [(t.serial, t.state) for t in targets] == [
        ("emulator-5554", AndroidState.DEVICE),
        ("R58M", AndroidState.UNAUTHORIZED),
        ("192.168.1.9:5555", AndroidState.DEVICE),
        ("deadbeef", AndroidState.OFFLINE),
    ]
    assert targets[0].model == "Pixel_7" and targets[0].connection == "usb"
    assert targets[2].connection == "wireless"
    backend, _ = _adb_with({
        "devices -l": (
            "List of devices attached\n"
            "adb-EXAMPLE1234-abcdef._adb-tls-connect._tcp device model:SM_S9280\n"
        ),
    })
    assert backend.list_devices()[0].connection == "wireless"


def test_adb_commands_are_serial_scoped_and_text_is_base64_wrapped():
    backend, calls = _adb_with({})
    text = "a b$(id)`x`"
    backend.tap(SERIAL, 10, 20)
    backend.swipe(SERIAL, 1, 2, 3, 4, 500)
    backend.nav(SERIAL, "back")
    backend.launch_app(SERIAL, "com.example.app")
    backend.input_text(SERIAL, text)

    lines = [" ".join(item) for item in calls]
    assert lines[0] == f"-s {SERIAL} shell input tap 10 20"
    assert lines[1] == f"-s {SERIAL} shell input swipe 1 2 3 4 500"
    assert lines[2] == f"-s {SERIAL} shell input keyevent 4"
    assert lines[3] == (
        f"-s {SERIAL} shell monkey -p com.example.app -c android.intent.category.LAUNCHER 1"
    )
    assert text not in lines[4]
    assert "base64 -d" in lines[4]
    assert base64.b64encode(text.encode("ascii")).decode("ascii") in lines[4]


def test_adb_backend_rejects_unsupported_text_and_package():
    backend, _ = _adb_with({})
    assert _raised_code(lambda: backend.input_text(SERIAL, "中文")) is ErrorCode.ANDROID_TEXT_UNSUPPORTED
    assert _raised_code(lambda: backend.launch_app(SERIAL, "com.example; rm")) is ErrorCode.ANDROID_PACKAGE_NOT_ALLOWED
    assert _raised_code(lambda: backend.nav(SERIAL, "power")) is ErrorCode.ANDROID_COMMAND_FAILED


def test_adb_backend_wraps_subprocess_failures(monkeypatch):
    class Result:
        returncode = 1
        stdout = b""
        stderr = b"device offline"

    monkeypatch.setattr(
        "say_pilot.android.device.subprocess.run", lambda *a, **k: Result(),
    )
    backend = ADBBackend("/usr/bin/adb")
    assert _raised_code(lambda: backend.tap(SERIAL, 1, 2)) is ErrorCode.ANDROID_COMMAND_FAILED

    def unavailable(*a, **k):
        raise OSError("adb not found")

    monkeypatch.setattr("say_pilot.android.device.subprocess.run", unavailable)
    assert _raised_code(lambda: backend.tap(SERIAL, 1, 2)) is ErrorCode.ANDROID_BACKEND_UNAVAILABLE


# ---------------------------------------------------------------------------
# MCP 工具面
# ---------------------------------------------------------------------------


def test_mcp_registers_phone_tools_with_expected_annotations():
    from say_pilot.mcp_server import build_server

    tools = {tool.name: tool for tool in asyncio.run(build_server().list_tools())}
    phone_tools = {
        "phone_list_devices", "phone_screenshot", "phone_confirm", "phone_tap",
        "phone_swipe", "phone_input_text", "phone_nav", "phone_launch_app",
        "phone_start_session", "phone_send_instruction", "phone_session_status",
        "phone_session_step", "phone_cancel_session",
    }
    assert phone_tools <= set(tools)
    assert tools["phone_list_devices"].annotations.read_only_hint is True
    assert tools["phone_list_devices"].annotations.idempotent_hint is True
    assert tools["phone_screenshot"].annotations.read_only_hint is True
    assert tools["phone_screenshot"].annotations.idempotent_hint is False
    assert tools["phone_confirm"].annotations.destructive_hint is False
    for name in ("phone_tap", "phone_swipe", "phone_input_text", "phone_nav", "phone_launch_app"):
        assert tools[name].annotations.destructive_hint is True, name
        assert tools[name].annotations.read_only_hint is False, name
    assert tools["phone_session_status"].annotations.read_only_hint is True
    assert tools["phone_session_status"].annotations.idempotent_hint is True
    assert tools["phone_session_step"].annotations.destructive_hint is True
    assert tools["phone_session_step"].annotations.read_only_hint is False
    assert tools["phone_session_step"].annotations.idempotent_hint is True
    for name in ("phone_start_session", "phone_send_instruction", "phone_cancel_session"):
        assert tools[name].annotations.read_only_hint is False, name
    assert tools["phone_cancel_session"].annotations.idempotent_hint is True


def test_phone_screenshot_preserves_wrapped_error(monkeypatch):
    from say_pilot import mcp_server

    def fail(self, device_serial, session_id=None):
        raise AndroidError(ErrorCode.ANDROID_LOCKED, "设备已锁屏")

    monkeypatch.setattr(PhoneService, "screenshot", fail)
    result = asyncio.run(mcp_server.build_server().call_tool(
        "phone_screenshot", {"device_serial": SERIAL},
    ))
    assert result.is_error is True
    assert "ANDROID_LOCKED" in result.content[0].text


def test_phone_tools_are_not_in_builtin_agent_schema():
    from say_pilot.agent import loop

    names = {tool["function"]["name"] for tool in loop.TOOLS}
    assert not any(name.startswith("phone_") for name in names)
    assert not any(name.startswith("phone_") for name in loop._TOOL_PARAMS)
    assert "confirm_action" not in loop._TOOL_PARAMS
