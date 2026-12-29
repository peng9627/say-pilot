# say-pilot 桌面界面

桌面壳采用 Electron，界面是同一套原生 HTML/CSS/JavaScript。macOS、Windows、Linux 共用窗口与交互代码，语音桥接、MCP、技能继续由 Python 负责。

## 构建

在项目根目录运行：

~~~bash
python3 scripts/build_desktop_ui.py
~~~

脚本会先用 PyInstaller 生成独立的 Python 语音桥接，再用 Electron Packager 生成当前系统的应用：

- macOS：`dist/say-pilot.app` 与 `dist/say-pilot-macos-x64.zip`（Apple Silicon 为 arm64）。
- Windows：`dist/say-pilot-win32-x64/` 与对应 zip。
- Linux：`dist/say-pilot-linux-x64/` 与对应 zip。

跨平台界面代码可以复用；完整安装包需在对应系统上执行构建，语音桥接会随宿主平台打包。`--bridge-only` 可以只重建 Python 桥接，`--skip-backend` 可以复用已有桥接产物。

首轮需要 Node.js 22.12+ 与 PyInstaller；Electron 运行时使用预编译二进制，不需要 Rust 编译。

macOS 会优先复用本机固定证书 `say-pilot hub local signing`，并把证书指纹写入固定的 designated requirement，后续覆盖安装不会改变应用签名身份。证书由 `scripts/setup_local_codesign.py` 创建；没有证书时回退临时签名，也可以传 `--ad-hoc` 强制使用临时签名。

## 交互

紧凑条始终只保留图标、一行状态或实时转写和开始/暂停按钮。点击图标或文本后，窗口切换到详情模式；详情模式提供会话选择、实时输入、最近识别、最近回复、打断朗读、关闭会话和退出应用。

Electron 壳通过 stdin/stdout JSONL 与 Python `say_pilot.voice.ui_bridge` 通信。开发模式下也可以设置 `SAY_PILOT_DESKTOP_BRIDGE` 指向独立桥接可执行文件，或设置 `SAY_PILOT_PYTHON` / `SAY_PILOT_PROJECT_ROOT` 指定 Python 环境。

没有可用桌面壳产物时，Python Tk 面板继续作为兼容回退路径。

`say-pilot-hub` 不再打包成第二个桌面 App；它保留为 Python 命令行工具，按需由宿主启动。唯一安装的桌面应用是 `say-pilot.app`。
