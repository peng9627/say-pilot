# 本地与持续集成检查

在项目根目录、已安装依赖的 Python 环境中运行全套检查。

```sh
python scripts/check.py
```

脚本依次运行五项检查。某项失败后仍会运行剩余项目，最后汇总耗时和状态，任一失败都会返回非零退出码。Python 测试会在终端列出跳过项的位置、数量和原因。

| 项目 | 实际检查 |
| --- | --- |
| `python` | 当前解释器的 `python -m pytest -q -ra`，包含本机可用的平台专项 |
| `worker` | 在 `cloudflare` 运行 `npm test`，使用 Node 测试运行器 |
| `lint` | Electron 页面契约和 JavaScript 语法检查 |
| `types` | 通过 TypeScript 检查 Electron 脚本 |
| `ui` | 为 `npm run test:ui` 设置 `SAY_PILOT_RUN_ELECTRON_UI=1`，在实际 BrowserWindow 中执行交互断言 |

局部复测可以指定一项或多项，例如 `python scripts/check.py --only worker lint types ui`。真实窗口检查需要可用的图形桌面，缺少 Electron 或无法建窗时会报告失败。

## 首次准备

项目要求 Python 3.11 及以上，Electron 依赖要求 Node.js 22.12 及以上。与 CI 对齐可选择 Python 3.14 和 Node.js 24。先创建并激活虚拟环境。

**macOS**

```sh
python3 -m venv .venv
source .venv/bin/activate
```

**Windows PowerShell**

```powershell
py -3.14 -m venv .venv
.\.venv\Scripts\Activate.ps1
```

两端均按项目依赖与锁文件安装。首次运行 Electron 时，如果本地尚无对应的二进制程序，其安装器会下载。

```sh
python -m pip install -e ".[dev,voice]"
npm --prefix cloudflare ci
npm --prefix desktop-ui/electron ci
python scripts/check.py
```

脚本为子进程设置临时用户目录，隔离现有 say-pilot 配置及 Codex、Claude 的会话路径。窗口测试使用模拟桥接数据。Worker 测试在本地执行，无需部署或配置 Cloudflare 凭据。

macOS 的两项截图集成测试在后台创建专用窗口，检查真实的系统截图、缩放和坐标换算。没有图形桌面或屏幕录制权限时会列出跳过原因。模拟转写的单元测试关闭系统语音预热，避免申请真实语音识别权限。

## 持续集成

[GitHub Actions 工作流](../.github/workflows/check.yml) 在推送、拉取请求及手动触发时并行运行 macOS 和 Windows 作业。两端都使用上面的总检查命令，任一平台失败不会取消另一平台。作业摘要列出各项结果及 Python 跳过用例的名称、原因。完整日志可查看每个测试运行器的输出。

Windows 的 UIA、语音和屏幕相关测试依赖 Windows PowerShell、.NET 和桌面环境。macOS 的原生测试依赖 PyObjC、SDK 或可用窗口。两端测试的跳过原因应结合另一端结果查看。真实设备与麦克风验收另见 [Windows 测试清单](windows-test-checklist.md)。
