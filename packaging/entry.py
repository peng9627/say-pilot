"""PyInstaller 入口：打包后的可执行文件直接进入 hub 命令行。"""

from __future__ import annotations

import sys

from say_pilot.hub.__main__ import main


if __name__ == "__main__":
    sys.exit(main())
