# say-pilot hub Cloudflare Worker

这个 Worker 提供公网网页、登录认证、Telegram webhook、Durable Object 会话历史和任务队列。本机 `say-pilot-hub` App 负责运行默认大脑 agent 与桌面/手机工具，通过 `/agent/poll`、`/agent/result` 和 `/agent/exchange` 与 Worker 通信。

Worker 打包直接读取仓库中的 [desktop-ui/chat](../desktop-ui/chat/index.html)。构建环境需同时检出该目录与 `cloudflare`，不用手工复制界面资源。

网页顶栏可以选择已连接的多台电脑，点“设置”可切换所选电脑的大脑 agent、模型、工作区和项目；Telegram 对应命令是 `/hosts`、`/agent`、`/model`、`/workspace`、`/project`、`/settings`。聊天记录支持按来源查看、回看历史会话和删除（网页按钮或 Telegram `/history`、`/delete`），删除会通过 `/agent/delete` 通知所属电脑同步删除本地记录。

## 本地调试

```bash
cd cloudflare
wrangler dev --local --ip 127.0.0.1 --port 8787
```

本地调试的变量放在 `.dev.vars`（已被 `.gitignore` 忽略）：

```text
WEB_USERS="admin:test-password"
WEB_SESSION_SECRET="random-session-secret"
CENTER_AGENT_TOKEN="random-agent-token"
TELEGRAM_WEBHOOK_SECRET="random-webhook-secret"
ALLOWED_TELEGRAM_USER_IDS="123456789"
TELEGRAM_BOT_TOKEN="telegram-bot-token"
```

## 部署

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

`wrangler.jsonc` 当前配置自定义域 `say-pilot.883848.xyz`。如果换账号或域名，修改 `routes` 后重新部署。`CENTER_AGENT_TOKEN` 同时写入本机 `~/.config/say-pilot/say-pilot.conf`：

```ini
SAY_PILOT_HUB_CLOUD_URL = "https://say-pilot.883848.xyz"
SAY_PILOT_HUB_CLOUD_TOKEN = "<CENTER_AGENT_TOKEN>"
```

部署并设置好 secret 后，设置 Telegram webhook：

```bash
curl -X POST https://say-pilot.883848.xyz/admin/telegram/set-webhook \
  -H "Authorization: Bearer <CENTER_AGENT_TOKEN>"
```

本机 App 必须保持运行，网页和 Telegram 消息才会被 `CloudRelay` 取走处理。不要提交 `.dev.vars`、真实 token、密码或 cookie。
