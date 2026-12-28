"""hub 的置顶悬浮窗：手动开始/暂停连续语音，并显示大脑回复。"""

from __future__ import annotations

import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox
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

    def _paint(self) -> None:
        active = self._hovering or self._pressed
        bg = self._hover_bg if active else self._normal_bg
        fg = self._hover_fg if active else self._normal_fg
        self.configure(bg=bg, fg=fg, highlightbackground=bg)

    def _on_key(self, _event: Any) -> None:
        self._command()

    def _on_enter(self, _event: Any) -> None:
        self._hovering = True
        self._paint()

    def _on_leave(self, _event: Any) -> None:
        self._hovering = False
        self._pressed = False
        self._paint()

    def _on_press(self, _event: Any) -> None:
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
    ) -> None:
        self.hub = hub
        self.max_seconds = max_seconds
        self.device = device
        self.language = language
        self.speak_reply = speak_reply
        self.on_open_web = on_open_web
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
        self._root.geometry("420x210")
        self._root.minsize(360, 190)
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
        title = tk.Label(
            header,
            text=f"say-pilot hub · 大脑 {agent_name}",
            bg=BG,
            fg=TEXT,
            font=(family, 13, "bold"),
            anchor="w",
        )
        title.pack(side="left")
        if project_name:
            tk.Label(
                header,
                text=project_name,
                bg=BG,
                fg=MUTED,
                font=(family, 10),
                anchor="e",
            ).pack(side="right")

        self._status = tk.Label(
            self._root,
            text="已暂停 · 点击开始聆听",
            bg=BG,
            fg=MUTED,
            font=(family, 11),
            anchor="w",
        )
        self._status.pack(fill="x", padx=14)

        self._transcript = tk.Label(
            self._root,
            text="你：—",
            bg=PANEL,
            fg=MUTED,
            font=(family, 11),
            anchor="w",
            justify="left",
            wraplength=384,
            padx=10,
            pady=6,
        )
        self._transcript.pack(fill="x", padx=14, pady=(8, 4))

        self._answer = tk.Label(
            self._root,
            text="大脑：—",
            bg=PANEL,
            fg=TEXT,
            font=(family, 11),
            anchor="w",
            justify="left",
            wraplength=384,
            padx=10,
            pady=6,
        )
        self._answer.pack(fill="x", padx=14)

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

        footer = tk.Frame(self._root, bg=BG)
        footer.pack(fill="x", padx=14, pady=(10, 12))
        self._footer = footer
        self._button = _FlatButton(
            footer,
            text="开始聆听",
            command=self._toggle,
            bg=START,
            fg=TEXT,
            activebackground=START_HOVER,
            activeforeground=TEXT,
            padx=14,
            pady=4,
            font=(family, 11, "bold"),
        )
        self._button.pack(side="left")
        if self.on_open_web is not None:
            _FlatButton(
                footer,
                text="打开网页",
                command=self.on_open_web,
                bg=PANEL,
                fg=TEXT,
                activebackground=BORDER,
                activeforeground=TEXT,
                padx=12,
                pady=4,
                font=(family, 11),
            ).pack(side="left", padx=(8, 0))
        _FlatButton(
            footer,
            text="历史",
            command=self._open_history,
            bg=PANEL,
            fg=TEXT,
            activebackground=BORDER,
            activeforeground=TEXT,
            padx=12,
            pady=4,
            font=(family, 11),
        ).pack(side="left", padx=(8, 0))
        _FlatButton(
            footer,
            text="关闭",
            command=self._close,
            bg=BG,
            fg=MUTED,
            activebackground=BORDER,
            activeforeground=TEXT,
            padx=10,
            pady=4,
            font=(family, 11),
        ).pack(side="right")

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
                if not self._approval.winfo_ismapped():
                    self._approval.pack(fill="x", padx=14, pady=(8, 0), before=self._footer)
                    self._root.geometry("420x270")
            except tk.TclError:
                return
        else:
            try:
                self._approval.pack_forget()
                self._root.geometry("420x210")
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
        if kind == "transcript":
            text = str(event.get("text") or "")
            self._transcript.configure(text=f"你：{text[:140]}")
            self._status.configure(text="思考中…")
        elif kind == "thinking":
            self._status.configure(text="思考中…")
        elif kind == "answer":
            text = str(event.get("text") or "")
            self._answer.configure(text=f"大脑：{text[:180]}")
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
                if user_text:
                    self._transcript.configure(text=f"{label} · 你：{user_text[:140]}")
                if error:
                    self._answer.configure(text=f"大脑出错：{error[:180]}")
                elif answer:
                    self._answer.configure(text=f"大脑：{answer[:180]}")
                self._status.configure(text="正在聆听…" if self._listening else f"来自{label} · 已更新")
        elif kind == "history_delete_result":
            self._history_deleting = False
            if self._history_status is not None:
                try:
                    self._history_status.configure(text=str(event.get("message") or ""))
                except tk.TclError:
                    pass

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
        loop = self._loop
        if loop is not None:
            loop.stop()
            loop.wait(1.5)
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
