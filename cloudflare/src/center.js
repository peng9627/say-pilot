const MAX_CONVERSATIONS = 200;
const MAX_MESSAGES = 1000;
const MAX_MESSAGE_CHARS = 200000;
const MESSAGE_CHUNK_CHARS = 20000;
const JOB_TEXT_CHUNK_CHARS = 20000;
const MAX_JOBS = 200;
const MAX_TELEGRAM_UPDATES = 200;
const MAX_EXCHANGE_IDS = 500;
const MAX_HOSTS = 50;
const MAX_DELETED_IDS = 500;
const MAX_HISTORY_MESSAGES = 30;
const UPLOAD_TTL_SECONDS = 60 * 60;
const MAX_UPLOAD_RECORDS = 500;
import { publicMetadata, validateAttachments } from "./attachments.js";
const ONLINE_WINDOW_SECONDS = 45;
const MAX_ACTIVITY_ITEMS = 60;
const SOURCES = new Set(["desktop", "web", "telegram", "cli"]);
const SOURCE_LABELS = Object.freeze({
  desktop: "本地语音",
  web: "网页",
  telegram: "Telegram",
  cli: "命令行",
});

function nowSeconds() {
  return Math.floor(Date.now() / 1000);
}

function newId(prefix) {
  return `${prefix}${crypto.randomUUID().replace(/-/g, "").slice(0, 12)}`;
}

function validId(value) {
  return /^[A-Za-z0-9_-]{1,48}$/.test(String(value || ""));
}

function normalizeSource(value) {
  const source = String(value || "").trim().toLowerCase();
  return SOURCES.has(source) ? source : "desktop";
}

function titleFrom(text) {
  const value = String(text || "").replace(/\s+/g, " ").trim();
  return value ? (value.length > 40 ? `${value.slice(0, 40).trim()}…` : value) : "新对话";
}

function clampText(value, limit = MAX_MESSAGE_CHARS) {
  return String(value || "").trim().slice(0, limit);
}

function parseApprovals(source) {
  const list = Array.isArray(source) ? source : [];
  const out = [];
  for (const item of list) {
    if (!item || typeof item !== "object") continue;
    const id = String(item.id || "");
    if (!/^apv[A-Za-z0-9_-]{4,44}$/.test(id)) continue;
    out.push({
      id,
      kind: String(item.kind || "unknown").slice(0, 40),
      title: String(item.title || "需要审批").slice(0, 120),
      summary: String(item.summary || "").slice(0, 600),
      reason: String(item.reason || "").slice(0, 600),
      source: String(item.source || "brain").slice(0, 20),
      agent: String(item.agent || "codex").slice(0, 20),
      project: String(item.project || "").slice(0, 200),
      task_id: String(item.task_id || "").slice(0, 48),
      task_name: String(item.task_name || "").slice(0, 120),
      created_at: Number(item.created_at || 0),
      expires_at: Number(item.expires_at || 0),
      decision: "",
      decided_by: "",
      decided_at: 0,
      delivered: false,
      notified: false,
    });
    if (out.length >= 20) break;
  }
  return out;
}

function hostFromStatus(agent) {
  const source = agent && typeof agent === "object" ? agent : {};
  const rawId = String(source.host_id || "").trim().replace(/[^A-Za-z0-9_-]/g, "-").replace(/^-+|-+$/g, "");
  const id = rawId.slice(0, 48) || "default";
  const name = String(source.host_name || "").trim().slice(0, 80) || id;
  const projects = Array.isArray(source.projects)
    ? source.projects.slice(0, 80).map((value) => String(value || "").trim().slice(0, 120)).filter(Boolean)
    : [];
  return {
    id,
    name,
    agent: String(source.agent || "codex").slice(0, 20),
    brain_model: String(source.brain_model || "").slice(0, 120),
    project: String(source.project || "").slice(0, 200),
    project_path: String(source.project_path || "").slice(0, 500),
    workspace: String(source.workspace || "").slice(0, 500),
    projects,
    busy: !!source.busy,
    conversation_id: String(source.conversation_id || "").slice(0, 48),
    held_job_ids: Array.isArray(source.held_job_ids)
      ? source.held_job_ids.slice(0, 100).map((value) => String(value || "")).filter((value) => validId(value))
      : [],
    approvals: parseApprovals(source.approvals),
    last_seen: nowSeconds(),
  };
}

function exchangeBroadcastText(meta, hostId, source, userText, answer, error) {
  const host = (meta.hosts || []).find((item) => item.id === hostId);
  const hostName = (host && host.name) || hostId || "本机";
  const label = SOURCE_LABELS[source] || source || "未知来源";
  const lines = [`[${hostName} · ${label}]`];
  const question = clampText(userText);
  if (question) lines.push(`你：${question}`);
  const reply = clampText(answer);
  const failure = clampText(error);
  if (reply) lines.push(`大脑：${reply}`);
  else if (failure) lines.push(`错误：${failure}`);
  return lines.join("\n");
}

function json(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" },
  });
}

function defaultMeta() {
  return {
    version: 2,
    hosts: [],
    active_by_host: {},
    conversations: [],
    jobs: [],
    telegram_updates: [],
    exchange_ids: [],
    telegram_hosts: {},
    deleted_ids: [],
  };
}

function convKey(id) {
  return `conv:${id}`;
}

function msgKey(id, seq) {
  return `msg:${id}:${String(seq).padStart(8, "0")}`;
}

function msgPartKey(id, seq, index) {
  return `msgpart:${id}:${String(seq).padStart(8, "0")}:${String(index).padStart(4, "0")}`;
}

function uploadKey(token) {
  return `upload:${token}`;
}

function clampActivityDetail(value, depth = 0) {
  if (value === null || typeof value === "boolean") return value;
  if (typeof value === "number") return value;
  if (typeof value === "string") return value.slice(0, 1500);
  if (depth >= 3) return "…";
  if (Array.isArray(value)) return value.slice(0, 20).map((item) => clampActivityDetail(item, depth + 1));
  if (value && typeof value === "object") {
    return Object.fromEntries(Object.entries(value).slice(0, 20).map(([key, item]) => [String(key).slice(0, 60), clampActivityDetail(item, depth + 1)]));
  }
  return String(value || "").slice(0, 200);
}

function cleanActivities(value) {
  if (!Array.isArray(value)) return [];
  return value.slice(-MAX_ACTIVITY_ITEMS).map((item, index) => ({
    activity_id: String(item?.activity_id || item?.id || `activity-${index + 1}`).slice(0, 80),
    kind: String(item?.kind || "tool").slice(0, 24),
    title: String(item?.title || "处理中").slice(0, 120),
    summary: String(item?.summary || "").slice(0, 800),
    status: ["running", "completed", "failed"].includes(String(item?.status || "")) ? String(item.status) : "running",
    detail: clampActivityDetail(item?.detail || {}),
    at: Number(item?.at || nowSeconds()),
  }));
}

function jobKey(id) {
  return `job:${id}`;
}

function jobPartKey(id, field, index) {
  return `jobpart:${id}:${field}:${String(index).padStart(4, "0")}`;
}

export class HubCenterDurableObject {
  constructor(state, env) {
    this.state = state;
    this.env = env;
    this.storage = state.storage;
    this.storageMutex = Promise.resolve();
    this.lastUploadPruneAt = 0;
  }

  async fetch(request) {
    const url = new URL(request.url);
    const path = url.pathname;
    let body = {};
    if (request.method !== "GET") {
      body = await request.json().catch(() => ({}));
      if (!body || typeof body !== "object" || Array.isArray(body)) body = {};
    }
    if (path === "/internal/status") return json(await this.status(body));
    if (path === "/internal/hosts") return json(await this.hosts(body));
    if (path === "/internal/conversations") return json(await this.conversations(body));
    if (path === "/internal/conversation") return json(await this.conversation(body));
    if (path === "/internal/new") return json(await this.newConversation(body));
    if (path === "/internal/ask") return json(await this.ask(body));
    if (path === "/internal/stop") return json(await this.stop(body));
    if (path === "/internal/job") return json(await this.job(body));
    if (path === "/internal/poll") return json(await this.poll(body));
    if (path === "/internal/result") return json(await this.result(body));
    if (path === "/internal/exchange") return json(await this.exchange(body));
    if (path === "/internal/upload") return json(await this.upload(body));
    if (path === "/internal/attachment") return json(await this.attachment(body));
    if (path === "/internal/attachment-delete") return json(await this.deleteUpload(body));
    if (path === "/internal/import") return json(await this.importConversations(body));
    if (path === "/internal/delete") return json(await this.deleteConversation(body));
    if (path === "/internal/settings") return json(await this.settings(body));
    if (path === "/internal/history") return json(await this.history(body));
    if (path === "/internal/telegram/state") return json(await this.telegramState(body));
    if (path === "/internal/telegram/select-host") return json(await this.selectTelegramHost(body));
    if (path === "/internal/approvals") return json(await this.approvals(body));
    if (path === "/internal/approval-decide") return json(await this.approvalDecide(body));
    return json({ ok: false, error: "NOT_FOUND" }, 404);
  }

