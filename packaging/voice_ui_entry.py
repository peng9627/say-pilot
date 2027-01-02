"""PyInstaller 入口：启动桌面 Electron 使用的语音桥接进程。"""

from __future__ import annotations

import sys

from say_pilot.voice.ui_bridge import main


if __name__ == "__main__":
    # 冻结后 sys.executable 指向本程序。分发任务和语音模块使用的子进程命令。
    if sys.argv[1:2] == ["runner"]:
        from say_pilot.hub.runner import main as runner_main

        raise SystemExit(runner_main(sys.argv[2:]))
    if len(sys.argv) >= 4 and sys.argv[1:3] == ["-m", "say_pilot.voice"] and sys.argv[3] in {"auto", "widget"}:
        from say_pilot.voice.__main__ import main as voice_main

        raise SystemExit(voice_main(sys.argv[3:]))
    if len(sys.argv) > 1 and sys.argv[1] in {"mcp", "brain-mcp", "desktop-mcp"}:
        command = sys.argv.pop(1)
        if command == "mcp":
            from say_pilot.hub.mcp_server import main as mcp_main

            raise SystemExit(mcp_main() or 0)
        if command == "brain-mcp":
            from say_pilot.hub.brain_mcp import main as brain_mcp_main

            raise SystemExit(brain_mcp_main() or 0)
        from say_pilot import mcp_server as desktop_mcp

        raise SystemExit(desktop_mcp.main([]) or 0)
    raise SystemExit(main())
