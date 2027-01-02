import assert from "node:assert/strict";
import test from "node:test";
import { HubCenterDurableObject } from "../src/center.js";

const agent = { host_id: "host", host_name: "测试电脑", held_job_ids: [] };

class MemoryStorage {
  data = new Map();
  reads = 0;

  async get(key) {
    this.reads++;
    return structuredClone(this.data.get(key));
  }

  async put(key, value) {
    this.data.set(key, structuredClone(value));
  }

  async list({ prefix = "", start, startAfter, end, limit, reverse = false } = {}) {
    const keys = [...this.data.keys()].filter(key =>
      key.startsWith(prefix) && (!start || key >= start) && (!startAfter || key > startAfter)
      && (!end || key < end)
    ).sort();
    if (reverse) keys.reverse();
    const items = keys.slice(0, limit);
    this.reads += items.length;
    return new Map(items.map(key => [key, structuredClone(this.data.get(key))]));
  }

  async delete(keys) {
    if (!Array.isArray(keys)) return this.data.delete(keys);
    return keys.filter(key => this.data.delete(key)).length;
  }
}

async function setup() {
  const storage = new MemoryStorage();
  const center = new HubCenterDurableObject({ storage }, {});
  await center.poll({ agent });
  return { center, storage };
}

test("重复上报最终结果只追加一次问答", async () => {
  const { center } = await setup();
  const { job_id } = await center.ask({ source: "web", text: "问题" });
  await center.poll({ agent });
  const payload = { job_id, ok: true, answer: "回复", conversation_id: "chat" };
  const first = await center.result(payload);
  const repeated = await center.result(payload);
  const { conversation } = await center.conversation({ id: "chat" });
  assert.deepEqual(conversation.messages.map(item => item.text), ["问题", "回复"]);
  assert.deepEqual(repeated.result, first.result);
});

test("同一轮追问保留各自的文本、来源、时间和附件，只记一次回复", async () => {
  const { center } = await setup();
  const inputs = [
    { text: "首条", source: "web", at: 120, attachments: [] },
    { text: "补充", source: "telegram", at: 121, attachments: [{ id: "file", name: "附注.txt" }] },
  ];
  const first = await center.ask(inputs[0]);
  await center.poll({ agent });
  const followup = await center.ask({ ...inputs[1], attachments: [{ ...inputs[1].attachments[0], token: "test" }] });
  await center.poll({ agent });
  const turn_id = "turn1";
  assert.equal((await center.result({ job_id: followup.job_id, ok: true, steered: true, turn_id })).ok, true);
  await center.result({ job_id: first.job_id, ok: true, conversation_id: "chat", turn_id, inputs, answer: "回复" });
  const { conversation } = await center.conversation({ id: "chat" });
  assert.deepEqual(conversation.messages.map(item => item.text), ["首条", "补充", "回复"]);
  assert.equal(conversation.messages[1].source, "telegram");
  assert.equal(conversation.messages[1].at, 121);
  assert.equal(conversation.messages[1].attachments[0].id, "file");
});

test("队列满时明确拒绝新任务，最早的待办仍可领取", async () => {
  const { center } = await setup();
  for (let index = 1; index <= 200; index++) {
    assert.equal((await center.ask({ text: "q" + index })).ok, true);
  }
  const overflow = await center.ask({ text: "q201" });
  const { job } = await center.poll({ agent });
  assert.equal(job.text, "q1");
  assert.equal(overflow.ok, false);
  assert.ok(overflow.error);
  await center.result({ job_id: job.id, ok: true, answer: "回复" });
  assert.equal((await center.ask({ text: "重试" })).ok, true);
});

async function setupLongChat() {
  const context = await setup();
  for (let index = 1; index <= 501; index++) {
    const answer = index === 1 ? "长".repeat(20001) : "a" + index;
    const response = await context.center.exchange({ conversation_id: "chat", user_text: "q" + index, answer });
    assert.equal(response.ok, true);
  }
  return context;
}

test("长会话按时间顺序返回最新 1000 条消息", async () => {
  const { center } = await setupLongChat();
  const { conversation } = await center.conversation({ id: "chat" });
  assert.equal(conversation.messages.length, 1000);
  assert.equal(conversation.messages[0].text, "q2");
  assert.equal(conversation.messages.at(-1).text, "a501");
});

test("删除长会话清理所有消息和分块", async () => {
  const { center, storage } = await setupLongChat();
  assert.equal((await center.deleteConversation({ id: "chat", origin: "host" })).deleted, true);
  assert.equal((await storage.list({ prefix: "msg:chat:" })).size, 0);
  assert.equal((await storage.list({ prefix: "msgpart:chat:" })).size, 0);
});