  async _readMeta() {
    const stored = await this.storage.get("meta");
    if (!stored || typeof stored !== "object") return defaultMeta();
    const meta = {
      ...defaultMeta(),
      ...stored,
      conversations: Array.isArray(stored.conversations) ? stored.conversations : [],
      jobs: Array.isArray(stored.jobs) ? stored.jobs : [],
      telegram_updates: Array.isArray(stored.telegram_updates) ? stored.telegram_updates : [],
      exchange_ids: Array.isArray(stored.exchange_ids) ? stored.exchange_ids : [],
      hosts: Array.isArray(stored.hosts) ? stored.hosts : [],
      active_by_host:
        stored.active_by_host && typeof stored.active_by_host === "object" && !Array.isArray(stored.active_by_host)
          ? stored.active_by_host
          : {},
      telegram_hosts:
        stored.telegram_hosts && typeof stored.telegram_hosts === "object" && !Array.isArray(stored.telegram_hosts)
          ? stored.telegram_hosts
          : {},
      deleted_ids: Array.isArray(stored.deleted_ids) ? stored.deleted_ids : [],
    };
    meta.legacy =
      !Array.isArray(stored.hosts) &&
      !!(stored.agent || stored.active_id || (Array.isArray(stored.conversations) && stored.conversations.length));
    return meta;
  }

  async _mutate(mutator) {
    const run = this.storageMutex.then(async () => {
      const meta = await this._readMeta();
      const result = await mutator(meta);
      await this.storage.put("meta", meta);
      return result;
    });
    this.storageMutex = run.catch(() => {});
    return run;
  }

  _normalizeHostId(value) {
    const raw = String(value || "").trim().replace(/[^A-Za-z0-9_-]/g, "-").replace(/^-+|-+$/g, "");
    return raw.slice(0, 48);
  }

  _hostOnline(host) {
    const lastSeen = Number(host?.last_seen || 0);
    return lastSeen > 0 && nowSeconds() - lastSeen <= ONLINE_WINDOW_SECONDS;
  }

  _hostView(host) {
    if (!host || typeof host !== "object") return null;
    return {
      id: host.id,
      host_id: host.id,
      name: host.name || host.id,
      host_name: host.name || host.id,
      online: this._hostOnline(host),
      agent: host.agent || "codex",
      brain_model: host.brain_model || "",
      project: host.project || "",
      project_path: host.project_path || "",
      workspace: host.workspace || "",
      projects: Array.isArray(host.projects) ? [...host.projects] : [],
      busy: !!host.busy,
      conversation_id: host.conversation_id || "",
      approvals: Array.isArray(host.approvals)
        ? host.approvals.filter((item) => item && !item.decision).map((item) => this._approvalView(item))
        : [],
      last_seen: Number(host.last_seen || 0),
    };
  }

  _approvalView(item) {
    return {
      id: item.id,
      kind: item.kind,
      title: item.title,
      summary: item.summary,
      reason: item.reason,
      source: item.source,
      agent: item.agent,
      project: item.project,
      task_id: item.task_id,
      task_name: item.task_name,
      created_at: Number(item.created_at || 0),
      expires_at: Number(item.expires_at || 0),
    };
  }

  _hosts(meta) {
    return [...(meta.hosts || [])].sort(
      (a, b) =>
        Number(this._hostOnline(b)) - Number(this._hostOnline(a)) ||
        Number(b.last_seen || 0) - Number(a.last_seen || 0),
    );
  }

  _findHost(meta, id) {
    return (meta.hosts || []).find((host) => host && host.id === id) || null;
  }

  _normalizeWebOwner(value) {
    return String(value || "").trim().slice(0, 120);
  }

  _hostWebOwners(host) {
    if (!host || typeof host !== "object") return [];
    const raw = Array.isArray(host.web_users)
      ? host.web_users
      : (host.web_owner ? [host.web_owner] : []);
    return [...new Set(raw.map((value) => this._normalizeWebOwner(value)).filter(Boolean))];
  }

  _hostAllowed(host, owner) {
    const webOwner = this._normalizeWebOwner(owner);
    return !webOwner || this._hostWebOwners(host).length === 0 || this._hostWebOwners(host).includes(webOwner);
  }

  _claimHost(meta, hostId, owner) {
    const webOwner = this._normalizeWebOwner(owner);
    if (!webOwner) return true;
    const host = this._findHost(meta, hostId);
    if (!host || !this._hostAllowed(host, webOwner)) return false;
    const owners = this._hostWebOwners(host);
    if (!owners.includes(webOwner)) host.web_users = [...owners, webOwner];
    return true;
  }

  _resolveHostId(meta, body = {}) {
    const owner = this._normalizeWebOwner(body.web_user);
    const explicit = this._normalizeHostId(body.host_id || body.host || "");
    if (explicit) {
      const host = this._findHost(meta, explicit);
      return host && this._hostAllowed(host, owner) ? explicit : "";
    }
    const telegramUser = String(body.telegram_user_id || body.user_id || "").trim();
    if (telegramUser) {
      const selected = this._normalizeHostId(meta.telegram_hosts?.[telegramUser] || "");
      const selectedHost = selected ? this._findHost(meta, selected) : null;
      if (selectedHost && this._hostAllowed(selectedHost, owner)) {
        return selected;
      }
      const online = this._hosts(meta).filter((host) => this._hostOnline(host) && this._hostAllowed(host, owner));
      if (online.length === 1) return online[0].id;
      const available = this._hosts(meta).filter((host) => this._hostAllowed(host, owner));
      if (available.length === 1) return available[0].id;
      return "";
    }
    return this._hosts(meta).find((host) => this._hostAllowed(host, owner))?.id || "";
  }

  _noHostMessage(meta) {
    return (meta.hosts || []).length
      ? "还没有选择电脑，请先发送 /hosts 选择。"
      : "没有可用电脑，请先启动本机 App，再发送 /hosts 查看。";
  }

  _pruneHosts(meta) {
    if (!Array.isArray(meta.hosts) || meta.hosts.length <= MAX_HOSTS) return;
    const keep = new Set([
      ...Object.keys(meta.active_by_host || {}),
      ...Object.values(meta.telegram_hosts || {}).map((value) => String(value || "")),
    ]);
    const ordered = [...meta.hosts].sort((a, b) => Number(b.last_seen || 0) - Number(a.last_seen || 0));
    const kept = [];
    for (const host of ordered) {
      if (kept.length < MAX_HOSTS || keep.has(host.id)) kept.push(host);
    }
    meta.hosts = kept;
    for (const userId of Object.keys(meta.telegram_hosts || {})) {
      if (!this._findHost(meta, meta.telegram_hosts[userId])) delete meta.telegram_hosts[userId];
    }
  }

  _pruneMeta(meta) {
    if (meta.conversations.length > MAX_CONVERSATIONS) {
      const keep = new Set(Object.values(meta.active_by_host || {}));
      const sorted = [...meta.conversations].sort((a, b) => Number(b.updated_at || 0) - Number(a.updated_at || 0));
      const kept = [];
      for (const item of sorted) {
        if (kept.length < MAX_CONVERSATIONS || keep.has(item.id)) kept.push(item);
      }
      meta.conversations = kept;
    }
    if (meta.jobs.length > MAX_JOBS) meta.jobs = meta.jobs.slice(-MAX_JOBS);
    if (meta.telegram_updates.length > MAX_TELEGRAM_UPDATES) {
      meta.telegram_updates = meta.telegram_updates.slice(-MAX_TELEGRAM_UPDATES);
    }
    if (meta.exchange_ids.length > MAX_EXCHANGE_IDS) {
      meta.exchange_ids = meta.exchange_ids.slice(-MAX_EXCHANGE_IDS);
    }
    if (meta.deleted_ids.length > MAX_DELETED_IDS) {
      meta.deleted_ids = meta.deleted_ids.slice(-MAX_DELETED_IDS);
    }
    this._pruneHosts(meta);
  }

