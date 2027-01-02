import assert from 'node:assert/strict';

// 由同一组共享脚本渲染长历史、实时增量和历史查看，命令只发送到模拟桥接。
async function chatFlow() {
  const byId = (id) => document.getElementById(id);
  const check = (ok, message) => { if (!ok) throw new Error(message); };
  const { calls, emit, failNextReset } = window.__smoke;
  const input = byId('input');
  const send = byId('send');
  const create = byId('composerNewChat');
  const live = byId('messages');
  const archive = byId('archive');
  const flush = () => new Promise((resolve) => setTimeout(resolve, 0));
  const waitFor = async (test, reason) => {
    const start = performance.now();
    while (!test()) {
      if (performance.now() - start > 10000) throw new Error(reason + ' / ' + byId('status').textContent);
      await flush();
    }
  };
  await waitFor(() => live.querySelectorAll('.bubble').length === 1000, '长会话加载失败');
  const rect = send.getBoundingClientRect();
  const adjacent = create.getBoundingClientRect();
  check(rect.bottom <= innerHeight && adjacent.width > 0 && adjacent.right <= rect.left
    && Math.abs(rect.top - adjacent.top) < 2, '新建会话和发送应并排可见');
  const first = live.querySelector('.bubble');
  const [current, previous] = document.querySelectorAll('.conv-open');
  current.focus();
  const key = (key) => document.activeElement.dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true }));
  key('End');
  check(document.activeElement === previous, 'End 键未移至末项');
  key('Home');
  check(document.activeElement === current, 'Home 键未移至首项');
  key('ArrowDown');
  check(document.activeElement === previous, '方向键未移动焦点');
  emit({ type: 'brain.turn.started', text: '当前问题', turn_id: 't1' });
  emit({ type: 'brain.text.delta', text: '第一段', turn_id: 't1' });
  check(first.isConnected, '流式增量重建了所有历史消息');
  previous.click();
  await waitFor(() => !archive.hidden && archive.textContent.includes('历史对话0'), '历史对话未加载');
  check(input.disabled && send.disabled && live.hidden, '历史对话应只读');
  input.value = '不能误发的草稿';
  input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
  check(!calls().some((call) => call.action === 'ask'), '历史对话误发到当前会话');
  emit({ type: 'brain.text.delta', text: '第二段', turn_id: 't1' });
  check(!archive.textContent.includes('第二段'), '当前回复出现在历史对话中');
  byId('backToActive').click();
  await flush();
  check(!input.disabled && !live.hidden && live.textContent.includes('第一段第二段'), '返回后实时回复丢失');
  emit({ type: 'brain.turn.queued', turn_id: 't2', text: '排队问题' });
  emit({ type: 'brain.turn.completed', turn_id: 't2', error: '排队已取消' });
  emit({ type: 'brain.text.delta', text: '第三段', turn_id: 't1' });
  check(live.textContent.includes('第一段第二段第三段'), '排队覆盖当前回复');
  emit({ type: 'brain.turn.completed', turn_id: 't1', answer: '第一段第二段第三段', ok: true });
  await flush();
  failNextReset();
  create.click();
  await flush();
  check(live.querySelector('.bubble') && byId('status').textContent.includes('模拟失败'), '新建失败时丢失原记录');
  create.click();
  byId('newChat').click();
  await flush();
  check(calls().filter(c => c.action === 'reset_session').length === 2, '新建会话重复提交');
  check(!live.querySelector('.bubble') && !input.disabled && input.value === '不能误发的草稿', '新建会话或草稿保留失败');
  input.value = '新消息';
  const files = new DataTransfer();
  files.items.add(new File(['附加内容'], 'note.txt', {type: 'text/plain'}));
  byId('fileInput').files = files.files;
  byId('fileInput').dispatchEvent(new Event('change'));
  await waitFor(() => byId('attachmentList').textContent.includes('note.txt'), '附件未完成读取');
  send.click();
  input.value = '下一条';
  await flush();
  check(input.value === '下一条', '回执覆盖新草稿');
  byId('settingsOpen').click();
  check(byId('settingsDialog').open, '无法打开共享设置');
  byId('settingsCancel').click();
  return calls().filter((call) => call.action === 'ask').map(({payload}) =>
    [payload.text, payload.attachments[0].name, payload.source]);
}

export async function verifyRendererFlow(window, file) {
  if (file !== 'chat/index.html') return;
  const results = await window.webContents.executeJavaScript(`(${chatFlow})()`);
  assert.deepEqual(results, [['新消息', 'note.txt', 'desktop']]);
}
