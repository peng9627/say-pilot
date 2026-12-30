import { HubCenterDurableObject } from "./center.js";
import { APP_HTML, LOGIN_HTML } from "./ui.js";
import { validateAttachments } from "./attachments.js";

export { HubCenterDurableObject };

const COOKIE_NAME = "say_pilot_session";
const SESSION_TTL = 7 * 24 * 3600;
const MAX_BODY_BYTES = 1024 * 1024;
const MAX_ASK_BODY_BYTES = 30 * 1024 * 1024;
const MAX_ASK_CHARS = 20000;
const TEXT_ENCODER = new TextEncoder();
const LOGIN_WINDOW_MS = 15 * 60 * 1000;
const LOGIN_MAX_FAILURES = 5;
const LOGIN_LOCK_MS = 60 * 1000;
const LOGIN_FAILURES = new Map();
const SOURCE_LABELS = Object.freeze({
  desktop: "本地语音",
  web: "网页",
  telegram: "Telegram",
  cli: "命令行",
});

function json(data, status = 200, extraHeaders = {}) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      "content-type": "application/json; charset=utf-8",
      "cache-control": "no-store",
      ...extraHeaders,
    },
  });
}

function html(body) {
  return new Response(body, {
    headers: {
      "content-type": "text/html; charset=utf-8",
      "cache-control": "no-store",
    },
  });
}

function base64Url(bytes) {
  let binary = "";
  for (const byte of new Uint8Array(bytes)) binary += String.fromCharCode(byte);
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function encodeText(value) {
  return base64Url(TEXT_ENCODER.encode(String(value)));
}

function decodeText(value) {
  const padded = String(value).replace(/-/g, "+").replace(/_/g, "/")
    + "=".repeat((4 - (String(value).length % 4)) % 4);
  const binary = atob(padded);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
  return new TextDecoder().decode(bytes);
}

export function constantTimeEqual(left, right) {
  const a = TEXT_ENCODER.encode(String(left ?? ""));
  const b = TEXT_ENCODER.encode(String(right ?? ""));
  let diff = a.length ^ b.length;
  const length = Math.max(a.length, b.length);
  for (let i = 0; i < length; i += 1) diff |= (a[i] || 0) ^ (b[i] || 0);
  return diff === 0;
}

export function parseWebUsers(raw) {
  const users = {};
  for (const part of String(raw || "").split(",")) {
    const entry = part.trim();
    if (!entry) continue;
    const separator = entry.indexOf(":");
    if (separator <= 0) continue;
    const username = entry.slice(0, separator).trim();
    const credential = entry.slice(separator + 1).trim();
    if (username && credential) users[username] = credential;
  }
  return users;
}

function parseIds(raw) {
  return new Set(
    String(raw || "").split(/[\s,]+/).map((part) => Number(part.trim())).filter((value) => Number.isSafeInteger(value))
  );
}

async function hmac(secret, message) {
  const key = await crypto.subtle.importKey(
    "raw",
    TEXT_ENCODER.encode(String(secret)),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"],
  );
  const signature = await crypto.subtle.sign("HMAC", key, TEXT_ENCODER.encode(String(message)));
  return base64Url(signature);
}

async function issueSession(env, username, credential) {
  if (!env.WEB_SESSION_SECRET) return "";
  const payload = `${encodeText(username)}.${Math.floor(Date.now() / 1000) + SESSION_TTL}`;
  const signature = await hmac(env.WEB_SESSION_SECRET, `${payload}.${credential}`);
  return `${payload}.${signature}`;
}

async function verifySession(env, token) {
  if (!token || !env.WEB_SESSION_SECRET) return null;
  const parts = String(token).split(".");
  if (parts.length !== 3) return null;
  const [encoded, expiresRaw, signature] = parts;
  const expires = Number(expiresRaw);
  if (!Number.isFinite(expires) || expires < Math.floor(Date.now() / 1000)) return null;
  let username = "";
  try {
    username = decodeText(encoded);
  } catch {
    return null;
  }
  const users = parseWebUsers(env.WEB_USERS);
  const credential = users[username];
  if (!credential) return null;
  const expected = await hmac(env.WEB_SESSION_SECRET, `${encoded}.${expiresRaw}.${credential}`);
  return constantTimeEqual(signature, expected) ? username : null;
}

function readCookie(request, name) {
  const header = request.headers.get("cookie") || "";
  for (const part of header.split(";")) {
    const separator = part.indexOf("=");
    if (separator < 0) continue;
    if (part.slice(0, separator).trim() === name) return part.slice(separator + 1).trim();
  }
  return "";
}

async function currentWebUser(request, env) {
  return verifySession(env, readCookie(request, COOKIE_NAME));
}

function isAgentAuthorized(request, env) {
  const expected = String(env.CENTER_AGENT_TOKEN || "");
  if (!expected) return false;
  const header = request.headers.get("authorization") || "";
  if (!header.startsWith("Bearer ")) return false;
  return constantTimeEqual(header.slice(7).trim(), expected);
}

function isTelegramSecretValid(request, env) {
  const expected = String(env.TELEGRAM_WEBHOOK_SECRET || "");
  if (!expected) return false;
  const supplied = request.headers.get("x-telegram-bot-api-secret-token") || "";
  return constantTimeEqual(supplied, expected);
}

async function readJson(request, maxBytes = MAX_BODY_BYTES) {
  const declaredLength = Number(request.headers.get("content-length") || 0);
  if (Number.isFinite(declaredLength) && declaredLength > maxBytes) return null;
  let raw = "";
  if (request.body && typeof request.body.getReader === "function") {
    const reader = request.body.getReader();
    const chunks = [];
    let total = 0;
    try {
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        total += value.byteLength;
        if (total > maxBytes) {
          await reader.cancel();
          return null;
        }
        chunks.push(value);
      }
    } finally {
      reader.releaseLock();
    }
    const bytes = new Uint8Array(total);
    let offset = 0;
    for (const chunk of chunks) {
      bytes.set(chunk, offset);
      offset += chunk.byteLength;
    }
    raw = new TextDecoder().decode(bytes);
  } else {
    raw = await request.text();
    if (TEXT_ENCODER.encode(raw).length > maxBytes) return null;
  }
  if (!raw.trim()) return {};
  try {
    const value = JSON.parse(raw);
    return value && typeof value === "object" && !Array.isArray(value) ? value : null;
  } catch {
    return null;
  }
}

