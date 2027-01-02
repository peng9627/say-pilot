import assert from "node:assert/strict";
import test from "node:test";
import { APP_HTML } from "./chat-html.mjs";

// 运行网页内嵌的请求与会话逻辑。用替身代替网络、页面渲染和定时启动。
function page(request) {
  const script = APP_HTML.match(/<script>([\s\S]*?)<\/script>/)[1];
  const setup = script.slice(0, script.indexOf("  init();"));
  const element = () => ({
    value: "", style: {}, classList: { toggle() {} },
    addEventListener() {}, querySelectorAll() { return []; }, focus() {}, remove() {}, firstChild: {},
  });
  return new Function("document", "localStorage", "apiMock", "element", `
    ${setup}
    const displayed = [];
    api = apiMock;
    sleep = async () => {};
    renderMessages = items => displayed.push(items);
    renderConversations = renderAttachmentList = () => {};
    appendMessage = element;
    updateStreamBubble = id => streamBubbles.set(id, element());
    hostId = 'machine'; activeId = 'chat';
    return {
      send, startNewChat, loadActiveMessages, openConversation, input, sendButton,
      loadStatus, statusText, displayed,
      get activeId() { return activeId; },
      get viewingId() { return viewingId; },
      get busy() { return isBusy(); },
      get attachments() { return selectedAttachments; },
      get streamCount() { return streamBubbles.size + streamActivities.size + streamTexts.size; },
    };
  `)({ getElementById: element }, { getItem() {} }, request, element);
}

test("轮询中断后释放流式状态，后续刷新能恢复服务器上的完整消息", async () => {
  let polls = 0;
  const ui = page(async path => {
    if (path === "/api/ask") return { ok: true, job_id: "j" };
    if (path === "/api/jobs/j") {
      if (++polls === 1) return { job: { status: "running", progress: { text: "片段" } } };
      throw new Error("断开");
    }
    if (path === "/api/status?host=machine") return { host_id: "machine", busy: false };
    return { conversation: { messages: [{ text: "完整回复" }] } };
  });
  ui.input.value = "请求";
  await ui.send();
  assert.equal(polls, 2);
  assert.equal(ui.input.value, "");
  assert.equal(ui.streamCount, 0);
  await ui.loadStatus();
  await ui.loadActiveMessages();
  assert.deepEqual(ui.displayed, [[{ text: "完整回复" }]]);
});

test("提交失败恢复文字与附件，不覆盖已输入的下一条草稿", async () => {
  for (const next of ["", "下一条"]) {
    const ui = page(async () => ({ ok: false, message: "队列已满" }));
    ui.input.value = "  原草稿  ";
    ui.attachments.push({ name: "备注.txt" });
    const submission = ui.send();
    ui.input.value = next;
    await submission;
    assert.equal(ui.busy, false);
    assert.equal(ui.input.value, next || "  原草稿  ");
    assert.deepEqual(ui.attachments, next ? [] : [{ name: "备注.txt" }]);
  }
});

test("历史请求和状态刷新晚于发送，不覆盖正在提交的对话", async () => {
  const submitted = Promise.withResolvers();
  const ui = page(async path => {
    if (path === "/api/ask") return submitted.promise;
    if (path === "/api/status?host=machine") return { host_id: "machine", busy: false };
    return { conversation: { messages: [{ text: "旧消息" }] } };
  });
  const active = ui.loadActiveMessages();
  const history = ui.openConversation("old");
  ui.input.value = "新问题";
  const sending = ui.send();
  await Promise.all([active, history, ui.loadStatus()]);
  assert.equal(ui.viewingId, "");
  assert.deepEqual(ui.displayed, []);
  assert.equal(ui.busy, true);
  submitted.resolve({ ok: false });
  await sending;
});

for (const ok of [true, false]) {
  test("新对话等待电脑确认，处理" + (ok ? "成功" : "失败"), async () => {
    const response = Promise.withResolvers();
    const calls = [];
    const ui = page(async path => {
      calls.push(path);
      if (path === "/api/new") return { ok: true, job_id: "reset" };
      if (path === "/api/jobs/reset") return response.promise;
      return { active_id: "", conversations: [] };
    });
    const resetting = ui.startNewChat();
    await Promise.resolve();
    assert.equal(ui.activeId, "chat");
    assert.equal(ui.sendButton.disabled, true);
    ui.input.value = "新问题";
    await ui.send();
    assert.deepEqual(calls, ["/api/new", "/api/jobs/reset"]);
    response.resolve({ job: { status: "done", result: { ok, message: "本机未能重置" } } });
    await resetting;
    assert.equal(ui.sendButton.disabled, false);
    assert.equal(ui.activeId, ok ? "" : "chat");
    assert.deepEqual(ui.displayed, ok ? [[]] : []);
    if (!ok) assert.match(ui.statusText.textContent, /本机未能重置/);
  });
}