  async _getConversationRecord(id) {
    if (!validId(id)) return null;
    const record = await this.storage.get(convKey(id));
    if (!record || typeof record !== "object") return null;
    const listed = await this.storage.list({
      prefix: "msg:" + id + ":",
      limit: MAX_MESSAGES,
      reverse: true,
    });
    const messages = [];
    for (const value of [...listed.values()].sort((a, b) => Number(a.seq || 0) - Number(b.seq || 0))) {
      const record = { ...value };
      if (Number(record.chunks || 0) > 0) {
        const parts = await this.storage.list({ prefix: `msgpart:${id}:${String(record.seq).padStart(8, "0")}:`, limit: 20 });
        record.text = [...parts.values()].sort((a, b) => Number(a.index || 0) - Number(b.index || 0)).map((part) => String(part.text || "")).join("");
        delete record.chunks;
      }
      messages.push(record);
    }
    return { ...record, messages };
  }

  async _putMessage(id, message) {
    const record = { ...message };
    const text = String(record.text || "").slice(0, MAX_MESSAGE_CHARS);
    const chunks = [];
    for (let offset = 0; offset < text.length; offset += MESSAGE_CHUNK_CHARS) {
      chunks.push(text.slice(offset, offset + MESSAGE_CHUNK_CHARS));
    }
    record.text = chunks.length > 1 ? "" : text;
    if (chunks.length > 1) record.chunks = chunks.length;
    await this.storage.put(msgKey(id, record.seq), record);
    if (chunks.length > 1) {
      for (let index = 0; index < chunks.length; index += 1) {
        await this.storage.put(msgPartKey(id, record.seq, index), { index, text: chunks[index] });
      }
    }
  }

  async _deleteUpload(token) {
    const listed = await this.storage.list({ prefix: `${uploadKey(token)}:` });
    const keys = [uploadKey(token), ...listed.keys()];
    if (keys.length) await this.storage.delete(keys);
  }

  async _pruneUploads(force = false) {
    const now = nowSeconds();
    if (!force && now - this.lastUploadPruneAt < 60) return;
    this.lastUploadPruneAt = now;
    const listed = await this.storage.list({ prefix: "upload:", limit: MAX_UPLOAD_RECORDS * 20 });
    const records = [];
    for (const [key, value] of listed.entries()) {
      if (!/^upload:u[A-Za-z0-9_-]{8,48}$/.test(key) || !value || typeof value !== "object") continue;
      records.push({ token: String(value.token || key.slice("upload:".length)), created_at: Number(value.created_at || 0) });
    }
    const stale = records.filter((item) => item.created_at <= 0 || now - item.created_at > UPLOAD_TTL_SECONDS);
    const keep = records
      .filter((item) => !stale.includes(item))
      .sort((left, right) => right.created_at - left.created_at);
    stale.push(...keep.slice(MAX_UPLOAD_RECORDS));
    for (const item of stale) await this._deleteUpload(item.token);
  }

  async upload(body = {}) {
    await this._pruneUploads();
    const raw = body.attachment && typeof body.attachment === "object" ? body.attachment : body;
    const checked = validateAttachments([raw]);
    if (!checked.ok) return checked;
    const item = checked.attachments[0];
    const token = newId("u");
    const data = String(item.data || "");
    const chunkSize = 60000;
    const chunks = [];
    for (let offset = 0; offset < data.length; offset += chunkSize) chunks.push(data.slice(offset, offset + chunkSize));
    await this.storage.put(uploadKey(token), {
      token,
      name: item.name,
      mime: item.mime,
      size: item.size,
      kind: item.kind,
      chunks: chunks.length,
      created_at: nowSeconds(),
    });
    for (let index = 0; index < chunks.length; index += 1) {
      await this.storage.put(`upload:${token}:${index}`, chunks[index]);
    }
    return { ok: true, attachment: { id: token, token, name: item.name, mime: item.mime, size: item.size, kind: item.kind } };
  }

  async attachment(body = {}) {
    await this._pruneUploads();
    const token = String(body.token || "");
    if (!/^u[A-Za-z0-9_-]{8,48}$/.test(token)) return { ok: false, error: "NOT_FOUND", message: "没有找到这个附件" };
    const meta = await this.storage.get(uploadKey(token));
    if (!meta || typeof meta !== "object") return { ok: false, error: "NOT_FOUND", message: "没有找到这个附件" };
    const parts = [];
    for (let index = 0; index < Number(meta.chunks || 0); index += 1) {
      parts.push(String(await this.storage.get(`upload:${token}:${index}`) || ""));
    }
    return { ok: true, attachment: { ...meta, data: parts.join("") } };
  }

  async deleteUpload(body = {}) {
    const tokens = Array.isArray(body.tokens) ? body.tokens : [body.token];
    for (const raw of tokens.slice(0, 10)) {
      const token = String(raw || "");
      if (/^u[A-Za-z0-9_-]{8,48}$/.test(token)) await this._deleteUpload(token);
    }
    return { ok: true };
  }

  _rememberHostIdentity(meta, hostId, hostName) {
    const id = this._normalizeHostId(hostId);
    if (!id) return "";
    const cleanName = String(hostName || "").trim().slice(0, 80);
    let host = this._findHost(meta, id);
    if (!host) {
      host = {
        id,
        name: cleanName || id,
        agent: "codex",
        brain_model: "",
        project: "",
        project_path: "",
        workspace: "",
        projects: [],
        busy: false,
        conversation_id: "",
        last_seen: 0,
      };
      meta.hosts.push(host);
    } else if (cleanName) {
      host.name = cleanName;
    }
    this._pruneHosts(meta);
    return id;
  }

  _upsertHost(meta, incoming) {
    if (!incoming || !incoming.id) return;
    const index = meta.hosts.findIndex((host) => host && host.id === incoming.id);
    if (index >= 0) {
      const existing = meta.hosts[index];
      const merged = { ...existing, ...incoming };
      if ((!incoming.name || incoming.name === incoming.id) && existing.name && existing.name !== existing.id) {
        merged.name = existing.name;
      }
      meta.hosts[index] = merged;
    } else {
      meta.hosts.push(incoming);
    }
    this._pruneHosts(meta);
  }

  async _assignHostToUnowned(meta, hostId) {
    if (!hostId) return;
    for (const summary of meta.conversations) {
      if (!summary || summary.host_id) continue;
      summary.host_id = hostId;
      const record = await this.storage.get(convKey(String(summary.id || "")));
      if (record && typeof record === "object" && !record.host_id) {
        record.host_id = hostId;
        await this.storage.put(convKey(String(summary.id || "")), record);
      }
    }
    for (const jobId of meta.jobs) {
      if (!validId(jobId)) continue;
      const job = await this._getJob(jobId);
      if (job && typeof job === "object" && !job.host_id) {
        job.host_id = hostId;
        await this._putJob(job);
      }
    }
  }

  async _getJob(id) {
    const job = await this.storage.get(jobKey(id));
    if (!job || typeof job !== "object") return job;
    const result = { ...job };
    for (const [field, property] of [["result", "answer"], ["progress", "text"]]) {
      const chunkMeta = result[`${field}_chunks`];
      if (!chunkMeta || !result[field] || typeof result[field] !== "object") continue;
      const count = Math.max(0, Number(chunkMeta.count || 0));
      const parts = [];
      for (let index = 0; index < count; index += 1) {
        parts.push(String(await this.storage.get(jobPartKey(id, field, index)) || ""));
      }
      result[field] = { ...result[field], [property]: parts.join("") };
      delete result[`${field}_chunks`];
    }
    return result;
  }

  async _putJob(job) {
    const result = { ...job };
    for (const [field, property] of [["result", "answer"], ["progress", "text"]]) {
      const value = result[field];
      const prefix = `jobpart:${result.id}:${field}:`;
      const previous = await this.storage.list({ prefix, limit: 100 });
      if (previous && previous.size) await this.storage.delete([...previous.keys()]);
      delete result[`${field}_chunks`];
      if (!value || typeof value !== "object" || typeof value[property] !== "string") continue;
      const text = value[property];
      const chunks = [];
      for (let offset = 0; offset < text.length; offset += JOB_TEXT_CHUNK_CHARS) {
        chunks.push(text.slice(offset, offset + JOB_TEXT_CHUNK_CHARS));
      }
      if (chunks.length > 1) {
        result[field] = { ...value, [property]: "" };
        result[`${field}_chunks`] = { count: chunks.length };
        for (let index = 0; index < chunks.length; index += 1) {
          await this.storage.put(jobPartKey(result.id, field, index), chunks[index]);
        }
      }
    }
    await this.storage.put(jobKey(result.id), result);
  }