function loginClientKey(request, username) {
  const address = request.headers.get("cf-connecting-ip") || "unknown";
  return `${address}:${username}`;
}

function loginThrottle(request, username, success) {
  const key = loginClientKey(request, username);
  const now = Date.now();
  for (const [entryKey, entry] of LOGIN_FAILURES) {
    if (now - entry.updated_at > LOGIN_WINDOW_MS) LOGIN_FAILURES.delete(entryKey);
  }
  const current = LOGIN_FAILURES.get(key);
  if (current && current.locked_until > now) {
    return Math.ceil((current.locked_until - now) / 1000);
  }
  if (success) {
    LOGIN_FAILURES.delete(key);
    return 0;
  }
  const next = current && now - current.updated_at <= LOGIN_WINDOW_MS
    ? { failures: current.failures + 1, updated_at: now, locked_until: current.locked_until }
    : { failures: 1, updated_at: now, locked_until: 0 };
  if (next.failures >= LOGIN_MAX_FAILURES) next.locked_until = now + LOGIN_LOCK_MS;
  LOGIN_FAILURES.set(key, next);
  while (LOGIN_FAILURES.size > 10000) LOGIN_FAILURES.delete(LOGIN_FAILURES.keys().next().value);
  return next.locked_until > now ? Math.ceil((next.locked_until - now) / 1000) : 0;
}

function centerStub(env) {
  return env.HUB_CENTER.get(env.HUB_CENTER.idFromName("main"));
}

async function callCenter(env, path, payload = {}, method = "POST") {
  const init = { method, headers: { "content-type": "application/json" } };
  if (method !== "GET") init.body = JSON.stringify(payload);
  return centerStub(env).fetch(`https://hub-center${path}`, init);
}

async function callCenterJson(env, path, payload = {}) {
  const response = await callCenter(env, path, payload);
  const data = await response.json().catch(() => ({ ok: false, error: "CENTER_BAD_RESPONSE" }));
  return { response, data };
}

