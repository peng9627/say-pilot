# say-pilot 桌面界面

界面是同一套原生 HTML/CSS/JavaScript。仓库使用 Electron 作为桌面壳，支持开发预览和 Electron 应用打包。语音桥接、MCP 和技能继续由 Python 负责。

## 本地预览

在 `desktop-ui/electron` 目录安装 Electron 依赖后，可以运行 `npm start` 预览界面，运行 `npm run package` 生成 Electron 应用。预览壳和打包应用都通过 stdin/stdout JSONL 与 Python `say_pilot.voice.ui_bridge` 通信。

也可以在仓库根目录运行 `python scripts/build_desktop_ui.py`，它会调用同一条 Electron 打包命令，并按当前系统选择平台和架构。

Electron 打包会优先用当前 Python 环境的 PyInstaller 生成平台匹配的 `say-pilot-ui-bridge`，并放入应用资源，因此正常打包结果不需要目标机单独安装 Python。构建机没有 PyInstaller 时会回退到源码桥接模式，设置 `SAY_PILOT_BUNDLE_BRIDGE=required` 可以把这类回退变成构建错误。复制到另一台机器时仍需要可用的 Codex 或 Claude 命令行程序，因为它们来自宿主应用并带有登录、许可和平台资源，默认不会被擅自复制进安装包。需要受控内部分发时，可在打包前设置 `SAY_PILOT_CODEX_BUNDLE` 或 `SAY_PILOT_CLAUDE_BUNDLE`，应用会把对应 bundle 放入资源并自动注入路径。设置 `SAY_PILOT_PROJECT_ROOT` 可以让开发模式改用外部源码目录，便于热更新。Tauri 和独立 Python 打包链路仍不提供。

macOS 打包会保留内置 Python 的相对符号链接。遇到失效链接、绝对链接或指向应用内桥接目录之外的链接时，构建会失败，以免应用换机后找不到运行时。

## 交互

紧凑条始终只保留图标、一行状态或实时转写和开始/暂停按钮。点击图标或文本后，窗口切换到详情模式；详情模式提供会话选择、实时输入、附件发送、最近识别、最近回复、流式大脑进度、图形审批、本地应用、设置、打断朗读、关闭会话和退出应用。点击“打开本地应用”会打开独立 Electron 窗口，在其中查看历史、发送消息和附件、审批、停止任务、调整设置。主面板和聊天窗口都能在“发送”旁新建会话。重置成功后历史仍可回看，未发送的草稿和附件会保留。

开发模式下也可以设置 `SAY_PILOT_DESKTOP_BRIDGE` 指向独立桥接进程，或设置 `SAY_PILOT_PYTHON` / `SAY_PILOT_PROJECT_ROOT` 指定 Python 环境。

`say-pilot-hub` 保留为 Python 命令行工具，按需由宿主启动。

Electron 的检查链位于 `desktop-ui/electron`。运行 `npm run check` 会执行静态界面契约检查、JavaScript 类型检查和页面冒烟检查；具备桌面 GUI 的环境还可以设置 `SAY_PILOT_RUN_ELECTRON_UI=1` 运行完整的 `BrowserWindow` 流程。


## 共用聊天界面

[chat/index.html](chat/index.html) 是桌面和云端 Web 唯一的聊天模板。[chat/chat.css](chat/chat.css) 和 [chat/chat.js](chat/chat.js) 负责布局与交互，[chat/markdown.js](chat/markdown.js) 渲染回复。两端通过 [chat/transport.js](chat/transport.js) 选择桥接命令或 Worker 请求。桌面通过 [chat/events.js](chat/events.js) 接收实时进度，无需本地 HTTP 服务。Worker 在打包时读取相同资源，浏览器拿到一份内嵌脚本和样式的页面。Telegram 保留原生命令和消息格式。

聊天列表用方向键、Home、End 移动焦点，Enter 或空格打开会话，Escape 返回当前对话。悬浮窗里按 Ctrl / Command + Enter 发送。可用 [统一检查命令](../docs/testing.md) 验证真实窗口与 Worker 行为。