  async _appendExchange(meta, hostId, conversationId, source, userText, answer, error, atUser, atReply, attachments = [], activities = [], inputs = [], owner = "") {
    const webOwner = this._normalizeWebOwner(owner);
    if (Array.isArray(inputs) && inputs.length > 0) {
      let currentId = conversationId;
      const entries = inputs.slice(0, 50);
      for (let index = 0; index < entries.length; index += 1) {
        const item = entries[index] && typeof entries[index] === "object" ? entries[index] : {};
        currentId = await this._appendExchange(
          meta,
          hostId,
          currentId,
          item.source || source,
          item.text || "",
          index === entries.length - 1 ? answer : "",
          index === entries.length - 1 ? error : "",
          Number(item.at || atUser),
          atReply,
          item.attachments || [],
          index === entries.length - 1 ? activities : [],
          [],
          webOwner,
        );
      }
      return currentId;
    }
    const normalizedSource = normalizeSource(source);
    const content = clampText(userText);
    const publicAttachments = publicMetadata(attachments);
    if (!content && !publicAttachments.length) return conversationId;
    if (validId(conversationId) && (meta.deleted_ids || []).includes(String(conversationId))) {
      return conversationId;
    }
    let id = validId(conversationId) ? String(conversationId) : newId("c");
    let record = await this.storage.get(convKey(id));
    let ownerId = "";
    if (record && typeof record === "object" && validId(record.host_id)) ownerId = String(record.host_id);
    if (!ownerId) ownerId = this._normalizeHostId(hostId);
    if (!ownerId) ownerId = this._hosts(meta)[0]?.id || "default";
    const now = nowSeconds();
    if (!record || typeof record !== "object") {
      record = {
        id,
        host_id: ownerId,
        ...(webOwner ? { owner: webOwner } : {}),
        title: titleFrom(content || publicAttachments.map((item) => item.name).join("、")),
        sources: [],
        created_at: Number(atUser || now),
        updated_at: Number(atReply || atUser || now),
        next_seq: 0,
        message_count: 0,
      };
    } else {
      if (!record.host_id) record.host_id = ownerId;
      if (webOwner && record.owner && record.owner !== webOwner) return conversationId;
      if (webOwner && !record.owner) record.owner = webOwner;
    }
    const sequence = Number(record.next_seq || 0);
    await this._putMessage(id, {
      seq: sequence,
      role: "user",
      text: content,
      at: Number(atUser || now),
      source: normalizedSource,
      ...(publicAttachments.length ? { attachments: publicAttachments } : {}),
    });
    record.next_seq = sequence + 1;
    record.message_count = Number(record.message_count || 0) + 1;
    const replySeq = record.next_seq;
    const reply = clampText(answer);
    const failure = clampText(error);
    if (reply) {
      await this._putMessage(id, {
        seq: replySeq,
        role: "assistant",
        text: reply,
        at: Number(atReply || now),
        source: normalizedSource,
        ...(cleanActivities(activities).length ? { activities: cleanActivities(activities) } : {}),
      });
      record.next_seq += 1;
      record.message_count += 1;
    } else if (failure) {
      await this._putMessage(id, {
        seq: replySeq,
        role: "error",
        text: failure,
        at: Number(atReply || now),
        source: normalizedSource,
        ...(cleanActivities(activities).length ? { activities: cleanActivities(activities) } : {}),
      });
      record.next_seq += 1;
      record.message_count += 1;
    }
    if (!Array.isArray(record.sources)) record.sources = [];
    if (!record.sources.includes(normalizedSource)) record.sources.push(normalizedSource);
    if (!record.title) record.title = titleFrom(content || publicAttachments.map((item) => item.name).join("、"));
    record.updated_at = Number(atReply || atUser || now);
    await this.storage.put(convKey(id), record);

    const summary = {
      id,
      host_id: record.host_id,
      ...(record.owner ? { owner: record.owner } : {}),
      title: record.title,
      sources: [...record.sources],
      created_at: record.created_at,
      updated_at: record.updated_at,
      message_count: record.message_count,
    };
    const index = meta.conversations.findIndex((item) => item.id === id);
    if (index >= 0) meta.conversations[index] = summary;
    else meta.conversations.push(summary);
    meta.active_by_host[record.host_id] = id;
    this._pruneMeta(meta);
    return id;
  }

  async _compactJobIndex(meta) {
    const retained = [];
    for (const id of meta.jobs) {
      if (!validId(id)) continue;
      const job = await this._getJob(id);
      if (!job || ["done", "failed", "cancelled"].includes(String(job.status || ""))) continue;
      retained.push(id);
    }
    meta.jobs = retained;
  }

  async _enqueue(meta, kind, payload = {}) {
    await this._compactJobIndex(meta);
    if (meta.jobs.length >= MAX_JOBS) return null;
    const job = {
      id: newId("j"),
      kind,
      status: "pending",
      created_at: nowSeconds(),
      ...payload,
      ...(this._normalizeWebOwner(payload.owner) ? { owner: this._normalizeWebOwner(payload.owner) } : {}),
    };
    await this._putJob(job);
    meta.jobs.push(job.id);
    this._pruneMeta(meta);
    return job;
  }

  async status(body = {}) {
    const read = async (meta) => {
      const hostId = this._resolveHostId(meta, body);
      const host = this._findHost(meta, hostId);
      return { hostId, host, activeId: host ? String(meta.active_by_host?.[host.id] || "") : "" };
    };
    const selected = await read(await this._readMeta());
    const hostId = selected?.hostId || "";
    const host = selected?.host;
    if (!host) {
      return {
        ok: true,
        online: false,
        host_id: "",
        host_name: "",
        agent: "",
        brain_model: "",
        project: "",
        project_path: "",
        workspace: "",
        projects: [],
        busy: false,
        conversation_id: "",
        last_seen: 0,
        active_id: "",
      };
    }
    return {
      ok: true,
      ...this._hostView(host),
      active_id: selected.activeId || "",
    };
  }

  async hosts(body = {}) {
    const owner = this._normalizeWebOwner(body.web_user);
    const meta = await this._readMeta();
    return {
      ok: true,
      hosts: this._hosts(meta)
        .filter((host) => this._hostAllowed(host, owner))
        .map((host) => this._hostView(host)),
    };
  }

  async conversations(body = {}) {
    const owner = this._normalizeWebOwner(body.web_user);
    const meta = await this._readMeta();
    const explicit = String(body.host_id || body.host || "").trim();
    const hostId = this._resolveHostId(meta, body);
    if (owner && !hostId && (explicit || (meta.hosts || []).length > 0)) {
      return { ok: true, host_id: "", active_id: "", conversations: [] };
    }
    const ordered = [...meta.conversations]
      .filter((item) => {
        if (owner && item.owner && item.owner !== owner) return false;
        if (owner && !item.owner) {
          const itemHost = this._findHost(meta, item.host_id || "");
          if (itemHost && !this._hostAllowed(itemHost, owner)) return false;
        }
        if (!hostId) return !explicit;
        return item.host_id === hostId || (!item.host_id && (meta.hosts || []).length <= 1);
      })
      .sort((a, b) => Number(b.updated_at || 0) - Number(a.updated_at || 0));
    return {
      ok: true,
      host_id: hostId,
      active_id: hostId ? String(meta.active_by_host?.[hostId] || "") : "",
      conversations: ordered,
    };
  }

  async conversation(body) {
    const id = String(body.id || "");
    if (!validId(id)) return { ok: false, error: "NOT_FOUND", message: "没有找到这个会话" };
    const record = await this._getConversationRecord(id);
    if (!record) return { ok: false, error: "NOT_FOUND", message: "没有找到这个会话" };
    const owner = this._normalizeWebOwner(body.web_user);
    const meta = owner ? await this._readMeta() : null;
    const summary = meta?.conversations?.find((item) => item && item.id === id);
    const knownOwner = this._normalizeWebOwner(record.owner || summary?.owner || "");
    if (owner && knownOwner && knownOwner !== owner) {
      return { ok: false, error: "NOT_FOUND", message: "没有找到这个会话" };
    }
    if (owner && !knownOwner) {
      const host = this._findHost(meta, record.host_id || summary?.host_id || "");
      if (host && !this._hostAllowed(host, owner)) {
        return { ok: false, error: "NOT_FOUND", message: "没有找到这个会话" };
      }
    }
    return { ok: true, conversation: record };
  }