async function uploadWebAttachments(env, items) {
  const uploaded = [];
  for (const attachment of items) {
    const { response, data } = await callCenterJson(env, "/internal/upload", { attachment });
    if (!response.ok || !data.ok || !data.attachment) {
      if (uploaded.length) {
        await callCenterJson(env, "/internal/attachment-delete", {
          tokens: uploaded.map((item) => item.token),
        });
      }
      return { ok: false, error: data.error || "ATTACHMENT_UPLOAD_FAILED", message: data.message || "上传附件失败" };
    }
    uploaded.push(data.attachment);
  }
  return { ok: true, attachments: uploaded };
}

async function deleteWebAttachments(env, attachments) {
  const tokens = (Array.isArray(attachments) ? attachments : [])
    .map((item) => String(item?.token || ""))
    .filter(Boolean);
  if (!tokens.length) return;
  await callCenterJson(env, "/internal/attachment-delete", { tokens });
}

function setCookieHeader(value, maxAge, secure) {
  return `${COOKIE_NAME}=${value}; HttpOnly; SameSite=Lax; Path=/; Max-Age=${maxAge}${secure ? "; Secure" : ""}`;
}

async function handleRoot(request, env) {
  const user = await currentWebUser(request, env);
  return html(user ? APP_HTML : LOGIN_HTML);
}

async function handleLogin(request, env, url) {
  const payload = await readJson(request);
  if (!payload) return json({ ok: false, error: "BAD_JSON", message: "请求格式错误" }, 400);
  const username = String(payload.username || "").trim();
  const credential = String(payload["pass" + "word"] || "");
  const users = parseWebUsers(env.WEB_USERS);
  const expected = users[username];
  const blockedFor = loginThrottle(request, username, false);
  if (blockedFor) {
    return json({ ok: false, error: "LOGIN_RATE_LIMITED", message: "登录尝试过多，请稍后重试" }, 429, {
      "retry-after": String(blockedFor),
    });
  }
  if (!username || !credential || !expected || !constantTimeEqual(credential, expected)) {
    return json({ ok: false, error: "INVALID_CREDENTIALS", message: "用户名或密码不正确" }, 401);
  }
  loginThrottle(request, username, true);
  const token = await issueSession(env, username, expected);
  if (!token) return json({ ok: false, error: "WEB_SESSION_SECRET_MISSING", message: "服务尚未配置登录签名密钥" }, 503);
  return json({ ok: true, username }, 200, {
    "set-cookie": setCookieHeader(token, SESSION_TTL, url.protocol === "https:"),
  });
}

function handleLogout(url) {
  return json({ ok: true }, 200, {
    "set-cookie": setCookieHeader("", 0, url.protocol === "https:"),
  });
}

