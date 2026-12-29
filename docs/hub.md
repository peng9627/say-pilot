# 独立 Hub 模式

say-pilot hub 是一个独立桌面入口：本机悬浮窗语音、命令行、网页和 Telegram 都连接到同一个配置好的默认「大脑」agent（Codex 或 Claude），由它通过 MCP 工具把任务分配给不同项目里的 Codex / Claude 并行执行。正式网页和 Telegram webhook 发布在 Cloudflare Worker 上，本机 App 通过 `CloudRelay` 轮询任务并回传结果；接入时不需要在 Codex 或 Claude 会话里安装 say-pilot 技能或插件：大脑和 worker 启动时都会自动注入 say-pilot 的 35 个桌面与手机控制工具，大脑还会额外获得 8 个 `say_pilot_brain` 专用工具来查看电脑、项目、会话和 token 用量，以及新建项目或 worker 会话；worker 不会加载这 8 个工具。`skills/say-pilot/SKILL.md` 只是给宿主模型的使用指引。项目和任务不需要单独的列表界面，直接问大脑即可；网页只保留与大脑的聊天记录列表（带来源，可回看历史会话）。多台电脑同时启动时，网页和 Telegram 都可以选择目标电脑，并切换该电脑的大脑 agent、模型、工作区和项目。

## 工作方式

```text
浏览器 / Telegram
        ↓ HTTPS
Cloudflare Worker（登录、网页、Telegram webhook、会话历史、任务队列）
        ↕ /agent/poll、/agent/result
本机 say-pilot-hub App（CloudRelay + HubBrain）
        ↓ MCP stdio（大脑：9 个 hub_* + 8 个 brain_* + 35 个 say_pilot；worker：35 个 say_pilot）
                 任务状态与 runner 进程
                    ↙              ↘
              Codex CLI         Claude CLI（应用内置）
           （注入 say_pilot）  （注入 say_pilot）
               项目 A             项目 B

本机悬浮窗语音 / 命令行 ask ──→ HubBrain，并通过 /agent/exchange 同步聊天记录
```

大脑每次启动时通过命令行参数注入 `say_pilot_hub`（9 个协调工具）、`say_pilot_brain`（8 个状态与会话专用工具）和 `say_pilot`（35 个桌面与手机工具）三个 MCP 服务，会话记录保存在状态目录的 `brain.json` 里，按「agent + 项目」续聊；续聊发现旧会话丢失时会自动新建一次。大脑自己的权限由配置文件里的 `SAY_PILOT_HUB_BRAIN_PERMISSION` 决定，三档对齐 Codex 桌面端：`request`（请求批准，默认）、`auto-review`（帮我批准，仅 Codex）、`full-access`（完全访问）。Codex 大脑的三档都通过 `codex app-server` 交互式运行，因此大脑工作期间可以继续发送消息并直接 steer 当前轮次。`request` 档使用 `workspace-write` 沙箱和 `on-request` 审批，`auto-review` 档使用 `workspace-write` 沙箱和自动评审，`full-access` 档使用 `danger-full-access` 沙箱和 `approval_policy="never"`。需要审批的操作会生成审批卡片，推送到桌面悬浮窗、本地网页与 Telegram，云模式下同时推送到 Cloudflare 网页与 Telegram，任一端点击「允许」或「拒绝」后回传给 Codex，超时（`SAY_PILOT_HUB_APPROVAL_TIMEOUT`，默认 600 秒）视为拒绝。三个档位都会把 say-pilot 自己的 `say_pilot_hub`、`say_pilot_brain`、`say_pilot` 三个 MCP 服务设成 `default_tools_approval_mode="approve"`，保证协调工具、状态工具与桌面/手机工具无需逐个确认。Claude 不需要单独安装 CLI：启动时自动探测 Claude 桌面应用内置的 Claude Code 二进制，并复用桌面登录凭据；Claude 大脑的 `request` 档通过该内置 CLI 的 `--input-format stream-json --output-format stream-json --permission-mode manual --permission-prompt-tool stdio` 交互运行，用 `can_use_tool` 控制请求把需要审批的工具调用转成同一套审批卡片，推送到桌面悬浮窗、本地网页与 Telegram（云模式下为 Cloudflare 网页与 Telegram），由用户点击允许或拒绝，超时视为拒绝；`say_pilot_hub`、`say_pilot_brain` 与 `say_pilot` 的 MCP 工具通过 `--allowedTools` 预先放行；`full-access` 档用 `--dangerously-skip-permissions`，`auto-review` 档不支持（Claude CLI 没有自动评审子代理，会返回 `BRAIN_PERMISSION_UNSUPPORTED`）。两者都可以直接操作本机界面或手机，也可以把独立任务分配给 worker。