  async newConversation(body = {}) {
    const source = normalizeSource(body.source) === "telegram" ? "telegram" : "web";
    return this._mutate(async (meta) => {
      const hostId = this._resolveHostId(meta, body);
      if (body.web_user && hostId && !this._claimHost(meta, hostId, body.web_user)) {
        return { ok: false, error: "NO_HOST_SELECTED", message: "没有权限操作这台电脑。" };
      }
      if (!hostId && source === "telegram") {
        return { ok: false, error: "NO_HOST_SELECTED", message: this._noHostMessage(meta) };
      }
      if (hostId) meta.active_by_host[hostId] = "";
      if (!hostId && meta.hosts.length > 1) {
        return { ok: false, error: "NO_HOST_SELECTED", message: "请先选择电脑。" };
      }
      await this._compactJobIndex(meta);
      if (meta.jobs.length >= MAX_JOBS) {
        return { ok: false, error: "QUEUE_FULL", message: "任务队列已满，请稍后重试。" };
      }
      const job = await this._enqueue(meta, "reset", {
        source,
        host_id: hostId,
        owner: this._normalizeWebOwner(body.web_user),
        telegram: body.telegram && typeof body.telegram === "object" ? body.telegram : null,
      });
      if (!job) return { ok: false, error: "QUEUE_FULL", message: "任务队列已满，请稍后重试。" };
      return { ok: true, queued: true, job_id: job.id, host_id: hostId };
    });
  }

  async ask(body) {
    const text = clampText(body.text);
    const rawAttachments = Array.isArray(body.attachments) ? body.attachments : [];
    const checked = rawAttachments.length && rawAttachments.every((item) => item && item.token)
      ? { ok: true, attachments: rawAttachments }
      : validateAttachments(rawAttachments);
    if (!checked.ok) return checked;
    if (!text && !checked.attachments.length) return { ok: false, error: "EMPTY_TEXT", message: "消息不能为空" };
    const source = normalizeSource(body.source);
    const updateId = Number(body.update_id || 0);
    return this._mutate(async (meta) => {
      const hostId = this._resolveHostId(meta, body);
      if (body.web_user && hostId && !this._claimHost(meta, hostId, body.web_user)) {
        return { ok: false, error: "NO_HOST_SELECTED", message: "没有权限操作这台电脑。" };
      }
      const host = this._findHost(meta, hostId);
      if (updateId && meta.telegram_updates.includes(updateId)) {
        return {
          ok: true,
          duplicate: true,
          online: !!(host && this._hostOnline(host)),
          host_id: hostId,
          host_name: host ? host.name : "",
        };
      }
      if (source === "telegram" && !hostId) {
        return { ok: false, error: "NO_HOST_SELECTED", message: this._noHostMessage(meta) };
      }
      if (updateId) meta.telegram_updates.push(updateId);
      const job = await this._enqueue(meta, "ask", {
        text,
        source,
        host_id: hostId,
        owner: this._normalizeWebOwner(body.web_user),
        attachments: checked.attachments.map((item) => ({
          id: item.id || "",
          token: String(item.token || ""),
          name: item.name,
          mime: item.mime,
          size: item.size,
          kind: item.kind,
        })),
        telegram: body.telegram && typeof body.telegram === "object" ? body.telegram : null,
      });
      if (!job) {
        if (updateId) meta.telegram_updates = meta.telegram_updates.filter((item) => item !== updateId);
        return { ok: false, error: "QUEUE_FULL", message: "任务队列已满，请稍后重试。" };
      }
      return {
        ok: true,
        job_id: job.id,
        online: !!(host && this._hostOnline(host)),
        host_id: hostId,
        host_name: host ? host.name : "",
      };
    });
  }

  async stop(body = {}) {
    return this._mutate(async (meta) => {
      const hostId = this._resolveHostId(meta, body);
      if (body.web_user && hostId && !this._claimHost(meta, hostId, body.web_user)) {
        return { ok: false, error: "NO_HOST_SELECTED", message: "没有权限操作这台电脑。" };
      }
      if (!hostId) {
        return { ok: false, error: "NO_HOST_SELECTED", message: this._noHostMessage(meta) };
      }
      const job = await this._enqueue(meta, "stop", {
        source: normalizeSource(body.source),
        host_id: hostId,
        owner: this._normalizeWebOwner(body.web_user),
        telegram: body.telegram && typeof body.telegram === "object" ? body.telegram : null,
      });
      if (!job) return { ok: false, error: "QUEUE_FULL", message: "任务队列已满，请稍后重试。" };
      return { ok: true, queued: true, job_id: job.id, host_id: hostId };
    });
  }

  async job(body) {
    const id = String(body.id || "");
    if (!validId(id)) return { ok: false, error: "NOT_FOUND", message: "没有找到这个任务" };
    const job = await this._getJob(id);
    if (!job || typeof job !== "object") {
      return { ok: false, error: "NOT_FOUND", message: "没有找到这个任务" };
    }
    const owner = this._normalizeWebOwner(body.web_user);
    if (owner && job.owner && job.owner !== owner) {
      return { ok: false, error: "NOT_FOUND", message: "没有找到这个任务" };
    }
    const meta = await this._readMeta();
    const host = this._findHost(meta, job.host_id || this._resolveHostId(meta, {}));
    if (owner && host && !this._hostAllowed(host, owner)) {
      return { ok: false, error: "NOT_FOUND", message: "没有找到这个任务" };
    }
    return {
      ok: true,
      online: !!(host && this._hostOnline(host)),
      host_id: host ? host.id : "",
      host_name: host ? host.name : "",
      job: {
        id: job.id,
        kind: job.kind,
        status: job.status,
        result: job.result || null,
        progress: job.progress || null,
        error: job.error || "",
        created_at: job.created_at || 0,
        started_at: job.started_at || 0,
        finished_at: job.finished_at || 0,
      },
    };
  }

  async poll(body) {
    const sends = [];
    const out = await this._mutate(async (meta) => {
      const incoming = hostFromStatus(body.agent);
      const hadLegacy = !!meta.legacy;
      const previousHost = this._findHost(meta, incoming.id);
      const previousApprovals = previousHost && Array.isArray(previousHost.approvals) ? previousHost.approvals : [];
      this._upsertHost(meta, incoming);
      const host = this._findHost(meta, incoming.id) || incoming;
      const approvalDecisions = this._syncApprovals(host, previousApprovals, sends);
      if (hadLegacy) {
        if (meta.active_id) meta.active_by_host[host.id] = String(meta.active_id);
        delete meta.agent;
        delete meta.active_id;
        meta.legacy = false;
      }
      if ((meta.hosts || []).length === 1) {
        await this._assignHostToUnowned(meta, host.id);
      }
      const held = new Set(Array.isArray(incoming.held_job_ids) ? incoming.held_job_ids : []);
      let selected = null;
      for (const id of meta.jobs) {
        if (!validId(id)) continue;
        if (held.has(id)) continue;
        const job = await this._getJob(id);
        if (!job || typeof job !== "object") continue;
        if (job.host_id && job.host_id !== host.id) continue;
        const stale = job.status === "running" && nowSeconds() - Number(job.started_at || 0) > 180;
        if (job.status === "pending" || stale) {
          if (!job.host_id) job.host_id = host.id;
          job.status = "running";
          job.started_at = nowSeconds();
          await this._putJob(job);
          selected = job;
          break;
        }
      }
      return { ok: true, host_id: host.id, job: selected, approval_decisions: approvalDecisions };
    });
    await this._deliverTelegram(sends);
    return out;
  }

  _syncApprovals(host, previous, sends) {
    const oldById = new Map((previous || []).filter((item) => item && item.id).map((item) => [item.id, item]));
    const now = nowSeconds();
    const merged = [];
    const decisions = [];
    for (const item of Array.isArray(host.approvals) ? host.approvals : []) {
      if (!item || !item.id) continue;
      if (Number(item.expires_at || 0) && Number(item.expires_at) <= now) continue;
      const old = oldById.get(item.id);
      const entry = {
        ...item,
        decision: old && old.decision ? old.decision : "",
        decided_by: old && old.decided_by ? old.decided_by : "",
        decided_at: old ? Number(old.decided_at || 0) : 0,
        delivered: old ? !!old.delivered : false,
        notified: old ? !!old.notified : false,
      };
      merged.push(entry);
      if (!entry.decision && !entry.notified) {
        for (const chatId of this._telegramRecipients()) {
          sends.push({
            chatId,
            text: this._approvalText(host, entry),
            replyMarkup: {
              inline_keyboard: [[
                { text: "允许", callback_data: "apv:" + entry.id + ":accept" },
                { text: "拒绝", callback_data: "apv:" + entry.id + ":decline" },
              ]],
            },
          });
        }
        entry.notified = true;
      }
    }
    for (const entry of merged) {
      if (entry.decision && !entry.delivered) {
        decisions.push({ id: entry.id, decision: entry.decision, by: entry.decided_by || "cloud" });
        entry.delivered = true;
      }
    }
    host.approvals = merged;
    return decisions;
  }