async function handleWebApi(request, env, url) {
  const user = await currentWebUser(request, env);
  if (!user) {
    return json({ ok: false, error: "UNAUTHORIZED", message: "请先登录" }, 401);
  }
  const callWeb = (path, payload = {}) => callCenter(env, path, { ...payload, web_user: user });
  const host = String(url.searchParams.get("host") || "").trim();
  if (url.pathname === "/api/hosts" && request.method === "GET") {
    return callWeb("/internal/hosts");
  }
  if (url.pathname === "/api/status" && request.method === "GET") {
    return callWeb("/internal/status", { host_id: host });
  }
  if (url.pathname === "/api/conversations" && request.method === "GET") {
    return callWeb("/internal/conversations", { host_id: host });
  }
  if (url.pathname === "/api/approvals" && request.method === "GET") {
    return callWeb("/internal/approvals", { host_id: host });
  }
  if (url.pathname === "/api/approvals/decide" && request.method === "POST") {
    const payload = await readJson(request);
    if (!payload) return json({ ok: false, error: "BAD_JSON", message: "请求格式错误" }, 400);
    return callWeb("/internal/approval-decide", {
      id: String(payload.id || "").trim(),
      decision: String(payload.decision || "").trim(),
      host_id: String(payload.host || host || "").trim(),
      by: "web",
    });
  }
  if (url.pathname === "/api/conversations/delete" && request.method === "POST") {
    const payload = await readJson(request);
    if (!payload) return json({ ok: false, error: "BAD_JSON", message: "请求格式错误" }, 400);
    const id = String(payload.id || "").trim();
    if (!id) return json({ ok: false, error: "EMPTY_ID", message: "缺少会话编号" }, 400);
    return callWeb("/internal/delete", {
      conversation_id: id,
      host_id: String(payload.host || host || "").trim(),
      origin: "web",
      source: "web",
    });
  }
  if (url.pathname.startsWith("/api/conversations/") && request.method === "GET") {
    const id = decodeURIComponent(url.pathname.slice("/api/conversations/".length));
    return callWeb("/internal/conversation", { id });
  }
  if (url.pathname === "/api/new" && request.method === "POST") {
    const payload = await readJson(request);
    if (!payload) return json({ ok: false, error: "BAD_JSON", message: "请求格式错误" }, 400);
    return callWeb("/internal/new", {
      host_id: String(payload.host || host || "").trim(),
      source: "web",
    });
  }
  if (url.pathname === "/api/ask" && request.method === "POST") {
    const payload = await readJson(request, MAX_ASK_BODY_BYTES);
    if (!payload) return json({ ok: false, error: "BAD_JSON", message: "请求格式错误" }, 400);
    const text = String(payload.text || "").trim();
    const checked = validateAttachments(payload.attachments);
    if (!checked.ok) return json(checked, 400);
    if (!text && !checked.attachments.length) return json({ ok: false, error: "EMPTY_TEXT", message: "消息不能为空" }, 400);
    if (text.length > MAX_ASK_CHARS) return json({ ok: false, error: "TEXT_TOO_LONG", message: "消息过长" }, 400);
    const uploaded = await uploadWebAttachments(env, checked.attachments);
    if (!uploaded.ok) return json(uploaded, 400);
    try {
      const response = await callWeb("/internal/ask", {
        text,
        attachments: uploaded.attachments,
        source: "web",
        host_id: String(payload.host || host || "").trim(),
      });
      const result = await response.clone().json().catch(() => null);
      if (!response.ok || !result?.ok) await deleteWebAttachments(env, uploaded.attachments);
      return response;
    } catch (error) {
      await deleteWebAttachments(env, uploaded.attachments);
      throw error;
    }
  }
  if (url.pathname === "/api/stop" && request.method === "POST") {
    const payload = await readJson(request);
    if (!payload) return json({ ok: false, error: "BAD_JSON", message: "请求格式错误" }, 400);
    return callWeb("/internal/stop", {
      host_id: String(payload.host || host || "").trim(),
      source: "web",
    });
  }
  if (url.pathname === "/api/settings" && request.method === "POST") {
    const payload = await readJson(request);
    if (!payload) return json({ ok: false, error: "BAD_JSON", message: "请求格式错误" }, 400);
    const centerPayload = {
      host_id: String(payload.host || host || "").trim(),
      source: "web",
    };
    for (const key of ["agent", "brain_model", "workspace", "project"]) {
      if (Object.prototype.hasOwnProperty.call(payload, key)) centerPayload[key] = payload[key];
    }
    return callWeb("/internal/settings", centerPayload);
  }
  if (url.pathname.startsWith("/api/jobs/") && request.method === "GET") {
    const id = decodeURIComponent(url.pathname.slice("/api/jobs/".length));
    return callWeb("/internal/job", { id });
  }
  return json({ ok: false, error: "NOT_FOUND", message: "未找到该路径" }, 404);
}

async function handleAgent(request, env, url) {
  if (!isAgentAuthorized(request, env)) {
    return json({ ok: false, error: "UNAUTHORIZED", message: "本机 agent 认证失败" }, 401);
  }
  if (request.method !== "POST") return json({ ok: false, error: "METHOD_NOT_ALLOWED" }, 405);
  const payload = await readJson(request);
  if (!payload) return json({ ok: false, error: "BAD_JSON", message: "请求格式错误" }, 400);
  const routes = {
    "/agent/poll": "/internal/poll",
    "/agent/result": "/internal/result",
    "/agent/stop": "/internal/stop",
    "/agent/exchange": "/internal/exchange",
    "/agent/import": "/internal/import",
    "/agent/delete": "/internal/delete",
    "/agent/attachment": "/internal/attachment",
    "/agent/upload": "/internal/upload",
  };
  const target = routes[url.pathname];
  if (!target) return json({ ok: false, error: "NOT_FOUND" }, 404);
  return callCenter(env, target, payload);
}

