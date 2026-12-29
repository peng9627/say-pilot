"""hub 的置顶悬浮窗：手动开始/暂停连续语音，并显示大脑回复。"""

from __future__ import annotations

import queue
import sys
import threading
import time
import tkinter as tk
import webbrowser
from tkinter import filedialog, messagebox
from pathlib import Path
from typing import Any, Callable

from ..voice.endpoint import CONTINUOUS_MAX_SECONDS
from . import approvals, conversations
from .voice import HubVoiceLoop

BG = "#111827"
PANEL = "#1F2937"
BORDER = "#374151"
TEXT = "#F3F4F6"
MUTED = "#D1D5DB"
START = "#2563EB"
START_HOVER = "#1D4ED8"
STOP = "#B45309"
STOP_HOVER = "#92400E"


def _ui_font() -> str:
    return "PingFang SC" if sys.platform == "darwin" else "Microsoft YaHei UI"


class _FlatButton(tk.Label):
    """自定义平面按钮：macOS 原生 tk.Button 会忽略自定义底色，导致文字看不清。"""

    def __init__(
        self,
        master: tk.Misc,
        *,
        text: str,
        command: Callable[[], None],
        bg: str,
        fg: str,
        activebackground: str,
        activeforeground: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            master,
            text=text,
            bg=bg,
            fg=fg,
            takefocus=1,
            highlightthickness=1,
            highlightbackground=bg,
            highlightcolor=TEXT,
            cursor="hand2",
            **kwargs,
        )
        self._command = command
        self._normal_bg = bg
        self._normal_fg = fg
        self._hover_bg = activebackground
        self._hover_fg = activeforeground or fg
        self._hovering = False
        self._pressed = False
        self._enabled = True
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Return>", self._on_key)
        self.bind("<space>", self._on_key)

    def set_text(self, text: str) -> None:
        self.configure(text=text)

    def set_colors(self, bg: str, activebackground: str) -> None:
        self._normal_bg = bg
        self._hover_bg = activebackground
        self._paint()

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)
        if not self._enabled:
            self._hovering = False
            self._pressed = False
        self.configure(
            takefocus=1 if self._enabled else 0,
            cursor="hand2" if self._enabled else "arrow",
        )
        self._paint()

    def _paint(self) -> None:
        if not self._enabled:
            self.configure(
                bg=self._normal_bg,
                fg="#6B7280",
                highlightbackground=self._normal_bg,
            )
            return
        active = self._hovering or self._pressed
        bg = self._hover_bg if active else self._normal_bg
        fg = self._hover_fg if active else self._normal_fg
        self.configure(bg=bg, fg=fg, highlightbackground=bg)

    def _on_key(self, _event: Any) -> None:
        if self._enabled:
            self._command()

    def _on_enter(self, _event: Any) -> None:
        if not self._enabled:
            return
        self._hovering = True
        self._paint()

    def _on_leave(self, _event: Any) -> None:
        self._hovering = False
        self._pressed = False
        self._paint()

    def _on_press(self, _event: Any) -> None:
        if not self._enabled:
            return
        self.focus_set()
        self._pressed = True
        self._paint()

    def _on_release(self, event: Any) -> None:
        inside = 0 <= event.x < self.winfo_width() and 0 <= event.y < self.winfo_height()
        was_pressed = self._pressed
        self._pressed = False
        self._paint()
        if was_pressed and inside:
            self._command()


