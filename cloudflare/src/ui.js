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

export const APP_HTML = `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>say-pilot hub</title>
<style>
  :root {
    color-scheme: dark;
    --src-desktop: #c084fc;
    --src-web: #60a5fa;
    --src-telegram: #2dd4bf;
    --src-cli: #9ca3af;
    --bg: #0b1220;
    --panel: #111827;
    --panel-soft: #0d1526;
    --border: #263244;
    --text: #f8fafc;
    --muted: #9ca3af;
    --accent: #2563eb;
    --accent-hover: #1d4ed8;
    --danger: #f87171;
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; }
  body { margin: 0; background: var(--bg); color: var(--text); font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei UI", sans-serif; display: flex; flex-direction: column; }
  header { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; padding: 12px 20px; border-bottom: 1px solid var(--border); background: var(--panel); }
  .brand { font-weight: 700; font-size: 16px; }
  .brand-block { min-width: 180px; }
  .meta { color: var(--muted); font-size: 12px; margin-top: 2px; overflow-wrap: anywhere; }
  .spacer { flex: 1; }
  .header-controls { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .host-picker { display: flex; align-items: center; gap: 6px; color: #d1d5db; font-size: 12px; }
  select, input { min-height: 40px; padding: 8px 10px; border-radius: 9px; border: 1px solid #374151; background: var(--bg); color: var(--text); font: inherit; outline: none; }
  select:focus, input:focus { border-color: #60a5fa; box-shadow: 0 0 0 3px rgba(96,165,250,.22); }
  select:disabled, input:disabled { opacity: .65; }
  #hostSelect { max-width: 220px; }
  .pill { display: inline-flex; align-items: center; gap: 6px; padding: 6px 10px; border-radius: 999px; background: #1f2937; color: #e5e7eb; font-size: 12px; }
  .dot { width: 7px; height: 7px; border-radius: 50%; background: #34d399; }
  .dot.offline { background: #f59e0b; }
  .dot.busy { background: #f59e0b; animation: pulse 1.2s ease-in-out infinite; }
  @keyframes pulse { 50% { opacity: .35; } }
  button.ghost { min-height: 40px; background: transparent; border: 1px solid #4b5563; color: #e5e7eb; border-radius: 9px; padding: 7px 11px; cursor: pointer; font: inherit; font-size: 12px; }
  button.ghost:hover { border-color: #93c5fd; color: #f8fafc; }
  button.ghost:disabled { opacity: .5; cursor: default; }
  .shell { flex: 1; min-height: 0; display: flex; }
  .chat { flex: 1; min-width: 0; min-height: 0; display: flex; flex-direction: column; }
  .sidebar { width: 284px; flex: none; display: flex; flex-direction: column; min-height: 0; border-right: 1px solid var(--border); background: var(--panel-soft); }
  .sidebar-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 12px 14px; border-bottom: 1px solid var(--border); }
  .sidebar-title { font-size: 13px; font-weight: 600; color: #e5e7eb; }
  button.new-chat { min-height: 38px; background: #1d4ed8; border: 0; color: #f8fafc; border-radius: 8px; padding: 6px 12px; cursor: pointer; font-size: 12px; font-weight: 600; }
  button.new-chat:hover { background: #1e40af; }
  button.new-chat:disabled { opacity: .55; cursor: default; }
  .conv-list { flex: 1; overflow-y: auto; padding: 8px; display: flex; flex-direction: column; gap: 6px; }
  .conv-empty { padding: 18px 10px; color: var(--muted); font-size: 12px; line-height: 1.6; text-align: center; }
  div.conv-item { width: 100%; text-align: left; background: transparent; border: 1px solid transparent; border-radius: 10px; padding: 9px 10px; cursor: pointer; color: inherit; font: inherit; display: flex; flex-direction: column; gap: 6px; }
  div.conv-item:hover { background: var(--panel); border-color: var(--border); }
  div.conv-item.selected { background: var(--panel); border-color: var(--accent); }
  div.conv-item:focus-visible { outline: 2px solid #93c5fd; outline-offset: 2px; }
  .conv-head { display: flex; align-items: center; gap: 6px; }
  .conv-title { flex: 1; min-width: 0; font-size: 13px; color: var(--text); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .conv-tag { flex: none; font-size: 10px; color: #bfdbfe; border: 1px solid #3b82f6; border-radius: 999px; padding: 0 6px; line-height: 1.6; }
  button.conv-del { flex: none; border: 0; background: transparent; color: #fca5a5; border-radius: 6px; padding: 4px 6px; min-height: 28px; font-size: 11px; cursor: pointer; }
  button.conv-del:hover { background: #3b1113; color: #fecaca; }
  button.conv-del:disabled { opacity: .45; cursor: default; }
  .conv-meta { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; color: var(--muted); font-size: 11px; }
  .badge { display: inline-flex; align-items: center; gap: 4px; padding: 1px 7px; border-radius: 999px; background: #1f2937; color: #e5e7eb; font-size: 11px; line-height: 1.6; }
  .badge::before { content: ""; width: 6px; height: 6px; border-radius: 50%; background: var(--src-cli); }
  .badge.desktop::before { background: var(--src-desktop); }
  .badge.web::before { background: var(--src-web); }
  .badge.telegram::before { background: var(--src-telegram); }
  .badge.cli::before { background: var(--src-cli); }
  .history-banner { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 8px 20px; background: #1e1b4b; border-bottom: 1px solid #3730a3; color: #e0e7ff; font-size: 12px; }
  .history-banner[hidden] { display: none; }
  .approvals { padding: 12px 20px; background: #1f2937; border-bottom: 1px solid var(--border); display: flex; flex-direction: column; gap: 8px; }
  .approvals[hidden] { display: none; }
  .approval-card { display: flex; align-items: flex-start; gap: 12px; flex-wrap: wrap; background: var(--panel); border: 1px solid #4b5563; border-radius: 12px; padding: 12px 14px; }
  .approval-body { flex: 1; min-width: 220px; display: flex; flex-direction: column; gap: 4px; }
  .approval-title { font-size: 13px; font-weight: 600; color: #fde68a; }
  .approval-meta { font-size: 11px; color: var(--muted); }
  .approval-summary { font-size: 13px; color: var(--text); white-space: pre-wrap; word-break: break-word; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
  .approval-reason { font-size: 12px; color: #e5e7eb; }
  .approval-actions { display: flex; gap: 8px; align-items: center; }
  button.approval-accept { min-height: 40px; background: #047857; border: 0; color: #ecfdf5; border-radius: 8px; padding: 7px 14px; cursor: pointer; font-size: 12px; font-weight: 600; }
  button.approval-decline { min-height: 40px; background: transparent; border: 1px solid #7f1d1d; color: #fca5a5; border-radius: 8px; padding: 7px 14px; cursor: pointer; font-size: 12px; }
  button.approval-accept:disabled, button.approval-decline:disabled { opacity: .55; cursor: default; }
  main { flex: 1; overflow-y: auto; padding: 20px; }
  .wrap { width: min(860px, 100%); margin: 0 auto; display: flex; flex-direction: column; gap: 12px; }
  .bubble { max-width: 82%; padding: 10px 14px; border-radius: 14px; line-height: 1.55; white-space: pre-wrap; word-break: break-word; overflow-wrap: anywhere; font-size: 14px; }
  .bubble.user { align-self: flex-end; background: #1d4ed8; color: #f8fafc; border-bottom-right-radius: 4px; }
  .bubble.assistant { align-self: flex-start; background: #1f2937; color: var(--text); border-bottom-left-radius: 4px; white-space: normal; }
  .bubble.error { align-self: flex-start; background: #3b1113; color: #fecaca; border: 1px solid #7f1d1d; }
  .bubble.typing { align-self: flex-start; background: #1f2937; color: #d1d5db; }
  .bubble.assistant .bubble-text { min-width: 0; }
  .bubble.assistant .bubble-text > :first-child { margin-top: 0; }
  .bubble.assistant .bubble-text > :last-child { margin-bottom: 0; }
  .bubble.assistant .bubble-text p { margin: 0 0 8px; }
  .bubble.assistant .bubble-text h1,
  .bubble.assistant .bubble-text h2,
  .bubble.assistant .bubble-text h3,
  .bubble.assistant .bubble-text h4,
  .bubble.assistant .bubble-text h5,
  .bubble.assistant .bubble-text h6 { margin: 12px 0 6px; font-weight: 700; line-height: 1.35; color: var(--text); }
  .bubble.assistant .bubble-text h1 { font-size: 19px; }
  .bubble.assistant .bubble-text h2 { font-size: 17px; }
  .bubble.assistant .bubble-text h3 { font-size: 15.5px; }
  .bubble.assistant .bubble-text h4,
  .bubble.assistant .bubble-text h5,
  .bubble.assistant .bubble-text h6 { font-size: 14px; }
  .bubble.assistant .bubble-text ul,
  .bubble.assistant .bubble-text ol { margin: 4px 0 8px; padding-left: 22px; }
  .bubble.assistant .bubble-text li { margin: 2px 0; }
  .bubble.assistant .bubble-text li > p { margin: 0 0 6px; }
  .bubble.assistant .bubble-text li > p:last-child { margin-bottom: 0; }
  .bubble.assistant .bubble-text li > ul,
  .bubble.assistant .bubble-text li > ol { margin: 2px 0; }
  .bubble.assistant .bubble-text li.task-item { display: grid; grid-template-columns: 15px minmax(0, 1fr); column-gap: 6px; margin-left: -18px; list-style: none; }
  .bubble.assistant .bubble-text li.task-item > input.task-check { grid-column: 1; width: 13px; height: 13px; min-height: 0; margin: 4px 0 0; padding: 0; border: 0; border-radius: 0; background: transparent; accent-color: #60a5fa; }
  .bubble.assistant .bubble-text li.task-item > .task-body { grid-column: 2; min-width: 0; }
  .bubble.assistant .bubble-text li.task-item > .task-body > :first-child { margin-top: 0; }
  .bubble.assistant .bubble-text li.task-item > .task-body > :last-child { margin-bottom: 0; }
  .bubble.assistant .bubble-text li.task-item > .task-body > ul,
  .bubble.assistant .bubble-text li.task-item > .task-body > ol { margin: 2px 0; }
  .bubble.assistant .bubble-text pre { max-width: 100%; margin: 8px 0; padding: 10px 12px; overflow-x: auto; border: 1px solid var(--border); border-radius: 8px; background: var(--bg); font-size: 12.5px; line-height: 1.5; white-space: pre; overflow-wrap: normal; word-break: normal; }
  .bubble.assistant .bubble-text code { padding: 1px 4px; border-radius: 4px; background: rgba(148,163,184,.16); font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: .92em; }
  .bubble.assistant .bubble-text pre code { padding: 0; background: transparent; font-size: inherit; white-space: pre; }
  .bubble.assistant .bubble-text blockquote { margin: 8px 0; padding: 2px 10px; border-left: 3px solid #60a5fa; color: #cbd5e1; }
  .bubble.assistant .bubble-text blockquote > :first-child { margin-top: 0; }
  .bubble.assistant .bubble-text blockquote > :last-child { margin-bottom: 0; }
  .bubble.assistant .bubble-text a { color: #93c5fd; text-decoration: underline; text-underline-offset: 2px; }
  .bubble.assistant .bubble-text hr { margin: 10px 0; border: 0; border-top: 1px solid #4b5563; }
  .bubble.assistant .bubble-text del { color: #cbd5e1; }
  .bubble.assistant .bubble-text .md-table-wrap { max-width: 100%; margin: 8px 0; overflow-x: auto; }
  .bubble.assistant .bubble-text table { width: 100%; border-collapse: collapse; font-size: 13px; }
  .bubble.assistant .bubble-text th,
  .bubble.assistant .bubble-text td { padding: 6px 8px; border: 1px solid #374151; text-align: left; vertical-align: top; }
  .bubble.assistant .bubble-text th { background: rgba(148,163,184,.1); font-weight: 600; }
  .bubble.assistant .bubble-text .align-center { text-align: center; }
  .bubble.assistant .bubble-text .align-right { text-align: right; }
  .bubble-meta { margin-top: 6px; display: flex; align-items: center; gap: 6px; font-size: 11px; color: #d1d5db; }
  .bubble.user .bubble-meta { justify-content: flex-end; color: #dbeafe; }
  .bubble.user .badge { background: rgba(255,255,255,.16); color: #f8fafc; }
  .message-attachments { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
  .message-attachment { display: inline-flex; align-items: center; gap: 6px; max-width: 100%; padding: 5px 8px; border-radius: 8px; background: rgba(148,163,184,.12); color: #dbeafe; font-size: 12px; }
  .message-attachment span { max-width: 260px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .activity-list { display: flex; flex-direction: column; gap: 5px; margin-top: 8px; }
  .activity-item { padding: 7px 9px; border: 1px solid #374151; border-radius: 8px; background: rgba(11,18,32,.65); color: #cbd5e1; font-size: 12px; }
  .activity-head { display: flex; align-items: center; gap: 6px; }
  .activity-status { width: 7px; height: 7px; border-radius: 50%; background: #f59e0b; flex: none; }
  .activity-status.completed { background: #34d399; }
  .activity-status.failed { background: #f87171; }
  .activity-title { font-weight: 600; color: #e5e7eb; }
  .activity-summary { margin-top: 3px; color: #9ca3af; white-space: pre-wrap; overflow-wrap: anywhere; }
  .empty { text-align: center; padding: 56px 16px; color: var(--muted); }
  .empty h2 { color: var(--text); font-size: 18px; margin: 0 0 8px; }
  .empty p { margin: 0 0 20px; font-size: 13px; line-height: 1.6; }
  .samples { display: flex; flex-wrap: wrap; gap: 10px; justify-content: center; }
  .samples button { background: var(--panel); border: 1px solid #4b5563; color: #e5e7eb; border-radius: 10px; padding: 9px 12px; cursor: pointer; font-size: 13px; text-align: left; max-width: 260px; min-height: 44px; }
  .samples button:hover { border-color: var(--accent); color: var(--text); }
  footer { border-top: 1px solid var(--border); background: var(--panel); padding: 14px 20px; }
  .composer { width: min(860px, 100%); margin: 0 auto; display: flex; flex-direction: column; gap: 8px; }
  .composer-row { display: flex; gap: 10px; align-items: flex-end; }
  .attach-button { flex: none; min-height: 44px; display: inline-flex; align-items: center; padding: 0 12px; border: 1px solid #4b5563; border-radius: 12px; color: #e5e7eb; cursor: pointer; font-size: 13px; }
  .attach-button:hover { border-color: #93c5fd; color: #f8fafc; }
  .attach-button input { display: none; }
  .attachment-list { display: flex; flex-wrap: wrap; gap: 6px; min-height: 0; }
  .attachment-list[hidden] { display: none; }
  .attachment-chip { display: inline-flex; align-items: center; gap: 6px; max-width: 100%; padding: 5px 8px; border: 1px solid #374151; border-radius: 8px; color: #d1d5db; background: var(--bg); font-size: 12px; }
  .attachment-chip span { max-width: 220px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .attachment-chip button { border: 0; background: transparent; color: #fca5a5; cursor: pointer; padding: 0 2px; font-size: 14px; line-height: 1; }
  textarea { flex: 1; resize: none; min-height: 86px; max-height: 260px; padding: 10px 12px; border-radius: 12px; border: 1px solid #4b5563; background: var(--bg); color: var(--text); font-family: inherit; font-size: 14px; line-height: 1.45; outline: none; }
  textarea:focus { border-color: #60a5fa; box-shadow: 0 0 0 3px rgba(96,165,250,.22); }
  textarea:disabled { opacity: .65; }
  button.send { height: 44px; padding: 0 18px; border: 0; border-radius: 12px; background: #1d4ed8; color: #f8fafc; font-size: 14px; font-weight: 600; cursor: pointer; }
  button.send:hover { background: #1e40af; }
  button.send:disabled { opacity: .55; cursor: default; }
  button.stop-brain { height: 44px; padding: 0 14px; border: 1px solid #92400e; border-radius: 12px; background: #451a03; color: #fed7aa; font-size: 13px; cursor: pointer; }
  button.stop-brain[hidden] { display: none; }
  .hint { width: min(860px, 100%); margin: 8px auto 0; color: var(--muted); font-size: 11px; }
  dialog { width: min(540px, calc(100vw - 28px)); border: 1px solid #4b5563; border-radius: 16px; padding: 0; background: var(--panel); color: var(--text); box-shadow: 0 24px 70px rgba(0,0,0,.55); }
  dialog::backdrop { background: rgba(3,7,18,.78); }
  .settings-body { padding: 22px; display: flex; flex-direction: column; gap: 14px; }
  .settings-body h2 { margin: 0; font-size: 18px; }
  .settings-sub { margin: 0; color: var(--muted); font-size: 12px; line-height: 1.6; }
  .field { display: flex; flex-direction: column; gap: 6px; }
  .field label { font-size: 13px; color: #e5e7eb; }
  .field .help { color: var(--muted); font-size: 11px; line-height: 1.5; }
  .field input, .field select { width: 100%; }
  .settings-status { min-height: 20px; color: #bfdbfe; font-size: 12px; }
  .settings-error { min-height: 20px; color: #fca5a5; font-size: 12px; }
  .form-actions { display: flex; justify-content: flex-end; gap: 8px; margin-top: 2px; }
  .form-actions button { min-height: 40px; }
  @media (prefers-reduced-motion: reduce) { .dot.busy { animation: none; } }
  @media (max-width: 820px) {
    .shell { flex-direction: column; }
    .sidebar { width: 100%; max-height: 176px; border-right: 0; border-bottom: 1px solid var(--border); }
    .conv-list { flex-direction: row; overflow-x: auto; overflow-y: hidden; }
    div.conv-item { min-width: 240px; max-width: 260px; flex: none; }
    .conv-empty { padding: 12px 10px; }
    .history-banner { padding: 8px 14px; }
    .brand-block { min-width: 0; }
  }
  @media (max-width: 680px) {
    header { padding: 10px 12px; }
    .spacer { display: none; }
    .header-controls { width: 100%; }
    #hostSelect { max-width: 180px; }
    main { padding: 14px; }
    footer { padding: 12px 14px; }
     .bubble { max-width: 92%; }
     .composer-row { flex-wrap: wrap; }
     .attach-button { order: 3; }
     .composer-row textarea { flex-basis: calc(100% - 10px); order: 1; }
     .composer-row .send, .composer-row .stop-brain { order: 2; }
    .meta { display: none; }
  }
</style>
</head>
<body>
<header>
  <div class="brand-block">
    <div class="brand">say-pilot hub</div>
    <div class="meta" id="meta">正在读取电脑状态…</div>
  </div>
  <div class="spacer"></div>
  <div class="header-controls">
    <label class="host-picker" for="hostSelect"><span>电脑</span><select id="hostSelect" aria-label="选择电脑"><option value="">连接中…</option></select></label>
    <span class="pill"><span class="dot offline" id="dot"></span><span id="status">连接中</span></span>
    <button class="ghost" id="settingsOpen" type="button">设置</button>
    <button class="ghost" id="logout" type="button">退出</button>
  </div>
</header>
<div class="approvals" id="approvals" hidden></div>
<div class="shell">
  <aside class="sidebar" aria-label="聊天记录">
    <div class="sidebar-head">
      <span class="sidebar-title">聊天记录</span>
      <button class="new-chat" id="newChat" type="button">新对话</button>
    </div>
    <div class="conv-list" id="convList"></div>
  </aside>
  <div class="chat">
    <div class="history-banner" id="historyBanner" hidden>
      <span>正在查看历史会话（只读）</span>
      <button class="ghost" id="backToActive" type="button">回到当前对话</button>
    </div>
    <main id="main"><div class="wrap" id="messages"></div></main>
    <footer>
      <div class="composer">
        <div class="composer-row">
          <label class="attach-button" for="fileInput">添加附件<input id="fileInput" type="file" multiple></label>
          <textarea id="input" rows="3" placeholder="告诉大脑要做什么，例如：让 codex 检查 say-pilot 的测试…"></textarea>
          <button class="send" id="send" type="button">发送</button>
          <button class="stop-brain" id="stopBrain" type="button" hidden>停止大脑</button>
        </div>
        <div class="attachment-list" id="attachmentList" hidden></div>
      </div>
      <div class="hint">Enter 发送 · Shift+Enter 换行 · 可添加图片或文件 · 本地语音、网页和 Telegram 共用当前上下文，并实时同步</div>
    </footer>
  </div>
</div>
<dialog id="settingsDialog" aria-labelledby="settingsTitle">
  <form class="settings-body" id="settingsForm">
    <h2 id="settingsTitle">大脑设置</h2>
    <p class="settings-sub" id="settingsHost">选择要修改的电脑。</p>
    <div class="field">
      <label for="settingAgent">大脑 agent</label>
      <select id="settingAgent">
        <option value="codex">Codex</option>
        <option value="claude">Claude</option>
      </select>
      <span class="help">切换 agent 会按新的大脑开启对应上下文。</span>
    </div>
    <div class="field">
      <label for="settingModel">模型</label>
      <input id="settingModel" type="text" autocomplete="off" placeholder="留空使用该 agent 的默认模型">
    </div>
    <div class="field">
      <label for="settingWorkspace">工作区</label>
      <input id="settingWorkspace" type="text" autocomplete="off" placeholder="/Users/you/project" required>
      <span class="help">填写本机可访问的目录绝对路径，也支持 ~。</span>
    </div>
    <div class="field">
      <label for="settingProject">项目</label>
      <input id="settingProject" type="text" autocomplete="off" list="projectOptions" placeholder="留空则使用工作区目录">
      <datalist id="projectOptions"></datalist>
    </div>
    <div class="settings-status" id="settingsStatus" role="status"></div>
    <div class="settings-error" id="settingsError" role="alert"></div>
    <div class="form-actions">
      <button class="ghost" id="settingsCancel" type="button">取消</button>
      <button class="send" id="settingsSave" type="submit">保存并应用</button>
    </div>
  </form>
</dialog>
<script>
  const messages = document.getElementById('messages');
  const main = document.getElementById('main');
  const input = document.getElementById('input');
  const sendButton = document.getElementById('send');
  const stopBrainButton = document.getElementById('stopBrain');
  const statusText = document.getElementById('status');
  const statusDot = document.getElementById('dot');
  const meta = document.getElementById('meta');
  const convList = document.getElementById('convList');
  const newChatButton = document.getElementById('newChat');
  const historyBanner = document.getElementById('historyBanner');
  const backButton = document.getElementById('backToActive');
  const hostSelect = document.getElementById('hostSelect');
  const settingsOpen = document.getElementById('settingsOpen');
  const settingsDialog = document.getElementById('settingsDialog');
  const settingsForm = document.getElementById('settingsForm');
  const settingsCancel = document.getElementById('settingsCancel');
  const settingsSave = document.getElementById('settingsSave');
  const settingsHost = document.getElementById('settingsHost');
  const settingAgent = document.getElementById('settingAgent');
  const settingModel = document.getElementById('settingModel');
  const settingWorkspace = document.getElementById('settingWorkspace');
  const settingProject = document.getElementById('settingProject');
  const projectOptions = document.getElementById('projectOptions');
  const settingsStatus = document.getElementById('settingsStatus');
  const settingsError = document.getElementById('settingsError');
  const approvalsBox = document.getElementById('approvals');
  const fileInput = document.getElementById('fileInput');
  const attachmentList = document.getElementById('attachmentList');

  const SOURCE_LABELS = { desktop: '本地语音', web: '网页', telegram: 'Telegram', cli: '命令行' };
  let hosts = [];
  let hostId = '';
  let preferredHost = localStorage.getItem('saypilot.host') || '';
  let currentStatus = null;
  let busy = false;
  let brainRunActive = false;
  let stopJobId = '';
  let settingsSaving = false;
  let refreshing = false;
  let activeId = '';
  let viewingId = '';
  let conversations = [];
  let agentOnline = false;
  let lastHostSignature = '';
  let lastConversationSignature = '';
  let lastMessageSignature = '';
  let settingsProjectInitial = '';
  let settingsAgentInitial = 'codex';
  let approvalsSignature = '';
  let pendingJobs = new Set();
  let streamBubbles = new Map();
  let streamTexts = new Map();
  let streamActivities = new Map();
  let selectedAttachments = [];

  function setStatus(text, state) {
    statusText.textContent = text;
    statusDot.classList.toggle('busy', state === 'busy');
    statusDot.classList.toggle('offline', state === 'offline');
  }

  function scrollToBottom() { main.scrollTop = main.scrollHeight; }
  function sourceLabel(source) { return SOURCE_LABELS[source] || source || '未知来源'; }
  function hostLabel(host) { return host ? (host.host_name || host.name || host.host_id || host.id || '未命名电脑') : ''; }
  function formatTime(ts) {
    const value = Number(ts || 0);
    if (!value) return '';
    const date = new Date(value * 1000);
    const current = new Date();
    const pad = (number) => String(number).padStart(2, '0');
    const clock = pad(date.getHours()) + ':' + pad(date.getMinutes());
    if (date.toDateString() === current.toDateString()) return clock;
    const day = (date.getMonth() + 1) + '月' + date.getDate() + '日 ' + clock;
    if (date.getFullYear() === current.getFullYear()) return day;
    return date.getFullYear() + '年' + day;
  }
  function makeBadge(source) {
    const span = document.createElement('span');
    span.className = 'badge ' + (SOURCE_LABELS[source] ? source : 'cli');
    span.textContent = sourceLabel(source);
    return span;
  }
  function renderMarkdown(text) {
    const backtick = String.fromCharCode(96);
    const backslash = String.fromCharCode(92);
    const newline = String.fromCharCode(10);
    const cr = String.fromCharCode(13);
    const tab = String.fromCharCode(9);
    const punctuation = backslash + backtick + '*_{}[]()#+-.!>~|';
    const entities = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

    function escapeHtml(value) {
      return String(value).replace(/[&<>"']/g, (ch) => entities[ch]);
    }

    function isSpace(ch) {
      return !ch || ch.trim() === '';
    }

    function isWordChar(ch) {
      return !!ch && /[A-Za-z0-9]/.test(ch);
    }

    function leadingIndent(line) {
      let index = 0;
      let width = 0;
      while (index < line.length && (line[index] === ' ' || line[index] === tab)) {
        width += line[index] === tab ? 4 : 1;
        index += 1;
      }
      return { width, index };
    }

    function stripIndent(line, width) {
      let index = 0;
      let consumed = 0;
      while (index < line.length && consumed < width) {
        if (line[index] === ' ') { consumed += 1; index += 1; continue; }
        if (line[index] === tab) { consumed += 4; index += 1; continue; }
        break;
      }
      return line.slice(index);
    }

    function sanitizeUrl(value) {
      let raw = String(value || '').trim();
      if (raw[0] === '<' && raw[raw.length - 1] === '>') raw = raw.slice(1, -1).trim();
      if (!raw) return '';
      try {
        const parsed = new URL(raw);
        if (parsed.protocol === 'http:' || parsed.protocol === 'https:' || parsed.protocol === 'mailto:') return parsed.href;
      } catch (err) {
        return '';
      }
      return '';
    }

    function stripTitle(value) {
      const target = value.trim();
      const quote = target[target.length - 1];
      if (quote !== '"' && quote !== "'") return target;
      let pos = target.length - 2;
      while (pos >= 0 && target[pos] !== quote) pos -= 1;
      if (pos <= 0 || !isSpace(target[pos - 1])) return target;
      return target.slice(0, pos - 1).trim();
    }

    function findCodeEnd(source, from, count) {
      let pos = source.indexOf(backtick, from);
      while (pos >= 0) {
        let run = 1;
        while (source[pos + run] === backtick) run += 1;
        if (run === count) return pos;
        pos = source.indexOf(backtick, pos + run);
      }
      return -1;
    }

    function findBalanced(source, from, open, close) {
      let depth = 0;
      for (let index = from; index < source.length; index += 1) {
        if (source[index] === backslash) {
          index += 1;
          continue;
        }
        if (source[index] === open) depth += 1;
        else if (source[index] === close) {
          if (depth === 0) return index;
          depth -= 1;
        }
      }
      return -1;
    }

    function canOpenDelimiter(source, start, char, run) {
      if (isSpace(source[start + run])) return false;
      return !(char === '_' && isWordChar(source[start - 1]));
    }

    function canCloseDelimiter(source, start, char, run) {
      if (isSpace(source[start - 1])) return false;
      return !(char === '_' && isWordChar(source[start + run]));
    }

    function findDelimiterEnd(source, from, char, size) {
      const nested = [];
      for (let index = from; index < source.length; index += 1) {
        if (source[index] === backslash) {
          index += 1;
          continue;
        }
        if (source[index] === backtick) {
          let run = 1;
          while (source[index + run] === backtick) run += 1;
          const end = findCodeEnd(source, index + run, run);
          if (end >= 0) {
            index = end + run - 1;
            continue;
          }
          index += run - 1;
          continue;
        }
        if (source[index] !== char) continue;
        let run = 1;
        while (source[index + run] === char) run += 1;
        if (char === '~' && run < 2) {
          index += run - 1;
          continue;
        }
        const opens = canOpenDelimiter(source, index, char, run);
        const closes = canCloseDelimiter(source, index, char, run);
        if (closes) {
          const top = nested.length ? nested[nested.length - 1] : 0;
          if (top === run) {
            nested.pop();
            index += run - 1;
            continue;
          }
          if (run === size) return index;
          if (run < size) {
            if (opens) nested.push(run);
            index += run - 1;
            continue;
          }
          if (!nested.length) return index;
          return index + run - size;
        }
        if (opens) nested.push(run);
        index += run - 1;
      }
      return -1;
    }

    function renderInline(source) {
      let out = '';
      let index = 0;
      while (index < source.length) {
        const ch = source[index];
        if (ch === backslash && index + 1 < source.length && punctuation.indexOf(source[index + 1]) >= 0) {
          out += escapeHtml(source[index + 1]);
          index += 2;
          continue;
        }
        if (ch === backtick) {
          let count = 1;
          while (source[index + count] === backtick) count += 1;
          const end = findCodeEnd(source, index + count, count);
          if (end >= 0) {
            let code = source.slice(index + count, end).split(newline).join(' ');
            if (code.length >= 2 && code[0] === ' ' && code[code.length - 1] === ' ' && code.trim()) code = code.slice(1, -1);
            out += '<code>' + escapeHtml(code) + '</code>';
            index = end + count;
            continue;
          }
          out += escapeHtml(source.slice(index, index + count));
          index += count;
          continue;
        }
        if (ch === '!' && source[index + 1] === '[') {
          const labelEnd = findBalanced(source, index + 2, '[', ']');
          if (labelEnd > 0 && source[labelEnd + 1] === '(') {
            const targetEnd = findBalanced(source, labelEnd + 2, '(', ')');
            if (targetEnd > 0) {
              const label = source.slice(index + 2, labelEnd);
              const target = stripTitle(source.slice(labelEnd + 2, targetEnd));
              const url = sanitizeUrl(target);
              if (url) {
                out += '<a class="md-image-link" href="' + escapeHtml(url) + '" target="_blank" rel="noopener noreferrer">' + renderInline(label || url) + '</a>';
              } else {
                out += renderInline(label);
              }
              index = targetEnd + 1;
              continue;
            }
          }
        }
        if (ch === '[') {
          const labelEnd = findBalanced(source, index + 1, '[', ']');
          if (labelEnd > 0 && source[labelEnd + 1] === '(') {
            const targetEnd = findBalanced(source, labelEnd + 2, '(', ')');
            if (targetEnd > 0) {
              const label = source.slice(index + 1, labelEnd);
              const target = stripTitle(source.slice(labelEnd + 2, targetEnd));
              const url = sanitizeUrl(target);
              out += url
                ? '<a href="' + escapeHtml(url) + '" target="_blank" rel="noopener noreferrer">' + renderInline(label) + '</a>'
                : renderInline(label);
              index = targetEnd + 1;
              continue;
            }
          }
        }
        if (ch === '<') {
          const end = source.indexOf('>', index + 1);
          if (end > index + 1) {
            const display = source.slice(index + 1, end);
            const url = sanitizeUrl(display);
            if (url) {
              out += '<a href="' + escapeHtml(url) + '" target="_blank" rel="noopener noreferrer">' + escapeHtml(display) + '</a>';
              index = end + 1;
              continue;
            }
          }
        }
        if (ch === '*' || ch === '_' || ch === '~') {
          let count = 1;
          while (source[index + count] === ch) count += 1;
          if (ch === '~' && count < 2) {
            out += '~';
            index += 1;
            continue;
          }
          if (ch === '_' && index > 0 && (isWordChar(source[index - 1]) || (source[index - 1] === '_' && isWordChar(source[index - 2])))) {
            out += '_';
            index += 1;
            continue;
          }
          const size = ch === '~' ? 2 : Math.min(count, 3);
          if (isSpace(source[index + size])) {
            out += escapeHtml(source.slice(index, index + size));
            index += size;
            continue;
          }
          if (index + size < source.length) {
            const end = findDelimiterEnd(source, index + size, ch, size);
            if (end > index + size) {
              const inner = source.slice(index + size, end);
              if (inner.trim()) {
                let rendered = renderInline(inner);
                if (size === 2 && ch === '~') rendered = '<del>' + rendered + '</del>';
                else if (size === 3) rendered = '<strong><em>' + rendered + '</em></strong>';
                else if (size === 2) rendered = '<strong>' + rendered + '</strong>';
                else rendered = '<em>' + rendered + '</em>';
                out += rendered;
                index = end + size;
                continue;
              }
            }
          }
          out += escapeHtml(source.slice(index, index + size));
          index += size;
          continue;
        }
        out += escapeHtml(ch);
        index += 1;
      }
      return out;
    }

    function matchFence(line) {
      const indent = leadingIndent(line);
      if (indent.width > 3) return null;
      const ch = line[indent.index];
      if (ch !== '~' && ch !== backtick) return null;
      let length = 0;
      while (line[indent.index + length] === ch) length += 1;
      if (length < 3) return null;
      const info = line.slice(indent.index + length).trim();
      if (ch === backtick && info.indexOf(backtick) >= 0) return null;
      return { char: ch, length, info };
    }

    function isClosingFence(line, fence) {
      const indent = leadingIndent(line);
      if (indent.width > 3) return false;
      let length = 0;
      while (line[indent.index + length] === fence.char) length += 1;
      if (length < fence.length) return false;
      return line.slice(indent.index + length).trim() === '';
    }

    function matchHeading(line) {
      const indent = leadingIndent(line);
      if (indent.width > 3) return null;
      let level = 0;
      while (line[indent.index + level] === '#') level += 1;
      if (level < 1 || level > 6) return null;
      const restStart = indent.index + level;
      if (restStart < line.length && !isSpace(line[restStart])) return null;
      let content = line.slice(restStart).trim();
      let end = content.length;
      while (end > 0 && content[end - 1] === '#') end -= 1;
      if (end > 0 && end < content.length && isSpace(content[end - 1])) content = content.slice(0, end).trim();
      return { level, content };
    }

    function isRule(line) {
      const compact = line.trim().split(' ').join('').split(tab).join('');
      if (compact.length < 3) return false;
      const first = compact[0];
      if (first !== '-' && first !== '*' && first !== '_') return false;
      for (let index = 0; index < compact.length; index += 1) {
        if (compact[index] !== first) return false;
      }
      return true;
    }

    function isQuote(line) {
      const indent = leadingIndent(line);
      return indent.width <= 3 && line[indent.index] === '>';
    }

    function stripQuote(line) {
      const indent = leadingIndent(line);
      let rest = line.slice(indent.index + 1);
      if (rest[0] === ' ') rest = rest.slice(1);
      return rest;
    }

    function matchListItem(line) {
      const indent = leadingIndent(line);
      const rest = line.slice(indent.index);
      if (!rest) return null;
      let markerLength = 1;
      let ordered = false;
      let start = 1;
      if (rest[0] === '-' || rest[0] === '*' || rest[0] === '+') {
        if (rest.length > 1 && !isSpace(rest[1])) return null;
      } else {
        let digits = '';
        while (digits.length < 9 && rest[digits.length] >= '0' && rest[digits.length] <= '9') digits += rest[digits.length];
        if (!digits || (rest[digits.length] !== '.' && rest[digits.length] !== ')')) return null;
        if (rest.length > digits.length + 1 && !isSpace(rest[digits.length + 1])) return null;
        ordered = true;
        start = Math.max(1, Number(digits));
        markerLength = digits.length + 1;
      }
      let contentStart = markerLength;
      while (contentStart < rest.length && isSpace(rest[contentStart])) contentStart += 1;
      let content = rest.slice(contentStart);
      let task = null;
      if (content.length >= 3 && content[0] === '[' && content[2] === ']' && (content.length === 3 || isSpace(content[3]))) {
        const mark = content[1].toLowerCase();
        if (mark === ' ' || mark === 'x') {
          task = mark === 'x';
          let taskStart = 3;
          while (taskStart < content.length && isSpace(content[taskStart])) taskStart += 1;
          content = content.slice(taskStart);
        }
      }
      return { indent: indent.width, ordered, start, markerLength: contentStart, content, task };
    }

    function splitTableRow(line) {
      let value = line.trim();
      if (value[0] === '|') value = value.slice(1);
      if (value[value.length - 1] === '|') value = value.slice(0, -1);
      const cells = [];
      let cell = '';
      let inCode = false;
      for (let index = 0; index < value.length; index += 1) {
        const ch = value[index];
        if (ch === backslash && index + 1 < value.length) {
          cell += value[index + 1];
          index += 1;
          continue;
        }
        if (ch === backtick) {
          inCode = !inCode;
          cell += ch;
          continue;
        }
        if (ch === '|' && !inCode) {
          cells.push(cell.trim());
          cell = '';
          continue;
        }
        cell += ch;
      }
      cells.push(cell.trim());
      return cells;
    }

    function parseTableAlign(cell) {
      let value = cell.trim();
      if (value.length < 3) return null;
      const left = value[0] === ':';
      const right = value[value.length - 1] === ':';
      if (left) value = value.slice(1);
      if (right) value = value.slice(0, -1);
      if (value.length < 3) return null;
      for (let index = 0; index < value.length; index += 1) {
        if (value[index] !== '-') return null;
      }
      return left && right ? 'center' : (right ? 'right' : 'left');
    }

    function matchTable(lines, index) {
      if (index + 1 >= lines.length) return null;
      if (lines[index].indexOf('|') < 0 || lines[index + 1].indexOf('|') < 0) return null;
      const headers = splitTableRow(lines[index]);
      const aligns = splitTableRow(lines[index + 1]).map(parseTableAlign);
      if (!headers.length || headers.length !== aligns.length || aligns.some((value) => !value)) return null;
      return { headers, aligns };
    }

    function startsBlock(lines, index) {
      const line = lines[index];
      if (!line || !line.trim()) return false;
      if (matchFence(line) || matchHeading(line) || isRule(line) || isQuote(line) || matchTable(lines, index) || matchListItem(line)) return true;
      return leadingIndent(line).width >= 4;
    }

    function renderTable(lines, index) {
      const spec = matchTable(lines, index);
      let pos = index + 2;
      const rows = [];
      while (pos < lines.length && lines[pos].trim() && lines[pos].indexOf('|') >= 0 && !matchFence(lines[pos])) {
        const cells = splitTableRow(lines[pos]);
        if (cells.length) rows.push(cells);
        pos += 1;
      }
      function cell(tag, value, align) {
        const cls = align && align !== 'left' ? ' class="align-' + align + '"' : '';
        return '<' + tag + cls + '>' + renderInline(value || '') + '</' + tag + '>';
      }
      let html = '<div class="md-table-wrap"><table><thead><tr>';
      for (let col = 0; col < spec.headers.length; col += 1) html += cell('th', spec.headers[col], spec.aligns[col]);
      html += '</tr></thead><tbody>';
      for (const row of rows) {
        html += '<tr>';
        for (let col = 0; col < spec.headers.length; col += 1) html += cell('td', row[col] || '', spec.aligns[col]);
        html += '</tr>';
      }
      return { html: html + '</tbody></table></div>', next: pos };
    }

    function parseList(lines, start) {
      const roots = [];
      const stack = [];
      let index = start;
      let lastEntry = null;
      let lastIndent = 0;
      let lastContentIndent = 2;
      const firstItem = matchListItem(lines[start]);
      const rootIndent = firstItem ? firstItem.indent : 0;
      while (index < lines.length) {
        const line = lines[index];
        if (!line.trim()) {
          let next = index + 1;
          while (next < lines.length && !lines[next].trim()) next += 1;
          if (next >= lines.length) break;
          const nextItem = matchListItem(lines[next]);
          if (nextItem && nextItem.indent >= rootIndent) {
            index = next;
            continue;
          }
          if (lastEntry && leadingIndent(lines[next]).width >= lastIndent + 2) {
            lastEntry.lines.push('');
            index = next;
            continue;
          }
          break;
        }
        const item = matchListItem(line);
        if (item) {
          while (stack.length && item.indent < stack[stack.length - 1].indent) stack.pop();
          if (stack.length && item.indent === stack[stack.length - 1].indent && item.ordered !== stack[stack.length - 1].ordered) stack.pop();
          if (!stack.length || item.indent > stack[stack.length - 1].indent) {
            const node = { ordered: item.ordered, start: item.start, indent: item.indent, items: [] };
            if (stack.length) {
              const parent = stack[stack.length - 1];
              parent.items[parent.items.length - 1].children.push(node);
            } else {
              roots.push(node);
            }
            stack.push(node);
          }
          const entry = { lines: [item.content], children: [], task: item.task };
          stack[stack.length - 1].items.push(entry);
          lastEntry = entry;
          lastIndent = item.indent;
          lastContentIndent = item.indent + item.markerLength;
          index += 1;
          continue;
        }
        if (lastEntry) {
          const indent = leadingIndent(line);
          if (indent.width >= lastIndent + 2) {
            lastEntry.lines.push(stripIndent(line, Math.min(indent.width, lastContentIndent)));
            index += 1;
            continue;
          }
          if (!startsBlock(lines, index)) {
            lastEntry.lines.push(line.trim());
            index += 1;
            continue;
          }
        }
        break;
      }
      function renderList(node) {
        const tag = node.ordered ? 'ol' : 'ul';
        const startAttr = node.ordered && node.start !== 1 ? ' start="' + node.start + '"' : '';
        let html = '<' + tag + startAttr + '>';
        for (const entry of node.items) {
          let body = renderBlocks(entry.lines);
          if (body.indexOf('<p>') === 0 && body.indexOf('</p>') === body.length - 4) body = body.slice(3, -4);
          for (const child of entry.children) body += renderList(child);
          if (entry.task === null) {
            html += '<li>' + body + '</li>';
          } else {
            const checked = entry.task ? ' checked' : '';
            const label = entry.task ? '已完成' : '未完成';
            html += '<li class="task-item"><input class="task-check" type="checkbox" disabled' + checked + ' aria-label="' + label + '"><div class="task-body">' + body + '</div></li>';
          }
        }
        return html + '</' + tag + '>';
      }
      let html = '';
      for (const root of roots) html += renderList(root);
      return { html, next: index };
    }

    function renderBlocks(lines) {
      let html = '';
      let index = 0;
      while (index < lines.length) {
        const line = lines[index];
        if (!line.trim()) {
          index += 1;
          continue;
        }
        const fence = matchFence(line);
        if (fence) {
          const codeLines = [];
          index += 1;
          while (index < lines.length && !isClosingFence(lines[index], fence)) {
            codeLines.push(lines[index]);
            index += 1;
          }
          if (index < lines.length) index += 1;
          let language = '';
          for (let pos = 0; pos < fence.info.length; pos += 1) {
            if (isSpace(fence.info[pos])) break;
            language += fence.info[pos];
          }
          const cls = /^[A-Za-z0-9_+-]+$/.test(language) ? ' class="language-' + language + '"' : '';
          html += '<pre><code' + cls + '>' + escapeHtml(codeLines.join(newline)) + '</code></pre>';
          continue;
        }
        const heading = matchHeading(line);
        if (heading) {
          html += '<h' + heading.level + '>' + renderInline(heading.content) + '</h' + heading.level + '>';
          index += 1;
          continue;
        }
        if (isRule(line)) {
          html += '<hr>';
          index += 1;
          continue;
        }
        if (isQuote(line)) {
          const quoted = [];
          while (index < lines.length && isQuote(lines[index])) {
            quoted.push(stripQuote(lines[index]));
            index += 1;
          }
          html += '<blockquote>' + renderBlocks(quoted) + '</blockquote>';
          continue;
        }
        if (matchTable(lines, index)) {
          const parsed = renderTable(lines, index);
          html += parsed.html;
          index = parsed.next;
          continue;
        }
        if (leadingIndent(line).width >= 4) {
          const codeLines = [];
          while (index < lines.length) {
            if (!lines[index].trim()) {
              codeLines.push('');
              index += 1;
              continue;
            }
            if (leadingIndent(lines[index]).width < 4) break;
            codeLines.push(stripIndent(lines[index], 4));
            index += 1;
          }
          while (codeLines.length && codeLines[codeLines.length - 1] === '') codeLines.pop();
          html += '<pre><code>' + escapeHtml(codeLines.join(newline)) + '</code></pre>';
          continue;
        }
        if (matchListItem(line)) {
          const parsed = parseList(lines, index);
          html += parsed.html;
          index = parsed.next;
          continue;
        }
        const paragraph = [];
        while (index < lines.length && lines[index].trim() && !startsBlock(lines, index)) {
          paragraph.push(lines[index].trim());
          index += 1;
        }
        if (!paragraph.length) {
          paragraph.push(line.trim());
          index += 1;
        }
        html += '<p>' + paragraph.map((part) => renderInline(part)).join('<br>') + '</p>';
      }
      return html;
    }

    const normalized = String(text == null ? '' : text).split(cr + newline).join(newline).split(cr).join(newline);
    if (!normalized.trim()) return '';
    return renderBlocks(normalized.split(newline));
  }
  function appendMessage(role, text, info) {
    const empty = messages.querySelector('.empty');
    if (empty) empty.remove();
    const bubble = document.createElement('div');
    bubble.className = 'bubble ' + role;
    const messageInfo = info && typeof info === 'object' ? info : {};
    const body = document.createElement('div');
    body.className = 'bubble-text';
    if (role === 'assistant') {
      body.classList.add('markdown');
      body.innerHTML = renderMarkdown(text);
    } else {
      body.textContent = text;
    }
    bubble.appendChild(body);
    const attachments = Array.isArray(messageInfo.attachments) ? messageInfo.attachments : [];
    if (attachments.length) {
      const attachmentBox = document.createElement('div');
      attachmentBox.className = 'message-attachments';
      for (const item of attachments) {
        const chip = document.createElement('div');
        chip.className = 'message-attachment';
        const label = document.createElement('span');
        label.textContent = attachmentKind(item) + ' · ' + String(item.name || '附件');
        chip.appendChild(label);
        attachmentBox.appendChild(chip);
      }
      bubble.appendChild(attachmentBox);
    }
    if (Array.isArray(messageInfo.activities) && messageInfo.activities.length) {
      updateActivityList(bubble, messageInfo.activities);
    }
    if (messageInfo.source || messageInfo.at) {
      const footer = document.createElement('div');
      footer.className = 'bubble-meta';
      if (messageInfo.source) footer.appendChild(makeBadge(messageInfo.source));
      const time = formatTime(messageInfo.at);
      if (time) { const stamp = document.createElement('span'); stamp.textContent = time; footer.appendChild(stamp); }
      if (footer.childNodes.length) bubble.appendChild(footer);
    }
    messages.appendChild(bubble);
    scrollToBottom();
    return bubble;
  }
  function updateBubbleTime(bubble, info) {
    if (!bubble || !info) return;
    let footer = bubble.querySelector('.bubble-meta');
    if (!footer) {
      footer = document.createElement('div');
      footer.className = 'bubble-meta';
      bubble.appendChild(footer);
    }
    footer.textContent = '';
    if (info.source) footer.appendChild(makeBadge(info.source));
    const time = formatTime(info.at);
    if (time) {
      const stamp = document.createElement('span');
      stamp.textContent = time;
      footer.appendChild(stamp);
    }
    if (!footer.childNodes.length) footer.remove();
  }
  function updateActivityList(bubble, activities) {
    if (!bubble) return;
    const previous = bubble.querySelector('.activity-list');
    if (previous) previous.remove();
    const items = Array.isArray(activities) ? activities : [];
    if (!items.length) return;
    const list = document.createElement('div');
    list.className = 'activity-list';
    for (const item of items) {
      const row = document.createElement('div');
      row.className = 'activity-item';
      const head = document.createElement('div');
      head.className = 'activity-head';
      const status = document.createElement('span');
      status.className = 'activity-status ' + String(item.status || 'running');
      const title = document.createElement('span');
      title.className = 'activity-title';
      title.textContent = String(item.title || item.kind || '处理中');
      head.appendChild(status);
      head.appendChild(title);
      row.appendChild(head);
      if (item.summary) {
        const summary = document.createElement('div');
        summary.className = 'activity-summary';
        summary.textContent = String(item.summary);
        row.appendChild(summary);
      }
      list.appendChild(row);
    }
    const footer = bubble.querySelector('.bubble-meta');
    if (footer) bubble.insertBefore(list, footer);
    else bubble.appendChild(list);
  }
  function renderEmpty() {
    if (messages.children.length) return;
    const box = document.createElement('div');
    box.className = 'empty';
    const title = document.createElement('h2');
    title.textContent = hostId ? '直接说需求，大脑来分配' : '还没有可用的电脑';
    const sub = document.createElement('p');
    sub.textContent = hostId
      ? '网页只负责入口和聊天记录；真正的 Codex / Claude 与桌面工具在所选电脑上执行。'
      : '在本机启动 say-pilot，等待它连上后再刷新即可。';
    box.appendChild(title); box.appendChild(sub);
    if (hostId) {
      const samples = document.createElement('div');
      samples.className = 'samples';
      for (const prompt of ['看看工作区里有哪些项目', '让 codex 检查 say-pilot 的测试并修复失败', '让 claude 审查 say-pilot 当前工作区的改动']) {
        const button = document.createElement('button');
        button.type = 'button'; button.textContent = prompt;
        button.addEventListener('click', () => { input.value = prompt; input.focus(); autoGrow(); });
        samples.appendChild(button);
      }
      box.appendChild(samples);
    }
    messages.appendChild(box);
  }
  function renderMessages(items) {
    messages.textContent = '';
    for (const item of items || []) {
      if (!item || (!item.text && !(Array.isArray(item.attachments) && item.attachments.length))) continue;
      const role = item.role === 'user' ? 'user' : (item.role === 'error' ? 'error' : 'assistant');
      appendMessage(role, item.text, { source: item.source, at: item.at, attachments: item.attachments, activities: item.activities });
    }
    renderEmpty(); scrollToBottom();
  }
  function renderConversations() {
    convList.textContent = '';
    if (!conversations.length) {
      const empty = document.createElement('div'); empty.className = 'conv-empty';
      empty.textContent = hostId ? '还没有聊天记录。发一句话，就会出现在这里。' : '连接电脑后，这里会显示聊天记录。';
      convList.appendChild(empty); return;
    }
    const selectedId = viewingId || activeId;
    for (const item of conversations) {
      const row = document.createElement('div');
      row.className = 'conv-item' + (item.id === selectedId ? ' selected' : '');
      row.setAttribute('role', 'button');
      row.setAttribute('tabindex', '0');
      row.title = item.title || '';
      const head = document.createElement('div'); head.className = 'conv-head';
      const title = document.createElement('div'); title.className = 'conv-title'; title.textContent = item.title || '新对话';
      head.appendChild(title);
      if (item.id === activeId) { const tag = document.createElement('span'); tag.className = 'conv-tag'; tag.textContent = '当前'; head.appendChild(tag); }
      const remove = document.createElement('button');
      remove.type = 'button'; remove.className = 'conv-del'; remove.textContent = '删除'; remove.disabled = busy;
      remove.title = '删除会话 ' + (item.title || '');
      remove.setAttribute('aria-label', remove.title);
      remove.addEventListener('click', (event) => deleteConversation(item, event));
      head.appendChild(remove);
      row.appendChild(head);
      const metaRow = document.createElement('div'); metaRow.className = 'conv-meta';
      const sources = Array.isArray(item.sources) && item.sources.length ? item.sources : ['desktop'];
      for (const source of sources) metaRow.appendChild(makeBadge(source));
      const time = formatTime(item.updated_at);
      if (time) { const stamp = document.createElement('span'); stamp.textContent = time; metaRow.appendChild(stamp); }
      const count = document.createElement('span'); count.textContent = (item.message_count || 0) + ' 条'; metaRow.appendChild(count);
      row.appendChild(metaRow);
      row.addEventListener('click', () => openConversation(item.id));
      row.addEventListener('keydown', (event) => {
        if (event.key === 'Enter' || event.key === ' ') { event.preventDefault(); openConversation(item.id); }
      });
      convList.appendChild(row);
    }
  }
  function applyComposerState() {
    const readonly = !!viewingId;
    const unavailable = !hostId;
    historyBanner.hidden = !readonly;
    input.disabled = readonly || settingsSaving || unavailable;
    fileInput.disabled = readonly || settingsSaving || unavailable;
    sendButton.disabled = readonly || settingsSaving || unavailable;
    stopBrainButton.hidden = !brainRunActive && !stopJobId && !(currentStatus && currentStatus.busy);
    stopBrainButton.disabled = !!stopJobId;
    newChatButton.disabled = busy || settingsSaving || unavailable;
    hostSelect.disabled = busy || settingsSaving || !hosts.length;
    settingsOpen.disabled = !hostId || settingsSaving;
    input.placeholder = unavailable
      ? '还没有可用的电脑，请先启动本机 App'
      : readonly
        ? '正在查看历史会话，点击“回到当前对话”后可继续输入'
        : '告诉大脑要做什么，例如：让 codex 检查 say-pilot 的测试…';
  }
  function attachmentKind(item) {
    const name = String(item && item.name || '').toLowerCase();
    const mime = String(item && item.mime || '').toLowerCase();
    if (mime.startsWith('image/') || /.(bmp|gif|heic|jpe?g|png|webp)$/.test(name)) return '图片';
    if (mime === 'application/pdf' || name.endsWith('.pdf')) return 'PDF';
    return '文件';
  }
  function renderAttachmentList() {
    attachmentList.textContent = '';
    attachmentList.hidden = !selectedAttachments.length;
    for (const [index, item] of selectedAttachments.entries()) {
      const chip = document.createElement('div');
      chip.className = 'attachment-chip';
      const label = document.createElement('span');
      label.textContent = attachmentKind(item) + ' · ' + item.name;
      chip.appendChild(label);
      const remove = document.createElement('button');
      remove.type = 'button';
      remove.textContent = '×';
      remove.setAttribute('aria-label', '移除 ' + item.name);
      remove.addEventListener('click', () => {
        selectedAttachments.splice(index, 1);
        renderAttachmentList();
      });
      chip.appendChild(remove);
      attachmentList.appendChild(chip);
    }
  }
  function readAttachment(file) {
    return new Promise((resolve, reject) => {
      if (file.size > 8 * 1024 * 1024) {
        reject(new Error(file.name + ' 超过 8 MB'));
        return;
      }
      const reader = new FileReader();
      reader.onload = () => resolve({
        name: file.name,
        mime: file.type || 'application/octet-stream',
        size: file.size,
        data: String(reader.result || ''),
      });
      reader.onerror = () => reject(new Error('读取附件失败：' + file.name));
      reader.readAsDataURL(file);
    });
  }
  async function chooseAttachments(event) {
    const files = Array.from(event.target.files || []);
    event.target.value = '';
    if (!files.length) return;
    if (selectedAttachments.length + files.length > 10) {
      setStatus('最多添加 10 个附件', 'offline');
      return;
    }
    try {
      const items = await Promise.all(files.map(readAttachment));
      selectedAttachments.push(...items);
      renderAttachmentList();
    } catch (err) {
      setStatus(err.message || '读取附件失败', 'offline');
    }
  }
  function autoGrow() { input.style.height = 'auto'; input.style.height = Math.min(input.scrollHeight, 260) + 'px'; }
  function hostQuery() { return hostId ? '?host=' + encodeURIComponent(hostId) : ''; }
  function approvalSourceLabel(item) {
    if (item.source === 'task' || item.task_id) return '任务：' + (item.task_name || item.task_id || '未命名');
    return '大脑';
  }
  function renderApprovals(items) {
    const list = items || [];
    const signature = JSON.stringify(list.map((item) => [item.id, item.title, item.summary, item.reason, item.expires_at]));
    if (signature === approvalsSignature) return;
    approvalsSignature = signature;
    approvalsBox.textContent = '';
    approvalsBox.hidden = !list.length;
    for (const item of list) {
      const card = document.createElement('div');
      card.className = 'approval-card';
      const body = document.createElement('div');
      body.className = 'approval-body';
      const title = document.createElement('div');
      title.className = 'approval-title';
      title.textContent = '需要审批 · ' + (item.title || item.kind || '操作');
      body.appendChild(title);
      const metaRow = document.createElement('div');
      metaRow.className = 'approval-meta';
      const parts = [approvalSourceLabel(item)];
      if (item.agent) parts.push(item.agent);
      if (item.project) parts.push('项目：' + item.project);
      if (item.host_name) parts.push('电脑：' + item.host_name);
      metaRow.textContent = parts.join(' · ');
      body.appendChild(metaRow);
      if (item.summary) {
        const summary = document.createElement('div');
        summary.className = 'approval-summary';
        summary.textContent = item.summary;
        body.appendChild(summary);
      }
      if (item.reason) {
        const reason = document.createElement('div');
        reason.className = 'approval-reason';
        reason.textContent = '原因：' + item.reason;
        body.appendChild(reason);
      }
      card.appendChild(body);
      const actions = document.createElement('div');
      actions.className = 'approval-actions';
      const accept = document.createElement('button');
      accept.type = 'button';
      accept.className = 'approval-accept';
      accept.textContent = '允许';
      const decline = document.createElement('button');
      decline.type = 'button';
      decline.className = 'approval-decline';
      decline.textContent = '拒绝';
      accept.addEventListener('click', () => decideApproval(item.id, 'accept', accept, decline));
      decline.addEventListener('click', () => decideApproval(item.id, 'decline', accept, decline));
      actions.appendChild(accept);
      actions.appendChild(decline);
      card.appendChild(actions);
      approvalsBox.appendChild(card);
    }
  }
  async function decideApproval(id, decision, acceptButton, declineButton) {
    acceptButton.disabled = true;
    declineButton.disabled = true;
    try {
      const data = await api('/api/approvals/decide', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: id, decision: decision, host: hostId }),
      });
      if (!data.ok) throw new Error(data.message || data.error || '审批失败');
      approvalsSignature = '';
      await loadApprovals();
    } catch (err) {
      approvalsSignature = '';
      await loadApprovals();
      if (err.message !== 'unauthorized') setStatus('审批失败', 'offline');
    }
  }
  async function loadApprovals() {
    if (!hostId) { renderApprovals([]); return; }
    const requestedHost = hostId;
    try {
      const data = await api('/api/approvals' + hostQuery());
      if (requestedHost !== hostId) return;
      renderApprovals(data.approvals || []);
    } catch (err) { /* 未登录时 api 已跳转 */ }
  }
  async function api(path, options) {
    const response = await fetch(path, Object.assign({ credentials: 'same-origin' }, options || {}));
    if (response.status === 401) { location.href = '/'; throw new Error('unauthorized'); }
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.message || ('请求失败：' + response.status));
    return data;
  }
  function renderHostOptions() {
    const signature = JSON.stringify(hosts.map((host) => [host.id, hostLabel(host), !!host.online, host.agent || '', host.project || '']));
    if (signature === lastHostSignature && hostSelect.querySelectorAll('option').length === Math.max(1, hosts.length)) {
      hostSelect.value = hostId;
      return;
    }
    lastHostSignature = signature;
    hostSelect.textContent = '';
    if (!hosts.length) {
      const option = document.createElement('option'); option.value = ''; option.textContent = '没有已连接电脑';
      hostSelect.appendChild(option); hostSelect.disabled = true;
      return;
    }
    for (const host of hosts) {
      const option = document.createElement('option');
      option.value = host.id;
      option.textContent = hostLabel(host) + '（' + (host.online ? '在线' : '离线') + '） · ' + (host.agent || 'codex');
      hostSelect.appendChild(option);
    }
    hostSelect.value = hostId;
  }
  async function loadHosts() {
    const data = await api('/api/hosts');
    hosts = Array.isArray(data.hosts) ? data.hosts : [];
    const previous = hostId;
    let chosen = '';
    if (hosts.some((host) => host.id === hostId)) chosen = hostId;
    else if (preferredHost && hosts.some((host) => host.id === preferredHost)) chosen = preferredHost;
    else if (hosts.length) chosen = (hosts.find((host) => host.online) || hosts[0]).id;
    hostId = chosen;
    renderHostOptions();
    if (previous !== hostId) {
      viewingId = '';
      activeId = '';
      lastConversationSignature = '';
      lastMessageSignature = '';
      approvalsSignature = '';
      renderMessages([]);
    }
    return previous !== hostId;
  }
  async function loadStatus() {
    const requestedHost = hostId;
    try {
      const data = await api('/api/status' + hostQuery());
      if (requestedHost !== hostId) return;
      currentStatus = data;
      agentOnline = !!data.online;
      if (!data.host_id) {
        meta.textContent = '还没有电脑连接';
        meta.title = '';
        setStatus('没有电脑', 'offline');
      } else {
        const parts = ['大脑：' + (data.agent || 'codex'), '模型：' + (data.brain_model || '默认')];
        if (data.project) parts.push('项目：' + data.project);
        meta.textContent = parts.join(' · ');
        meta.title = '工作区：' + (data.workspace || '');
        if (data.busy) brainRunActive = true;
        else if (!pendingJobs.size && !stopJobId) brainRunActive = false;
        busy = brainRunActive || pendingJobs.size > 0 || !!stopJobId;
        if (data.busy || busy) setStatus('思考中', 'busy');
        else if (!agentOnline) setStatus('离线', 'offline');
        else setStatus('在线', 'online');
      }
      applyComposerState();
    } catch (err) {
      if (err.message !== 'unauthorized') setStatus('连接异常', 'offline');
    }
  }
  async function loadConversations(options) {
    const force = !!(options && options.force);
    const requestedHost = hostId;
    const data = await api('/api/conversations' + hostQuery());
    if (requestedHost !== hostId) return false;
    activeId = data.active_id || '';
    conversations = data.conversations || [];
    if (viewingId && !conversations.some((item) => item.id === viewingId)) viewingId = '';
    const signature = JSON.stringify({
      activeId: activeId,
      items: conversations.map((item) => [item.id, item.title, item.sources, item.updated_at, item.message_count]),
    });
    if (force || signature !== lastConversationSignature) {
      lastConversationSignature = signature;
      renderConversations();
      applyComposerState();
    }
    return true;
  }
  async function loadActiveMessages(options) {
    const force = !!(options && options.force);
    if (viewingId || busy || streamBubbles.size) return;
    if (!activeId) {
      if (force || lastMessageSignature) { lastMessageSignature = ''; renderMessages([]); }
      return;
    }
    const requestedHost = hostId;
    const requestedConversation = activeId;
    try {
      const data = await api('/api/conversations/' + encodeURIComponent(requestedConversation));
      if (requestedHost !== hostId || requestedConversation !== activeId || viewingId) return;
      const items = (data.conversation && data.conversation.messages) || [];
      const signature = JSON.stringify(items.map((item) => [item.seq, item.role, item.text, item.at, item.source]));
      if (force || signature !== lastMessageSignature) {
        lastMessageSignature = signature;
        renderMessages(items);
      }
    } catch (err) {
      if (force && err.message !== 'unauthorized') renderMessages([]);
    }
  }
  async function refresh(options) {
    const force = !!(options && options.force);
    if (refreshing || settingsSaving) return;
    refreshing = true;
    try {
      const hostChanged = await loadHosts();
      await loadStatus();
      await loadApprovals();
      await loadConversations({ force: force || hostChanged });
      if (!busy && !viewingId) await loadActiveMessages({ force: force || hostChanged });
    } catch (err) {
      if (err.message !== 'unauthorized') setStatus('连接异常', 'offline');
    } finally {
      refreshing = false;
    }
  }
  async function showActive() {
    viewingId = ''; applyComposerState();
    await loadConversations({ force: true }); await loadActiveMessages({ force: true }); input.focus();
  }
  async function openConversation(id) {
    if (busy) return;
    if (id === activeId) { await showActive(); return; }
    try {
      const data = await api('/api/conversations/' + encodeURIComponent(id));
      viewingId = id; historyBanner.hidden = false;
      renderMessages((data.conversation && data.conversation.messages) || []);
      renderConversations(); applyComposerState();
    } catch (err) {
      if (err.message !== 'unauthorized') setStatus('读取失败', 'offline');
    }
  }
  async function deleteConversation(item, event) {
    event.stopPropagation();
    if (busy || settingsSaving) return;
    const name = item.title || '新对话';
    if (!window.confirm('删除会话“' + name + '”？此操作不可恢复。')) return;
    try {
      const data = await api('/api/conversations/delete', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: item.id, host: hostId }),
      });
      if (!data.ok) throw new Error(data.message || data.error || '删除失败');
      if (viewingId === item.id) viewingId = '';
      if (activeId === item.id) activeId = '';
      lastConversationSignature = '';
      lastMessageSignature = '';
      await loadConversations({ force: true });
      await loadActiveMessages({ force: true });
    } catch (err) {
      if (err.message !== 'unauthorized') window.alert('删除失败：' + err.message);
    }
  }
  async function startNewChat() {
    if (busy || !hostId) return;
    newChatButton.disabled = true;
    try {
      const data = await api('/api/new', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ host: hostId }),
      });
      if (!data.ok) throw new Error(data.message || data.error || '开启新对话失败');
      viewingId = ''; activeId = ''; lastConversationSignature = ''; lastMessageSignature = '';
      renderMessages([]);
      await loadConversations({ force: true }); applyComposerState();
      setStatus(agentOnline ? '在线' : '离线', agentOnline ? 'online' : 'offline'); input.focus();
    } catch (err) {
      if (err.message !== 'unauthorized') setStatus('操作失败', 'offline');
    } finally { applyComposerState(); }
  }
  function sleep(ms) { return new Promise((resolve) => setTimeout(resolve, ms)); }
  async function pollJob(jobId, onProgress) {
    const started = Date.now();
    while (Date.now() - started < 600000) {
      const data = await api('/api/jobs/' + encodeURIComponent(jobId));
      const job = data.job || {};
      if (job.status === 'done') return job.result || {};
      if (job.status === 'error') throw new Error(job.error || '处理失败');
      if (typeof onProgress === 'function') onProgress(data);
      await sleep(600);
    }
    throw new Error('等待电脑响应超时');
  }
  function updateStreamBubble(jobId, text, activities) {
    let bubble = streamBubbles.get(jobId);
    if (!bubble) {
      bubble = appendMessage('assistant', '', { source: 'web', at: Date.now() / 1000, activities: activities || [] });
      streamBubbles.set(jobId, bubble);
    }
    const body = bubble.querySelector('.bubble-text');
    body.classList.add('markdown');
    body.innerHTML = renderMarkdown(text || '');
    if (activities !== undefined) updateActivityList(bubble, activities);
    scrollToBottom();
    return bubble;
  }
  async function stopBrain() {
    if (stopJobId) return;
    stopBrainButton.disabled = true;
    stopJobId = 'requesting';
    busy = true;
    applyComposerState();
    try {
      const data = await api('/api/stop', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ host: hostId }),
      });
      if (!data.ok) throw new Error(data.message || data.error || '停止失败');
      stopJobId = data.job_id || '';
      if (stopJobId) {
        const jobId = stopJobId;
        pollJob(jobId).then((result) => {
          if (!result.ok) throw new Error(result.message || result.error || '停止失败');
          brainRunActive = false;
          setStatus('已停止', 'online');
        }).catch((err) => {
          if (err.message !== 'unauthorized') setStatus('停止失败', 'offline');
        }).finally(async () => {
          pendingJobs.delete(jobId);
          if (stopJobId === jobId) stopJobId = '';
          busy = brainRunActive || pendingJobs.size > 0;
          applyComposerState();
          await refresh({ force: true });
        });
      } else {
        brainRunActive = false;
        stopJobId = '';
      }
    } catch (err) {
      if (err.message !== 'unauthorized') setStatus('停止失败', 'offline');
      stopJobId = '';
    } finally {
      busy = brainRunActive || pendingJobs.size > 0 || !!stopJobId;
      stopBrainButton.disabled = false;
      applyComposerState();
    }
  }
  function openSettings() {
    if (!hostId) return;
    const host = hosts.find((item) => item.id === hostId) || currentStatus || {};
    settingsHost.textContent = '将应用到电脑：' + hostLabel(host);
    settingAgent.value = host.agent === 'claude' ? 'claude' : 'codex';
    settingsAgentInitial = settingAgent.value;
    settingModel.value = host.brain_model || '';
    settingWorkspace.value = host.workspace || '';
    const workspacePath = String(host.workspace || '').replace(/\\/+$/, '');
    const projectPath = String(host.project_path || '').replace(/\\/+$/, '');
    settingsProjectInitial = projectPath && projectPath !== workspacePath
      ? projectPath
      : (projectPath ? '' : String(host.project || ''));
    settingProject.value = settingsProjectInitial;
    projectOptions.textContent = '';
    for (const value of (host.projects || [])) {
      const option = document.createElement('option'); option.value = value; projectOptions.appendChild(option);
    }
    settingsStatus.textContent = '';
    settingsError.textContent = '';
    settingsDialog.showModal();
  }
  async function saveSettings(event) {
    event.preventDefault();
    if (settingsSaving || !hostId) return;
    const workspace = settingWorkspace.value.trim();
    if (!workspace) {
      settingsError.textContent = '请填写工作区路径。';
      settingWorkspace.focus();
      return;
    }
    settingsSaving = true; settingsSave.disabled = true; settingsCancel.disabled = true;
    settingsError.textContent = ''; settingsStatus.textContent = '正在提交设置…';
    applyComposerState();
    try {
      const data = await api('/api/settings', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          host: hostId,
          agent: settingAgent.value,
          brain_model: settingModel.value.trim(),
          workspace: workspace,
          project: settingProject.value.trim(),
        }),
      });
      if (!data.ok) throw new Error(data.message || data.error || '提交设置失败');
      settingsStatus.textContent = '等待所选电脑应用设置…';
      const result = await pollJob(data.job_id, (job) => {
        settingsStatus.textContent = job.online === false ? '电脑当前离线，设置任务已排队…' : '等待所选电脑应用设置…';
      });
      if (!result.ok) throw new Error(result.message || result.error || '应用设置失败');
      settingsStatus.textContent = result.message || '设置已更新';
      settingsDialog.close();
      await refresh({ force: true });
    } catch (err) {
      if (err.message !== 'unauthorized') settingsError.textContent = err.message;
    } finally {
      settingsSaving = false; settingsSave.disabled = false; settingsCancel.disabled = false;
      applyComposerState();
    }
  }
  async function send() {
    const text = input.value.trim();
    const attachments = selectedAttachments.slice();
    if ((!text && !attachments.length) || viewingId || !hostId) return;
    const at = Date.now() / 1000;
    brainRunActive = true;
    busy = true; input.value = ''; selectedAttachments = []; renderAttachmentList(); autoGrow(); applyComposerState(); renderConversations();
    appendMessage('user', text, { source: 'web', at: at, attachments: attachments });
    const typing = appendMessage('typing', '正在交给所选电脑的大脑…');
    let jobId = '';
    setStatus('思考中', 'busy');
    try {
      const data = await api('/api/ask', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: text, host: hostId, attachments: attachments }),
      });
      if (!data.ok) throw new Error(data.message || data.error || '提交失败');
      jobId = data.job_id;
      if (data.online === false) typing.firstChild.textContent = '电脑当前离线，消息已排队；上线后会自动处理…';
      pendingJobs.add(jobId);
      applyComposerState();
      const result = await pollJob(jobId, (job) => {
        const progress = job.job && job.job.progress;
        if (progress && (progress.text || (Array.isArray(progress.activities) && progress.activities.length))) {
          typing.remove();
          const previousText = String(streamTexts.get(jobId) || '');
          const nextText = String(progress.text || '');
          const textSnapshot = nextText.length >= previousText.length ? nextText : previousText;
          streamTexts.set(jobId, textSnapshot);
          const activities = Array.isArray(progress.activities) ? progress.activities : (streamActivities.get(jobId) || []);
          streamActivities.set(jobId, activities);
          updateStreamBubble(jobId, textSnapshot, activities);
        } else {
          const target = typing.firstChild;
          target.textContent = job.online === false ? '电脑当前离线，消息已排队；上线后会自动处理…' : '大脑思考中…';
        }
      });
      typing.remove();
      if (result.steered) {
        setStatus('思考中', 'busy');
      } else {
        brainRunActive = false;
        if (!result.ok) setStatus('出错', 'offline');
        else setStatus(agentOnline ? '在线' : '离线', agentOnline ? 'online' : 'offline');
      }
      if (result.conversation_id) activeId = result.conversation_id;
      if (!result.steered) {
        const bubble = streamBubbles.get(jobId);
        const streamed = String(streamTexts.get(jobId) || '');
        const answer = String(result.answer || '');
        const finalAnswer = answer.length >= streamed.length ? answer : streamed;
        const finalActivities = Array.isArray(result.activities)
          ? result.activities.slice(-60)
          : (streamActivities.get(jobId) || []);
        if (bubble && (finalAnswer || finalActivities.length)) {
          const body = bubble.querySelector('.bubble-text');
          body.innerHTML = renderMarkdown(finalAnswer);
          updateActivityList(bubble, finalActivities);
          updateBubbleTime(bubble, { source: 'web', at: result.answer_at || Date.now() / 1000 });
        } else if (finalAnswer) {
          appendMessage('assistant', finalAnswer, { source: 'web', at: result.answer_at || Date.now() / 1000 });
        }
        streamTexts.delete(jobId);
        streamActivities.delete(jobId);
        streamBubbles.delete(jobId);
        await loadConversations({ force: true }); await loadActiveMessages({ force: true });
      }
    } catch (err) {
      typing.remove();
      if (!jobId) brainRunActive = false;
      if (err.message !== 'unauthorized') { appendMessage('error', '请求失败：' + err.message, { source: 'web', at: Date.now() / 1000 }); setStatus('连接异常', 'offline'); }
    } finally {
      if (jobId) pendingJobs.delete(jobId);
      busy = brainRunActive || pendingJobs.size > 0 || !!stopJobId;
      applyComposerState(); renderConversations(); if (!viewingId) input.focus();
    }
  }
  sendButton.addEventListener('click', send);
  stopBrainButton.addEventListener('click', stopBrain);
  fileInput.addEventListener('change', chooseAttachments);
  input.addEventListener('input', autoGrow);
  input.addEventListener('keydown', (event) => { if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) { event.preventDefault(); send(); } });
  document.getElementById('logout').addEventListener('click', async () => { try { await fetch('/api/logout', { method: 'POST', credentials: 'same-origin' }); } catch (err) {} location.href = '/'; });
  newChatButton.addEventListener('click', startNewChat);
  backButton.addEventListener('click', showActive);
  hostSelect.addEventListener('change', async () => {
    if (busy || settingsSaving) { hostSelect.value = hostId; return; }
    hostId = hostSelect.value;
    preferredHost = hostId;
    localStorage.setItem('saypilot.host', hostId);
    viewingId = ''; activeId = ''; lastConversationSignature = ''; lastMessageSignature = '';
    approvalsSignature = '';
    renderMessages([]);
    await refresh({ force: true });
  });
  settingsOpen.addEventListener('click', openSettings);
  settingsCancel.addEventListener('click', () => settingsDialog.close());
  settingsForm.addEventListener('submit', saveSettings);
  settingAgent.addEventListener('change', () => {
    if (settingAgent.value !== settingsAgentInitial) settingModel.value = '';
  });
  settingWorkspace.addEventListener('input', () => {
    if (settingProject.value.trim() === settingsProjectInitial) settingProject.value = '';
  });
  settingsDialog.addEventListener('cancel', (event) => { if (settingsSaving) event.preventDefault(); });
  init();
  setInterval(() => { if (!document.hidden) refresh(); }, 2000);

  async function init() {
    applyComposerState();
    await refresh({ force: true });
  }
</script>
</body>
</html>`;