真正动手的是 runner 进程拉起的 worker CLI：每个任务的权限档位由大脑在 `hub_start_task(permission=...)` 里按任务指定，不写时默认 `request`。Codex 的三个权限档位全部通过 `codex app-server` 交互式运行，`request` 使用 `workspace-write` 沙箱和 `on-request` 审批，`auto-review` 使用 `workspace-write` 沙箱和自动评审，`full-access` 使用 `danger-full-access` 沙箱和 `approval_policy="never"`。需要审批的操作会推送到桌面悬浮窗、本地网页与 Telegram（云模式下为 Cloudflare 网页与 Telegram），由用户点击允许或拒绝，超时视为拒绝；三个档位都会把 `say_pilot` MCP 服务设成 `default_tools_approval_mode="approve"`，保证 worker 的桌面与手机工具调用不会被审批拦住。Claude 的 `request` 档通过同一套 stream-json 交互协议运行，用 `--permission-mode manual --permission-prompt-tool stdio` 将需要审批的工具调用推送到审批中心，`say_pilot` 的 35 个 MCP 工具通过 `--allowedTools` 预先放行，`full-access` 档用 `--dangerously-skip-permissions`，同样不支持 `auto-review`。续聊同一任务会沿用该任务创建时的档位，并重新声明沙箱与审批策略。无论大脑还是 worker、新会话还是续聊，启动时都会注入 `say_pilot` MCP 服务（35 个桌面与手机工具），所以 worker 不需要另外安装技能或插件也能控制电脑和手机。`say_pilot_brain` 只注入大脑；worker 的 Codex、Claude 以及续聊命令都不包含这个服务，也不会获得 `brain_*` 工具。启动任务不会阻塞大脑，多个任务可以同时运行，数量受 `SAY_PILOT_HUB_MAX_CONCURRENT` 限制。

## 配置

配置文件位置：

- macOS / Linux：`~/.config/say-pilot/say-pilot.conf`
- Windows：`%APPDATA%\say-pilot\say-pilot.conf`
- 可用 `SAY_PILOT_CONFIG` 环境变量指向其他文件