test("迟到的同步不能复活已删除会话", async () => {
  const { center } = await setup();
  await center.exchange({ conversation_id: "chat", user_text: "问题", answer: "回复" });
  assert.equal((await center.deleteConversation({ id: "chat", origin: "host" })).deleted, true);
  await center.exchange({ conversation_id: "chat", user_text: "迟到", answer: "回复" });
  assert.equal((await center.conversation({ id: "chat" })).ok, false);
});

test("网页用户只能读取和删除自己创建的会话与任务", async () => {
  const { center } = await setup();
  const aliceJob = await center.ask({ web_user: "alice", source: "web", text: "alice" });
  const alicePoll = await center.poll({ agent });
  await center.result({ job_id: alicePoll.job.id, ok: true, answer: "a", conversation_id: "alice-chat" });
  const bobJob = await center.ask({ web_user: "bob", source: "web", text: "bob" });
  assert.equal((await center.conversations({ web_user: "alice" })).conversations.map((item) => item.id).join(), "alice-chat");
  assert.equal((await center.conversation({ id: "alice-chat", web_user: "bob" })).ok, false);
  assert.equal((await center.deleteConversation({ id: "alice-chat", web_user: "bob", origin: "web" })).ok, false);
  assert.equal((await center.job({ id: bobJob.job_id, web_user: "alice" })).ok, false);
});

test("附件删除和过期清理会移除元数据及分块", async () => {
  const { center, storage } = await setup();
  const uploaded = await center.upload({ attachment: {
    name: "note.txt",
    mime: "text/plain",
    data: "data:text/plain;base64,SGk=",
  } });
  const token = uploaded.attachment.token;
  assert.ok(storage.data.has(`upload:${token}`));
  assert.equal((await center.deleteUpload({ tokens: [token] })).ok, true);
  assert.equal(storage.data.has(`upload:${token}`), false);
  await storage.put(`upload:${token}`, {
    token,
    name: "note.txt",
    mime: "text/plain",
    size: 2,
    kind: "text",
    chunks: 1,
    created_at: 1,
  });
  await storage.put(`upload:${token}:0`, "SGk=");
  await center._pruneUploads(true);
  assert.equal(storage.data.has(`upload:${token}`), false);
  assert.equal(storage.data.has(`upload:${token}:0`), false);
});

test("网页用户只能看到并操作自己认领的主机", async () => {
  const { center } = await setup();
  assert.equal((await center.hosts({ web_user: "alice" })).hosts.length, 1);
  assert.equal((await center.hosts({ web_user: "bob" })).hosts.length, 1);
  assert.equal((await center.settings({ web_user: "alice", host_id: "host", agent: "codex" })).ok, true);
  assert.equal((await center.hosts({ web_user: "bob" })).hosts.length, 0);
  assert.equal((await center.status({ web_user: "bob", host_id: "host" })).host_id, "");
  assert.equal((await center.settings({ web_user: "bob", host_id: "host", agent: "codex" })).ok, false);
  assert.equal((await center.status({ web_user: "alice", host_id: "host" })).host_id, "host");
});

test("读取未认领任务不会抢占网页主机权限", async () => {
  const { center } = await setup();
  const { job_id } = await center.ask({ source: "desktop", text: "本机任务" });
  assert.equal((await center.job({ id: job_id, web_user: "alice" })).ok, true);
  const host = (await center.hosts({ web_user: "bob" })).hosts[0];
  assert.equal(host.host_id, "host");
});

test("空闲轮询无需重新读取 200 个已完成任务", async () => {
  const { center, storage } = await setup();
  for (let index = 0; index < 200; index++) {
    const { job_id } = await center.ask({ text: "q" + index });
    const { job } = await center.poll({ agent });
    assert.equal(job.id, job_id);
    await center.result({ job_id, ok: true, answer: "回复", conversation_id: "chat" });
  }
  await center.poll({ agent });
  storage.reads = 0;
  assert.equal((await center.poll({ agent })).job, null);
  assert.ok(storage.reads < 20, "空闲时读取记录数 " + storage.reads);
});

test("电脑选择失效时，消息和重置不能误交给另一台电脑", async () => {
  const { center } = await setup();
  const target = { host_id: "previous-host", web_user: "alice", source: "web" };
  assert.equal((await center.ask({ ...target, text: "任务" })).error, "NO_HOST_SELECTED");
  assert.equal((await center.newConversation(target)).error, "NO_HOST_SELECTED");
  assert.equal((await center.poll({ agent })).job, null);
});