async function sendTelegramMessage(env, chatId, text) {
  const token = String(env.TELEGRAM_BOT_TOKEN || "");
  if (!token || !chatId) return 0;
  const value = String(text || "").trim();
  if (!value) return 0;
  const chunks = [];
  for (let offset = 0; offset < value.length; offset += 3900) chunks.push(value.slice(offset, offset + 3900));
  let firstMessageId = 0;
  for (const chunk of chunks) {
    try {
      const response = await fetch("https://api.telegram.org/bot" + token + "/sendMessage", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ chat_id: chatId, text: chunk, disable_web_page_preview: true }),
      });
      const data = await response.json().catch(() => ({}));
      if (response.ok && data && data.ok && data.result && !firstMessageId) {
        firstMessageId = Number(data.result.message_id || 0) || 0;
      }
    } catch {
      continue;
    }
  }
  return firstMessageId;
}

async function editTelegramMessage(env, chatId, messageId, text) {
  if (!chatId || !messageId) return false;
  const result = await telegramApi(env, "editMessageText", {
    chat_id: chatId,
    message_id: messageId,
    text: String(text || "").slice(0, 3900),
    disable_web_page_preview: true,
  });
  return !!result.ok;
}
function shortenText(value, limit = 800) {
  const text = String(value || "").trim();
  return text.length > limit ? text.slice(0, limit).trim() + "…" : text;
}

function telegramStatusText(status) {
  if (!status || !status.host_id) return "say-pilot hub：还没有可用电脑，请先启动本机 App。";
  const name = status.host_name || status.host_id;
  const state = status.online ? "在线" : "离线";
  const agent = status.agent || "codex";
  const model = status.brain_model || "默认";
  const lines = [
    "say-pilot hub",
    "电脑：" + name + "（" + state + "）",
    "大脑：" + agent,
    "模型：" + model,
    "项目：" + (status.project || "未设置"),
  ];
  if (status.workspace) lines.push("工作区：" + status.workspace);
  return lines.join("\n");
}

function formatHostsMessage(data) {
  const hosts = Array.isArray(data.hosts) ? data.hosts : [];
  if (!hosts.length) return "还没有电脑连接。启动本机 App 后发送 /hosts 刷新。";
  const lines = ["选择电脑：发送 /hosts 序号"];
  hosts.forEach((host, index) => {
    const name = host.host_name || host.host_id || "未命名电脑";
    const state = host.online ? "在线" : "离线";
    const model = host.brain_model || "默认模型";
    lines.push(
      (index + 1) + ". " + name + "（" + state + "） · " + (host.agent || "codex")
        + " · " + model + " · " + (host.project || "未设置项目"),
    );
  });
  const current = data.host || null;
  lines.push("");
  lines.push(current ? "当前：" + (current.host_name || current.host_id) : "当前：未选择");
  return lines.join("\n");
}

function formatHistoryMessage(data, limit = 30) {
  const host = data.host || {};
  const conversation = data.conversation || null;
  const lines = [
    "say-pilot hub 历史",
    "电脑：" + (host.host_name || host.host_id || "未知"),
    conversation
      ? "会话：" + (conversation.title || "新对话") + "（" + conversation.id + "）"
      : "会话：当前还没有对话",
  ];
  const messages = Array.isArray(data.messages) ? data.messages.slice(-limit) : [];
  if (!messages.length) {
    lines.push("", "当前会话还没有消息。");
    return lines.join("\n");
  }
  lines.push("");
  messages.forEach((message) => {
    const label = SOURCE_LABELS[message.source] || message.source || "未知";
    const role = message.role === "user" ? "你" : message.role === "error" ? "错误" : "大脑";
    lines.push("[" + label + "] " + role + "：" + shortenText(message.text || ""));
  });
  if (conversation) lines.push("", "删除会话：/delete " + conversation.id);
  return lines.join("\n");
}

