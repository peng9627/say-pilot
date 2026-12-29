"""PyInstaller 入口：语音界面桥接，同时承接冻结后的监听子进程。"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any


def _print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _parse_device(raw: str | None) -> int | str | None:
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except ValueError:
        return raw


def _run_voice_command(args: list[str]) -> int:
    """处理 auto.start 通过 ``sys.executable -m say_pilot.voice auto`` 发起的调用。"""
    from say_pilot.voice.endpoint import CONTINUOUS_MAX_SECONDS

    if not args:
        return 2
    command = args[0]
    if command == "auto":
        parser = argparse.ArgumentParser(prog="say-pilot-voice auto")
        parser.add_argument("--thread", required=True)
        parser.add_argument("--language")
        parser.add_argument("--seconds", type=float, default=CONTINUOUS_MAX_SECONDS)
        parser.add_argument("--device")
        parser.add_argument("--parent-pid", type=int)
        parser.add_argument("--session-key")
        parser.add_argument("--project")
        options = parser.parse_args(args[1:])

        from say_pilot.voice.auto import run_auto
        from say_pilot.voice.full_duplex import enabled

        result = run_auto(
            options.thread,
            language=options.language,
            max_seconds=float(options.seconds),
            device=_parse_device(options.device),
            parent_pid=options.parent_pid,
            session_key=options.session_key,
            project=options.project,
            full_duplex=enabled(),
        )
        _print_json(result)
        return 0 if result.get("ok", True) is not False else 1

    if command == "auto-status":
        parser = argparse.ArgumentParser(prog="say-pilot-voice auto-status")
        parser.add_argument("--session-key")
        parser.add_argument("--thread")
        options = parser.parse_args(args[1:])
        from say_pilot.voice import auto

        if options.thread:
            result = auto.status(options.session_key, thread_id=options.thread)
        else:
            result = auto.status(options.session_key)
        _print_json(result)
        return 0 if result.get("ok", True) is not False else 1

    if command == "auto-stop":
        parser = argparse.ArgumentParser(prog="say-pilot-voice auto-stop")
        target = parser.add_mutually_exclusive_group()
        target.add_argument("--session-key")
        target.add_argument("--thread")
        target.add_argument("--all", action="store_true")
        options = parser.parse_args(args[1:])
        from say_pilot.voice import auto
        from say_pilot.voice.session import session_key_for

        if options.thread:
            result = auto.stop(
                options.session_key or session_key_for(options.thread),
                thread_id=options.thread,
            )
        elif options.all:
            result = auto.stop_all()
        else:
            result = auto.stop(options.session_key)
        _print_json(result)
        return 0 if result.get("ok", True) is not False else 1

    return 2


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if len(raw) >= 3 and raw[0] == "-m" and raw[1] == "say_pilot.voice":
        return _run_voice_command(raw[2:])
    if raw and raw[0] in {"mcp", "brain-mcp", "desktop-mcp", "runner"}:
        from say_pilot.hub.__main__ import main as hub_main

        return hub_main(raw)
    from say_pilot.voice.ui_bridge import main as bridge_main

    return bridge_main(raw)


if __name__ == "__main__":
    raise SystemExit(main())