test("删除早于首次同步时，补发和旧快照不能复活会话或再次转发消息", async () => {
  const { center } = await setup();
  const forwarded = [];
  center._telegramRecipients = () => ["1"];
  center._deliverTelegram = async items => forwarded.push(...items);
  await center.deleteConversation({ id: "old", host_id: agent.host_id, origin: "host" });
  await center.exchange({ conversation_id: "old", user_text: "迟到", answer: "回复" });
  await center.importConversations({ active_id: "old", conversations: [{ id: "old" }] });
  assert.equal((await center.conversation({ id: "old" })).ok, false);
  assert.equal((await center.status()).active_id, "");
  assert.deepEqual(forwarded, []);
});

test("重置请求失败时保留活动会话并显示真实结果", async () => {
  const { center } = await setup();
  await center.exchange({ conversation_id: "chat", user_text: "问题", answer: "回复" });
  const { job_id } = await center.newConversation({ source: "web" });
  await center.poll({ agent });
  await center.result({ job_id, ok: false, error: "OSError", message: "无法重置" });
  const { job } = await center.job({ id: job_id });
  assert.equal(job.result.ok, false);
  assert.equal(job.result.message, "无法重置");
  assert.equal((await center.status()).active_id, "chat");
  const reset = await center.newConversation({ source: "web" });
  await center.poll({ agent });
  await center.result({ job_id: reset.job_id, ok: true });
  assert.equal((await center.status()).active_id, "");
});

for (const editOk of [true, false]) {
  test("Telegram 长回复完整交付，编辑占位消息" + (editOk ? "成功" : "失败"), async t => {
    const { center } = await setup();
    const parts = [];
    center.env.TELEGRAM_BOT_TOKEN = "mock";
    t.mock.method(globalThis, "fetch", async (url, init) => {
      const ok = !url.endsWith("/editMessageText") || editOk;
      if (ok) parts.push(JSON.parse(init.body).text);
      return Response.json({ ok }, { status: ok ? 200 : 400 });
    });
    const { job_id } = await center.ask({
      source: "telegram", text: "问题", telegram: { chat_id: 123, message_id: 21 },
    });
    await center.poll({ agent });
    const answer = "我".repeat(3899) + "🎯" + "好".repeat(4600);
    await center.result({ job_id, progress: { text: answer } });
    assert.equal(parts.length, editOk ? 1 : 0, "进度只更新占位消息");
    parts.length = 0;
    await center.result({ job_id, ok: true, answer });
    assert.equal(parts.length, 3);
    assert.ok(parts.every(part => part.length <= 3900 && !/[\ud800-\udbff]$/.test(part)));
    assert.equal(parts.join("") === answer, true);
  });
}

test("桌面新建会话只清当前电脑的活动指针，Web 和 Telegram 仍可回看旧记录", async () => {
  const { center } = await setup();
  const target = { host_id: agent.host_id };
  await center.exchange({ ...target, conversation_id: "old", user_text: "旧话题", answer: "旧回复" });
  await center.exchange({ host_id: "other", conversation_id: "second", user_text: "另一台电脑" });
  await center.poll({ agent: { ...agent, conversation_id: "" } }); // 旧客户端没有重置标记
  assert.equal((await center.status(target)).active_id, "old");
  const reset = { agent: { ...agent, conversation_id: "", reset_conversation_id: "old" } };
  await center.poll(reset);
  assert.equal((await center.status(target)).active_id, "");
  assert.equal((await center.history(target)).conversation, null);
  const list = await center.conversations(target);
  assert.equal(list.active_id, "");
  assert.equal(list.conversations[0].id, "old");
  assert.equal((await center.status({ host_id: "other" })).active_id, "second");

  await center.importConversations({ ...target, active_id: "old", conversations: [{ id: "old" }] });
  assert.equal((await center.status(target)).active_id, "");
  await center.exchange({ ...target, conversation_id: "fresh", user_text: "新话题" });
  await center.poll(reset); // 重试上次轮询
  await center.exchange({ ...target, conversation_id: "old", user_text: "离线补发" });
  assert.equal((await center.status(target)).active_id, "fresh");
  assert.deepEqual((await center.conversation({ id: "old" })).conversation.messages.map(m => m.text),
    ["旧话题", "旧回复", "离线补发"]);
});

test("新旧客户端迟到的重置回执与旧任务完成都不能覆盖新对话", async () => {
  for (const marker of [{}, { reset_conversation_id: "old" }]) {
    const { center } = await setup();
    await center.exchange({ conversation_id: "old", user_text: "旧话题" });
    const ask = await center.ask({ text: "旧追问" });
    await center.poll({ agent });
    const reset = await center.newConversation();
    await center.poll({ agent });
    await center.exchange({ conversation_id: "new", user_text: "新话题" });
    await center.result({ job_id: reset.job_id, ok: true, ...marker });
    await center.result({ job_id: ask.job_id, ok: true, conversation_id: "old", answer: "迟到的回答" });
    assert.equal((await center.status()).active_id, "new");
    assert.equal((await center.history()).conversation.id, "new");
  }
});