同名环境变量优先于配置文件。配置键与语音设置共用这份文件。

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `SAY_PILOT_HUB_AGENT` | `codex` | 默认大脑，`codex` 或 `claude` |
| `SAY_PILOT_HUB_BRAIN_MODEL` | 空 | 大脑使用的模型，留空用 CLI 默认；Codex 传 `-m`，Claude 传 `--model` |
| `SAY_PILOT_HUB_WORKSPACE` | `~/IdeaProjects`（不存在时为用户目录） | 工作区根目录；大脑默认在这里运行（未单独设置 `SAY_PILOT_HUB_PROJECT` 时），也是项目列表的基准 |
| `SAY_PILOT_HUB_PROJECT` | 等于工作区 | 默认项目；相对路径按工作区解析 |
| `SAY_PILOT_HUB_STATE_DIR` | 配置文件同级的 `hub/` | 大脑会话、任务与聊天记录保存目录 |
| `SAY_PILOT_HUB_CODEX_BIN` | 自动探测 | 指定 Codex CLI 路径 |
| `SAY_PILOT_HUB_CLAUDE_BIN` | 自动探测 | 指定完整 CLI 路径；留空时自动探测 Claude 桌面应用内置 CLI，并复用桌面登录凭据 |
| `SAY_PILOT_HUB_BRAIN_PERMISSION` | `request` | 大脑权限档位：`request`（请求批准）/ `auto-review`（帮我批准，仅 Codex）/ `full-access`（完全访问）；Claude 不支持 `auto-review` |
| `SAY_PILOT_HUB_CODEX_SANDBOX` | `workspace-write` | 旧任务缺少权限档位时的 Codex 沙箱回退：`read-only` / `workspace-write` / `danger-full-access`；新任务由 `hub_start_task(permission=...)` 决定 |
| `SAY_PILOT_HUB_CLAUDE_PERMISSION_MODE` | `auto` | 旧任务缺少权限档位时的 Claude 权限回退：`auto`（跳过确认）、`acceptEdits`、`bypassPermissions`、`manual`、`dontAsk`、`plan`；新任务由 `hub_start_task(permission=...)` 决定 |
| `SAY_PILOT_HUB_MAX_CONCURRENT` | `4` | 同时运行的任务上限，范围 1–16 |
| `SAY_PILOT_HUB_BRAIN_TIMEOUT` | `600` | 大脑单次回复超时（秒），范围 5–7200 |
| `SAY_PILOT_HUB_APPROVAL_TIMEOUT` | `600` | 交互审批等待超时（秒），范围 5–86400，超时按拒绝处理 |
| `SAY_PILOT_HUB_HOST_ID` | 主机名规范化后的值 | 这台电脑在网页和 Telegram 里的唯一标识，只允许字母、数字、`_` 和 `-`，最长 48 个字符 |
| `SAY_PILOT_HUB_HOST_NAME` | 本机主机名 | 网页电脑下拉框和 Telegram `/hosts` 里显示的名字 |
| `SAY_PILOT_HUB_CLOUD_URL` | 空 | Cloudflare Worker 公网地址，例如 `https://say-pilot.883848.xyz`；配置后网页和 Telegram 使用云端入口 |
| `SAY_PILOT_HUB_CLOUD_TOKEN` | 空 | 本机 App 调用 Worker 的 Bearer token，对应 Worker secret `CENTER_AGENT_TOKEN` |
| `SAY_PILOT_HUB_WEB_HOST` | `127.0.0.1` | 网页监听地址 |
| `SAY_PILOT_HUB_WEB_PORT` | `8765` | 网页监听端口 |
| `SAY_PILOT_HUB_WEB_USERS` | 空 | 网页登录账号，格式 `用户名:密码`，多个用逗号分隔；留空则不启用网页 |
| `SAY_PILOT_HUB_WEB_SECRET` | 空 | 登录 cookie 的签名密钥；配置后重启仍保持登录，留空则每次启动重新生成临时密钥 |
| `SAY_PILOT_HUB_TELEGRAM_TOKEN` | 空 | Telegram bot token；留空则不启用 Telegram |
| `SAY_PILOT_HUB_TELEGRAM_ALLOWED_USERS` | 空 | 允许访问的 Telegram 数字用户 id，多个用逗号或空格分隔；启用 Telegram 时必填 |
| `SAY_PILOT_HUB_TELEGRAM_PROXY` | 空 | 访问 Telegram API 的 HTTP/HTTPS 代理，例如 `http://127.0.0.1:7890` |

一份最小配置示例：

```ini
SAY_PILOT_HUB_AGENT = "codex"
SAY_PILOT_HUB_BRAIN_MODEL = ""
SAY_PILOT_HUB_BRAIN_PERMISSION = "request"
SAY_PILOT_HUB_WORKSPACE = "/Users/you/IdeaProjects"
SAY_PILOT_HUB_PROJECT = "my-app"
SAY_PILOT_HUB_MAX_CONCURRENT = "4"
SAY_PILOT_HUB_CLOUD_URL = "https://say-pilot.883848.xyz"
SAY_PILOT_HUB_CLOUD_TOKEN = "和 Worker 的 CENTER_AGENT_TOKEN 相同"
```