async function handleTelegramWebhook(request, env) {
  if (!env.TELEGRAM_WEBHOOK_SECRET || !env.TELEGRAM_BOT_TOKEN) {
    return json({ ok: false, error: "TELEGRAM_NOT_CONFIGURED" }, 503);
  }
  if (!isTelegramSecretValid(request, env)) {
    return json({ ok: false, error: "UNAUTHORIZED" }, 401);
  }
  const update = await readJson(request);
  if (!update) return json({ ok: false, error: "BAD_JSON" }, 400);
  const callback = update.callback_query;
  if (callback && typeof callback === "object") {
    const callbackFrom = callback.from;
    if (!callbackFrom || !parseIds(env.ALLOWED_TELEGRAM_USER_IDS).has(Number(callbackFrom.id))) {
      return json({ ok: true });
    }
    const data = String(callback.data || "").trim();
    const match = data.match(/^apv:([A-Za-z0-9_-]{1,48}):(accept|decline)$/);
    const callbackId = String(callback.id || "");
    if (!match) {
      if (callbackId) {
        await telegramApi(env, "answerCallbackQuery", { callback_query_id: callbackId, text: "无效的审批操作" });
      }
      return json({ ok: true });
    }
    const approvalId = match[1];
    const decision = match[2];
    const { data: result } = await callCenterJson(env, "/internal/approval-decide", {
      id: approvalId,
      decision,
      telegram_user_id: Number(callbackFrom.id),
      by: "telegram",
    });
    const ok = !!result.ok;
    const label = decision === "accept" ? "已允许" : "已拒绝";
    let toast = ok ? label : String(result.message || "审批不存在或已结束");
    if (ok && result.duplicate) {
      toast = "已由 " + (result.by || "其他入口") + " 处理：" + (result.decision === "accept" ? "已允许" : "已拒绝");
    }
    if (callbackId) {
      await telegramApi(env, "answerCallbackQuery", {
        callback_query_id: callbackId,
        text: toast.slice(0, 200),
      });
    }
    const callbackMessage = callback.message;
    if (callbackMessage && callbackMessage.chat && callbackMessage.message_id) {
      const original = String(callbackMessage.text || "").trim();
      const suffix = ok ? label : toast;
      await telegramApi(env, "editMessageText", {
        chat_id: callbackMessage.chat.id,
        message_id: callbackMessage.message_id,
        text: (original + "\n\n" + suffix).trim().slice(0, 3900),
        reply_markup: { inline_keyboard: [] },
      });
    }
    return json({ ok: true });
  }
  const message = update.message;
  if (!message || !message.chat || !message.from || message.chat.type !== "private") {
    return json({ ok: true });
  }
  if (!parseIds(env.ALLOWED_TELEGRAM_USER_IDS).has(Number(message.from.id))) {
    return json({ ok: true });
  }
  const text = String(message.text || "").trim();
  if (!text) return json({ ok: true });
  const chatId = Number(message.chat.id);
  const userId = Number(message.from.id);
  const messageId = Number(message.message_id || 0);
  if (text === "/start" || text.startsWith("/start ") || text === "/help") {
    await sendTelegramMessage(
      env,
      chatId,
      "直接发消息即可交给所选电脑的大脑处理。\n"
        + "/hosts 查看或选择电脑\n"
        + "/history 查看当前会话历史\n"
        + "/delete <会话ID> 删除会话\n"
        + "/status 查看当前配置\n"
        + "/stop 停止当前大脑轮次\n"
        + "/new 开启新对话\n"
        + "/agent [codex|claude] 切换大脑\n"
        + "/model [模型名|default] 切换模型\n"
        + "/workspace [路径] 设置工作区\n"
        + "/project [项目] 设置项目\n"
        + "/settings 查看全部设置",
    );
    return json({ ok: true });
  }
  const hostsMatch = text.match(/^\/hosts(?:@\w+)?(?:\s+([\s\S]+))?$/);
  if (hostsMatch) {
    const { data: state } = await callCenterJson(env, "/internal/telegram/state", { user_id: userId });
    const argument = String(hostsMatch[1] || "").trim();
    if (!argument) {
      await sendTelegramMessage(env, chatId, formatHostsMessage(state));
      return json({ ok: true });
    }
    const index = Number(argument);
    const hosts = Array.isArray(state.hosts) ? state.hosts : [];
    if (!Number.isInteger(index) || index < 1 || index > hosts.length) {
      await sendTelegramMessage(env, chatId, "电脑序号无效。发送 /hosts 查看列表。");
      return json({ ok: true });
    }
    const { data: selected } = await callCenterJson(env, "/internal/telegram/select-host", {
      user_id: userId,
      host_id: hosts[index - 1].host_id || hosts[index - 1].id,
    });
    if (!selected.ok) {
      await sendTelegramMessage(env, chatId, selected.message || "选择电脑失败。");
    } else {
      const host = selected.host || hosts[index - 1];
      await sendTelegramMessage(env, chatId, "已选择电脑：" + (host.host_name || host.host_id) + "。");
    }
    return json({ ok: true });
  }
  if (/^\/history(?:@\w+)?$/.test(text)) {
    const { data } = await callCenterJson(env, "/internal/history", { telegram_user_id: userId });
    await sendTelegramMessage(
      env,
      chatId,
      data.ok ? formatHistoryMessage(data) : data.message || "暂时无法读取历史会话。",
    );
    return json({ ok: true });
  }
  const deleteMatch = text.match(/^\/delete(?:@\w+)?(?:\s+([\s\S]+))?$/);
  if (deleteMatch) {
    const id = String(deleteMatch[1] || "").trim().split(/\s+/)[0] || "";
    if (!id) {
      await sendTelegramMessage(env, chatId, "用法：/delete <会话ID>，会话 ID 可在 /history 中查看。");
      return json({ ok: true });
    }
    const { data } = await callCenterJson(env, "/internal/delete", {
      conversation_id: id,
      telegram_user_id: userId,
      origin: "telegram",
      source: "telegram",
      telegram: { chat_id: chatId, message_id: messageId },
    });
    if (!data.ok) {
      await sendTelegramMessage(env, chatId, data.message || "删除会话失败。");
    } else if (data.job_id) {
      await sendTelegramMessage(env, chatId, "已从云端删除会话，正在等待电脑同步删除。");
    } else {
      await sendTelegramMessage(env, chatId, "会话已删除。");
    }
    return json({ ok: true });
  }
  if (text === "/new") {
    const { data } = await callCenterJson(env, "/internal/new", {
      source: "telegram",
      telegram_user_id: userId,
    });
    await sendTelegramMessage(env, chatId, data.ok ? "已开启新对话。" : data.message || "开启新对话失败。");
    return json({ ok: true });
  }
  if (text === "/status") {
    const { data } = await callCenterJson(env, "/internal/status", { telegram_user_id: userId });
    await sendTelegramMessage(env, chatId, telegramStatusText(data));
    return json({ ok: true });
  }
  if (text === "/stop") {
    const placeholderId = await sendTelegramMessage(env, chatId, "⏳ 正在停止当前大脑轮次…");
    const { data } = await callCenterJson(env, "/internal/stop", {
      source: "telegram",
      telegram_user_id: userId,
      telegram: { chat_id: chatId, message_id: placeholderId || 0 },
    });
    if (!data.ok) {
      const failure = data.message || "停止大脑失败。";
      if (!(await editTelegramMessage(env, chatId, placeholderId, failure))) {
        await sendTelegramMessage(env, chatId, failure);
      }
    }
    return json({ ok: true });
  }
  const settingsMatch = text.match(/^\/(agent|model|workspace|project|settings)(?:@\w+)?(?:\s+([\s\S]*))?$/);
  if (settingsMatch) {
    const command = settingsMatch[1];
    const argument = String(settingsMatch[2] || "").trim();
    const { data: status } = await callCenterJson(env, "/internal/status", { telegram_user_id: userId });
    if (!status.host_id) {
      await sendTelegramMessage(env, chatId, telegramStatusText(status));
      return json({ ok: true });
    }
    if (!argument) {
      const usage = "\n\n/agent codex|claude\n/model 模型名或 default\n/workspace /绝对/路径\n/project 项目名或路径";
      const value = command === "agent"
        ? "\n当前大脑：" + (status.agent || "codex")
        : command === "model"
          ? "\n当前模型：" + (status.brain_model || "默认")
          : command === "workspace"
            ? "\n当前工作区：" + (status.workspace || "未设置")
            : command === "project"
              ? "\n当前项目：" + (status.project || "未设置")
              : "";
      await sendTelegramMessage(
        env,
        chatId,
        command === "settings" ? telegramStatusText(status) + usage : telegramStatusText(status) + value + usage,
      );
      return json({ ok: true });
    }
    if (command === "settings") {
      await sendTelegramMessage(env, chatId, telegramStatusText(status) + "\n\n请使用 /agent、/model、/workspace 或 /project 修改设置。");
      return json({ ok: true });
    }
    const settingsPayload = {
      telegram_user_id: userId,
      source: "telegram",
      telegram: { chat_id: chatId, message_id: messageId },
    };
    if (command === "agent") {
      const value = argument.toLowerCase();
      if (!["codex", "claude"].includes(value)) {
        await sendTelegramMessage(env, chatId, "agent 只能是 codex 或 claude。");
        return json({ ok: true });
      }
      settingsPayload.agent = value;
    } else if (command === "model") {
      settingsPayload.brain_model = ["default", "默认", "clear", "清除"].includes(argument.toLowerCase())
        ? ""
        : argument;
    } else {
      settingsPayload[command] = argument;
    }
    const { data } = await callCenterJson(env, "/internal/settings", settingsPayload);
    await sendTelegramMessage(
      env,
      chatId,
      data.ok ? "已提交设置变更，等待所选电脑确认。" : data.message || "提交设置失败。",
    );
    return json({ ok: true });
  }
  const placeholderId = await sendTelegramMessage(env, chatId, "⏳ 大脑思考中…");
  const { data } = await callCenterJson(env, "/internal/ask", {
    text,
    source: "telegram",
    telegram_user_id: userId,
    telegram: { chat_id: chatId, message_id: placeholderId || 0 },
    update_id: Number(update.update_id || 0),
  });
  if (!data.ok) {
    const prefix = data.error === "NO_HOST_SELECTED" ? "" : "处理失败：";
    const failure = prefix + (data.message || data.error || "未知错误");
    if (!(await editTelegramMessage(env, chatId, placeholderId, failure))) {
      await sendTelegramMessage(env, chatId, failure);
    }
  } else if (data.online === false) {
    const name = data.host_name || data.host_id || "所选电脑";
    const queued = name + " 当前未连接，消息已排队；上线后会自动处理并回复。";
    if (!(await editTelegramMessage(env, chatId, placeholderId, queued))) {
      await sendTelegramMessage(env, chatId, queued);
    }
  }
  return json({ ok: true });
}

