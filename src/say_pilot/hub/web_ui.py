"""hub 网页入口的内嵌页面：登录页与单一大脑对话页。"""

LOGIN_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>say-pilot hub · 登录</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body {
    margin: 0; min-height: 100vh; display: grid; place-items: center;
    background: #0b1220; color: #f3f4f6;
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei UI", sans-serif;
    padding: 24px;
  }
  .card {
    width: min(380px, 100%); background: #111827; border: 1px solid #374151;
    border-radius: 16px; padding: 28px; box-shadow: 0 18px 48px rgba(0,0,0,.35);
  }
  h1 { margin: 0 0 6px; font-size: 20px; }
  p.sub { margin: 0 0 22px; color: #9ca3af; font-size: 13px; line-height: 1.5; }
  label { display: block; font-size: 13px; color: #d1d5db; margin: 14px 0 6px; }
  input {
    width: 100%; padding: 10px 12px; border-radius: 10px; border: 1px solid #374151;
    background: #0b1220; color: #f3f4f6; font-size: 15px; outline: none;
  }
  input:focus { border-color: #2563eb; box-shadow: 0 0 0 3px rgba(37,99,235,.25); }
  button {
    width: 100%; margin-top: 20px; padding: 11px; border: 0; border-radius: 10px;
    background: #2563eb; color: #f3f4f6; font-size: 15px; font-weight: 600; cursor: pointer;
  }
  button:hover { background: #1d4ed8; }
  button:disabled { opacity: .6; cursor: default; }
  .error { min-height: 20px; margin-top: 12px; color: #fca5a5; font-size: 13px; }
  .foot { margin-top: 16px; color: #6b7280; font-size: 12px; line-height: 1.5; }
</style>
</head>
<body>
<form class="card" id="form">
  <h1>say-pilot hub</h1>
  <p class="sub">登录后直接和协调大脑对话，由它分配 Codex / Claude 任务。</p>
  <label for="username">账号</label>
  <input id="username" name="username" autocomplete="username" required autofocus>
  <label for="password">密码</label>
  <input id="password" name="password" type="password" autocomplete="current-password" required>
  <button id="submit" type="submit">登录</button>
  <div class="error" id="error" role="alert"></div>
  <div class="foot">账号来自 say-pilot.conf 的 SAY_PILOT_HUB_WEB_USERS。</div>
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
      if (response.ok && data.ok) {
        location.href = '/';
        return;
      }
      error.textContent = data.message || '登录失败，请检查账号密码';
    } catch (err) {
      error.textContent = '无法连接服务：' + err.message;
    } finally {
      submit.disabled = false;
    }
  });
</script>
</body>
</html>
"""


CHAT_HTML = r"""<!doctype html>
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
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; }
  body {
    margin: 0; background: #0b1220; color: #f3f4f6;
    font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei UI", sans-serif;
    display: flex; flex-direction: column;
  }
  header {
    display: flex; align-items: center; gap: 12px; padding: 14px 20px;
    border-bottom: 1px solid #1f2937; background: #111827;
  }
  .brand { font-weight: 700; font-size: 16px; }
  .meta { color: #9ca3af; font-size: 12px; }
  .spacer { flex: 1; }
  .pill {
    display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px;
    border-radius: 999px; background: #1f2937; color: #d1d5db; font-size: 12px;
  }
  .dot { width: 7px; height: 7px; border-radius: 50%; background: #34d399; }
  .dot.busy { background: #f59e0b; animation: pulse 1.2s ease-in-out infinite; }
  @keyframes pulse { 50% { opacity: .35; } }
  button.ghost {
    background: transparent; border: 1px solid #374151; color: #d1d5db;
    border-radius: 8px; padding: 6px 10px; cursor: pointer; font-size: 12px;
  }
  button.ghost:hover { border-color: #6b7280; color: #f3f4f6; }
  .shell { flex: 1; min-height: 0; display: flex; }
  .chat { flex: 1; min-width: 0; min-height: 0; display: flex; flex-direction: column; }
  .sidebar {
    width: 272px; flex: none; display: flex; flex-direction: column; min-height: 0;
    border-right: 1px solid #1f2937; background: #0d1526;
  }
  .sidebar-head {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    padding: 12px 14px; border-bottom: 1px solid #1f2937;
  }
  .sidebar-title { font-size: 13px; font-weight: 600; color: #d1d5db; }
  button.new-chat {
    background: #2563eb; border: 0; color: #f3f4f6; border-radius: 8px;
    padding: 6px 12px; cursor: pointer; font-size: 12px; font-weight: 600;
  }
  button.new-chat:hover { background: #1d4ed8; }
  button.new-chat:disabled { opacity: .55; cursor: default; }
  .conv-list { flex: 1; overflow-y: auto; padding: 8px; display: flex; flex-direction: column; gap: 6px; }
  .conv-empty { padding: 18px 10px; color: #6b7280; font-size: 12px; line-height: 1.6; text-align: center; }
  button.conv-item {
    width: 100%; text-align: left; background: transparent; border: 1px solid transparent;
    border-radius: 10px; padding: 9px 10px; cursor: pointer; color: inherit; font: inherit;
    display: flex; flex-direction: column; gap: 6px;
  }
  button.conv-item:hover { background: #111827; border-color: #1f2937; }
  button.conv-item.selected { background: #111827; border-color: #2563eb; }
  .conv-head { display: flex; align-items: center; gap: 6px; }
  .conv-title {
    flex: 1; min-width: 0; font-size: 13px; color: #f3f4f6;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .conv-tag {
    flex: none; font-size: 10px; color: #93c5fd; border: 1px solid #1d4ed8;
    border-radius: 999px; padding: 0 6px; line-height: 1.6;
  }
  .conv-meta { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; color: #6b7280; font-size: 11px; }
  .badge {
    display: inline-flex; align-items: center; gap: 4px; padding: 1px 7px; border-radius: 999px;
    background: #1f2937; color: #d1d5db; font-size: 11px; line-height: 1.6;
  }
  .badge::before { content: ""; width: 6px; height: 6px; border-radius: 50%; background: var(--src-cli); }
  .badge.desktop::before { background: var(--src-desktop); }
  .badge.web::before { background: var(--src-web); }
  .badge.telegram::before { background: var(--src-telegram); }
  .badge.cli::before { background: var(--src-cli); }
  .history-banner {
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    padding: 8px 20px; background: #1e1b4b; border-bottom: 1px solid #3730a3;
    color: #c7d2fe; font-size: 12px;
  }
  .history-banner[hidden] { display: none; }
  .approvals { padding: 12px 20px; background: #1f2937; border-bottom: 1px solid #374151; display: flex; flex-direction: column; gap: 8px; }
  .approvals[hidden] { display: none; }
  .approval-card { display: flex; align-items: flex-start; gap: 12px; flex-wrap: wrap; background: #111827; border: 1px solid #4b5563; border-radius: 12px; padding: 12px 14px; }
  .approval-body { flex: 1; min-width: 220px; display: flex; flex-direction: column; gap: 4px; }
  .approval-title { font-size: 13px; font-weight: 600; color: #fef3c7; }
  .approval-meta { font-size: 11px; color: #9ca3af; }
  .approval-summary { font-size: 13px; color: #f3f4f6; white-space: pre-wrap; word-break: break-word; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
  .approval-reason { font-size: 12px; color: #d1d5db; }
  .approval-actions { display: flex; gap: 8px; align-items: center; }
  button.approval-accept { background: #047857; border: 0; color: #ecfdf5; border-radius: 8px; padding: 7px 14px; cursor: pointer; font-size: 12px; font-weight: 600; }
  button.approval-decline { background: transparent; border: 1px solid #7f1d1d; color: #fca5a5; border-radius: 8px; padding: 7px 14px; cursor: pointer; font-size: 12px; }
  button.approval-accept:disabled, button.approval-decline:disabled { opacity: .55; cursor: default; }
  main { flex: 1; overflow-y: auto; padding: 20px; }
  .wrap { width: min(860px, 100%); margin: 0 auto; display: flex; flex-direction: column; gap: 12px; }
  .bubble {
    max-width: 82%; padding: 10px 14px; border-radius: 14px; line-height: 1.55;
    white-space: pre-wrap; word-break: break-word; font-size: 14px;
  }
  .bubble.user { align-self: flex-end; background: #2563eb; color: #f3f4f6; border-bottom-right-radius: 4px; }
  .bubble.assistant { align-self: flex-start; background: #1f2937; color: #f3f4f6; border-bottom-left-radius: 4px; }
  .bubble.error { align-self: flex-start; background: #3b1113; color: #fca5a5; border: 1px solid #7f1d1d; }
  .bubble.typing { align-self: flex-start; background: #1f2937; color: #9ca3af; }
  .bubble-meta {
    margin-top: 6px; display: flex; align-items: center; gap: 6px;
    font-size: 11px; color: #9ca3af;
  }
  .bubble.user .bubble-meta { justify-content: flex-end; color: #bfdbfe; }
  .bubble.user .badge { background: rgba(255,255,255,.16); color: #eff6ff; }
  .empty { text-align: center; padding: 56px 16px; color: #9ca3af; }
  .empty h2 { color: #f3f4f6; font-size: 18px; margin: 0 0 8px; }
  .empty p { margin: 0 0 20px; font-size: 13px; line-height: 1.6; }
  .samples { display: flex; flex-wrap: wrap; gap: 10px; justify-content: center; }
  .samples button {
    background: #111827; border: 1px solid #374151; color: #d1d5db; border-radius: 10px;
    padding: 9px 12px; cursor: pointer; font-size: 13px; text-align: left; max-width: 260px;
  }
  .samples button:hover { border-color: #2563eb; color: #f3f4f6; }
  footer { border-top: 1px solid #1f2937; background: #111827; padding: 14px 20px; }
  .composer { width: min(860px, 100%); margin: 0 auto; display: flex; gap: 10px; align-items: flex-end; }
  textarea {
    flex: 1; resize: none; min-height: 44px; max-height: 180px; padding: 10px 12px;
    border-radius: 12px; border: 1px solid #374151; background: #0b1220; color: #f3f4f6;
    font-family: inherit; font-size: 14px; line-height: 1.45; outline: none;
  }
  textarea:focus { border-color: #2563eb; box-shadow: 0 0 0 3px rgba(37,99,235,.22); }
  textarea:disabled { opacity: .65; }
  button.send {
    height: 44px; padding: 0 18px; border: 0; border-radius: 12px; background: #2563eb;
    color: #f3f4f6; font-size: 14px; font-weight: 600; cursor: pointer;
  }
  button.send:hover { background: #1d4ed8; }
  button.send:disabled { opacity: .55; cursor: default; }
  .hint { width: min(860px, 100%); margin: 8px auto 0; color: #6b7280; font-size: 11px; }
  @media (prefers-reduced-motion: reduce) { .dot.busy { animation: none; } }
  @media (max-width: 760px) {
    .shell { flex-direction: column; }
    .sidebar { width: 100%; max-height: 176px; border-right: 0; border-bottom: 1px solid #1f2937; }
    .conv-list { flex-direction: row; overflow-x: auto; overflow-y: hidden; }
    button.conv-item { min-width: 210px; max-width: 240px; flex: none; }
    .conv-empty { padding: 12px 10px; }
    .history-banner { padding: 8px 14px; }
  }
  @media (max-width: 640px) {
    header { padding: 12px 14px; }
    main { padding: 14px; }
    footer { padding: 12px 14px; }
    .bubble { max-width: 92%; }
    .meta { display: none; }
  }
</style>
</head>
<body>
<header>
  <div>
    <div class="brand">say-pilot hub</div>
    <div class="meta" id="meta">正在读取大脑配置…</div>
  </div>
  <div class="spacer"></div>
  <span class="pill"><span class="dot" id="dot"></span><span id="status">在线</span></span>
  <button class="ghost" id="logout" type="button">退出</button>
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
        <textarea id="input" rows="1" placeholder="告诉大脑要做什么，例如：让 codex 检查 say-pilot 的测试…"></textarea>
        <button class="send" id="send" type="button">发送</button>
      </div>
      <div class="hint">Enter 发送 · Shift+Enter 换行 · 大脑与工作区配置：~/.config/say-pilot/say-pilot.conf</div>
    </footer>
  </div>
</div>
<script>
  const messages = document.getElementById('messages');
  const main = document.getElementById('main');
  const input = document.getElementById('input');
  const sendButton = document.getElementById('send');
  const statusText = document.getElementById('status');
  const statusDot = document.getElementById('dot');
  const meta = document.getElementById('meta');
  const convList = document.getElementById('convList');
  const newChatButton = document.getElementById('newChat');
  const historyBanner = document.getElementById('historyBanner');
  const backButton = document.getElementById('backToActive');
  const approvalsBox = document.getElementById('approvals');

  const SOURCE_LABELS = { desktop: '桌面版', web: '网页', telegram: 'Telegram', cli: '命令行' };

  let busy = false;
  let activeId = '';
  let viewingId = '';
  let conversations = [];
  let approvalsSignature = '';

  function setStatus(text, isBusy) {
    statusText.textContent = text;
    statusDot.classList.toggle('busy', !!isBusy);
  }

  function scrollToBottom() {
    main.scrollTop = main.scrollHeight;
  }

  function sourceLabel(source) {
    return SOURCE_LABELS[source] || source || '未知来源';
  }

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

  function appendMessage(role, text, info) {
    const empty = messages.querySelector('.empty');
    if (empty) empty.remove();
    const bubble = document.createElement('div');
    bubble.className = 'bubble ' + role;
    const body = document.createElement('div');
    body.className = 'bubble-text';
    body.textContent = text;
    bubble.appendChild(body);
    if (info && (info.source || info.at)) {
      const footer = document.createElement('div');
      footer.className = 'bubble-meta';
      if (info.source) footer.appendChild(makeBadge(info.source));
      const time = formatTime(info.at);
      if (time) {
        const stamp = document.createElement('span');
        stamp.textContent = time;
        footer.appendChild(stamp);
      }
      if (footer.childNodes.length) bubble.appendChild(footer);
    }
    messages.appendChild(bubble);
    scrollToBottom();
    return bubble;
  }

  function renderEmpty() {
    if (messages.children.length) return;
    const box = document.createElement('div');
    box.className = 'empty';
    const title = document.createElement('h2');
    title.textContent = '直接说需求，大脑来分配';
    const sub = document.createElement('p');
    sub.textContent = '例如：“让 codex 继续完成 say-pilot 的某个功能”或“让 claude 审查当前改动”。';
    box.appendChild(title);
    box.appendChild(sub);
    const samples = document.createElement('div');
    samples.className = 'samples';
    const prompts = [
      '看看工作区里有哪些项目',
      '让 codex 检查 say-pilot 的测试并修复失败',
      '让 claude 审查 say-pilot 当前工作区的改动',
    ];
    for (const prompt of prompts) {
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = prompt;
      button.addEventListener('click', () => {
        input.value = prompt;
        input.focus();
        autoGrow();
      });
      samples.appendChild(button);
    }
    box.appendChild(samples);
    messages.appendChild(box);
  }

  function renderMessages(items) {
    messages.textContent = '';
    for (const item of items || []) {
      if (!item || !item.text) continue;
      const role = item.role === 'user' ? 'user' : (item.role === 'error' ? 'error' : 'assistant');
      appendMessage(role, item.text, { source: item.source, at: item.at });
    }
    renderEmpty();
    scrollToBottom();
  }

  function renderConversations() {
    convList.textContent = '';
    if (!conversations.length) {
      const empty = document.createElement('div');
      empty.className = 'conv-empty';
      empty.textContent = '还没有聊天记录。发一句话，就会出现在这里。';
      convList.appendChild(empty);
      return;
    }
    const selectedId = viewingId || activeId;
    for (const item of conversations) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'conv-item' + (item.id === selectedId ? ' selected' : '');
      button.title = item.title || '';
      const head = document.createElement('div');
      head.className = 'conv-head';
      const title = document.createElement('div');
      title.className = 'conv-title';
      title.textContent = item.title || '新对话';
      head.appendChild(title);
      if (item.id === activeId) {
        const tag = document.createElement('span');
        tag.className = 'conv-tag';
        tag.textContent = '当前';
        head.appendChild(tag);
      }
      button.appendChild(head);
      const metaRow = document.createElement('div');
      metaRow.className = 'conv-meta';
      const sources = Array.isArray(item.sources) && item.sources.length ? item.sources : ['desktop'];
      for (const source of sources) metaRow.appendChild(makeBadge(source));
      const time = formatTime(item.updated_at);
      if (time) {
        const stamp = document.createElement('span');
        stamp.textContent = time;
        metaRow.appendChild(stamp);
      }
      const count = document.createElement('span');
      count.textContent = (item.message_count || 0) + ' 条';
      metaRow.appendChild(count);
      button.appendChild(metaRow);
      button.addEventListener('click', () => openConversation(item.id));
      convList.appendChild(button);
    }
  }

  function applyComposerState() {
    const readonly = !!viewingId;
    historyBanner.hidden = !readonly;
    input.disabled = readonly || busy;
    sendButton.disabled = readonly || busy;
    input.placeholder = readonly
      ? '正在查看历史会话，点击“回到当前对话”后可继续输入'
      : '告诉大脑要做什么，例如：让 codex 检查 say-pilot 的测试…';
  }

  function autoGrow() {
    input.style.height = 'auto';
    input.style.height = Math.min(input.scrollHeight, 180) + 'px';
  }

  async function api(path, options) {
    const response = await fetch(path, Object.assign({ credentials: 'same-origin' }, options || {}));
    if (response.status === 401) {
      location.href = '/';
      throw new Error('unauthorized');
    }
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error(data.message || ('请求失败：' + response.status));
    }
    return data;
  }

  async function loadStatus() {
    try {
      const data = await api('/api/status');
      const parts = ['大脑：' + data.agent, '模型：' + (data.brain_model || '默认')];
      if (data.project) parts.push('项目：' + data.project);
      meta.textContent = parts.join(' · ');
      meta.title = '工作区：' + (data.workspace || '') + '\n配置文件：~/.config/say-pilot/say-pilot.conf';
      if (data.busy && !busy) setStatus('思考中', true);
    } catch (err) {
      if (err.message !== 'unauthorized') setStatus('连接异常', false);
    }
  }

  async function loadConversations() {
    try {
      const data = await api('/api/conversations');
      activeId = data.active_id || '';
      conversations = data.conversations || [];
      if (viewingId && !conversations.some((item) => item.id === viewingId)) viewingId = '';
      renderConversations();
      applyComposerState();
    } catch (err) { /* 未登录时 api 已跳转 */ }
  }

  function approvalSourceLabel(item) {
    if (item.source === 'task' || item.task_id) {
      return '任务：' + (item.task_name || item.task_id || '未命名');
    }
    return '大脑';
  }

  function renderApprovals(items) {
    const list = items || [];
    const signature = JSON.stringify(list.map((item) => [item.id, item.title, item.summary, item.reason]));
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
      const metaParts = [approvalSourceLabel(item)];
      if (item.agent) metaParts.push(item.agent);
      if (item.project) metaParts.push('项目：' + item.project);
      metaRow.textContent = metaParts.join(' · ');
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
      await api('/api/approvals/decide', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: id, decision: decision }),
      });
      approvalsSignature = '';
      await loadApprovals();
    } catch (err) {
      approvalsSignature = '';
      await loadApprovals();
      if (err.message !== 'unauthorized') setStatus('审批失败', false);
    }
  }

  async function loadApprovals() {
    try {
      const data = await api('/api/approvals');
      renderApprovals(data.approvals || []);
    } catch (err) { /* 未登录时 api 已跳转 */ }
  }

  async function loadActiveMessages() {
    if (!activeId) {
      renderMessages([]);
      return;
    }
    try {
      const data = await api('/api/conversations/' + encodeURIComponent(activeId));
      if (viewingId) return;
      renderMessages((data.conversation && data.conversation.messages) || []);
    } catch (err) {
      renderMessages([]);
    }
  }

  async function showActive() {
    viewingId = '';
    applyComposerState();
    await loadConversations();
    await loadActiveMessages();
    input.focus();
  }

  async function openConversation(id) {
    if (busy) return;
    if (id === activeId) {
      await showActive();
      return;
    }
    try {
      const data = await api('/api/conversations/' + encodeURIComponent(id));
      viewingId = id;
      historyBanner.hidden = false;
      renderMessages((data.conversation && data.conversation.messages) || []);
      renderConversations();
      applyComposerState();
    } catch (err) {
      if (err.message !== 'unauthorized') setStatus('打开失败', false);
    }
  }

  async function startNewChat() {
    if (busy) return;
    newChatButton.disabled = true;
    try {
      await api('/api/new', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
      });
      viewingId = '';
      activeId = '';
      await loadConversations();
      renderMessages([]);
      applyComposerState();
      setStatus('在线', false);
      input.focus();
    } catch (err) {
      if (err.message !== 'unauthorized') setStatus('操作失败', false);
    } finally {
      newChatButton.disabled = false;
    }
  }

  async function init() {
    await loadStatus();
    await loadConversations();
    await loadActiveMessages();
    await loadApprovals();
    applyComposerState();
  }

  async function send() {
    const text = input.value.trim();
    if (!text || busy || viewingId) return;
    busy = true;
    input.value = '';
    autoGrow();
    applyComposerState();
    appendMessage('user', text, { source: 'web', at: Date.now() / 1000 });
    const typing = appendMessage('typing', '大脑思考中…');
    setStatus('思考中', true);
    try {
      const data = await api('/api/ask', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: text }),
      });
      typing.remove();
      const now = Date.now() / 1000;
      if (data.ok) {
        appendMessage('assistant', data.answer || '（没有返回内容）', { source: 'web', at: now });
        setStatus('在线', false);
      } else {
        appendMessage('error', '处理失败：' + (data.message || data.error || '未知错误'), { source: 'web', at: now });
        setStatus('出错', false);
      }
      if (data.conversation_id) activeId = data.conversation_id;
      await loadConversations();
    } catch (err) {
      typing.remove();
      if (err.message !== 'unauthorized') {
        appendMessage('error', '请求失败：' + err.message, { source: 'web', at: Date.now() / 1000 });
        setStatus('连接异常', false);
      }
    } finally {
      busy = false;
      applyComposerState();
      if (!viewingId) input.focus();
    }
  }

  sendButton.addEventListener('click', send);
  input.addEventListener('input', autoGrow);
  input.addEventListener('keydown', (event) => {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      send();
    }
  });
  document.getElementById('logout').addEventListener('click', async () => {
    try { await fetch('/api/logout', { method: 'POST', credentials: 'same-origin' }); } catch (err) {}
    location.href = '/';
  });
  newChatButton.addEventListener('click', startNewChat);
  backButton.addEventListener('click', showActive);

  init();
  setInterval(loadStatus, 15000);
  setInterval(loadApprovals, 1500);
</script>
</body>
</html>
"""


__all__ = ["CHAT_HTML", "LOGIN_HTML"]