`SAY_PILOT_HUB_BRAIN_MODEL` 留空时使用 CLI 自己的默认模型，填入模型名后大脑每次启动都会带上它（如 Codex 的 `gpt-5-codex`、Claude 的 `claude-sonnet-4-5`）。`SAY_PILOT_HUB_BRAIN_PERMISSION` 配置大脑自己的权限档位（默认 `request`，需要大脑直接写文件或执行超出沙箱的命令时改成 `full-access`）；worker 每个任务的权限不在这里配置，由大脑调用 `hub_start_task` 时按任务指定。`SAY_PILOT_HUB_WORKSPACE` 设置大脑默认工作区，`SAY_PILOT_HUB_PROJECT` 可指定默认项目。要使用正式网页入口，配置 `SAY_PILOT_HUB_CLOUD_URL` 与 `SAY_PILOT_HUB_CLOUD_TOKEN`；本机调试仍可追加 `SAY_PILOT_HUB_WEB_USERS = "admin:换成你的密码"` 和 `SAY_PILOT_HUB_TELEGRAM_TOKEN` 等本地入口配置。运行 `say-pilot-hub check` 会检查配置、CLI、语音依赖与入口状态，输出不包含密钥。

## 使用

### 语音悬浮窗

```bash
say-pilot-hub            # 等价于 say-pilot-hub widget
```

悬浮窗支持开始 / 暂停连续语音聆听并显示转写与回复，默认朗读回复；来自网页、Telegram 和命令行的新往来也会实时显示在悬浮窗里。点底部“历史”会打开本地历史会话窗口，可按来源查看全部会话并删除（删除会同时同步到云端）。悬浮窗底部的操作区分成两行并固定在窗口底部；转写和回复在窗口内的滚动区域显示，长文本不会改变窗口高度或把底部按钮挤出可视范围。点“设置”可修改大脑、模型、工作区与项目，保存时同步写入 `say-pilot.conf`，下次启动继续使用；切换大脑或工作区会开启新会话。悬浮窗内的“本地网页”区域可以随时打开或关闭本地网页服务；打开后会显示实际访问地址，并可点“打开浏览器”直接访问，关闭后立即停止监听。未配置 `SAY_PILOT_HUB_WEB_USERS` 时会提示缺少网页登录账号。

没有配置云端入口且已配置网页账号时，`widget` 会像以前一样自动启动本地网页；配置了云端入口时，本地网页默认关闭，可随时从悬浮窗打开，云端入口仍由底部“云端网页”按钮打开。`--no-web`、`--no-telegram` 可分别隐藏本地网页控制区并关闭本地 Telegram 入口，也可用 `--agent`、`--project` 临时覆盖默认大脑与项目。

### 网页与 Telegram

正式入口是 Cloudflare Worker：浏览器打开部署后的 Worker 地址（当前为 `https://say-pilot.883848.xyz/`），登录后直接和大脑对话。页面顶栏的“电脑”下拉框用于在多台已启动的电脑之间切换（选择会记在浏览器里）；点“设置”可以修改所选电脑的大脑 agent（Codex / Claude）、模型、工作区路径和项目，保存后由该电脑的 `CloudRelay` 应用并写入本地配置，之后的消息按新设置执行。切换 agent 或工作区会开启新的大脑上下文，旧会话仍保留在历史里。

页面左侧是聊天记录列表：每条会话和消息都带来源标签（本地语音 / 网页 / Telegram / 命令行），可以只读回看任意历史会话并回到当前对话；列表右侧的“删除”会删除云端记录并通知所属电脑同步删除本地记录。每次“新对话”或大脑会话失效后会自动开启一个新会话。Cloudflare Worker 会把网页和 Telegram 消息排入队列，由本机 App 的 `CloudRelay` 取走交给大脑；本机 App 离线时页面会显示“本机离线”，消息保留在队列里，等本机上线再处理。

Telegram 只有白名单用户的私聊消息会被处理（群聊消息直接忽略）。直接发消息就是交给所选电脑的大脑处理并记入聊天记录（来源为 Telegram），支持的命令：

- `/start`、`/help`：帮助
- `/hosts`：列出已连接的电脑；`/hosts 序号` 选择电脑
- `/status`、`/settings`：查看所选电脑的大脑、模型、工作区和项目
- `/agent`：查看当前 agent；`/agent codex` 或 `/agent claude` 切换大脑（会清空当前模型并开启新上下文）
- `/model`：查看当前模型；`/model 模型名` 指定模型；`/model default` 恢复 CLI 默认模型
- `/workspace`：查看工作区；`/workspace /绝对/路径` 切换工作区（新工作区必须在该电脑上存在）
- `/project`：查看项目；`/project 项目名或路径` 切换项目
- `/new`：开启新对话，清空大脑续聊会话，历史记录仍保留
- `/history`：查看当前会话的最近消息（带来源）
- `/delete 会话ID`：删除会话（云端立即删除，并通知电脑同步删除本地记录）

