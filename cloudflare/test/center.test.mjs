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
