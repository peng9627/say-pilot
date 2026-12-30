# say-pilot 桌面界面

界面是同一套原生 HTML/CSS/JavaScript。仓库使用 Electron 作为桌面壳，支持开发预览和 Electron 应用打包。语音桥接、MCP 和技能继续由 Python 负责。

## 本地预览

在 `desktop-ui/electron` 目录安装 Electron 依赖后，可以运行 `npm start` 预览界面，运行 `npm run package` 生成 Electron 应用。预览壳和打包应用都通过 stdin/stdout JSONL 与 Python `say_pilot.voice.ui_bridge` 通信。

也可以在仓库根目录运行 `python scripts/build_desktop_ui.py`，它会调用同一条 Electron 打包命令，并按当前系统选择平台和架构。

Electron 打包只包含桌面界面和 Electron 运行时，不把 Python 或 PyInstaller 打进应用。运行打包结果前，需要设置 `SAY_PILOT_PROJECT_ROOT` 指向 say-pilot 项目根目录，并准备好可用的 Python 环境。Tauri 和独立 Python 打包链路仍不提供。

## 交互

紧凑条始终只保留图标、一行状态或实时转写和开始/暂停按钮。点击图标或文本后，窗口切换到详情模式；详情模式提供会话选择、实时输入、最近识别、最近回复、打断朗读、关闭会话和退出应用。

开发模式下也可以设置 `SAY_PILOT_DESKTOP_BRIDGE` 指向独立桥接进程，或设置 `SAY_PILOT_PYTHON` / `SAY_PILOT_PROJECT_ROOT` 指定 Python 环境。

`say-pilot-hub` 保留为 Python 命令行工具，按需由宿主启动。