长回复会按 3900 字符分块发送。设置类命令由 Cloudflare 排入所选电脑的任务队列，电脑上线后应用并在 Telegram 里回执结果；设置会持久化，重启 App 后仍然生效。

桌面悬浮窗、命令行和语音的大脑对话会通过 `HubBrain` 同步到 Worker 的 `conversations`，因此网页聊天列表能看到全部来源：本地语音 / 网页 / Telegram / 命令行。三端共用同一个大脑上下文：无论从哪一端发送，后续在另一端继续发消息都会沿用它；桌面端、网页和 Telegram 里的新往来也会实时出现在另外两端。网络异常时本机会把未送达的往来和删除请求写入状态目录，恢复连接后自动重试。

本机的 `say-pilot-hub web`、`say-pilot-hub telegram`、`say-pilot-hub serve` 仍保留作为调试入口；当配置了 `SAY_PILOT_HUB_CLOUD_URL` 和 `SAY_PILOT_HUB_CLOUD_TOKEN` 时，`widget`/`serve` 会优先启动 CloudRelay，不再启动本机 Telegram 长轮询，避免和 Cloudflare webhook 冲突。此时仍可在 `widget` 悬浮窗按需打开本地网页；`serve` 不提供悬浮窗开关。

`CloudRelay` 把同一个云端任务在 2 秒窗口内产生的流式片段合并后上报 `/agent/result`；大脑轮次完成或停止时，尚未发送的缓冲会直接丢弃，由最终结果消息提交全文。空闲时每 2 秒轮询一次，worker 运行期间仍保持 1 秒心跳。这样减少发布到 Cloudflare Durable Object 的中间写入，同时保留运行中进度和在线状态。

### Cloudflare Worker 部署

`cloudflare/` 是 Worker 项目，包含网页登录、Durable Object 会话存储、任务队列、Telegram webhook 和本机 agent API。首次配置：

```bash
cd cloudflare
wrangler secret put WEB_USERS --name say-pilot-hub
wrangler secret put WEB_SESSION_SECRET --name say-pilot-hub
wrangler secret put TELEGRAM_BOT_TOKEN --name say-pilot-hub
wrangler secret put ALLOWED_TELEGRAM_USER_IDS --name say-pilot-hub
wrangler secret put TELEGRAM_WEBHOOK_SECRET --name say-pilot-hub
wrangler secret put CENTER_AGENT_TOKEN --name say-pilot-hub
wrangler deploy
```

`CENTER_AGENT_TOKEN` 只在本机配置和 Worker secret 中使用，不要写进仓库。`wrangler.jsonc` 已配置自定义域 `say-pilot.883848.xyz`；换账号或换域名时修改 `routes`，然后重新执行 `wrangler deploy`。部署完成后用本机配置中的 token 调用 webhook 设置接口：

```bash
curl -X POST https://say-pilot.883848.xyz/admin/telegram/set-webhook \
  -H "Authorization: Bearer <CENTER_AGENT_TOKEN>"
```

Worker 通过 `getWebhookInfo` 显示 webhook 地址应为 `https://say-pilot.883848.xyz/telegram/webhook`。本机 App 需要保持运行，才能把网页/Telegram 任务交给大脑并回传结果。

### 命令行

```bash
# 把一句话交给大脑（可加 --agent、--project、--file 音频文件、--speak）
say-pilot-hub ask "现在有哪些任务在跑"

# 绕过大脑，直接让指定 agent 在项目里执行任务
say-pilot-hub start --agent claude --project my-app --permission full-access --name 修复登录 "继续完成登录页的校验"

# 查看、续发、取消任务
say-pilot-hub tasks --all
say-pilot-hub task t1a2b3c4
say-pilot-hub message t1a2b3c4 "再补一组测试"
say-pilot-hub cancel t1a2b3c4

# 以 MCP stdio 运行 say-pilot 桌面与手机工具（Hub 会自动注入，也可单独给其他 MCP 客户端注册）
say-pilot-hub desktop-mcp

# 以 MCP stdio 运行仅大脑使用的状态与会话工具
say-pilot-hub brain-mcp
```

