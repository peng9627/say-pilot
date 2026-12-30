# say-pilot 桌面界面

界面是同一套原生 HTML/CSS/JavaScript。仓库保留 Electron 开发壳用于本地调试，桌面安装包构建已移除。语音桥接、MCP 和技能继续由 Python 负责。

## 本地预览

在 `desktop-ui/electron` 目录安装 Electron 依赖后，可以运行 `npm start` 预览界面。预览壳通过 stdin/stdout JSONL 与 Python `say_pilot.voice.ui_bridge` 通信。

仓库不再提供 Electron + PyInstaller 或 Tauri 的打包脚本、配置和产物。需要桌面面板时，运行环境会优先使用外部 `SAY_PILOT_DESKTOP_UI`，找不到时回退到 Python Tk 面板。

## 交互

紧凑条始终只保留图标、一行状态或实时转写和开始/暂停按钮。点击图标或文本后，窗口切换到详情模式；详情模式提供会话选择、实时输入、最近识别、最近回复、打断朗读、关闭会话和退出应用。

开发模式下也可以设置 `SAY_PILOT_DESKTOP_BRIDGE` 指向独立桥接进程，或设置 `SAY_PILOT_PYTHON` / `SAY_PILOT_PROJECT_ROOT` 指定 Python 环境。

`say-pilot-hub` 保留为 Python 命令行工具，按需由宿主启动。