async function telegramApi(env, method, payload) {
  const token = String(env.TELEGRAM_BOT_TOKEN || "");
  if (!token) return { ok: false, description: "TELEGRAM_BOT_TOKEN 未配置" };
  const response = await fetch(`https://api.telegram.org/bot${token}/${method}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
  return response.json().catch(() => ({ ok: false, description: `Telegram HTTP ${response.status}` }));
}

async function handleTelegramAdmin(request, env, url, method) {
  if (!isAgentAuthorized(request, env)) return json({ ok: false, error: "UNAUTHORIZED" }, 401);
  if (method === "set") {
    if (!env.TELEGRAM_WEBHOOK_SECRET) {
      return json({ ok: false, error: "TELEGRAM_WEBHOOK_SECRET_MISSING" }, 503);
    }
    const result = await telegramApi(env, "setWebhook", {
      url: `${url.origin}/telegram/webhook`,
      secret_token: env.TELEGRAM_WEBHOOK_SECRET,
      allowed_updates: ["message", "callback_query"],
    });
    return json(result, result.ok ? 200 : 502);
  }
  const result = await telegramApi(env, "deleteWebhook", { drop_pending_updates: false });
  return json(result, result.ok ? 200 : 502);
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    try {
      if (url.pathname === "/") return handleRoot(request, env);
      if (url.pathname === "/api/login" && request.method === "POST") return handleLogin(request, env, url);
      if (url.pathname === "/api/logout" && request.method === "POST") return handleLogout(url);
      if (url.pathname.startsWith("/api/")) return handleWebApi(request, env, url);
      if (url.pathname.startsWith("/agent/")) return handleAgent(request, env, url);
      if (url.pathname === "/telegram/webhook" && request.method === "POST") return handleTelegramWebhook(request, env);
      if (url.pathname === "/admin/telegram/set-webhook" && request.method === "POST") {
        return handleTelegramAdmin(request, env, url, "set");
      }
      if (url.pathname === "/admin/telegram/delete-webhook" && request.method === "POST") {
        return handleTelegramAdmin(request, env, url, "delete");
      }
      return json({ ok: false, error: "NOT_FOUND", message: "未找到该路径" }, 404);
    } catch (error) {
      console.error("say-pilot worker request failed", error);
      return json({ ok: false, error: "INTERNAL_ERROR", message: "服务暂时不可用，请稍后重试" }, 500);
    }
  },
};