class HubWidget:
    def __init__(
        self,
        hub: Any,
        *,
        max_seconds: float = CONTINUOUS_MAX_SECONDS,
        device: int | str | None = None,
        language: str | None = None,
        speak_reply: bool = True,
        on_open_web: Callable[[], None] | None = None,
        open_web_label: str = "打开网页",
        local_web: Any | None = None,
    ) -> None:
        self.hub = hub
        self.max_seconds = max_seconds
        self.device = device
        self.language = language
        self.speak_reply = speak_reply
        self.on_open_web = on_open_web
        self.open_web_label = open_web_label
        self.local_web = local_web
        self._local_web_busy = False
        self._local_web_pending_action = ""
        self._local_web_error = ""
        self._local_web_button: _FlatButton | None = None
        self._local_web_open_button: _FlatButton | None = None
        self._web_status: tk.Label | None = None
        self._web_panel: tk.Frame | None = None
        self._cloud_web_button: _FlatButton | None = None
        self._settings_button: _FlatButton | None = None
        self._settings_window: tk.Toplevel | None = None
        self._settings_agent = "codex"
        self._settings_agent_initial = "codex"
        self._settings_agent_buttons: dict[str, _FlatButton] = {}
        self._settings_model_entry: tk.Entry | None = None
        self._settings_workspace_entry: tk.Entry | None = None
        self._settings_project_entry: tk.Entry | None = None
        self._settings_error: tk.Label | None = None
        self._answer_text = "大脑：—"
        self._transcript_text = "你：—"
        self._answer_streaming = False
        self._stream_text = ""
        self._stream_activities: list[dict[str, Any]] = []
        self._base_width = 460 if local_web is not None else 420
        self._base_height = 400 if local_web is not None else 330
        self._queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self._loop: HubVoiceLoop | None = None
        self._listening = False
        self._history_window: tk.Toplevel | None = None
        self._history_list: tk.Listbox | None = None
        self._history_text: tk.Text | None = None
        self._history_title: tk.Label | None = None
        self._history_status: tk.Label | None = None
        self._history_ids: list[str] = []
        self._history_selected_id = ""
        self._history_signature = ""
        self._history_detail_signature = ""
        self._history_after_id: str | None = None
        self._history_deleting = False
        self._pending_approvals: list[dict[str, Any]] = []
        self._approval_signature = ""
        self._approval_poll_counter = 0
        add_listener = getattr(hub, "add_listener", None)
        if callable(add_listener):
            add_listener(self._on_event)

        self._root = tk.Tk()
        self._root.title("say-pilot hub")
        self._root.geometry(f"{self._base_width}x{self._base_height}")
        self._root.minsize(self._base_width, self._base_height - 10)
        self._root.configure(bg=BG)
        try:
            self._root.attributes("-topmost", True)
        except tk.TclError:
            pass
        family = _ui_font()
        self._family = family
        self._root.option_add("*Font", (family, 12))
        self._build(family)
        self._root.protocol("WM_DELETE_WINDOW", self._close)
        self._root.bind("<Escape>", lambda _event: self._toggle())
        if sys.platform == "darwin":
            try:
                self._root.createcommand("::tk::mac::Quit", self._close)
            except tk.TclError:
                pass
        self._root.after(100, self._poll)

    def _build(self, family: str) -> None:
        header = tk.Frame(self._root, bg=BG)
        header.pack(fill="x", padx=14, pady=(12, 4))
        agent = getattr(self.hub, "cfg", None)
        agent_name = getattr(agent, "agent", "")
        project_name = Path(str(getattr(agent, "project", ""))).name
        self._title_label = tk.Label(
            header,
            text=f"say-pilot hub · 大脑 {agent_name}",
            bg=BG,
            fg=TEXT,
            font=(family, 13, "bold"),
            anchor="w",
        )
        self._title_label.pack(side="left")
        self._project_label = tk.Label(
            header,
            text=project_name,
            bg=BG,
            fg=MUTED,
            font=(family, 10),
            anchor="e",
        )
        self._project_label.pack(side="right")

        footer = tk.Frame(self._root, bg=BG)
        footer.pack(side="bottom", fill="x", padx=14, pady=(8, 12))
        self._footer = footer
        primary = tk.Frame(footer, bg=BG)
        primary.pack(fill="x")
        secondary = tk.Frame(footer, bg=BG)
        secondary.pack(fill="x", pady=(6, 0))
        self._button = _FlatButton(
            primary,
            text="开始聆听",
            command=self._toggle,
            bg=START,
            fg=TEXT,
            activebackground=START_HOVER,
            activeforeground=TEXT,
            padx=12,
            pady=3,
            font=(family, 10, "bold"),
        )
        self._button.pack(side="left")
        self._stop_brain_button = _FlatButton(
            primary,
            text="停止大脑",
            command=self._stop_brain,
            bg=STOP,
            fg=TEXT,
            activebackground=STOP_HOVER,
            activeforeground=TEXT,
            padx=10,
            pady=3,
            font=(family, 10),
        )
        self._stop_brain_button.pack(side="left", padx=(6, 0))
        self._settings_button = _FlatButton(
            primary,
            text="设置",
            command=self._open_settings,
            bg=PANEL,
            fg=TEXT,
            activebackground=BORDER,
            activeforeground=TEXT,
            padx=10,
            pady=3,
            font=(family, 10),
        )
        self._settings_button.pack(side="left", padx=(6, 0))
        _FlatButton(
            primary,
            text="关闭",
            command=self._close,
            bg=BG,
            fg=MUTED,
            activebackground=BORDER,
            activeforeground=TEXT,
            padx=8,
            pady=3,
            font=(family, 10),
        ).pack(side="right")
        if self.on_open_web is not None:
            self._cloud_web_button = _FlatButton(
                secondary,
                text=self.open_web_label,
                command=self.on_open_web,
                bg=PANEL,
                fg=TEXT,
                activebackground=BORDER,
                activeforeground=TEXT,
                padx=10,
                pady=3,
                font=(family, 10),
            )
            self._cloud_web_button.pack(side="left")
        _FlatButton(
            secondary,
            text="历史",
            command=self._open_history,
            bg=PANEL,
            fg=TEXT,
            activebackground=BORDER,
            activeforeground=TEXT,
            padx=10,
            pady=3,
            font=(family, 10),
        ).pack(side="left", padx=(6 if self._cloud_web_button else 0, 0))

        self._status = tk.Label(
            self._root,
            text="已暂停 · 点击开始聆听",
            bg=BG,
            fg=MUTED,
            font=(family, 11),
            anchor="w",
        )
        self._status.pack(fill="x", padx=14)

        transcript_frame, self._transcript = self._make_scroll_text(
            self._root, family, height=2, fg=MUTED
        )
        transcript_frame.pack(fill="x", padx=14, pady=(8, 4))
        answer_frame, self._answer = self._make_scroll_text(
            self._root, family, height=6, fg=TEXT
        )
        answer_frame.pack(fill="both", expand=True, padx=14)

        if self.local_web is not None:
            self._build_web_panel(family)

        self._approval = tk.Frame(self._root, bg="#3B2F12")
        self._approval_label = tk.Label(
            self._approval,
            text="",
            bg="#3B2F12",
            fg="#FDE68A",
            font=(family, 10),
            anchor="w",
            justify="left",
            wraplength=230,
            padx=8,
            pady=4,
        )
        self._approval_label.pack(side="left", fill="x", expand=True)
        _FlatButton(
            self._approval,
            text="允许",
            command=lambda: self._decide_approval("accept"),
            bg="#047857",
            fg=TEXT,
            activebackground="#065F46",
            activeforeground=TEXT,
            padx=10,
            pady=2,
            font=(family, 10, "bold"),
        ).pack(side="left", padx=(4, 0))
        _FlatButton(
            self._approval,
            text="拒绝",
            command=lambda: self._decide_approval("decline"),
            bg=PANEL,
            fg="#FCA5A5",
            activebackground="#7F1D1D",
            activeforeground=TEXT,
            padx=10,
            pady=2,
            font=(family, 10),
        ).pack(side="left", padx=(4, 0))


    @staticmethod
    def _make_scroll_text(
        parent: tk.Misc, family: str, *, height: int, fg: str
    ) -> tuple[tk.Frame, tk.Text]:
        frame = tk.Frame(parent, bg=PANEL)
        scroll = tk.Scrollbar(frame, orient="vertical")
        scroll.pack(side="right", fill="y")
        text = tk.Text(
            frame,
            height=height,
            width=1,
            wrap="word",
            state="disabled",
            bg=PANEL,
            fg=fg,
            insertbackground=TEXT,
            selectbackground=START,
            selectforeground=TEXT,
            borderwidth=0,
            highlightthickness=0,
            padx=10,
            pady=6,
            spacing1=2,
            spacing3=2,
            font=(family, 11),
            yscrollcommand=scroll.set,
        )
        text.pack(side="left", fill="both", expand=True)
        scroll.configure(command=text.yview)
        return frame, text

    @staticmethod
    def _write_scroll_text(widget: tk.Text, value: str, *, scroll_end: bool = False) -> None:
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", value)
        widget.configure(state="disabled")
        widget.see("end" if scroll_end else "1.0")

    def _set_transcript(self, value: str) -> None:
        self._transcript_text = value
        self._write_scroll_text(self._transcript, value)

    def _set_answer(self, value: str, *, scroll_end: bool = False) -> None:
        self._answer_text = value
        self._write_scroll_text(self._answer, value, scroll_end=scroll_end)

    def _build_web_panel(self, family: str) -> None:
        panel = tk.Frame(self._root, bg=PANEL)
        self._web_panel = panel
        panel.pack(side="bottom", fill="x", padx=14, pady=(8, 0))
        controls = tk.Frame(panel, bg=PANEL)
        controls.pack(fill="x", padx=10, pady=(6, 0))
        tk.Label(
            controls,
            text="本地网页",
            bg=PANEL,
            fg=TEXT,
            font=(family, 11, "bold"),
        ).pack(side="left")
        self._local_web_button = _FlatButton(
            controls,
            text="打开本地网页",
            command=self._toggle_local_web,
            bg="#047857",
            fg=TEXT,
            activebackground="#065F46",
            activeforeground=TEXT,
            padx=10,
            pady=3,
            font=(family, 10, "bold"),
        )
        self._local_web_button.pack(side="right")
        self._local_web_open_button = _FlatButton(
            controls,
            text="打开浏览器",
            command=self._open_local_web,
            bg=START,
            fg=TEXT,
            activebackground=START_HOVER,
            activeforeground=TEXT,
            padx=10,
            pady=3,
            font=(family, 10, "bold"),
        )
        self._local_web_open_button.pack(side="right", padx=(0, 6))
        self._web_status = tk.Label(
            panel,
            text="",
            bg=PANEL,
            fg=MUTED,
            font=(family, 10),
            anchor="w",
            justify="left",
            wraplength=396,
        )
        self._web_status.pack(fill="x", padx=10, pady=(4, 6))
        self._refresh_local_web_ui()

    def _refresh_local_web_ui(self) -> None:
        if self._web_status is None:
            return
        local_web = self.local_web
        approval = getattr(self, "_approval", None)
        approval_visible = bool(approval and approval.winfo_manager())
        height = self._base_height + (60 if approval_visible else 0)
        if local_web is None:
            text = "使用云端网页"
            self._toggle_web_panel(False)
        elif self._local_web_busy:
            text = "正在开启…" if self._local_web_pending_action == "start" else "正在关闭…"
            self._toggle_web_panel(True)
        elif not getattr(local_web, "configured", False):
            text = "未配置网页账号，请设置 SAY_PILOT_HUB_WEB_USERS"
            self._toggle_web_panel(True)
        elif getattr(local_web, "running", False):
            text = f"已开启 · {local_web.url}"
            self._toggle_web_panel(True)
        elif self._local_web_error or getattr(local_web, "error", ""):
            message = self._local_web_error or str(getattr(local_web, "error", "") or "")
            text = f"操作失败：{self._format_local_web_error(message)}"
            self._toggle_web_panel(True)
        else:
            text = "已关闭"
            self._toggle_web_panel(True)
        try:
            self._web_status.configure(text=text)
            self._root.geometry(f"{self._base_width}x{height}")
            if self._local_web_button is not None:
                running = bool(local_web and getattr(local_web, "running", False))
                configured = bool(local_web and getattr(local_web, "configured", False))
                if self._local_web_busy:
                    self._local_web_button.set_text("处理中…")
                    self._local_web_button.set_colors(PANEL, BORDER)
                elif not configured:
                    self._local_web_button.set_text("未配置账号")
                    self._local_web_button.set_colors(PANEL, BORDER)
                elif running:
                    self._local_web_button.set_text("关闭本地网页")
                    self._local_web_button.set_colors(STOP, STOP_HOVER)
                else:
                    self._local_web_button.set_text("打开本地网页")
                    self._local_web_button.set_colors("#047857", "#065F46")
                self._local_web_button.set_enabled(configured and not self._local_web_busy)
            if self._local_web_open_button is not None:
                can_open = bool(local_web and getattr(local_web, "running", False))
                self._local_web_open_button.set_colors(
                    START if can_open else PANEL,
                    START_HOVER if can_open else PANEL,
                )
                self._local_web_open_button.set_enabled(can_open and not self._local_web_busy)
        except tk.TclError:
            pass

    @staticmethod
    def _format_local_web_error(value: Any) -> str:
        text = " ".join(str(value or "").split())
        if not text:
            return "未知错误"
        return text if len(text) <= 24 else text[:23] + "…"

    def _toggle_web_panel(self, visible: bool) -> None:
        panel = self._web_panel
        if panel is None:
            return
        try:
            if visible and not panel.winfo_manager():
                panel.pack(side="bottom", fill="x", padx=14, pady=(8, 0))
            elif not visible and panel.winfo_manager():
                panel.pack_forget()
        except tk.TclError:
            pass

    def _toggle_local_web(self) -> None:
        if self.local_web is None or self._local_web_busy:
            return
        if not getattr(self.local_web, "configured", False):
            if self._web_status is not None:
                try:
                    self._web_status.configure(
                        text="未配置网页账号，请设置 SAY_PILOT_HUB_WEB_USERS"
                    )
                except tk.TclError:
                    pass
            return
        self._local_web_busy = True
        self._local_web_error = ""
        action = "stop" if getattr(self.local_web, "running", False) else "start"
        self._local_web_pending_action = action
        self._refresh_local_web_ui()

        def worker() -> None:
            if action == "stop":
                try:
                    self.local_web.stop()
                except Exception as exc:  # noqa: BLE001 - 展示错误，不中断界面
                    self._queue.put({"type": "local_web", "action": action, "ok": False, "message": str(exc)})
                    return
                self._queue.put({"type": "local_web", "action": action, "ok": True, "url": ""})
                return
            try:
                url = self.local_web.start()
            except Exception as exc:  # noqa: BLE001 - 展示错误，不中断界面
                self._queue.put({"type": "local_web", "action": action, "ok": False, "message": str(exc)})
                return
            self._queue.put({"type": "local_web", "action": action, "ok": True, "url": url})

        threading.Thread(target=worker, name=f"say-pilot-local-web-{action}", daemon=True).start()

    def _open_local_web(self) -> None:
        local_web = self.local_web
        if local_web is None or not getattr(local_web, "running", False):
            return
        url = str(getattr(local_web, "url", "") or "")
        if not url:
            return
        try:
            opened = webbrowser.open(url)
        except Exception as exc:  # noqa: BLE001 - 展示错误，不中断界面
            if self._web_status is not None:
                try:
                    self._web_status.configure(text=f"打开浏览器失败：{type(exc).__name__}")
                except tk.TclError:
                    pass
            return
        if opened is False and self._web_status is not None:
            try:
                self._web_status.configure(text=f"无法打开浏览器 · {url}")
            except tk.TclError:
                pass

    def _on_event(self, event: dict[str, Any]) -> None:
        self._queue.put(event)

    def _toggle(self) -> None:
        if self._listening:
            self._pause()
        else:
            self._start()

    def _start(self) -> None:
        if self._listening:
            return
        self._loop = HubVoiceLoop(
            self.hub,
            max_seconds=self.max_seconds,
            device=self.device,
            language=self.language,
            speak_reply=self.speak_reply,
            on_event=self._on_event,
            source="desktop",
            forward_brain_events=False,
        )
        if not self._loop.start():
            self._status.configure(text="无法启动语音监听")
            return
        self._listening = True
        self._button.set_text("暂停")
        self._button.set_colors(STOP, STOP_HOVER)
        self._status.configure(text="正在聆听…")

    def _pause(self) -> None:
        loop = self._loop
        if loop is not None:
            loop.stop()
            loop.wait(1.5)
        self._listening = False
        self._button.set_text("开始聆听")
        self._button.set_colors(START, START_HOVER)
        self._status.configure(text="已暂停 · 点击开始聆听")

    def _stop_brain(self) -> None:
        stop = getattr(self.hub, "stop", None)
        if not callable(stop):
            self._status.configure(text="当前大脑不支持停止")
            return
        try:
            result = stop()
        except Exception as exc:  # noqa: BLE001
            self._status.configure(text=f"停止失败：{str(exc)[:60]}")
            return
        if isinstance(result, dict) and result.get("stopped"):
            self._status.configure(text="已停止大脑轮次")
        else:
            self._status.configure(text="当前没有运行中的大脑轮次")

    @staticmethod
    def _format_message_time(value: Any) -> str:
        try:
            stamp = float(value or 0.0)
        except (TypeError, ValueError):
            stamp = 0.0
        if stamp <= 0:
            return ""
        return time.strftime("%H:%M", time.localtime(stamp))

    @staticmethod
    def _attachments_text(items: Any) -> str:
        if not isinstance(items, list):
            return ""
        names = [
            str(item.get("name") or "").strip()
            for item in items
            if isinstance(item, dict) and str(item.get("name") or "").strip()
        ]
        return "附件：" + "、".join(names) if names else ""

    def _set_transcript_message(self, text: str, at: Any = 0.0, attachments: Any = None, label: str = "你") -> None:
        value = f"{label}：{text}"
        attachment_text = self._attachments_text(attachments)
        if attachment_text:
            value += f"\n{attachment_text}"
        stamp = self._format_message_time(at)
        if stamp:
            value += f"\n时间：{stamp}"
        self._set_transcript(value)

    def _render_stream_answer(self, text: str, *, at: Any = 0.0, include_time: bool = False) -> None:
        lines = [f"大脑：{text or '…'}"]
        if self._stream_activities:
            lines.append("")
            lines.append("处理中：")
            for item in self._stream_activities:
                title = str(item.get("title") or item.get("kind") or "工具调用")
                status = str(item.get("status") or "running")
                status_label = {
                    "running": "进行中",
                    "completed": "已完成",
                    "failed": "失败",
                }.get(status, status)
                summary = str(item.get("summary") or "").strip()
                detail = f" · {summary}" if summary else ""
                lines.append(f"- {title}（{status_label}）{detail}")
        stamp = self._format_message_time(at)
        if include_time and stamp:
            lines.append(f"时间：{stamp}")
        self._set_answer("\n".join(lines), scroll_end=self._answer_streaming)

    def _poll(self) -> None:
        changed = False
        while True:
            try:
                event = self._queue.get_nowait()
            except queue.Empty:
                break
            changed = True
            self._apply_event(event)
        self._approval_poll_counter += 1
        if self._approval_poll_counter >= 4:
            self._approval_poll_counter = 0
            self._refresh_approvals()
        if changed:
            self._root.update_idletasks()
        try:
            self._root.after(100, self._poll)
        except tk.TclError:
            pass

    def _refresh_approvals(self) -> None:
        cfg = getattr(self.hub, "cfg", None)
        state_dir = getattr(cfg, "state_dir", "")
        if not state_dir:
            return
        try:
            pending = approvals.pending_payload(state_dir)
        except OSError:
            return
        signature = "|".join(str(item.get("id") or "") for item in pending)
        if signature == self._approval_signature:
            return
        self._approval_signature = signature
        self._pending_approvals = pending
        if pending:
            item = pending[0]
            title = str(item.get("title") or "需要审批")
            summary = str(item.get("summary") or "")
            text = f"待审批（{len(pending)}）：{title}"
            if summary:
                text += " · " + summary
            if len(text) > 90:
                text = text[:89] + "…"
            try:
                self._approval_label.configure(text=text)
                self._status.configure(text=f"等待审批（{len(pending)}）")
                if not self._approval.winfo_manager():
                    self._approval.pack(side="bottom", fill="x", padx=14, pady=(8, 0))
                    self._root.geometry(f"{self._base_width}x{self._base_height + 60}")
            except tk.TclError:
                return
        else:
            try:
                self._approval.pack_forget()
                self._root.geometry(f"{self._base_width}x{self._base_height}")
                self._status.configure(text="正在聆听…" if self._listening else "已暂停 · 点击开始聆听")
            except tk.TclError:
                pass

    def _decide_approval(self, decision: str) -> None:
        item = self._pending_approvals[0] if self._pending_approvals else None
        if not item:
            return
        cfg = getattr(self.hub, "cfg", None)
        state_dir = getattr(cfg, "state_dir", "")
        if not state_dir:
            return
        result = approvals.decide(state_dir, str(item.get("id") or ""), decision, by="desktop")
        if result.get("ok"):
            self._approval_signature = ""
            self._refresh_approvals()
        else:
            try:
                self._status.configure(
                    text=f"审批失败：{result.get('message') or result.get('error') or '未知错误'}"
                )
            except tk.TclError:
                pass

    def _apply_event(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "brain.turn.started":
            self._answer_streaming = True
            self._stream_text = ""
            self._stream_activities = []
            if event.get("text") or event.get("attachments"):
                self._set_transcript_message(
                    str(event.get("text") or ""),
                    event.get("at"),
                    event.get("attachments"),
                )
            self._render_stream_answer("")
            self._status.configure(text="思考中…")
            return
        if kind == "brain.text.delta":
            self._answer_streaming = True
            self._stream_text += str(event.get("text") or "")
            self._render_stream_answer(self._stream_text)
            self._status.configure(text="思考中…")
            return
        if kind == "brain.activity":
            activity = dict(event)
            activity_id = str(activity.get("activity_id") or activity.get("id") or "")
            updated = [
                item
                for item in self._stream_activities
                if str(item.get("activity_id") or item.get("id") or "") != activity_id
            ]
            updated.append(activity)
            self._stream_activities = updated[-60:]
            self._answer_streaming = True
            self._render_stream_answer(self._stream_text)
            self._status.configure(text="处理中…")
            return
        if kind == "brain.steer":
            if event.get("source") and event.get("source") != "desktop":
                self._set_transcript_message(
                    str(event.get("text") or ""),
                    event.get("at"),
                    event.get("attachments"),
                    label=f"{conversations.SOURCE_LABELS.get(str(event.get('source')), str(event.get('source')))} · 你",
                )
            return
        if kind == "brain.turn.completed":
            self._answer_streaming = False
            answer = str(event.get("answer") or "")
            self._stream_text = answer if len(answer) >= len(self._stream_text) else self._stream_text
            if self._stream_text or self._stream_activities:
                answer_stamp = event.get("answer_at") or event.get("at")
                self._render_stream_answer(
                    self._stream_text,
                    at=answer_stamp,
                    include_time=bool(answer_stamp),
                )
            stopped = str(event.get("error") or "") == "已停止当前大脑轮次"
            if stopped:
                self._status.configure(text="已停止大脑轮次")
            elif event.get("ok"):
                self._status.configure(text="已回复")
            else:
                if event.get("error") and not self._stream_text:
                    self._set_answer(
                        f"大脑出错：{str(event.get('error') or '处理失败')}\n时间：{self._format_message_time(event.get('at'))}"
                    )
                self._status.configure(text=f"出错：{str(event.get('error') or '处理失败')[:70]}")
            return
        if kind == "brain.stopped":
            self._status.configure(text="已停止大脑轮次")
            return
        if kind == "transcript":
            text = str(event.get("text") or "")
            self._set_transcript_message(text, event.get("at"))
            self._status.configure(text="思考中…")
        elif kind == "thinking":
            self._status.configure(text="思考中…")
        elif kind == "answer":
            self._answer_streaming = False
            text = str(event.get("text") or "")
            self._stream_text = text
            self._stream_activities = []
            self._render_stream_answer(text, at=event.get("at"), include_time=True)
            seconds = float(event.get("elapsed_ms") or 0) / 1000.0
            self._status.configure(text=f"已回复 · {seconds:.1f}s" if seconds else "已回复")
        elif kind == "error":
            message = str(event.get("message") or event.get("error") or "未知错误")
            self._status.configure(text=f"出错：{message[:70]}")
        elif kind == "stopped":
            self._listening = False
            self._button.set_text("开始聆听")
            self._button.set_colors(START, START_HOVER)
            self._status.configure(text="已暂停 · 点击开始聆听")
        elif kind == "exchange":
            source = str(event.get("source") or "")
            if source and source != "desktop":
                label = conversations.SOURCE_LABELS.get(source, source)
                user_text = str(event.get("user_text") or "")
                answer = str(event.get("answer") or "")
                error = str(event.get("error") or "")
                if user_text or event.get("attachments"):
                    self._set_transcript_message(
                        user_text,
                        event.get("user_at") or event.get("at"),
                        event.get("attachments"),
                        label=f"{label} · 你",
                    )
                if error:
                    self._answer_streaming = False
                    self._stream_text = ""
                    self._stream_activities = []
                    self._set_answer(f"大脑出错：{error}\n时间：{self._format_message_time(event.get('answer_at') or event.get('at'))}")
                elif answer:
                    self._answer_streaming = False
                    if answer not in self._stream_text:
                        self._stream_text = answer if len(answer) >= len(self._stream_text) else self._stream_text
                    self._render_stream_answer(
                        self._stream_text,
                        at=event.get("answer_at") or event.get("at"),
                        include_time=True,
                    )
                self._status.configure(text="正在聆听…" if self._listening else f"来自{label} · 已更新")
        elif kind == "history_delete_result":
            self._history_deleting = False
            if self._history_status is not None:
                try:
                    self._history_status.configure(text=str(event.get("message") or ""))
                except tk.TclError:
                    pass
        elif kind == "local_web":
            self._local_web_busy = False
            self._local_web_pending_action = ""
            self._local_web_error = (
                ""
                if event.get("ok")
                else self._format_local_web_error(event.get("message"))
            )
            self._refresh_local_web_ui()

    def _current_settings(self) -> dict[str, str]:
        getter = getattr(self.hub, "settings", None)
        if callable(getter):
            try:
                value = getter()
            except Exception:  # noqa: BLE001 - 配置读取失败时退回当前配置
                value = None
            if isinstance(value, dict):
                return {str(key): str(item or "") for key, item in value.items()}
        cfg = getattr(self.hub, "cfg", None)
        return {
            "agent": str(getattr(cfg, "agent", "") or ""),
            "brain_model": str(getattr(cfg, "brain_model", "") or ""),
            "workspace": str(getattr(cfg, "workspace", "") or ""),
            "project": str(getattr(cfg, "project", "") or ""),
        }

    def _refresh_header(self, settings: dict[str, str] | None = None) -> None:
        current = settings or self._current_settings()
        agent_name = current.get("agent") or "codex"
        project = current.get("project") or current.get("workspace") or ""
        try:
            self._title_label.configure(text=f"say-pilot hub · 大脑 {agent_name}")
            self._project_label.configure(text=Path(project).name if project else "")
        except tk.TclError:
            pass

    def _open_settings(self) -> None:
        window = self._settings_window
        if window is not None:
            try:
                window.deiconify()
                window.lift()
                window.focus_set()
            except tk.TclError:
                self._settings_window = None
            else:
                return
        current = self._current_settings()
        workspace = current.get("workspace", "")
        project = current.get("project", "")
        if project.rstrip("/\\") == workspace.rstrip("/\\"):
            project = ""
        self._settings_agent = current.get("agent") if current.get("agent") in ("codex", "claude") else "codex"
        self._settings_agent_initial = self._settings_agent
        self._settings_agent_buttons = {}

        family = self._family
        window = tk.Toplevel(self._root)
        window.title("say-pilot 设置")
        window.geometry("600x470")
        window.minsize(520, 430)
        window.configure(bg=BG)
        window.transient(self._root)
        window.protocol("WM_DELETE_WINDOW", self._close_settings)
        self._settings_window = window

        top = tk.Frame(window, bg=BG)
        top.pack(fill="x", padx=18, pady=(16, 4))
        tk.Label(
            top,
            text="大脑设置",
            bg=BG,
            fg=TEXT,
            font=(family, 15, "bold"),
        ).pack(side="left")
        tk.Label(
            top,
            text="保存后写入配置文件",
            bg=BG,
            fg=MUTED,
            font=(family, 10),
        ).pack(side="right")

        actions = tk.Frame(window, bg=BG)
        actions.pack(side="bottom", fill="x", padx=18, pady=(10, 14))
        _FlatButton(
            actions,
            text="取消",
            command=self._close_settings,
            bg=PANEL,
            fg=TEXT,
            activebackground=BORDER,
            activeforeground=TEXT,
            padx=14,
            pady=4,
            font=(family, 11),
        ).pack(side="right")
        _FlatButton(
            actions,
            text="保存",
            command=self._save_settings,
            bg=START,
            fg=TEXT,
            activebackground=START_HOVER,
            activeforeground=TEXT,
            padx=16,
            pady=4,
            font=(family, 11, "bold"),
        ).pack(side="right", padx=(0, 8))

        tk.Label(
            window,
            text="模型留空使用默认模型；项目留空使用工作区目录。切换大脑或工作区会开启新会话。",
            bg=BG,
            fg=MUTED,
            font=(family, 10),
            anchor="w",
            justify="left",
            wraplength=560,
        ).pack(side="bottom", fill="x", padx=18, pady=(6, 0))
        self._settings_error = tk.Label(
            window,
            text="",
            bg=BG,
            fg="#FCA5A5",
            font=(family, 10),
            anchor="w",
            justify="left",
            wraplength=560,
        )
        self._settings_error.pack(side="bottom", fill="x", padx=18, pady=(6, 0))

        form = tk.Frame(window, bg=BG)
        form.pack(fill="both", expand=True, padx=18, pady=(12, 0))
        form.grid_columnconfigure(1, weight=1)

        tk.Label(
            form,
            text="大脑",
            bg=BG,
            fg=MUTED,
            font=(family, 11),
        ).grid(row=0, column=0, sticky="w", padx=(0, 14), pady=8)
        agent_row = tk.Frame(form, bg=BG)
        agent_row.grid(row=0, column=1, sticky="w", pady=8)
        for value, label in (("codex", "Codex"), ("claude", "Claude")):
            button = _FlatButton(
                agent_row,
                text=label,
                command=lambda selected=value: self._choose_settings_agent(selected),
                bg=PANEL,
                fg=TEXT,
                activebackground=BORDER,
                activeforeground=TEXT,
                padx=16,
                pady=4,
                font=(family, 10, "bold"),
            )
            button.pack(side="left", padx=(0, 8))
            self._settings_agent_buttons[value] = button
        self._paint_settings_agents()

        tk.Label(
            form,
            text="模型",
            bg=BG,
            fg=MUTED,
            font=(family, 11),
        ).grid(row=1, column=0, sticky="w", padx=(0, 14), pady=8)
        self._settings_model_entry = self._make_settings_entry(
            form, current.get("brain_model", "")
        )
        self._settings_model_entry.grid(row=1, column=1, sticky="ew", pady=8, ipady=5)

        tk.Label(
            form,
            text="工作区",
            bg=BG,
            fg=MUTED,
            font=(family, 11),
        ).grid(row=2, column=0, sticky="w", padx=(0, 14), pady=8)
        self._settings_workspace_entry = self._build_settings_directory_row(
            form, row=2, value=workspace, target="workspace"
        )

        tk.Label(
            form,
            text="项目",
            bg=BG,
            fg=MUTED,
            font=(family, 11),
        ).grid(row=3, column=0, sticky="w", padx=(0, 14), pady=8)
        self._settings_project_entry = self._build_settings_directory_row(
            form, row=3, value=project, target="project"
        )
        try:
            window.focus_set()
        except tk.TclError:
            pass

    def _make_settings_entry(self, parent: tk.Misc, value: str) -> tk.Entry:
        entry = tk.Entry(
            parent,
            bg=PANEL,
            fg=TEXT,
            insertbackground=TEXT,
            relief="flat",
            highlightthickness=1,
            highlightbackground=BORDER,
            highlightcolor=START,
            font=(self._family, 11),
        )
        if value:
            entry.insert(0, value)
        return entry

    def _build_settings_directory_row(
        self, form: tk.Frame, *, row: int, value: str, target: str
    ) -> tk.Entry:
        wrapper = tk.Frame(form, bg=BG)
        wrapper.grid(row=row, column=1, sticky="ew", pady=8)
        entry = self._make_settings_entry(wrapper, value)
        entry.pack(side="left", fill="x", expand=True, ipady=5)
        _FlatButton(
            wrapper,
            text="选择…",
            command=lambda: self._browse_settings_directory(target),
            bg=PANEL,
            fg=TEXT,
            activebackground=BORDER,
            activeforeground=TEXT,
            padx=10,
            pady=4,
            font=(self._family, 10),
        ).pack(side="left", padx=(6, 0))
        return entry

    def _paint_settings_agents(self) -> None:
        for name, button in self._settings_agent_buttons.items():
            selected = name == self._settings_agent
            button.set_colors(
                START if selected else PANEL,
                START_HOVER if selected else BORDER,
            )

    def _choose_settings_agent(self, agent: str) -> None:
        if agent not in ("codex", "claude") or agent == self._settings_agent:
            return
        if agent != self._settings_agent_initial and self._settings_model_entry is not None:
            self._settings_model_entry.delete(0, "end")
        self._settings_agent = agent
        self._paint_settings_agents()

    def _browse_settings_directory(self, target: str) -> None:
        entry = (
            self._settings_workspace_entry
            if target == "workspace"
            else self._settings_project_entry
        )
        if entry is None:
            return
        workspace_entry = self._settings_workspace_entry
        initial = entry.get().strip()
        if not initial and workspace_entry is not None:
            initial = workspace_entry.get().strip()
        if not initial or not Path(initial).expanduser().is_dir():
            initial = str(Path.home())
        title = "选择工作区" if target == "workspace" else "选择项目目录"
        try:
            chosen = filedialog.askdirectory(
                parent=self._settings_window, initialdir=initial, title=title
            )
        except tk.TclError:
            return
        if chosen:
            entry.delete(0, "end")
            entry.insert(0, chosen)

    def _close_settings(self) -> None:
        window = self._settings_window
        self._settings_window = None
        self._settings_agent_buttons = {}
        self._settings_model_entry = None
        self._settings_workspace_entry = None
        self._settings_project_entry = None
        self._settings_error = None
        if window is not None:
            try:
                window.destroy()
            except tk.TclError:
                pass

    def _save_settings(self) -> dict[str, Any] | None:
        apply_settings = getattr(self.hub, "apply_settings", None)
        if not callable(apply_settings):
            if self._settings_error is not None:
                self._settings_error.configure(text="当前大脑不支持修改设置。")
            return None
        workspace_entry = self._settings_workspace_entry
        if workspace_entry is None:
            return None
        workspace = workspace_entry.get().strip()
        if not workspace:
            if self._settings_error is not None:
                self._settings_error.configure(text="请填写工作区路径。")
            workspace_entry.focus_set()
            return None
        brain_model = self._settings_model_entry.get().strip() if self._settings_model_entry else ""
        project = self._settings_project_entry.get().strip() if self._settings_project_entry else ""
        kwargs = {
            "agent": self._settings_agent,
            "brain_model": brain_model,
            "workspace": workspace,
            "project": project,
        }
        try:
            result = apply_settings(**kwargs)
        except Exception as exc:  # noqa: BLE001 - 设置失败展示给用户
            result = {"ok": False, "message": str(exc)}
        if not isinstance(result, dict) or not result.get("ok"):
            message = ""
            if isinstance(result, dict):
                message = str(result.get("message") or result.get("error") or "")
            if self._settings_error is not None:
                self._settings_error.configure(text=message or "保存设置失败。")
            return result if isinstance(result, dict) else None
        saved = result.get("settings")
        settings = dict(saved) if isinstance(saved, dict) else dict(kwargs)
        new_session = bool(result.get("new_session"))
        self._close_settings()
        self._refresh_header(settings)
        if new_session:
            self._set_transcript("你：—")
            self._set_answer("大脑：—")
            self._answer_streaming = False
            self._stream_text = ""
            self._stream_activities = []
        try:
            self._status.configure(
                text="设置已保存，重启后仍生效 · 已开启新会话" if new_session else "设置已保存，重启后仍生效"
            )
        except tk.TclError:
            pass
        return result

    def _open_history(self) -> None:
        window = self._history_window
        if window is not None:
            try:
                window.deiconify()
                window.lift()
                window.focus_set()
            except tk.TclError:
                self._history_window = None
            else:
                return
        family = self._family
        window = tk.Toplevel(self._root)
        window.title("say-pilot 历史会话")
        window.geometry("800x540")
        window.minsize(640, 420)
        window.configure(bg=BG)
        window.protocol("WM_DELETE_WINDOW", self._close_history)
        self._history_window = window

        top = tk.Frame(window, bg=BG)
        top.pack(fill="x", padx=14, pady=(12, 8))
        tk.Label(
            top,
            text="历史会话",
            bg=BG,
            fg=TEXT,
            font=(family, 14, "bold"),
        ).pack(side="left")
        _FlatButton(
            top,
            text="关闭",
            command=self._close_history,
            bg=BG,
            fg=MUTED,
            activebackground=BORDER,
            activeforeground=TEXT,
            padx=10,
            pady=3,
            font=(family, 10),
        ).pack(side="right")
        _FlatButton(
            top,
            text="删除",
            command=self._delete_selected_history,
            bg=PANEL,
            fg="#fca5a5",
            activebackground="#7f1d1d",
            activeforeground=TEXT,
            padx=10,
            pady=3,
            font=(family, 10),
        ).pack(side="right", padx=(0, 8))
        _FlatButton(
            top,
            text="刷新",
            command=lambda: self._render_history(force=True),
            bg=PANEL,
            fg=TEXT,
            activebackground=BORDER,
            activeforeground=TEXT,
            padx=10,
            pady=3,
            font=(family, 10),
        ).pack(side="right", padx=(0, 8))

        body = tk.Frame(window, bg=BG)
        body.pack(fill="both", expand=True, padx=14)
        left = tk.Frame(body, bg=BG, width=270)
        left.pack(side="left", fill="y")
        left.pack_propagate(False)
        list_frame = tk.Frame(left, bg=PANEL)
        list_frame.pack(fill="both", expand=True)
        scroll = tk.Scrollbar(list_frame, orient="vertical")
        scroll.pack(side="right", fill="y")
        self._history_list = tk.Listbox(
            list_frame,
            bg=PANEL,
            fg=TEXT,
            selectbackground=START,
            selectforeground=TEXT,
            activestyle="none",
            borderwidth=0,
            highlightthickness=0,
            exportselection=False,
            font=(family, 11),
            yscrollcommand=scroll.set,
        )
        self._history_list.pack(side="left", fill="both", expand=True)
        scroll.configure(command=self._history_list.yview)
        self._history_list.bind("<<ListboxSelect>>", lambda _event: self._load_selected_history())

        right = tk.Frame(body, bg=BG)
        right.pack(side="left", fill="both", expand=True, padx=(12, 0))
        self._history_title = tk.Label(
            right,
            text="选择左侧会话查看",
            bg=BG,
            fg=MUTED,
            anchor="w",
            justify="left",
            font=(family, 11),
        )
        self._history_title.pack(fill="x", pady=(0, 6))
        text_frame = tk.Frame(right, bg=PANEL)
        text_frame.pack(fill="both", expand=True)
        text_scroll = tk.Scrollbar(text_frame, orient="vertical")
        text_scroll.pack(side="right", fill="y")
        self._history_text = tk.Text(
            text_frame,
            wrap="word",
            state="disabled",
            bg=PANEL,
            fg=TEXT,
            insertbackground=TEXT,
            borderwidth=0,
            highlightthickness=0,
            padx=10,
            pady=8,
            font=(family, 11),
            spacing1=3,
            spacing3=3,
            yscrollcommand=text_scroll.set,
        )
        self._history_text.pack(side="left", fill="both", expand=True)
        text_scroll.configure(command=self._history_text.yview)
        self._history_text.tag_configure("meta", foreground=MUTED, font=(family, 9))
        self._history_text.tag_configure("user", foreground="#bfdbfe")
        self._history_text.tag_configure("assistant", foreground=TEXT)
        self._history_text.tag_configure("error", foreground="#fca5a5")

        self._history_status = tk.Label(
            window,
            text="每 2 秒自动同步本地与云端会话",
            bg=BG,
            fg=MUTED,
            anchor="w",
            font=(family, 10),
        )
        self._history_status.pack(fill="x", padx=14, pady=(8, 10))
        self._history_selected_id = ""
        self._history_signature = ""
        self._history_detail_signature = ""
        self._render_history(force=True)
        self._schedule_history_refresh()

    def _close_history(self) -> None:
        if self._history_after_id is not None:
            try:
                self._root.after_cancel(self._history_after_id)
            except tk.TclError:
                pass
            self._history_after_id = None
        window = self._history_window
        self._history_window = None
        self._history_list = None
        self._history_text = None
        self._history_title = None
        self._history_status = None
        if window is not None:
            try:
                window.destroy()
            except tk.TclError:
                pass

    def _schedule_history_refresh(self) -> None:
        window = self._history_window
        if window is None:
            return
        try:
            self._history_after_id = window.after(2000, self._history_tick)
        except tk.TclError:
            self._history_after_id = None

    def _history_tick(self) -> None:
        self._history_after_id = None
        if self._history_window is None:
            return
        self._render_history()
        self._schedule_history_refresh()

    @staticmethod
    def _format_history_time(value: Any) -> str:
        try:
            stamp = float(value or 0)
        except (TypeError, ValueError):
            return ""
        if stamp <= 0:
            return ""
        return time.strftime("%m-%d %H:%M", time.localtime(stamp))

    def _history_state_dir(self) -> Path | None:
        cfg = getattr(self.hub, "cfg", None)
        raw = getattr(cfg, "state_dir", None)
        return Path(str(raw)) if raw else None

    def _render_history(self, *, force: bool = False) -> None:
        widget = self._history_list
        if widget is None:
            return
        state_dir = self._history_state_dir()
        if state_dir is None:
            return
        snapshot = conversations.list_conversations(state_dir, limit=200)
        items = snapshot.get("conversations") or []
        signature = f"{snapshot.get('active_id', '')}|" + "|".join(
            f"{item.get('id')}:{item.get('title')}:{item.get('updated_at')}:{item.get('message_count')}"
            for item in items
        )
        if force or signature != self._history_signature:
            self._history_signature = signature
            self._history_ids = [str(item.get("id") or "") for item in items]
            widget.delete(0, "end")
            for item in items:
                title = str(item.get("title") or "新对话")
                sources = "、".join(
                    conversations.SOURCE_LABELS.get(str(source), str(source))
                    for source in (item.get("sources") or [])
                )
                when = self._format_history_time(item.get("updated_at"))
                meta = " · ".join(part for part in (sources, when, f"{item.get('message_count') or 0} 条") if part)
                widget.insert("end", f"{title}  ·  {meta}")
            wanted = self._history_selected_id
            active_id = str(snapshot.get("active_id") or "")
            if wanted not in self._history_ids:
                wanted = active_id if active_id in self._history_ids else (self._history_ids[0] if self._history_ids else "")
            if wanted:
                index = self._history_ids.index(wanted)
                widget.selection_set(index)
                widget.activate(index)
                widget.see(index)
            self._history_selected_id = wanted
        self._load_selected_history(force=force)

    def _load_selected_history(self, *, force: bool = False) -> None:
        widget = self._history_list
        text_widget = self._history_text
        if widget is None or text_widget is None:
            return
        selection = widget.curselection()
        index = int(selection[0]) if selection else -1
        conversation_id = self._history_ids[index] if 0 <= index < len(self._history_ids) else ""
        self._history_selected_id = conversation_id
        state_dir = self._history_state_dir()
        if state_dir is None:
            return
        detail = conversations.get_conversation(state_dir, conversation_id) if conversation_id else None
        if detail is None:
            self._history_detail_signature = ""
            if self._history_title is not None:
                self._history_title.configure(text="选择左侧会话查看")
            text_widget.configure(state="normal")
            text_widget.delete("1.0", "end")
            if not self._history_ids:
                text_widget.insert("end", "还没有会话记录。去语音、网页或 Telegram 说一句话就会出现在这里。")
            text_widget.configure(state="disabled")
            return
        messages = detail.get("messages") or []
        signature = f"{conversation_id}:{len(messages)}:" + ":".join(
            str(message.get("at") or 0) for message in messages[-2:]
        )
        if not force and signature == self._history_detail_signature:
            return
        self._history_detail_signature = signature
        if self._history_title is not None:
            self._history_title.configure(
                text=f"{detail.get('title') or '新对话'}  ·  {len(messages)} 条消息  ·  {conversation_id}"
            )
        text_widget.configure(state="normal")
        text_widget.delete("1.0", "end")
        role_labels = {"user": "你", "assistant": "大脑", "error": "错误"}
        for message in messages:
            role = str(message.get("role") or "assistant")
            source = str(message.get("source") or "desktop")
            label = conversations.SOURCE_LABELS.get(source, source)
            when = self._format_history_time(message.get("at"))
            meta = " · ".join(part for part in (label, role_labels.get(role, role), when) if part)
            text_widget.insert("end", f"[{meta}]\n", "meta")
            text_widget.insert("end", str(message.get("text") or "") + "\n\n", role if role in role_labels else "assistant")
        if not messages:
            text_widget.insert("end", "这个会话还没有消息。")
        text_widget.configure(state="disabled")
        text_widget.see("end")

    def _delete_selected_history(self) -> None:
        if self._history_deleting:
            return
        conversation_id = self._history_selected_id
        if not conversation_id:
            if self._history_status is not None:
                self._history_status.configure(text="先选择要删除的会话")
            return
        state_dir = self._history_state_dir()
        if state_dir is None:
            return
        detail = conversations.get_conversation(state_dir, conversation_id)
        title = str((detail or {}).get("title") or conversation_id)
        if not messagebox.askyesno(
            "删除会话",
            f"删除会话“{title}”？\n\n会同时删除本机和云端记录，无法恢复。",
            parent=self._history_window,
        ):
            return
        deleted = conversations.delete_conversation(state_dir, conversation_id)
        self._history_deleting = True
        if self._history_status is not None:
            self._history_status.configure(text="已从本机删除，正在同步云端…")
        self._history_selected_id = ""
        self._history_signature = ""
        self._history_detail_signature = ""
        self._render_history(force=True)
        self._sync_history_delete(conversation_id, deleted)

    def _sync_history_delete(self, conversation_id: str, deleted: bool) -> None:
        cfg = getattr(self.hub, "cfg", None)
        if not (getattr(cfg, "cloud_url", "") and getattr(cfg, "cloud_token", "")):
            self._queue.put({
                "type": "history_delete_result",
                "message": "已从本机历史删除。" if deleted else "本机没有这个会话。",
            })
            return

        def worker() -> None:
            from .cloud import sync_delete

            try:
                result = sync_delete(
                    cfg,
                    conversation_id,
                    host_id=str(getattr(cfg, "host_id", "") or ""),
                )
                ok = bool(result.get("ok"))
                message = (
                    "已从本机和云端删除。"
                    if ok
                    else "已从本机删除；云端同步失败，稍后会自动重试。"
                )
            except Exception as exc:  # noqa: BLE001 - 后台同步失败只提示界面
                ok = False
                message = f"已从本机删除；云端同步失败：{type(exc).__name__}"
            self._queue.put({"type": "history_delete_result", "ok": ok, "message": message})

        threading.Thread(target=worker, name="say-pilot-history-delete", daemon=True).start()

    def _close(self) -> None:
        self._close_history()
        self._close_settings()
        loop = self._loop
        if loop is not None:
            loop.stop()
            loop.wait(1.5)
        if self.local_web is not None:
            try:
                self.local_web.stop()
            except Exception:  # noqa: BLE001 - 退出时尽力释放本地网页端口
                pass
        remove_listener = getattr(self.hub, "remove_listener", None)
        if callable(remove_listener):
            remove_listener(self._on_event)
        try:
            self._root.destroy()
        except tk.TclError:
            pass

    def run(self) -> None:
        self._root.mainloop()


__all__ = ["HubWidget"]