  _approvalText(host, item) {
    const hostName = (host && (host.name || host.id)) || "本机";
    let source = "大脑";
    if (item.source === "task" || item.task_id) {
      source = "任务" + (item.task_name ? "：" + item.task_name : (item.task_id ? "：" + item.task_id : ""));
    }
    const lines = [
      "【需要审批】" + (item.title || item.kind || "操作"),
      "电脑：" + hostName + " · " + source + (item.agent ? "（" + item.agent + "）" : ""),
    ];
    if (item.project) lines.push("项目：" + item.project);
    if (item.summary) lines.push(String(item.summary).slice(0, 800));
    if (item.reason) lines.push("原因：" + String(item.reason).slice(0, 300));
    return lines.join("\n");
  }

  async approvals(body = {}) {
    const owner = this._normalizeWebOwner(body.web_user);
    const meta = await this._readMeta();
    const explicit = this._normalizeHostId(body.host_id || body.host || "");
    const hostId = this._resolveHostId(meta, body);
    if (owner && explicit && !hostId) return { ok: true, approvals: [] };
    const hosts = hostId
      ? [this._findHost(meta, hostId)].filter(Boolean)
      : this._hosts(meta).filter((host) => this._hostAllowed(host, owner));
    const now = nowSeconds();
    const approvals = [];
    for (const host of hosts) {
      for (const item of Array.isArray(host.approvals) ? host.approvals : []) {
        if (!item || !item.id || item.decision) continue;
        if (Number(item.expires_at || 0) && Number(item.expires_at) <= now) continue;
        approvals.push({
          ...this._approvalView(item),
          host_id: host.id,
          host_name: host.name || host.id,
        });
      }
    }
    return { ok: true, host_id: hostId, approvals };
  }

  async approvalDecide(body = {}) {
    const approvalId = String(body.id || body.approval_id || "").trim();
    if (!/^apv[A-Za-z0-9_-]{4,44}$/.test(approvalId)) {
      return { ok: false, error: "INVALID_ID", message: "审批编号无效" };
    }
    const raw = String(body.decision || "").trim().toLowerCase();
    let decision = "";
    if (["accept", "allow", "approve", "approved", "yes", "allow_once"].includes(raw)) decision = "accept";
    else if (["decline", "deny", "reject", "rejected", "no"].includes(raw)) decision = "decline";
    if (!decision) return { ok: false, error: "INVALID_DECISION", message: "审批决定只能是允许或拒绝" };
    return this._mutate(async (meta) => {
      const owner = this._normalizeWebOwner(body.web_user);
      let host = this._findHost(meta, this._resolveHostId(meta, body));
      if (host && owner && !this._claimHost(meta, host.id, owner)) host = null;
      let entry = host ? (host.approvals || []).find((item) => item && item.id === approvalId) : null;
      if (!entry) {
        for (const candidate of meta.hosts || []) {
          if (owner && !this._hostAllowed(candidate, owner)) continue;
          const found = (candidate.approvals || []).find((item) => item && item.id === approvalId);
          if (found) {
            host = candidate;
            if (owner && !this._claimHost(meta, host.id, owner)) continue;
            entry = found;
            break;
          }
        }
      }
      if (!host || !entry) {
        return { ok: false, error: "NOT_FOUND", message: "审批不存在或已结束" };
      }
      if (Number(entry.expires_at || 0) && Number(entry.expires_at) <= nowSeconds()) {
        return { ok: false, error: "EXPIRED", message: "审批已超时" };
      }
      if (entry.decision) {
        return {
          ok: true,
          duplicate: true,
          id: approvalId,
          decision: entry.decision,
          by: entry.decided_by || "",
          host_id: host.id,
        };
      }
      entry.decision = decision;
      entry.decided_by = String(body.by || "cloud").slice(0, 40);
      entry.decided_at = nowSeconds();
      entry.delivered = false;
      return { ok: true, id: approvalId, decision, by: entry.decided_by, host_id: host.id };
    });
  }

  async result(body) {
    const jobId = String(body.job_id || "");
    const sends = [];
    const send = (chatId, text) => {
      if (!chatId || !text) return;
      sends.push({ chatId: String(chatId), text: String(text) });
    };
    const out = await this._mutate(async (meta) => {
      if (!validId(jobId)) return { ok: false, error: "NOT_FOUND", message: "没有找到这个任务" };
      const job = await this._getJob(jobId);
      if (!job || typeof job !== "object") {
        return { ok: false, error: "NOT_FOUND", message: "没有找到这个任务" };
      }
      if (job.status === "done") {
        if (body.progress) return { ok: true, progress: false, ignored: true, job_id: jobId };
        return { ok: true, duplicate: true, result: job.result };
      }
      if (body.progress && typeof body.progress === "object") {
        const previous = job.progress && typeof job.progress === "object" ? job.progress : {};
        const delta = clampText(body.progress.text, 20000);
        const snapshot = body.progress.snapshot === true;
        job.progress = {
          snapshot: true,
          turn_id: String(body.progress.turn_id || previous.turn_id || ""),
          text: snapshot ? delta : String(previous.text || "") + delta,
          activities: cleanActivities(snapshot ? body.progress.activities : (previous.activities || body.progress.activities)),
          truncated: !!body.progress.truncated,
          updated_at: nowSeconds(),
        };
        job.status = "running";
        await this._putJob(job);
        if (job.telegram && job.telegram.chat_id && job.telegram.message_id) {
          sends.push({
            chatId: String(job.telegram.chat_id),
            messageId: Number(job.telegram.message_id),
            text: "大脑思考中…\n\n" + job.progress.text,
            edit: true,
          });
        }
        return { ok: true, progress: true, job_id: jobId };
      }
      if (body.steered) {
        job.status = "done";
        job.finished_at = nowSeconds();
        job.result = {
          ok: true,
          steered: true,
          turn_id: String(body.turn_id || ""),
        };
        await this._putJob(job);
        meta.jobs = meta.jobs.filter((id) => id !== jobId);
        if (job.telegram && job.telegram.chat_id) {
          const text = "已补充到当前大脑轮次，继续思考中…";
          if (job.telegram.message_id) {
            sends.push({
              chatId: String(job.telegram.chat_id),
              messageId: Number(job.telegram.message_id),
              text,
              edit: true,
            });
          } else {
            send(job.telegram.chat_id, text);
          }
        }
        return { ok: true, steered: true, result: job.result };
      }
      const finished = nowSeconds();
      if (job.kind === "reset") {
        job.status = "done";
        job.finished_at = finished;
        job.result = { ok: true };
        await this._putJob(job);
        meta.jobs = meta.jobs.filter((id) => id !== jobId);
        if (job.telegram && job.telegram.chat_id) send(job.telegram.chat_id, "已开启新对话。");
        return { ok: true, result: job.result };
      }
      if (job.kind === "stop") {
        const ok = body.ok !== false;
        const result = {
          ok,
          stopped: !!body.stopped,
          turn_id: String(body.turn_id || ""),
          message: ok
            ? (body.stopped ? "已停止当前大脑轮次。" : "当前没有运行中的大脑轮次。")
            : clampText(body.message || body.error || "停止失败"),
          error: ok ? "" : String(body.error || "STOP_FAILED"),
        };
        job.status = "done";
        job.finished_at = finished;
        job.result = result;
        await this._putJob(job);
        meta.jobs = meta.jobs.filter((id) => id !== jobId);
        if (job.telegram && job.telegram.chat_id) {
          if (job.telegram.message_id) {
            sends.push({
              chatId: String(job.telegram.chat_id),
              messageId: Number(job.telegram.message_id),
              text: result.message,
              edit: true,
            });
          } else {
            send(job.telegram.chat_id, result.message);
          }
        }
        return { ok: true, result };
      }
      if (job.kind === "settings" || job.kind === "delete") {
        const ok = body.ok !== false;
        const fallback = job.kind === "delete" ? "会话已删除。" : "设置已更新。";
        const detail = clampText(body.message, 1000);
        const error = ok ? "" : clampText(body.error || detail || "操作失败", 1000);
        const result = {
          ok,
          message: ok ? detail || fallback : detail || error,
          error,
          ...(body.settings && typeof body.settings === "object" ? { settings: body.settings } : {}),
          ...(job.kind === "delete" ? { deleted: ok && body.deleted !== false } : {}),
          ...(job.kind === "settings" && ok && body.new_session === true ? { new_session: true } : {}),
        };
        const jobHostId = this._normalizeHostId(job.host_id || "");
        if (job.kind === "settings" && ok && body.new_session === true && jobHostId) {
          meta.active_by_host[jobHostId] = "";
        }
        job.status = "done";
        job.finished_at = finished;
        job.result = result;
        await this._putJob(job);
        meta.jobs = meta.jobs.filter((id) => id !== jobId);
        if (job.telegram && job.telegram.chat_id) {
          send(job.telegram.chat_id, ok ? result.message : "操作失败：" + (result.message || result.error));
        }
        return { ok: true, result };
      }
      const ok = body.ok !== false;
      const answer = ok ? clampText(body.answer) : "";
      const error = ok ? "" : clampText(body.error || body.message || "处理失败");
      if (!ok && String(body.error || "") === "SESSION_RESET") {
        const result = {
          ok: false,
          answer: "",
          error: "SESSION_RESET",
          message: clampText(body.message || "会话已切换，已丢弃旧轮次。"),
          conversation_id: String(body.conversation_id || ""),
          user_at: Number(body.user_at || job.created_at || finished),
          answer_at: Number(body.answer_at || finished),
          activities: cleanActivities(body.activities),
          inputs: Array.isArray(body.inputs) ? body.inputs : [],
          turn_id: String(body.turn_id || ""),
        };
        job.status = "done";
        job.finished_at = finished;
        job.result = result;
        await this._putJob(job);
        meta.jobs = meta.jobs.filter((id) => id !== jobId);
        return { ok: true, result };
      }
      const activities = cleanActivities(body.activities);
      const hostId = job.host_id || meta.hosts[0]?.id || "default";
      const conversationId = await this._appendExchange(
        meta,
        hostId,
        String(body.conversation_id || ""),
        job.source,
        job.text,
        answer,
        error,
        job.created_at,
        finished,
        job.attachments,
        activities,
        body.inputs,
        job.owner,
      );
      const result = {
        ok,
        answer,
        error: ok ? "" : String(body.error || "BRAIN_FAILED"),
        message: ok ? "" : String(body.message || error),
        conversation_id: conversationId,
        user_at: Number(body.user_at || job.created_at || finished),
        answer_at: Number(body.answer_at || finished),
        activities,
        inputs: Array.isArray(body.inputs) ? body.inputs : [],
        turn_id: String(body.turn_id || ""),
      };
      job.status = "done";
      job.finished_at = finished;
      job.result = result;
      await this._putJob(job);
      meta.jobs = meta.jobs.filter((id) => id !== jobId);
      if (job.telegram && job.telegram.chat_id) {
        const text = ok ? answer : "处理失败：" + error;
        if (job.telegram.message_id) {
          sends.push({
            chatId: String(job.telegram.chat_id),
            messageId: Number(job.telegram.message_id),
            text,
            edit: true,
          });
        } else {
          send(job.telegram.chat_id, text);
        }
      } else if (normalizeSource(job.source) !== "telegram") {
        const text = exchangeBroadcastText(meta, hostId, normalizeSource(job.source), job.text, answer, error);
        for (const chatId of this._telegramRecipients()) send(chatId, text);
      }
      return { ok: true, result };
    });
    await this._deliverTelegram(sends);
    return out;
  }