`start` 的 `--agent` 是执行任务的 worker，默认跟随配置里的默认大脑；`--permission` 按任务指定 worker 权限档位（`request` / `auto-review` / `full-access`，缺省 `request`，`auto-review` 仅 Codex 支持）。`message` 只对已经结束且有会话 id 的任务续聊，会沿用原会话和该任务的权限档位重新启动一轮。

### 对大脑说

- 「打开 codex 的 my-app 项目，继续完成登录页」
- 「同时让 claude 去 api-server 项目检查接口测试」
- 「看看这两个任务现在什么状态，完成后告诉我结果」
- 「给 my-app 那个任务追加一句：顺便更新 README」
- 「取消 api-server 的任务」

## MCP 工具

大脑通过 `say_pilot_hub` 调用以下 9 个协调工具：

| 工具 | 作用 |
|---|---|
| `hub_list_agents` | 查看可用 agent 与 CLI、默认配置、大脑权限与每个 agent 支持的权限档位 |
| `hub_list_projects` | 列出工作区里的项目目录 |
| `hub_start_task` | 在指定项目里启动指定 agent 的任务，`permission` 按任务指定 worker 权限（`request` 默认 / `auto-review` 仅 Codex / `full-access`），可连续调用并行启动多个 |
| `hub_task_status` | 查询单个任务的状态、结果或错误 |
| `hub_wait_task` | 等待任务结束，单次最多 120 秒，可多次调用 |
| `hub_list_tasks` | 列出任务，可包含已结束的 |
| `hub_send_task_message` | 向已结束的任务续发指令（沿用会话） |
| `hub_cancel_task` | 取消正在运行或排队中的任务 |
| `hub_task_output` | 查看任务结果与日志尾部 |

项目参数为相对路径时必须在工作区内；绝对路径必须存在。任务状态包括 `queued`、`running`、`done`、`failed`、`cancelled`。

### say_pilot_brain 大脑专用工具

以下 8 个工具只注入大脑（服务名 `say_pilot_brain`），worker 不加载：

| 工具 | 作用 |
|---|---|
| `brain_computer_status` | 查看 CPU、负载、内存、磁盘、运行时间、hub 当前配置、活跃任务数与待审批数量 |
| `brain_list_projects` | 列出工作区里的项目，包含 Git 分支、更新时间与活跃任务数，可选查看未提交变更 |
| `brain_create_project` | 在工作区下新建项目目录，可按需执行 `git init` |
| `brain_list_sessions` | 按最近活动列出 Codex / Claude 会话，可按 engine、project、关键词筛选并查看状态 |
| `brain_session_status` | 查看指定会话或 hub 任务的状态、项目、消息数、token 用量、最近活动和关联任务 |
| `brain_token_usage` | 按最近几天或日期范围统计 token，返回总量、每日趋势、分引擎与分项目统计，可按 engine、project 筛选 |
| `brain_create_session` | 为 worker 新建会话并下发任务，默认沿用当前配置的 agent 与项目，可覆盖 agent、project、name、permission，返回任务 id |
| `brain_list_approvals` | 列出当前等待用户处理的审批请求 |

大脑在需要查询电脑、项目、会话或 token 用量时使用这些工具；新建项目和新建 worker 会话也由大脑统一调用。`brain_create_session` 返回的任务继续用 `hub_task_status` 或 `hub_wait_task` 跟踪。

### say_pilot 桌面与手机工具

大脑和 worker 都会自动获得以下 35 个工具（服务名 `say_pilot`），不需要执行安装脚本：

