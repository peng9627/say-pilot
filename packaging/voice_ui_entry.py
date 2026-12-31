"""PyInstaller 入口：启动桌面 Electron 使用的语音桥接进程。"""

from __future__ import annotations

from say_pilot.voice.ui_bridge import main


if __name__ == "__main__":
    raise SystemExit(main())