  async exchange(body) {
    const exchangeId = String(body.exchange_id || "").slice(0, 80);
    const text = clampText(body.user_text);
    const publicAttachments = publicMetadata(body.attachments);
    if (!text && !publicAttachments.length) return { ok: false, error: "EMPTY_TEXT" };
    const out = await this._mutate(async (meta) => {
      const requested = this._normalizeHostId(body.host_id || body.host || "");
      let hostId = requested
        ? this._rememberHostIdentity(meta, requested, body.host_name)
        : this._resolveHostId(meta, body) || this._hosts(meta)[0]?.id || "default";
      if (!requested && hostId === "default") hostId = this._rememberHostIdentity(meta, hostId, body.host_name) || hostId;
      if (exchangeId && meta.exchange_ids.includes(exchangeId)) {
        return {
          response: {
            ok: true,
            duplicate: true,
            conversation_id: String(body.conversation_id || meta.active_by_host?.[hostId] || ""),
            host_id: hostId,
          },
          broadcast: "",
        };
      }
      if (exchangeId) meta.exchange_ids.push(exchangeId);
      const normalizedSource = normalizeSource(body.source);
      const answer = clampText(body.answer);
      const error = clampText(body.error);
      const conversationId = await this._appendExchange(
        meta,
        hostId,
        String(body.conversation_id || ""),
        normalizedSource,
        text,
        answer,
        error,
        Number(body.user_at || body.at || nowSeconds()),
        Number(body.answer_at || body.at || nowSeconds()),
        publicAttachments,
        body.activities,
        body.inputs,
      );
      const broadcast =
        normalizedSource === "telegram"
          ? ""
          : exchangeBroadcastText(meta, hostId, normalizedSource, text, answer, error);
      return {
        response: { ok: true, conversation_id: conversationId, host_id: hostId },
        broadcast,
      };
    });
    if (out.broadcast) {
      await this._deliverTelegram(this._telegramRecipients().map((chatId) => ({ chatId, text: out.broadcast })));
    }
    return out.response;
  }

  async importConversations(body) {
    const items = Array.isArray(body.conversations) ? body.conversations : [];
    return this._mutate(async (meta) => {
      const requested = this._normalizeHostId(body.host_id || body.host || "");
      let hostId = requested
        ? this._rememberHostIdentity(meta, requested, body.host_name)
        : this._resolveHostId(meta, body) || this._hosts(meta)[0]?.id || "default";
      if (!hostId) hostId = this._rememberHostIdentity(meta, "default", body.host_name) || "default";
      let imported = 0;
      for (const item of items.slice(-MAX_CONVERSATIONS)) {
        if (!item || !validId(item.id)) continue;
        if (meta.deleted_ids.includes(String(item.id))) continue;
        const exists = await this.storage.get(convKey(String(item.id)));
        if (exists) continue;
        let record = {
          id: String(item.id),
          host_id: hostId,
          title: titleFrom(item.title || "新对话"),
          sources: Array.isArray(item.sources) ? item.sources.map(normalizeSource) : ["desktop"],
          created_at: Number(item.created_at || nowSeconds()),
          updated_at: Number(item.updated_at || item.created_at || nowSeconds()),
          next_seq: 0,
          message_count: 0,
        };
        for (const message of Array.isArray(item.messages) ? item.messages.slice(-MAX_MESSAGES) : []) {
          const text = clampText(message?.text);
          const messageAttachments = publicMetadata(message?.attachments);
          if (!text && !messageAttachments.length) continue;
          const seq = record.next_seq;
          await this._putMessage(record.id, {
            seq,
            role: ["user", "assistant", "error"].includes(message.role) ? message.role : "assistant",
            text,
            at: Number(message.at || record.updated_at),
            source: normalizeSource(message.source),
            ...(messageAttachments.length ? { attachments: messageAttachments } : {}),
          });
          record.next_seq += 1;
          record.message_count += 1;
        }
        await this.storage.put(convKey(record.id), record);
        meta.conversations.push({
          id: record.id,
          host_id: hostId,
          title: record.title,
          sources: record.sources,
          created_at: record.created_at,
          updated_at: record.updated_at,
          message_count: record.message_count,
        });
        imported += 1;
      }
      this._pruneMeta(meta);
      const activeId = String(body.active_id || "");
      if (validId(activeId)) {
        const activeStored = await this.storage.get(convKey(activeId));
        const activeHost = activeStored && typeof activeStored === "object" ? String(activeStored.host_id || "") : "";
        if (!activeHost || activeHost === hostId) meta.active_by_host[hostId] = activeId;
      }
      return { ok: true, imported, host_id: hostId, active_id: meta.active_by_host[hostId] || "" };
    });
  }