- 桌面与窗口（10）：`permissions`、`list_windows`、`open_target`、`get_ui_tree`、`act`、`quick`、`act_sequence`、`screenshot`、`wait_change`、`register_points`
- 任务协议与确认（6）：`begin_task`、`task_status`、`finish_task`、`verify_task`、`stop_task`、`confirm_action`
- Android 手机（13）：`phone_list_devices`、`phone_screenshot`、`phone_start_session`、`phone_send_instruction`、`phone_session_status`、`phone_session_step`、`phone_cancel_session`、`phone_confirm`、`phone_tap`、`phone_swipe`、`phone_input_text`、`phone_nav`、`phone_launch_app`
- 语音（6）：`voice_listen`、`voice_next`、`voice_speak`、`voice_auto_start`、`voice_auto_stop`、`voice_auto_status`

这些工具由 Hub 启动 Codex / Claude 时通过 `-c mcp_servers.say_pilot...`（Codex）或 `--mcp-config`（Claude）自动注入；`skills/say-pilot/SKILL.md` 只是调用顺序与恢复策略的说明。Hub 的语音悬浮窗直接监听，不依赖 `voice_auto_*` 工具。

## 状态文件

状态目录默认在 `~/.config/say-pilot/hub/`：

- `brain.json`：大脑续聊的 agent、项目、会话 id、轮次与当前聊天会话 id
- `tasks/<id>.json`：任务状态与结果；同目录的 `.log` 保存原始输出，`.last.txt` 为 Codex 最后一条回复
- `conversations.json`：聊天会话与消息（含每条消息的来源：`desktop` / `web` / `telegram` / `cli`），最多保留 200 个会话、每个会话最近 1000 条消息
- `web-chat.json`：旧版网页历史；首次读取时会自动迁移为 `conversations.json` 里一个来源为网页的历史会话，原文件保留不删
- `brain-settings.json`：从悬浮窗、网页或 Telegram 切换后的大脑设置缓存（agent、模型、工作区、项目），与 `say-pilot.conf` 同步写入并在启动时恢复
- `cloud-outbox.json`：云端同步失败的往来，带稳定 `exchange_id`，重连后按顺序重试
- `cloud-deletes.json`：云端删除失败的会话 id，重连后自动重试删除

Cloudflare Worker 的 Durable Object 保存云端会话历史，本机启动时会通过 `/agent/import` 导入本地已有会话；本机产生的每条新往来会通过 `/agent/exchange` 追加到云端。本机状态目录仍是断网时的本地记录。

## 打包

```bash
.venv/bin/pip install 'say-pilot[package,voice]'
.venv/bin/python scripts/build_app.py
```

- macOS：生成 `dist/say-pilot-hub.app` 并打包为 `dist/say-pilot-hub-0.1.0.dmg`
- Windows：在 Windows 上运行同一脚本，生成单文件 `dist/say-pilot-hub.exe`

打包后的程序直接进入 hub 命令行，双击运行等同于 `widget`。`--skip-build` 可跳过 PyInstaller，只用已有产物生成 DMG。DMG 与 EXE 都包含 `CloudRelay` 与本机大脑实现（仅用标准库），正式网页与 Telegram webhook 由 Cloudflare Worker 提供；语音采集需要安装 `voice` 依赖。

在 macOS 上仅本机自用时，可以生成一个固定的本地代码签名证书，无需登录 Apple 账号：

```bash
.venv/bin/python scripts/setup_local_codesign.py
```

之后运行 `scripts/build_app.py` 会自动使用该证书签名。证书和受保护的钥匙串口令保存在 `~/Library/Application Support/say-pilot-hub/signing/`；同一证书签名的后续构建会保持相同的 macOS 权限身份。首次从临时签名切换到该证书时需要重新授权一次，删除该目录后重新生成证书也会重置权限。临时需要恢复旧行为时可给打包脚本传 `--ad-hoc`。

打包产物已内置 `say_pilot.mcp_server` 与 `say_pilot.hub.brain_mcp`，冻结程序里的 `say-pilot-hub desktop-mcp` 和 `say-pilot-hub brain-mcp` 同样可以完成 MCP 握手并列出对应工具。

## 与旧 tgbot-codex 的关系

旧的 `tgbot-codex` 目录保持不动，可以停用。当前 hub 采用了它的 Cloudflare Worker 中心模式：Worker 负责公网网页、登录、Telegram webhook 和云端会话历史，本机 App 负责大脑与桌面/手机工具。旧的“直接调用 agent + 多项目/会话列表”界面不再需要，网页只保留与大脑的聊天记录。
