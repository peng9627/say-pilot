"""Android 设备选择、ADB 执行与设备作用域证据。

所有动作都必须绑定显式 serial；截图证据同时绑定设备、屏幕状态、旋转、分辨率、
前台应用、会话 epoch 和任务。设备状态变化或执行动作后，旧证据立即失效。
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from enum import StrEnum
import hashlib
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from typing import Any, Callable, Protocol

from .. import task_runtime
from ..types import ErrorCode, SayPilotError
from ..vision.diff import _png_rows


class AndroidError(SayPilotError):
    """手机控制面的稳定错误；保留 code 供 MCP 和审计统一处理。"""

    def __init__(
        self, code: str | ErrorCode, message: str,
        hint: str | None = None, details: dict[str, Any] | None = None,
    ) -> None:
        try:
            parsed = code if isinstance(code, ErrorCode) else ErrorCode(str(code))
        except ValueError:
            parsed = ErrorCode.INTERNAL
        super().__init__(parsed, message, hint, details)


class AndroidState(StrEnum):
    DEVICE = "device"
    UNAUTHORIZED = "unauthorized"
    OFFLINE = "offline"


@dataclass(frozen=True)
class AndroidTarget:
    serial: str
    state: AndroidState
    model: str = ""
    connection: str = "usb"

    def to_dict(self) -> dict[str, str]:
        return {"serial": self.serial, "state": str(self.state),
                "model": self.model, "connection": self.connection}


@dataclass(frozen=True)
class AndroidDeviceState:
    width: int
    height: int
    rotation: int = 0
    foreground_package: str = ""
    screen_on: bool = True
    locked: bool = False
    secure: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "width": self.width, "height": self.height, "rotation": self.rotation,
            "foreground_package": self.foreground_package,
            "screen_on": self.screen_on, "locked": self.locked, "secure": self.secure,
        }


class AndroidBackend(Protocol):
    def list_devices(self) -> list[AndroidTarget]: ...
    def describe(self, serial: str) -> AndroidDeviceState: ...
    def screenshot(self, serial: str) -> bytes: ...
    def tap(self, serial: str, x: int, y: int) -> None: ...
    def swipe(self, serial: str, x1: int, y1: int, x2: int, y2: int, duration_ms: int) -> None: ...
    def input_text(self, serial: str, text: str) -> None: ...
    def nav(self, serial: str, action: str) -> None: ...
    def launch_app(self, serial: str, package: str) -> None: ...


_NAV_KEYS = {"back": "4", "home": "3", "recents": "187", "notification": "83"}
_PACKAGE_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+")
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _validate_text(text: str) -> str:
    if not isinstance(text, str) or not text:
        raise AndroidError(ErrorCode.ANDROID_TEXT_UNSUPPORTED, "输入文本不能为空")
    if len(text) > 500:
        raise AndroidError(ErrorCode.ANDROID_TEXT_UNSUPPORTED, "输入文本超过 500 字符上限")
    if any(ch in "\r\n\x00" for ch in text) or any(ord(ch) < 32 or ord(ch) > 126 for ch in text):
        raise AndroidError(
            ErrorCode.ANDROID_TEXT_UNSUPPORTED,
            "ADB input text 仅支持可打印 ASCII，且不接受换行或控制字符",
            "需要输入中文或富文本时请安装受控输入法桥接，不要用 shell 拼接",
        )
    return text


def _validate_package(package: str) -> str:
    if not isinstance(package, str) or not _PACKAGE_RE.fullmatch(package):
        raise AndroidError(ErrorCode.ANDROID_PACKAGE_NOT_ALLOWED, "应用包名格式不合法")
    return package


class ADBBackend:
    """最小 ADB 适配器；不假定设备存在，所有命令都绑定显式 serial。"""

    def __init__(self, executable: str | None = None) -> None:
        self.executable = executable or shutil.which("adb") or "adb"

    def _run(self, *args: str, binary: bool = False) -> bytes | str:
        try:
            result = subprocess.run(
                [self.executable, *args], capture_output=True,
                timeout=15.0, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise AndroidError(ErrorCode.ANDROID_BACKEND_UNAVAILABLE, f"adb 无法执行：{exc}") from exc
        if result.returncode != 0:
            detail = result.stderr.decode("utf-8", "replace").strip()[-300:]
            raise AndroidError(
                ErrorCode.ANDROID_COMMAND_FAILED, detail or f"adb 退出码 {result.returncode}",
            )
        return result.stdout if binary else result.stdout.decode("utf-8", "replace")

    def list_devices(self) -> list[AndroidTarget]:
        text = str(self._run("devices", "-l"))
        targets: list[AndroidTarget] = []
        for line in text.splitlines():
            parts = line.split()
            if len(parts) < 2 or line.startswith("List of devices") or line.startswith("*"):
                continue
            serial, raw_state = parts[0], parts[1].lower()
            if raw_state == "device":
                state = AndroidState.DEVICE
            elif raw_state == "unauthorized" or raw_state == "no":
                state = AndroidState.UNAUTHORIZED
            else:
                state = AndroidState.OFFLINE
            model = ""
            for item in parts[2:]:
                if item.startswith("model:"):
                    model = item.split(":", 1)[1]
            targets.append(AndroidTarget(
                serial, state, model,
                "wireless" if ":" in serial or "_adb-tls-connect._tcp" in serial.lower() else "usb",
            ))
        return targets

    @staticmethod
    def _flag(text: str, patterns: tuple[str, ...], label: str) -> bool:
        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                return match.group(1).lower() == "true"
        raise AndroidError(
            ErrorCode.ANDROID_STATE_UNAVAILABLE, f"无法从 adb 输出解析{label}",
            "确认设备已解锁并允许 USB 调试后重试",
        )

    def describe(self, serial: str) -> AndroidDeviceState:
        size_text = str(self._run("-s", serial, "shell", "wm", "size"))
        override = re.search(r"Override size:\s*(\d+)x(\d+)", size_text)
        physical = re.search(r"Physical size:\s*(\d+)x(\d+)", size_text)
        match = override or physical
        if not match:
            raise AndroidError(ErrorCode.ANDROID_STATE_UNAVAILABLE, "无法解析设备分辨率")
        width, height = int(match.group(1)), int(match.group(2))
        displays = str(self._run("-s", serial, "shell", "dumpsys", "window", "displays"))
        rotation = None
        for pattern in (
            r"\bmDisplayRotation=ROTATION_(\d+)\b",
            r"\bmRotation=ROTATION_(\d+)\b",
        ):
            rotation_match = re.search(pattern, displays, re.IGNORECASE)
            if rotation_match is not None:
                value = int(rotation_match.group(1))
                if value in (0, 90, 180, 270):
                    rotation = value // 90
                elif value in (0, 1, 2, 3):
                    rotation = value
                else:
                    raise AndroidError(
                        ErrorCode.ANDROID_STATE_UNAVAILABLE, "无法解析设备旋转方向",
                    )
                break
        if rotation is None:
            rotation_match = re.search(r"\brot=(\d+)", displays, re.IGNORECASE)
            if rotation_match is not None:
                rotation = int(rotation_match.group(1)) % 4
        if rotation is None:
            inputs = str(self._run("-s", serial, "shell", "dumpsys", "input"))
            rotation_match = re.search(r"SurfaceOrientation:\s*(\d+)", inputs, re.IGNORECASE)
            if rotation_match is not None:
                rotation = int(rotation_match.group(1)) % 4
        if rotation is None:
            rotation_match = re.search(
                r"(?:InputDeviceOrientation|Orientation):\s*Rotation(\d)\b",
                inputs, re.IGNORECASE,
            )
            if rotation_match is not None:
                rotation = int(rotation_match.group(1)) % 4
        if rotation is None:
            raise AndroidError(ErrorCode.ANDROID_STATE_UNAVAILABLE, "无法解析设备旋转方向")
        power = str(self._run("-s", serial, "shell", "dumpsys", "power"))
        wakefulness = re.search(r"mWakefulness=(\w+)", power)
        if wakefulness is not None:
            screen_on = wakefulness.group(1).lower() == "awake"
        else:
            legacy = re.search(r"mScreenOn=(true|false)", power, re.IGNORECASE)
            if legacy is None:
                raise AndroidError(ErrorCode.ANDROID_STATE_UNAVAILABLE, "无法解析屏幕点亮状态")
            screen_on = legacy.group(1).lower() == "true"
        policy = str(self._run("-s", serial, "shell", "dumpsys", "window", "policy"))
        locked: bool | None = None
        for pattern in (
            r"mKeyguardShowing=(true|false)", r"mShowingLockscreen=(true|false)",
            r"isStatusBarKeyguard=(true|false)", r"\bshowing=(true|false)",
        ):
            found = re.search(pattern, policy, re.IGNORECASE)
            if found is not None:
                locked = found.group(1).lower() == "true"
                break
        windows = str(self._run("-s", serial, "shell", "dumpsys", "window", "windows"))
        if locked is None:
            dreaming = re.search(r"mDreamingLockscreen=(true|false)", windows, re.IGNORECASE)
            if dreaming is not None:
                locked = dreaming.group(1).lower() == "true"
        if locked is None:
            raise AndroidError(ErrorCode.ANDROID_STATE_UNAVAILABLE, "无法解析锁屏状态")
        activity = str(self._run("-s", serial, "shell", "dumpsys", "activity", "activities"))
        foreground = ""
        resumed = re.search(
            r"(?:mResumedActivity|topResumedActivity|ResumedActivity)[^\n]*?\s([A-Za-z][A-Za-z0-9_.]*)/",
            activity,
        )
        if resumed is None:
            focus = re.search(
                r"mCurrentFocus=[^\n]*?\su\d+\s+([A-Za-z][A-Za-z0-9_.]*)/", windows,
            ) or re.search(r"mCurrentFocus=[^\n]*?\s([A-Za-z][A-Za-z0-9_.]*)/", windows)
            resumed = focus
        if resumed is not None:
            foreground = resumed.group(1)
        if not foreground and not locked and screen_on:
            raise AndroidError(ErrorCode.ANDROID_STATE_UNAVAILABLE, "无法解析前台应用包名")
        secure = False
        if foreground:
            for block in re.split(r"\n(?=\s*Window #)", windows):
                if f"u0 {foreground}/" not in block:
                    continue
                flags = re.search(r"\bfl=0x([0-9a-fA-F]+)", block)
                if flags is not None and int(flags.group(1), 16) & 0x2000:
                    secure = True
                break
        return AndroidDeviceState(
            width=width, height=height, rotation=rotation,
            foreground_package=foreground, screen_on=screen_on,
            locked=locked, secure=secure,
        )

    def screenshot(self, serial: str) -> bytes:
        raw = self._run("-s", serial, "exec-out", "screencap", "-p", binary=True)
        if not isinstance(raw, bytes):
            raise AndroidError(ErrorCode.ANDROID_SCREENSHOT_INVALID, "adb 没有返回二进制截图")
        return raw

    def tap(self, serial: str, x: int, y: int) -> None:
        self._run("-s", serial, "shell", "input", "tap", str(x), str(y))

    def swipe(self, serial: str, x1: int, y1: int, x2: int, y2: int, duration_ms: int) -> None:
        self._run("-s", serial, "shell", "input", "swipe",
                  str(x1), str(y1), str(x2), str(y2), str(duration_ms))

    def input_text(self, serial: str, text: str) -> None:
        payload = base64.b64encode(_validate_text(text).encode("ascii")).decode("ascii")
        script = f'input text "$(printf %s {payload} | base64 -d)"'
        self._run("-s", serial, "shell", script)

    def nav(self, serial: str, action: str) -> None:
        key = _NAV_KEYS.get(action)
        if key is None:
            raise AndroidError(ErrorCode.ANDROID_COMMAND_FAILED, f"不支持的导航动作：{action}")
        self._run("-s", serial, "shell", "input", "keyevent", key)

    def launch_app(self, serial: str, package: str) -> None:
        package = _validate_package(package)
        self._run("-s", serial, "shell", "monkey", "-p", package,
                  "-c", "android.intent.category.LAUNCHER", "1")


def _is_mostly_black(rows: list[bytes], width: int, height: int, channels: int) -> bool:
    row_step = max(1, height // 64)
    pixel_step = max(1, width // 64) * channels
    for row in rows[::row_step]:
        for index in range(0, len(row), pixel_step):
            pixel = row[index:index + channels]
            if channels == 1 or channels == 2:
                if pixel and pixel[0] != 0:
                    return False
            elif any(pixel[channel] for channel in range(3)):
                return False
    return True


class AndroidDeviceManager:
    """设备选择、状态复核与证据生命周期；多设备和无授权均 fail closed。"""

    def __init__(
        self, backend: AndroidBackend | None = None, *,
        allowed_packages: set[str] | frozenset[str] | None = None,
        evidence_ttl: float = 30.0, runtime: Any | None = None,
    ) -> None:
        self.backend = backend or ADBBackend()
        self.allowed_packages = frozenset(
            str(item).strip() for item in (allowed_packages or ()) if str(item).strip()
        )
        self.evidence_ttl = max(1.0, min(300.0, float(evidence_ttl)))
        self.runtime = runtime
        self._evidence: dict[str, dict[str, Any]] = {}
        self._lock = threading.RLock()

    @classmethod
    def from_env(cls, runtime: Any | None = None) -> "AndroidDeviceManager":
        packages = {
            item.strip() for item in os.environ.get(
                "SAY_PILOT_ANDROID_ALLOWED_PACKAGES", "",
            ).split(",") if item.strip()
        }
        try:
            ttl = float(os.environ.get("SAY_PILOT_ANDROID_EVIDENCE_TTL_S", "30") or 30)
        except ValueError:
            ttl = 30.0
        return cls(
            ADBBackend(os.environ.get("SAY_PILOT_ANDROID_ADB") or None),
            allowed_packages=packages, evidence_ttl=ttl, runtime=runtime,
        )

    def list_devices(self) -> list[AndroidTarget]:
        try:
            return list(self.backend.list_devices())
        except AndroidError:
            raise
        except (OSError, subprocess.SubprocessError) as exc:
            raise AndroidError(ErrorCode.ANDROID_BACKEND_UNAVAILABLE, f"无法枚举 Android 设备：{exc}") from exc

    def select(self, serial: str | None) -> AndroidTarget:
        if not isinstance(serial, str) or not serial.strip():
            raise AndroidError(
                ErrorCode.ANDROID_DEVICE_REQUIRED,
                "手机操作必须显式传 device_serial",
                "先调用 phone_list_devices 并在每次调用中指定设备 serial",
            )
        target = next((item for item in self.list_devices() if item.serial == serial), None)
        if target is None:
            raise AndroidError(ErrorCode.ANDROID_DEVICE_NOT_FOUND, f"设备 {serial} 不在线")
        if target.state is AndroidState.UNAUTHORIZED:
            raise AndroidError(
                ErrorCode.ANDROID_UNAUTHORIZED, "设备未授权，请在手机上允许 USB 调试",
            )
        if target.state is not AndroidState.DEVICE:
            raise AndroidError(ErrorCode.ANDROID_OFFLINE, f"设备 {serial} 当前不可用：{target.state}")
        return target

    def state(self, serial: str) -> AndroidDeviceState:
        try:
            target = self.select(serial)
            state = self.backend.describe(target.serial)
        except AndroidError:
            self._invalidate_device(serial)
            raise
        except (OSError, subprocess.SubprocessError) as exc:
            self._invalidate_device(serial)
            raise AndroidError(ErrorCode.ANDROID_STATE_UNAVAILABLE, f"无法读取设备状态：{exc}") from exc
        if not isinstance(state, AndroidDeviceState) or state.width <= 0 or state.height <= 0:
            self._invalidate_device(serial)
            raise AndroidError(ErrorCode.ANDROID_STATE_UNAVAILABLE, "设备返回了无效屏幕状态")
        # 即使设备随后恢复原状，已观察到的中断也不能让旧截图重新生效。
        if not state.screen_on or state.locked or state.secure:
            self._invalidate_device(serial)
        return state

    def state_signature(self, serial: str) -> dict[str, Any]:
        return self.state(serial).to_dict()

    def ready_state(
        self, serial: str, *, expected: AndroidDeviceState | None = None,
    ) -> AndroidDeviceState:
        state = self.state(serial)
        if not state.screen_on:
            raise AndroidError(ErrorCode.ANDROID_SCREEN_OFF, "设备屏幕未点亮")
        if state.locked:
            raise AndroidError(
                ErrorCode.ANDROID_LOCKED, "设备已锁屏", "先在手机上解锁后重试",
            )
        if expected is not None and state != expected:
            self._invalidate_device(serial)
            raise AndroidError(
                ErrorCode.ANDROID_STATE_CHANGED, "发送动作前设备状态已变化",
                "重新观察设备并确认动作",
            )
        return state

    def _task_context(self, session: str | None) -> tuple[int | None, str | None, int | None]:
        if self.runtime is None or session is None:
            return None, None, None
        epoch = self.runtime.ledger.epoch(session)
        task = self.runtime.active_task(session)
        if task is None:
            return epoch, None, None
        return epoch, task.task_id, task.generation

    def _prune_locked(self, now: float) -> None:
        for capture_id, evidence in list(self._evidence.items()):
            if now > evidence["expires_at"]:
                self._evidence.pop(capture_id, None)

    def screenshot(self, serial: str, *, session: str | None = None) -> dict[str, Any]:
        before = self.ready_state(serial)
        if before.secure:
            raise AndroidError(
                ErrorCode.ANDROID_SCREEN_PROTECTED,
                "当前前台窗口启用了 FLAG_SECURE，无法获取可操作截图",
            )
        try:
            raw = self.backend.screenshot(serial)
        except (AndroidError, OSError, subprocess.SubprocessError):
            self._invalidate_device(serial)
            raise
        if not isinstance(raw, bytes) or not raw.startswith(_PNG_MAGIC):
            self._invalidate_device(serial)
            raise AndroidError(ErrorCode.ANDROID_SCREENSHOT_INVALID, "设备返回的不是 PNG 截图")
        try:
            width, height, channels, rows = _png_rows(raw)
        except Exception as exc:  # noqa: BLE001 - 不可信 PNG 的解析失败必须统一拒绝
            self._invalidate_device(serial)
            raise AndroidError(
                ErrorCode.ANDROID_SCREENSHOT_INVALID, "设备截图 PNG 无法解析",
                "需要 8bit 非隔行 PNG",
            ) from exc
        state = self.state(serial)
        if state != before:
            self._invalidate_device(serial)
            raise AndroidError(
                ErrorCode.ANDROID_STALE_EVIDENCE,
                "截图期间设备状态已经变化",
                "等界面稳定后重新截图和确认",
            )
        if _is_mostly_black(rows, width, height, channels):
            self._invalidate_device(serial)
            raise AndroidError(
                ErrorCode.ANDROID_SCREEN_PROTECTED,
                "截图几乎全黑，可能是 FLAG_SECURE 或屏幕关闭",
                "先在设备上解锁并确认画面可见，再重新截图",
            )
        digest = hashlib.sha256(raw).hexdigest()
        # 相同画面可以由不同会话或任务观察，截图编号必须独立于内容摘要。
        capture_id = f"phone-{uuid.uuid4().hex}"
        observed_at = time.time()
        epoch, task_id, generation = self._task_context(session)
        evidence = {
            "platform": "android", "device_serial": serial,
            "capture_id": capture_id, "sha256": digest,
            "width": width, "height": height,
            "state_width": state.width, "state_height": state.height,
            "rotation": state.rotation, "foreground_package": state.foreground_package,
            "screen_on": state.screen_on, "locked": state.locked, "secure": state.secure,
            "observed_at": observed_at, "expires_at": observed_at + self.evidence_ttl,
            "session_id": session, "epoch": epoch, "task_id": task_id,
            "generation": generation,
        }
        with self._lock:
            self._prune_locked(observed_at)
            self._evidence[capture_id] = evidence
            for old_id, old in sorted(
                self._evidence.items(), key=lambda item: item[1]["observed_at"],
            )[:-64]:
                self._evidence.pop(old_id, None)
        return {**self._public(evidence), "bytes": raw}

    @staticmethod
    def _public(evidence: dict[str, Any]) -> dict[str, Any]:
        keys = (
            "platform", "device_serial", "capture_id", "sha256", "width", "height",
            "rotation", "foreground_package", "screen_on", "locked", "observed_at",
            "expires_at", "task_id", "generation",
        )
        return {key: evidence[key] for key in keys}

    def _invalidate_device(self, serial: str, *, session: str | None = None) -> None:
        with self._lock:
            for capture_id, evidence in list(self._evidence.items()):
                if evidence["device_serial"] != serial:
                    continue
                if session is not None and evidence.get("session_id") != session:
                    continue
                self._evidence.pop(capture_id, None)

    def invalidate_evidence(self, serial: str, *, session: str | None = None) -> None:
        """动作或异常后画面可能已变化，旧截图证据必须立即失效。"""
        self._invalidate_device(serial, session=session)

    def validate_evidence(
        self, serial: str, capture_id: str, *, session: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(capture_id, str) or not capture_id:
            raise AndroidError(ErrorCode.ANDROID_STALE_EVIDENCE, "capture_id 必须是非空字符串")
        with self._lock:
            evidence = self._evidence.get(capture_id)
            if evidence is None or evidence["device_serial"] != serial:
                raise AndroidError(
                    ErrorCode.ANDROID_STALE_EVIDENCE,
                    "手机截图证据不存在、已失效或属于其他设备",
                    "重新调用 phone_screenshot 并重新确认",
                )
            now = time.time()
            if now > evidence["expires_at"]:
                self._evidence.pop(capture_id, None)
                raise AndroidError(
                    ErrorCode.ANDROID_STALE_EVIDENCE, "手机截图证据已超过有效期",
                    "重新调用 phone_screenshot 并重新确认",
                )
            if session is not None and evidence.get("session_id") != session:
                raise AndroidError(
                    ErrorCode.ANDROID_STALE_EVIDENCE, "手机截图证据属于其他会话",
                    "在当前会话重新截图",
                )
            if self.runtime is not None and session is not None:
                epoch, task_id, generation = self._task_context(session)
                if (evidence.get("epoch") != epoch or task_id != evidence.get("task_id")
                        or evidence.get("generation") != generation):
                    self._evidence.pop(capture_id, None)
                    raise AndroidError(
                        ErrorCode.ANDROID_STALE_EVIDENCE,
                        "手机截图证据属于旧任务或旧 epoch",
                        "新任务必须重新截图和确认",
                    )
            state = self.state(serial)
            if not state.screen_on:
                raise AndroidError(ErrorCode.ANDROID_SCREEN_OFF, "设备屏幕已关闭")
            if state.locked:
                raise AndroidError(
                    ErrorCode.ANDROID_LOCKED, "设备已锁屏", "先解锁设备，再重新截图和确认",
                )
            if state.secure:
                raise AndroidError(
                    ErrorCode.ANDROID_SCREEN_PROTECTED,
                    "当前前台窗口启用了 FLAG_SECURE",
                )
            expected = (
                evidence["state_width"], evidence["state_height"], evidence["rotation"],
                evidence["foreground_package"],
            )
            actual = (state.width, state.height, state.rotation, state.foreground_package)
            if expected != actual:
                self._invalidate_device(serial)
                raise AndroidError(
                    ErrorCode.ANDROID_STALE_EVIDENCE,
                    "设备分辨率、旋转方向或前台应用已经变化",
                    "旧坐标不能投影到新状态，请重新截图和确认",
                    details={"reason": "state_changed"},
                )
            return dict(evidence)

    @staticmethod
    def _coordinate(value: Any, label: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise AndroidError(ErrorCode.ANDROID_OUT_OF_BOUNDS, f"{label} 必须是整数像素坐标")
        return value

    def _dispatch(self, serial: str, send: Callable[..., None], *args: Any) -> None:
        # 最后一次设备复核和任务检查都通过后，才将操作标记为已投递。
        task_runtime.checkpoint("before_dispatch")
        task_runtime.mark_dispatched()
        try:
            send(serial, *args)
        finally:
            # ADB 失败也可能已在设备上生效，同设备的所有会话都需重新观察。
            self._invalidate_device(serial)

    def tap(self, serial: str, capture_id: str, x: int, y: int, *, session: str | None = None) -> dict[str, Any]:
        x = self._coordinate(x, "x")
        y = self._coordinate(y, "y")
        evidence = self.validate_evidence(serial, capture_id, session=session)
        if not (0 <= x < evidence["width"] and 0 <= y < evidence["height"]):
            raise AndroidError(
                ErrorCode.ANDROID_OUT_OF_BOUNDS, "点击坐标超出当前截图边界",
                details={"width": evidence["width"], "height": evidence["height"]},
            )
        self._dispatch(serial, self.backend.tap, x, y)
        return {
            "ok": True, "platform": "android", "device_serial": serial,
            "capture_id": capture_id, "x": x, "y": y, "target_verified": False,
        }

    def swipe(
        self, serial: str, capture_id: str, x1: int, y1: int, x2: int, y2: int,
        duration_ms: int = 300, *, session: str | None = None,
    ) -> dict[str, Any]:
        x1, y1 = self._coordinate(x1, "x1"), self._coordinate(y1, "y1")
        x2, y2 = self._coordinate(x2, "x2"), self._coordinate(y2, "y2")
        if isinstance(duration_ms, bool) or not isinstance(duration_ms, int) or not 1 <= duration_ms <= 10000:
            raise AndroidError(ErrorCode.ANDROID_OUT_OF_BOUNDS, "duration_ms 必须在 1 到 10000 之间")
        evidence = self.validate_evidence(serial, capture_id, session=session)
        for label, x, y in (("起点", x1, y1), ("终点", x2, y2)):
            if not (0 <= x < evidence["width"] and 0 <= y < evidence["height"]):
                raise AndroidError(ErrorCode.ANDROID_OUT_OF_BOUNDS, f"滑动{label}超出当前截图边界")
        self._dispatch(serial, self.backend.swipe, x1, y1, x2, y2, duration_ms)
        return {
            "ok": True, "platform": "android", "device_serial": serial,
            "capture_id": capture_id, "x1": x1, "y1": y1, "x2": x2, "y2": y2,
            "duration_ms": duration_ms, "target_verified": False,
        }

    def input_text(self, serial: str, capture_id: str, text: str, *, session: str | None = None) -> dict[str, Any]:
        text = _validate_text(text)
        self.validate_evidence(serial, capture_id, session=session)
        self._dispatch(serial, self.backend.input_text, text)
        return {
            "ok": True, "platform": "android", "device_serial": serial,
            "capture_id": capture_id, "text_length": len(text),
            "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
            "target_verified": False,
        }

    def nav(
        self, serial: str, action: str, *, session: str | None = None,
        expected_state: AndroidDeviceState | None = None,
    ) -> dict[str, Any]:
        if action not in _NAV_KEYS:
            raise AndroidError(
                ErrorCode.ANDROID_COMMAND_FAILED, f"不支持的导航动作：{action}",
                "可选 back / home / recents / notification",
            )
        self.ready_state(serial, expected=expected_state)
        self._dispatch(serial, self.backend.nav, action)
        return {
            "ok": True, "platform": "android", "device_serial": serial,
            "nav": action, "target_verified": False,
        }

    def launch_app(
        self, serial: str, package: str, *, session: str | None = None,
        expected_state: AndroidDeviceState | None = None,
    ) -> dict[str, Any]:
        package = _validate_package(package)
        if package not in self.allowed_packages:
            raise AndroidError(
                ErrorCode.ANDROID_PACKAGE_NOT_ALLOWED, f"应用包名 {package} 不在白名单",
                "通过 SAY_PILOT_ANDROID_ALLOWED_PACKAGES 配置逗号分隔的允许包名",
            )
        self.ready_state(serial, expected=expected_state)
        self._dispatch(serial, self.backend.launch_app, package)
        return {
            "ok": True, "platform": "android", "device_serial": serial,
            "package": package, "target_verified": False,
        }


__all__ = [
    "ADBBackend", "AndroidBackend", "AndroidDeviceManager", "AndroidDeviceState",
    "AndroidError", "AndroidState", "AndroidTarget",
]