  async deleteConversation(body) {
    const id = String(body.conversation_id || body.id || "");
    if (!validId(id)) return { ok: false, error: "NOT_FOUND", message: "没有找到这个会话" };
    return this._mutate(async (meta) => {
      const stored = await this.storage.get(convKey(id));
      const summary = meta.conversations.find((item) => item && item.id === id);
      if ((!stored || typeof stored !== "object") && !summary) {
        return { ok: false, error: "NOT_FOUND", message: "没有找到这个会话" };
      }
      const webOwner = this._normalizeWebOwner(body.web_user);
      const recordOwner = this._normalizeWebOwner(
        (stored && stored.owner) || (summary && summary.owner) || "",
      );
      if (webOwner && recordOwner && recordOwner !== webOwner) {
        return { ok: false, error: "NOT_FOUND", message: "没有找到这个会话" };
      }
      if (webOwner && !recordOwner) {
        if (stored && typeof stored === "object") {
          stored.owner = webOwner;
          await this.storage.put(convKey(id), stored);
        }
        if (summary) summary.owner = webOwner;
      }
      const hostId = this._normalizeHostId(
        (stored && stored.host_id) ||
          (summary && summary.host_id) ||
          body.host_id ||
          body.host ||
          this._resolveHostId(meta, body) ||
          "",
      );
      if (webOwner && hostId && !this._claimHost(meta, hostId, webOwner)) {
        return { ok: false, error: "NOT_FOUND", message: "没有找到这个会话" };
      }
      const origin = String(body.origin || "").trim().toLowerCase();
      await this._compactJobIndex(meta);
      if (hostId && origin !== "host" && meta.jobs.length >= MAX_JOBS) {
        return { ok: false, error: "QUEUE_FULL", message: "任务队列已满，请稍后重试。" };
      }
      const keys = [convKey(id)];
      for (const prefix of ["msg:" + id + ":", "msgpart:" + id + ":"]) {
        let startAfter;
        for (;;) {
          const listed = await this.storage.list({ prefix, limit: 100, startAfter });
          for (const key of listed.keys()) keys.push(key);
          const page = [...listed.keys()];
          if (page.length < 100) break;
          startAfter = page[page.length - 1];
        }
      }
      await this.storage.delete(keys);
      meta.conversations = meta.conversations.filter((item) => !item || item.id !== id);
      for (const [owner, conversationId] of Object.entries(meta.active_by_host || {})) {
        if (conversationId === id) meta.active_by_host[owner] = "";
      }
      if (!meta.deleted_ids.includes(id)) meta.deleted_ids.push(id);
      let job = null;
      if (hostId && origin !== "host") {
        job = await this._enqueue(meta, "delete", {
          host_id: hostId,
          conversation_id: id,
          source: normalizeSource(body.source),
          owner: webOwner,
          telegram: body.telegram && typeof body.telegram === "object" ? body.telegram : null,
        });
        if (!job) return { ok: false, error: "QUEUE_FULL", message: "任务队列已满，请稍后重试。" };
      }
      this._pruneMeta(meta);
      return {
        ok: true,
        deleted: true,
        host_id: hostId,
        ...(job ? { job_id: job.id } : {}),
      };
    });
  }

  async settings(body) {
    const updates = {};
    const has = (key) => Object.prototype.hasOwnProperty.call(body, key);
    if (has("agent")) {
      const value = String(body.agent || "").trim().toLowerCase();
      if (!["codex", "claude"].includes(value)) {
        return { ok: false, error: "INVALID_AGENT", message: "agent 只能是 codex 或 claude。" };
      }
      updates.agent = value;
    }
    if (has("brain_model")) updates.brain_model = String(body.brain_model || "").trim().slice(0, 120);
    if (has("workspace")) updates.workspace = String(body.workspace || "").trim().slice(0, 500);
    if (has("project")) updates.project = String(body.project || "").trim().slice(0, 200);
    if (!Object.keys(updates).length) {
      return { ok: false, error: "EMPTY_SETTINGS", message: "没有可更新的设置。" };
    }
    return this._mutate(async (meta) => {
      const hostId = this._resolveHostId(meta, body);
      if (body.web_user && hostId && !this._claimHost(meta, hostId, body.web_user)) {
        return { ok: false, error: "NO_HOST_SELECTED", message: "没有权限操作这台电脑。" };
      }
      if (!hostId) return { ok: false, error: "NO_HOST_SELECTED", message: this._noHostMessage(meta) };
      const source = normalizeSource(body.source);
      const job = await this._enqueue(meta, "settings", {
        host_id: hostId,
        source,
        owner: this._normalizeWebOwner(body.web_user),
        telegram: body.telegram && typeof body.telegram === "object" ? body.telegram : null,
        ...updates,
      });
      if (!job) return { ok: false, error: "QUEUE_FULL", message: "任务队列已满，请稍后重试。" };
      return { ok: true, job_id: job.id, host_id: hostId };
    });
  }

  async history(body = {}) {
    const owner = this._normalizeWebOwner(body.web_user);
    const read = async (meta) => {
      const hostId = this._resolveHostId(meta, body);
      const host = this._findHost(meta, hostId);
      if (!host) return { ok: false, error: "NO_HOST_SELECTED", message: this._noHostMessage(meta) };
      const conversationId = String(meta.active_by_host?.[host.id] || "");
      const record = conversationId ? await this._getConversationRecord(conversationId) : null;
      if (owner && record?.owner && record.owner !== owner) {
        return { ok: true, host: this._hostView(host), conversation: null, messages: [] };
      }
      const requested = Number(body.limit || MAX_HISTORY_MESSAGES);
      const limit = Number.isFinite(requested)
        ? Math.max(1, Math.min(MAX_HISTORY_MESSAGES, Math.floor(requested)))
        : MAX_HISTORY_MESSAGES;
      return {
        ok: true,
        host: this._hostView(host),
        conversation: record
          ? {
              id: record.id,
              host_id: record.host_id || host.id,
              title: record.title || "新对话",
              message_count: Number(record.message_count || 0),
            }
          : null,
        messages: record ? record.messages.slice(-limit) : [],
      };
    };
    const result = await read(await this._readMeta());
    return result || { ok: false, error: "NO_HOST_SELECTED", message: "没有权限操作这台电脑。" };
  }

  async telegramState(body) {
    const meta = await this._readMeta();
    const userId = String(body.user_id || body.telegram_user_id || "").trim();
    const hostId = this._resolveHostId(meta, { telegram_user_id: userId });
    const host = this._findHost(meta, hostId);
    return {
      ok: true,
      host_id: host ? host.id : "",
      host: host ? this._hostView(host) : null,
      hosts: this._hosts(meta).map((item) => this._hostView(item)),
    };
  }

  async selectTelegramHost(body) {
    const userId = String(body.user_id || body.telegram_user_id || "").trim();
    const hostId = this._normalizeHostId(body.host_id || "");
    if (!userId || !validId(hostId)) {
      return { ok: false, error: "INVALID_HOST", message: "电脑编号无效。" };
    }
    return this._mutate(async (meta) => {
      const host = this._findHost(meta, hostId);
      if (!host) return { ok: false, error: "NOT_FOUND", message: "没有找到这台电脑。" };
      meta.telegram_hosts[userId] = hostId;
      return { ok: true, host: this._hostView(host) };
    });
  }

  _telegramRecipients() {
    const values = String(this.env.ALLOWED_TELEGRAM_USER_IDS || "").split(/[\s,]+/);
    const result = [];
    for (const value of values) {
      const id = Number(value);
      if (!Number.isSafeInteger(id) || id <= 0) continue;
      const text = String(id);
      if (!result.includes(text)) result.push(text);
    }
    return result;
  }

  async _deliverTelegram(sends) {
    if (!Array.isArray(sends) || !sends.length) return;
    const task = (async () => {
      for (const item of sends) {
        if (!item || !item.chatId || !item.text) continue;
        if (item.edit && item.messageId) {
          await this._editTelegram(item.chatId, item.messageId, item.text);
        } else {
          await this._sendTelegram(item.chatId, item.text, item.replyMarkup);
        }
      }
    })();
    if (this.state && typeof this.state.waitUntil === "function") {
      try {
        this.state.waitUntil(task);
        return;
      } catch {}
    }
    await task;
  }


  async _sendTelegram(chatId, text, replyMarkup) {
    const token = this.env.TELEGRAM_BOT_TOKEN || "";
    if (!token || !chatId || !text) return;
    const value = String(text);
    for (let offset = 0; offset < value.length; offset += 3900) {
      const chunk = value.slice(offset, offset + 3900);
      const payload = { chat_id: chatId, text: chunk, disable_web_page_preview: true };
      if (replyMarkup && offset === 0) payload.reply_markup = replyMarkup;
      try {
        await fetch(`https://api.telegram.org/bot${token}/sendMessage`, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify(payload),
        });
      } catch {
        return;
      }
    }
  }

  async _editTelegram(chatId, messageId, text) {
    const token = this.env.TELEGRAM_BOT_TOKEN || "";
    if (!token || !chatId || !messageId || !text) return;
    try {
      await fetch("https://api.telegram.org/bot" + token + "/editMessageText", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          chat_id: chatId,
          message_id: messageId,
          text: String(text).slice(0, 3900),
          disable_web_page_preview: true,
        }),
      });
    } catch {}
  }
}
