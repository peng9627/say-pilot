export const LOGIN_HTML = `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>say-pilot hub · 登录</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body { margin: 0; min-height: 100vh; display: grid; place-items: center; background: #0b1220; color: #f3f4f6; font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei UI", sans-serif; padding: 24px; }
  .card { width: min(380px, 100%); background: #111827; border: 1px solid #374151; border-radius: 16px; padding: 28px; box-shadow: 0 18px 48px rgba(0,0,0,.35); }
  h1 { margin: 0 0 6px; font-size: 20px; }
  p.sub { margin: 0 0 22px; color: #9ca3af; font-size: 13px; line-height: 1.5; }
  label { display: block; font-size: 13px; color: #d1d5db; margin: 14px 0 6px; }
  input { width: 100%; padding: 10px 12px; border-radius: 10px; border: 1px solid #374151; background: #0b1220; color: #f3f4f6; font-size: 15px; outline: none; }
  input:focus { border-color: #2563eb; box-shadow: 0 0 0 3px rgba(37,99,235,.25); }
  button { width: 100%; margin-top: 20px; padding: 11px; border: 0; border-radius: 10px; background: #2563eb; color: #f3f4f6; font-size: 15px; font-weight: 600; cursor: pointer; }
  button:hover { background: #1d4ed8; }
  button:disabled { opacity: .6; cursor: default; }
  .error { min-height: 20px; margin-top: 12px; color: #fca5a5; font-size: 13px; }
  .foot { margin-top: 16px; color: #6b7280; font-size: 12px; line-height: 1.5; }
</style>
</head>
<body>
<form class="card" id="form">
  <h1>say-pilot hub</h1>
  <p class="sub">登录后可从任意设备访问本机大脑，网页和 Telegram 共用同一份聊天记录。</p>
  <label for="username">账号</label>
  <input id="username" name="username" autocomplete="username" required autofocus>
  <label for="password">密码</label>
  <input id="password" name="password" type="password" autocomplete="current-password" required>
  <button id="submit" type="submit">登录</button>
  <div class="error" id="error" role="alert"></div>
  <div class="foot">账号由 Cloudflare Worker 的 WEB_USERS 配置提供。</div>
</form>
<script>
  const form = document.getElementById('form');
  const error = document.getElementById('error');
  const submit = document.getElementById('submit');
  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    error.textContent = '';
    submit.disabled = true;
    try {
      const response = await fetch('/api/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          username: document.getElementById('username').value.trim(),
          password: document.getElementById('password').value,
        }),
      });
      const data = await response.json().catch(() => ({}));
      if (response.ok && data.ok) { location.href = '/'; return; }
      error.textContent = data.message || '登录失败，请检查账号密码';
    } catch (err) {
      error.textContent = '无法连接服务：' + err.message;
    } finally {
      submit.disabled = false;
    }
  });
</script>
</body>
</html>`;

// Electron 直接打开同一份模板，网页把资源合入一次响应。
export function renderChat(template, style, ...scripts) {
  return template
    .replace('<link rel="stylesheet" href="chat.css">', () => "<style>" + style + "</style>")
    .replace(/(?:<script src="[^"]+"><\/script>\s*)+/, () => "<script>" + scripts.join("\n") + "</script>\n");
}
