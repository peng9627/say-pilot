"""为跨平台桌面界面提供本机 JSONL 控制通道。

桥接进程承载默认桌面会话、Hub 大脑和云端中继，并通过标准输入输出与界面通信。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
from collections.abc import Mapping
from typing import Any

from ..hub.brain import HubBrain
from ..hub.cloud import CloudRelay
from ..hub.config import HubConfig
from ..hub.voice import HubVoiceLoop
from . import auto, barge_in, echo, full_duplex, registry

DESKTOP_SESSION_KEY = "desktop"
DESKTOP_SESSION_LABEL = "桌面语音"


class VoiceUiBridge:
    def __init__(
        self,
        *,
        interval: float = 0.2,
        start_services: bool = True,
        hub: Any | None = None,
        voice_loop_factory: Any | None = None,
        cloud_relay_factory: Any | None = None,
    ) -> None:
        self.interval = max(0.05, float(interval))
        self._stop = threading.Event()
        self._write_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._snapshot_lock = threading.Lock()
        self._shutdown_lock = threading.Lock()
        self._last_snapshot = ""
        self._shutdown_started = False
        self._hub = hub
        self._service_config: HubConfig | None = None
        self._service_error = ""
        self._voice_loop: Any | None = None
        self._voice_loop_factory = voice_loop_factory or HubVoiceLoop
        self._cloud: Any | None = None
        self._cloud_thread: Any | None = None
        self._cloud_relay_factory = cloud_relay_factory or CloudRelay
        self._cloud_status: dict[str, Any] = {
            "configured": False,
            "started": False,
            "url": "",
            "error": "",
        }
        self._desktop_state: dict[str, Any] = {
            "running": False,
            "transcribing": False,
            "sending": False,
            "last_transcript": "",
            "last_result": None,
            "last_error": "",
            "last_event": "",
            "message": "",
            "stt_provider": "",
        }
        if hub is None and start_services:
            self._start_services()

    def emit(self, payload: Mapping[str, Any]) -> None:
        line = json.dumps(dict(payload), ensure_ascii=False, separators=(",", ":"))
        with self._write_lock:
            try:
                sys.stdout.write(line + "\n")
                sys.stdout.flush()
            except (BrokenPipeError, OSError):
                self._stop.set()

    def _configure_hub(self, cfg: HubConfig, hub: Any) -> None:
        with self._state_lock:
            self._service_config = cfg
            self._hub = hub
            cloud_configured = bool(cfg.cloud_url and cfg.cloud_token)
            self._cloud_status.update({
                "configured": cloud_configured,
                "started": False,
                "url": cfg.cloud_url or "",
                "error": "",
            })
        if not cloud_configured:
            return
        try:
            relay = self._cloud_relay_factory(cfg, hub)
            thread = relay.start()
        except Exception as exc:  # noqa: BLE001 - 云端失败不能拖垮本地语音
            with self._state_lock:
                self._cloud_status["error"] = str(exc)
            return
        with self._state_lock:
            self._cloud = relay
            self._cloud_thread = thread
            self._cloud_status["started"] = True

    def _start_services(self) -> None:
        try:
            cfg = HubConfig.load()
            hub = HubBrain(cfg)
        except Exception as exc:  # noqa: BLE001 - 配置错误通过界面提示
            self._service_error = f"桌面语音服务不可用：{exc}"
            return
        self._configure_hub(cfg, hub)

    def _services_snapshot(self) -> dict[str, Any]:
        with self._state_lock:
            cloud = dict(self._cloud_status)
            service_error = self._service_error
        thread = self._cloud_thread
        if cloud.get("started") and thread is not None:
            cloud["running"] = bool(getattr(thread, "is_alive", lambda: False)())
        else:
            cloud["running"] = bool(cloud.get("started"))
        return {"cloud": cloud, "error": service_error}

    def _desktop_row(self) -> dict[str, Any]:
        with self._state_lock:
            state = dict(self._desktop_state)
            loop = self._voice_loop
            service_error = self._service_error if self._hub is None else ""
        loop_running = bool(loop is not None and getattr(loop, "running", False))
        state["running"] = bool(state.get("running") and loop_running)
        if service_error:
            state["last_error"] = service_error
            state["message"] = service_error
        return {
            "session_key": DESKTOP_SESSION_KEY,
            "thread_id": None,
            "project": DESKTOP_SESSION_LABEL,
            "created_at": "",
            "pinned": True,
            "kind": "desktop",
            **state,
            "status": "listening" if state["running"] else "stopped",
        }

    @staticmethod
    def _session_rows() -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for entry in registry.visible_sessions():
            key = str(entry.get("session_key") or "")
            if not key:
                continue
            state = entry.get("state")
            if not isinstance(state, dict):
                state = auto.status(key, thread_id=entry.get("thread_id"))
            row = {
                "session_key": key,
                "thread_id": entry.get("thread_id"),
                "project": entry.get("project"),
                "created_at": entry.get("created_at"),
                **state,
            }
            rows.append(row)
        rows.sort(key=lambda item: str(item.get("created_at") or item.get("updated_at") or ""))
        return rows

    def snapshot(self, *, force: bool = False) -> list[dict[str, Any]]:
        rows = [self._desktop_row(), *self._session_rows()]
        payload = {"type": "snapshot", "sessions": rows, "services": self._services_snapshot()}
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        with self._snapshot_lock:
            if force or encoded != self._last_snapshot:
                self._last_snapshot = encoded
                self.emit(payload)
        return rows

    def _on_voice_event(self, event: Mapping[str, Any]) -> None:
        kind = str(event.get("type") or "")
        text = str(event.get("text") or "")
        with self._state_lock:
            state = self._desktop_state
            if kind == "transcript":
                state.update({
                    "transcribing": False,
                    "sending": False,
                    "last_transcript": text,
                    "last_error": "",
                    "message": "",
                    "last_event": "transcript",
                })
                state.pop("stream_text", None)
            elif kind == "thinking":
                state.update({
                    "transcribing": False,
                    "sending": True,
                    "last_error": "",
                    "message": "",
                    "last_event": "thinking",
                })
                state.pop("stream_text", None)
            elif kind == "brain.turn.started":
                state["sending"] = True
            elif kind == "brain.text.delta":
                if text:
                    stream = str(state.get("stream_text") or "") + text
                    state.update({
                        "stream_text": stream,
                        "sending": True,
                        "last_error": "",
                        "message": "",
                        "last_event": "delta",
                        "last_result": {"ok": True, "message": stream, "streaming": True},
                    })
            elif kind == "answer":
                state.update({
                    "sending": False,
                    "transcribing": False,
                    "last_result": {"ok": True, "message": text},
                    "last_error": "",
                    "message": "",
                    "last_event": "answer",
                })
                state.pop("stream_text", None)
            elif kind == "brain.stopped":
                state["sending"] = False
            elif kind == "error":
                message = str(event.get("message") or event.get("error") or "语音处理失败")
                state.update({
                    "sending": False,
                    "transcribing": False,
                    "last_error": message,
                    "message": message,
                    "last_event": "error",
                })
            elif kind == "stopped":
                state.update({
                    "running": False,
                    "sending": False,
                    "transcribing": False,
                    "message": "",
                    "last_event": "stopped",
                })

    def _desktop_loop(self) -> Any | None:
        with self._state_lock:
            if self._voice_loop is not None:
                return self._voice_loop
            if self._hub is None:
                return None
            self._voice_loop = self._voice_loop_factory(
                self._hub,
                speak_reply=True,
                on_event=self._on_voice_event,
                session_key=DESKTOP_SESSION_KEY,
                source="desktop",
                forward_brain_events=True,
            )
            return self._voice_loop

    def _toggle_desktop(self, starting: bool | None = None) -> dict[str, Any]:
        with self._state_lock:
            was_running = bool(self._desktop_state.get("running"))
            loop = self._voice_loop
        running = was_running and bool(getattr(loop, "running", False))
        if starting is False or (starting is None and running):
            self._stop_desktop()
            self.snapshot(force=True)
            return {"ok": True, "running": False, "status": "stopped"}
        if starting is True and running:
            return {"ok": True, "running": True, "status": "listening", "session_key": DESKTOP_SESSION_KEY}
        loop = self._desktop_loop()
        if loop is None:
            message = self._service_error or "Hub 大脑没有启动"
            return {"ok": False, "error": "HUB_UNAVAILABLE", "message": message}
        if getattr(loop, "running", False):
            wait = getattr(loop, "wait", None)
            if callable(wait):
                wait(0.5)
            if getattr(loop, "running", False):
                return {"ok": False, "error": "VOICE_STOPPING", "message": "监听正在停止，请稍后再试"}
        started = bool(loop.start())
        if not started:
            wait = getattr(loop, "wait", None)
            if callable(wait):
                wait(0.5)
            started = bool(loop.start())
        if not started:
            return {"ok": False, "error": "VOICE_START_FAILED", "message": "无法开始监听，请稍后再试"}
        with self._state_lock:
            self._desktop_state.update({
                "running": True,
                "sending": False,
                "transcribing": False,
                "last_transcript": "",
                "last_result": None,
                "last_error": "",
                "last_event": "listening",
                "message": "",
            })
            self._desktop_state.pop("stream_text", None)
        self.snapshot(force=True)
        return {
            "ok": True,
            "running": True,
            "status": "listening",
            "session_key": DESKTOP_SESSION_KEY,
        }

    def _stop_desktop(self, *, clear: bool = False) -> None:
        with self._state_lock:
            loop = self._voice_loop
        if loop is not None and getattr(loop, "running", False):
            loop.stop()
        with self._state_lock:
            self._desktop_state.update({
                "running": False,
                "sending": False,
                "transcribing": False,
            })
            if clear:
                self._desktop_state.update({
                    "last_transcript": "",
                    "last_result": None,
                    "last_error": "",
                    "last_event": "",
                    "message": "",
                })
                self._desktop_state.pop("stream_text", None)

    @staticmethod
    def _entry_for(payload: Mapping[str, Any]) -> dict[str, Any]:
        key = str(payload.get("session_key") or "").strip()
        if key:
            return registry.read_entry(key)
        thread_id = str(payload.get("thread_id") or "").strip()
        if thread_id:
            for entry in registry.entries():
                if str(entry.get("thread_id") or "") == thread_id:
                    return entry
        visible = registry.visible_sessions()
        return visible[0] if visible else {}

    @staticmethod
    def _interrupt(session_key: str | None) -> bool:
        key = session_key or full_duplex.DEFAULT_SESSION_KEY
        try:
            barge_in.arm(session_key)
        except OSError:
            pass
        try:
            full_duplex.interrupt_listener(key)
        except OSError:
            pass
        try:
            return bool(echo.interrupt(session_key))
        except OSError:
            return False

    def _shutdown_services(self, *, wait: bool = False) -> None:
        with self._shutdown_lock:
            if self._shutdown_started:
                return
            self._shutdown_started = True
            loop = self._voice_loop
            relay = self._cloud
        if loop is not None:
            try:
                loop.stop()
            except Exception:  # noqa: BLE001 - 退出时尽力释放后台资源
                pass

        def stop_relay() -> None:
            if relay is None:
                return
            try:
                relay.stop()
            except Exception:  # noqa: BLE001
                pass

        if wait:
            if loop is not None:
                waiter = getattr(loop, "wait", None)
                if callable(waiter):
                    waiter(0.5)
            stop_relay()
        elif relay is not None:
            threading.Thread(target=stop_relay, daemon=True, name="say-pilot-ui-stop-cloud").start()

    def _desktop_command(self, action: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        if action == "toggle":
            return self._toggle_desktop(payload.get("starting"))
        if action == "interrupt":
            interrupted = self._interrupt(DESKTOP_SESSION_KEY)
            return {"ok": interrupted, "interrupted": interrupted}
        if action == "close_session":
            self._interrupt(DESKTOP_SESSION_KEY)
            self._stop_desktop(clear=True)
            self.snapshot(force=True)
            return {
                "ok": True,
                "pinned": True,
                "message": "桌面会话已清空，固定入口会保留",
            }
        return {"ok": False, "error": "UNKNOWN_ACTION", "message": f"未知界面命令：{action}"}

    def command(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        action = str(payload.get("action") or "").strip()
        if action == "snapshot":
            return {"ok": True, "sessions": self.snapshot(force=True)}

        if action == "close_window":
            self._shutdown_services()
            registry.mark_panel_closed()
            registry.mark_all_closed()
            interrupted = self._interrupt(None)
            result = auto.stop_all()
            self.snapshot(force=True)
            self._stop.set()
            return {"ok": bool(result.get("ok", True)), "interrupted": interrupted, **result}

        requested_key = str(payload.get("session_key") or "").strip()
        if requested_key == DESKTOP_SESSION_KEY or (
            not requested_key and action in {"toggle", "interrupt", "close_session"}
        ):
            return self._desktop_command(action, payload)

        entry = self._entry_for(payload)
        key = str(payload.get("session_key") or entry.get("session_key") or "").strip() or None
        thread_id = str(payload.get("thread_id") or entry.get("thread_id") or "").strip() or None

        if action == "toggle":
            if not key or not thread_id:
                return {"ok": False, "error": "SESSION_NOT_FOUND", "message": "没有找到语音会话"}
            current = auto.status(key, thread_id=thread_id)
            starting = payload.get("starting")
            if isinstance(starting, bool) and starting == bool(current.get("running")):
                result = current
            elif current.get("running"):
                result = auto.stop(key, thread_id=thread_id)
            else:
                result = auto.start(
                    thread_id=thread_id,
                    language=payload.get("language"),
                    session_key=key,
                    project=entry.get("project"),
                    wait_until_ready=False,
                )
            self.snapshot(force=True)
            return result

        if action == "interrupt":
            interrupted = self._interrupt(key)
            return {"ok": interrupted, "interrupted": interrupted}

        if action == "close_session":
            if not key:
                return {"ok": False, "error": "SESSION_NOT_FOUND", "message": "没有找到语音会话"}
            registry.mark_closed(key)
            self._interrupt(key)
            result = auto.stop(key, thread_id=thread_id)
            self.snapshot(force=True)
            return {"ok": bool(result.get("ok")), **result}

        return {"ok": False, "error": "UNKNOWN_ACTION", "message": f"未知界面命令：{action}"}

    def poll(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.snapshot()
            except Exception as exc:  # noqa: BLE001 - 界面桥接不能静默退出
                self.emit({"type": "error", "message": f"读取语音状态失败：{exc}"})

    def run(self) -> int:
        poller = threading.Thread(target=self.poll, name="say-pilot-ui-state", daemon=True)
        poller.start()
        self.snapshot(force=True)
        try:
            for line in sys.stdin:
                if self._stop.is_set():
                    break
                raw = line.strip()
                if not raw:
                    continue
                try:
                    payload = json.loads(raw)
                except json.JSONDecodeError as exc:
                    self.emit({"type": "error", "message": f"界面命令不是有效 JSON：{exc}"})
                    continue
                if not isinstance(payload, dict):
                    self.emit({"type": "error", "message": "界面命令必须是 JSON 对象"})
                    continue
                try:
                    result = self.command(payload)
                except Exception as exc:  # noqa: BLE001 - 把桥接错误显示给用户
                    result = {"ok": False, "error": type(exc).__name__, "message": str(exc)}
                    self.emit({"type": "error", "message": result["message"]})
                self.emit({
                    "type": "command_result",
                    "id": payload.get("id"),
                    "action": payload.get("action"),
                    **result,
                })
                if self._stop.is_set():
                    break
        except (KeyboardInterrupt, BrokenPipeError, OSError):
            pass
        finally:
            self._stop.set()
            self._shutdown_services()
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="say-pilot 跨平台桌面 UI 桥接进程")
    parser.add_argument("--interval", type=float, default=0.2, help="状态轮询间隔秒数")
    args = parser.parse_args(argv)
    return VoiceUiBridge(interval=args.interval).run()


if __name__ == "__main__":
    raise SystemExit(main())
