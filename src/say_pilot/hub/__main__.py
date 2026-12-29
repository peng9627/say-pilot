"""命令行入口：``say-pilot-hub`` / ``python -m say_pilot.hub``。

子命令：

* ``widget``（默认）—— 悬浮窗语音入口，同时托管已配置的网页与 Telegram 入口。
* ``serve``  —— 启动网页与 Telegram 服务（阻塞运行）。
* ``web`` / ``telegram`` —— 单独启动某一个入口。
* ``ask``    —— 文本 / WAV / 标准输入交给大脑处理。
* ``listen`` —— 连续语音监听（或 ``--file x.wav`` 单次处理）。
* ``check``  —— 检查配置、CLI、语音与入口是否就绪（不显示密钥）。
* ``start`` / ``tasks`` / ``task`` / ``cancel`` / ``message`` —— 任务管理。
* ``mcp`` / ``runner`` —— 供大脑 agent 与任务 worker 内部调用。
* ``brain-mcp`` —— 以 MCP stdio 运行大脑专用工具（电脑状态、项目、会话与 token 统计，仅注入大脑）。
* ``desktop-mcp`` —— 以 MCP stdio 运行 say-pilot 桌面与手机工具，供大脑与 worker 调用。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any

from ..plugin_config import ConfigError
from . import tasks
from .brain import HubBrain
from .config import HubConfig


def _print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _parse_device(raw: str | None) -> int | str | None:
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except ValueError:
        return raw


def _load_cfg(args: argparse.Namespace) -> HubConfig:
    return HubConfig.load(
        agent=getattr(args, "agent", None),
        project=getattr(args, "project", None),
    )


def _start_web(cfg: HubConfig, hub: HubBrain, *, host: str | None, port: int | None):
    from .web import HubWebServer

    server = HubWebServer(hub, cfg, host=host, port=port)
    server.start()
    return server


def _start_telegram(cfg: HubConfig, hub: HubBrain):
    from .telegram import TelegramBot

    bot = TelegramBot(hub, cfg)
    bot.start()
    return bot


def _cloud_ready(cfg: HubConfig) -> bool:
    return bool(cfg.cloud_url and cfg.cloud_token)


def _start_cloud(cfg: HubConfig, hub: HubBrain):
    from .cloud import CloudRelay

    relay = CloudRelay(cfg, hub)
    relay.start()
    return relay


def _serve_loop(
    args: argparse.Namespace,
    *,
    allow_web: bool,
    allow_telegram: bool,
) -> dict[str, Any]:
    cfg = _load_cfg(args)
    hub = HubBrain(cfg)
    host = getattr(args, "host", None)
    port = getattr(args, "port", None)
    servers: list[tuple[str, Any]] = []
    errors: list[dict[str, str]] = []
    web_url = ""
    use_cloud = args.command == "serve" and _cloud_ready(cfg)
    if use_cloud:
        try:
            relay = _start_cloud(cfg, hub)
            servers.append(("cloud", relay))
            web_url = cfg.cloud_url
        except Exception as exc:  # noqa: BLE001
            errors.append({
                "service": "cloud",
                "error": type(exc).__name__,
                "message": str(exc),
            })
    elif allow_web and cfg.web_users:
        try:
            web = _start_web(cfg, hub, host=host, port=port)
            servers.append(("web", web))
            web_url = web.url
        except (OSError, ConfigError) as exc:
            errors.append({"service": "web", "error": type(exc).__name__, "message": str(exc)})
    if not use_cloud and allow_telegram and cfg.telegram_token:
        try:
            bot = _start_telegram(cfg, hub)
            servers.append(("telegram", bot))
        except ConfigError as exc:
            errors.append({
                "service": "telegram",
                "error": type(exc).__name__,
                "message": str(exc),
            })
    if not servers:
        out: dict[str, Any] = {
            "ok": False,
            "error": "NOTHING_TO_SERVE",
            "message": "网页与 Telegram 都没有可用的配置",
            "hint": (
                "在 say-pilot.conf 里配置 SAY_PILOT_HUB_CLOUD_URL + "
                "SAY_PILOT_HUB_CLOUD_TOKEN（Cloudflare Worker），或配置本地调试入口 "
                "SAY_PILOT_HUB_WEB_USERS / SAY_PILOT_HUB_TELEGRAM_TOKEN"
            ),
            "services": errors,
        }
        return out
    summary: dict[str, Any] = {
        "ok": True,
        "mode": "serve",
        "agent": cfg.agent,
        "project": str(cfg.project),
        "web": web_url or None,
        "cloud": any(name == "cloud" for name, _ in servers),
        "telegram": any(name == "telegram" for name, _ in servers),
        "services": errors,
    }
    _print_json(summary)
    sys.stdout.flush()
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        for name, server in servers:
            try:
                server.stop()
                if name == "telegram":
                    server.wait(2.0)
            except Exception:  # noqa: BLE001
                pass
    return {"ok": True, "mode": "serve", "stopped": True}


def command_serve(args: argparse.Namespace) -> dict[str, Any]:
    return _serve_loop(
        args,
        allow_web=not args.no_web,
        allow_telegram=not args.no_telegram,
    )


def command_widget(args: argparse.Namespace) -> dict[str, Any]:
    import webbrowser

    from .local_web import LocalWebService
    from .widget import HubWidget

    cfg = _load_cfg(args)
    hub = HubBrain(cfg)
    servers: list[tuple[str, Any]] = []
    errors: list[dict[str, str]] = []
    web_url = ""
    use_cloud = _cloud_ready(cfg)
    local_web = None if args.no_web else LocalWebService(hub)
    if use_cloud:
        try:
            relay = _start_cloud(cfg, hub)
            servers.append(("cloud", relay))
            web_url = cfg.cloud_url
        except Exception as exc:  # noqa: BLE001
            errors.append({
                "service": "cloud",
                "error": type(exc).__name__,
                "message": str(exc),
            })
    if local_web is not None and not use_cloud and local_web.configured:
        try:
            web_url = local_web.start()
        except (OSError, ConfigError) as exc:
            errors.append({"service": "web", "error": type(exc).__name__, "message": str(exc)})
    if not use_cloud and not args.no_telegram and cfg.telegram_token:
        try:
            bot = _start_telegram(cfg, hub)
            servers.append(("telegram", bot))
        except ConfigError as exc:
            errors.append({
                "service": "telegram",
                "error": type(exc).__name__,
                "message": str(exc),
            })
    cloud_web_url = web_url if use_cloud else ""
    on_open_web = (
        (lambda: webbrowser.open(cloud_web_url)) if cloud_web_url else None
    )
    try:
        widget = HubWidget(
            hub,
            max_seconds=args.seconds,
            device=_parse_device(args.device),
            language=args.language,
            speak_reply=args.speak,
            on_open_web=on_open_web,
            open_web_label="云端网页",
            local_web=local_web,
        )
        widget.run()
    finally:
        if local_web is not None:
            try:
                local_web.stop()
            except Exception:  # noqa: BLE001 - 退出时尽力释放监听端口
                pass
        for name, server in servers:
            try:
                server.stop()
                if name == "telegram":
                    server.wait(2.0)
            except Exception:  # noqa: BLE001
                pass
    return {
        "ok": True,
        "mode": "widget",
        "agent": cfg.agent,
        "project": str(cfg.project),
        "web": web_url or None,
        "local_web": bool(local_web and local_web.running),
        "cloud": any(name == "cloud" for name, _ in servers),
        "services": errors,
    }


def command_ask(args: argparse.Namespace) -> dict[str, Any]:
    from .voice import speech_text, transcribe_file

    text = " ".join(args.text or []).strip()
    if not text and args.file:
        text = transcribe_file(args.file, args.language).strip()
    if not text and not args.file and not sys.stdin.isatty():
        text = sys.stdin.read().strip()
    if not text:
        return {
            "ok": False,
            "error": "EMPTY_TEXT",
            "message": "没有可发送的内容",
            "hint": "传入文本、--file x.wav，或通过标准输入提供内容",
        }
    cfg = _load_cfg(args)
    hub = HubBrain(cfg)
    result = hub.ask(text, source="cli")
    if args.speak and result.get("ok"):
        spoken = speech_text(str(result.get("answer") or ""))
        if spoken:
            from ..voice.tts import speak

            speak(spoken, session_key="hub-cli")
    return result


def command_listen(args: argparse.Namespace) -> dict[str, Any]:
    from .voice import HubVoiceLoop, speech_text, transcribe_file

    cfg = _load_cfg(args)
    hub = HubBrain(cfg)
    if args.file:
        transcript = transcribe_file(args.file, args.language).strip()
        if not transcript:
            return {
                "ok": False,
                "error": "NO_SPEECH",
                "message": "转写结果为空",
                "source": args.file,
                "hint": "确认 WAV 里有清晰人声",
            }
        result = hub.ask(transcript, source="cli")
        if args.speak and result.get("ok"):
            spoken = speech_text(str(result.get("answer") or ""))
            if spoken:
                from ..voice.tts import speak

                speak(spoken, session_key="hub-cli")
        return {
            "ok": bool(result.get("ok")),
            "transcript": transcript,
            "brain": result,
            "source": args.file,
        }

    def on_event(event: dict[str, Any]) -> None:
        print(json.dumps(event, ensure_ascii=False), flush=True)

    loop = HubVoiceLoop(
        hub,
        max_seconds=args.seconds,
        device=_parse_device(args.device),
        language=args.language,
        speak_reply=args.speak,
        on_event=on_event,
        source="cli",
    )
    if not loop.start():
        return {"ok": False, "error": "VOICE_BUSY", "message": "语音监听已经在运行"}
    try:
        loop.wait()
    except KeyboardInterrupt:
        loop.stop()
        loop.wait(2.0)
    return {"ok": True, "mode": "listen", "stopped": True}


def command_check(args: argparse.Namespace) -> dict[str, Any]:
    from ..plugin_config import describe_config
    from ..voice.capture import sounddevice_available
    from ..voice.stt import SttConfig
    from ..voice.tts import TtsConfig
    from .backends import find_claude_cli, find_codex_cli

    cfg = _load_cfg(args)
    stt = SttConfig.from_env()
    tts = TtsConfig.from_env()
    codex_cli = find_codex_cli(cfg.codex_bin)
    claude_cli = find_claude_cli(cfg.claude_bin)
    active = tasks.list_tasks(cfg, include_finished=False, limit=10)
    return {
        "ok": True,
        "platform": sys.platform,
        "config": describe_config(),
        "hub": cfg.public_dict(),
        "agents": {
            "codex": {"available": bool(codex_cli), "cli": codex_cli},
            "claude": {"available": bool(claude_cli), "cli": claude_cli},
        },
        "stt": stt.public_dict(),
        "tts": tts.public_dict(),
        "microphone": {"sounddevice": sounddevice_available()},
        "tasks": {
            "active": active.get("active", 0),
            "max_concurrent": cfg.max_concurrent,
            "items": active.get("tasks", []),
        },
        "web": {"configured": bool(cfg.web_users), "host": cfg.web_host, "port": cfg.web_port},
        "cloud": {
            "configured": bool(cfg.cloud_url and cfg.cloud_token),
            "url": cfg.cloud_url or None,
        },
        "telegram": {
            "configured": bool(cfg.telegram_token),
            "allowed_users_configured": bool(cfg.telegram_allowed_users),
        },
    }


def command_start(args: argparse.Namespace) -> dict[str, Any]:
    cfg = HubConfig.load(project=args.project)
    prompt = " ".join(args.prompt).strip()
    return tasks.start_task(
        cfg,
        agent=args.agent or cfg.agent,
        project=args.project or str(cfg.project),
        prompt=prompt,
        name=args.name or "",
        permission=args.permission or "",
    )


def command_tasks(args: argparse.Namespace) -> dict[str, Any]:
    cfg = _load_cfg(args)
    return tasks.list_tasks(
        cfg,
        include_finished=bool(args.include_finished or args.all),
        limit=args.limit,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="say-pilot-hub",
        description="say-pilot 独立 hub：默认大脑 agent 协调多个 Codex / Claude 项目任务。",
    )
    sub = parser.add_subparsers(dest="command")

    def add_target(cmd: argparse.ArgumentParser) -> None:
        cmd.add_argument("--agent", help="覆盖默认大脑 agent（codex / claude）")
        cmd.add_argument("--project", help="覆盖默认项目名或目录")

    widget = sub.add_parser("widget", help="打开悬浮窗语音入口（同时托管已配置的网页与 Telegram）")
    add_target(widget)
    widget.add_argument("--seconds", type=float, default=30.0, help="单句最长监听秒数")
    widget.add_argument("--language", help="转写语言，如 zh / en")
    widget.add_argument("--device", help="输入设备序号或名称")
    widget.add_argument("--speak", action=argparse.BooleanOptionalAction, default=True, help="朗读大脑回复")
    widget.add_argument("--no-web", action="store_true", help="不启动网页入口")
    widget.add_argument("--no-telegram", action="store_true", help="不启动 Telegram 入口")

    serve = sub.add_parser("serve", help="启动网页与 Telegram 入口（阻塞运行）")
    add_target(serve)
    serve.add_argument("--host", help="网页监听地址（默认取配置）")
    serve.add_argument("--port", type=int, help="网页监听端口（默认取配置）")
    serve.add_argument("--no-web", action="store_true", help="不启动网页入口")
    serve.add_argument("--no-telegram", action="store_true", help="不启动 Telegram 入口")

    web = sub.add_parser("web", help="只启动网页入口")
    add_target(web)
    web.add_argument("--host", help="网页监听地址（默认取配置）")
    web.add_argument("--port", type=int, help="网页监听端口（默认取配置）")
    web.set_defaults(no_web=False, no_telegram=True)

    telegram = sub.add_parser("telegram", help="只启动 Telegram 入口")
    add_target(telegram)
    telegram.set_defaults(no_web=True, no_telegram=False)

    ask = sub.add_parser("ask", help="把文本、WAV 或标准输入交给大脑处理")
    add_target(ask)
    ask.add_argument("text", nargs="*", help="要发送的文本")
    ask.add_argument("--file", help="读取 WAV 文件转写后发送")
    ask.add_argument("--language", help="转写语言，如 zh / en")
    ask.add_argument("--speak", action=argparse.BooleanOptionalAction, default=False, help="朗读大脑回复")

    listen = sub.add_parser("listen", help="连续语音监听（或 --file 单次处理）")
    add_target(listen)
    listen.add_argument("--file", help="读取 WAV 文件单次处理")
    listen.add_argument("--seconds", type=float, default=30.0, help="单句最长监听秒数")
    listen.add_argument("--language", help="转写语言，如 zh / en")
    listen.add_argument("--device", help="输入设备序号或名称")
    listen.add_argument("--speak", action=argparse.BooleanOptionalAction, default=True, help="朗读大脑回复")

    check = sub.add_parser("check", help="检查配置、CLI、语音与入口是否就绪")
    add_target(check)

    start = sub.add_parser("start", help="把任务交给指定 agent 在项目里执行")
    start.add_argument("--agent", choices=("codex", "claude"), help="执行任务的 agent（默认用大脑 agent）")
    start.add_argument("--project", help="目标项目名或目录（默认用配置里的项目）")
    start.add_argument("--name", help="任务名称")
    start.add_argument(
        "--permission",
        help="任务权限档位：request（请求批准，默认）/ auto-review（帮我批准，仅 codex）/ full-access（完全访问）",
    )
    start.add_argument("prompt", nargs="+", help="任务内容")

    list_cmd = sub.add_parser("tasks", help="列出任务")
    add_target(list_cmd)
    list_cmd.add_argument("--include-finished", action="store_true", help="包含已结束的任务")
    list_cmd.add_argument("--all", action="store_true", help="等同 --include-finished")
    list_cmd.add_argument("--limit", type=int, default=20, help="最多返回条数")

    task = sub.add_parser("task", help="查看单个任务状态")
    add_target(task)
    task.add_argument("task_id")

    cancel = sub.add_parser("cancel", help="取消任务")
    add_target(cancel)
    cancel.add_argument("task_id")

    message = sub.add_parser("message", help="向已结束任务续发消息")
    add_target(message)
    message.add_argument("task_id")
    message.add_argument("text", nargs="+")

    sub.add_parser("mcp", help="以 MCP stdio 服务运行（供大脑 agent 调用）")
    sub.add_parser("brain-mcp", help="以 MCP stdio 服务运行大脑专用工具（仅注入大脑）")
    sub.add_parser("desktop-mcp", help="以 MCP stdio 服务运行 say-pilot 桌面与手机工具（供大脑与 worker 调用）")
    runner = sub.add_parser("runner", help="内部任务 worker")
    runner.add_argument("task_id")

    return parser


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if not raw:
        raw = ["widget"]
    elif raw[0].startswith("-") and raw[0] not in ("-h", "--help"):
        raw = ["widget", *raw]
    args = _build_parser().parse_args(raw)
    try:
        if args.command == "serve":
            out: Any = command_serve(args)
        elif args.command == "web" or args.command == "telegram":
            out = command_serve(args)
        elif args.command == "widget":
            out = command_widget(args)
        elif args.command == "ask":
            out = command_ask(args)
        elif args.command == "listen":
            out = command_listen(args)
        elif args.command == "check":
            out = command_check(args)
        elif args.command == "start":
            out = command_start(args)
        elif args.command == "tasks":
            out = command_tasks(args)
        elif args.command == "task":
            out = tasks.get_task(_load_cfg(args), args.task_id)
        elif args.command == "cancel":
            out = tasks.cancel_task(_load_cfg(args), args.task_id)
        elif args.command == "message":
            out = tasks.send_task_message(
                _load_cfg(args), args.task_id, " ".join(args.text)
            )
        elif args.command == "mcp":
            from .mcp_server import main as mcp_main

            mcp_main()
            return 0
        elif args.command == "brain-mcp":
            from .brain_mcp import main as brain_mcp_main

            brain_mcp_main()
            return 0
        elif args.command == "desktop-mcp":
            from .. import mcp_server as desktop_mcp

            desktop_mcp.main([])
            return 0
        elif args.command == "runner":
            from . import runner

            return runner.main([args.task_id])
        else:
            out = {"ok": False, "error": "UNKNOWN_COMMAND", "message": str(args.command)}
    except Exception as exc:  # noqa: BLE001 - 命令行统一输出结构化错误
        from ..voice.capture import MicError
        from ..voice.stt import SttError

        if isinstance(exc, (ConfigError, SttError, MicError)):
            out = {
                "ok": False,
                "error": type(exc).__name__,
                "message": str(exc),
                "hint": getattr(exc, "hint", None),
            }
        else:
            out = {
                "ok": False,
                "error": type(exc).__name__,
                "message": str(exc),
            }
        _print_json(out)
        return 1
    _print_json(out)
    return 0 if out.get("ok", True) is not False else 1


if __name__ == "__main__":
    raise SystemExit(main())
