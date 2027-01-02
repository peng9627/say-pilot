import assert from 'node:assert/strict';

// 在测试窗口内运行，所有命令只进入模拟桥接，不读写用户的设置、会话或麦克风。
async function detailFlow() {
  const byId = (id) => document.getElementById(id);
  const check = (ok, reason) => { if (!ok) throw new Error(reason); };
  const flush = () => new Promise((resolve) => setTimeout(resolve, 0));
  const panel = byId('detailPanel');
  const opener = byId('brandButton');
  if (panel.inert) opener.click();
  check(opener.getAttribute('aria-expanded') === 'true' && !panel.inert, '详情面板没有展开');
  check(matchMedia('(prefers-reduced-motion: reduce)').matches, '窗口测试未启用减少动态效果');
  check(!panel.getAnimations({ subtree: true }).length, '减少动态效果时仍在执行展开动画');
  const scroll = panel.querySelector('.detail-scroll');
  const actions = panel.querySelector('.detail-actions');
  check(scroll.scrollHeight > scroll.clientHeight && actions.getBoundingClientRect().bottom <= innerHeight,
    '小屏详情窗需能独立滚动内容并显示底部操作');

  const text = byId('exchangeInput');
  const files = byId('exchangeAttachmentInput');
  const send = byId('exchangeSendButton');
  const create = byId('exchangeNewConversationButton');
  const status = byId('exchangeStatus');
  const shortcut = () => text.dispatchEvent(new KeyboardEvent('keydown', {
    key: 'Enter', ctrlKey: true, bubbles: true, cancelable: true,
  }));
  send.scrollIntoView({ block: 'center' });
  const box = send.getBoundingClientRect();
  const adjacent = create.getBoundingClientRect();
  check(adjacent.width > 0 && adjacent.right <= box.left && Math.abs(adjacent.top - box.top) < 1
    && box.right <= innerWidth && box.bottom <= actions.getBoundingClientRect().top,
    '新建会话与发送按钮应并排可见');

  text.value = '第一条';
  send.click();
  check(create.disabled, '等待发送回执时仍能重置会话');
  create.click();
  text.value = '下一条';
  const selection = new DataTransfer();
  selection.items.add(new File(['新附件'], 'next.txt'));
  files.files = selection.files;
  files.dispatchEvent(new Event('change'));
  await flush();
  check(status.textContent === '已发送' && text.value === '下一条' && files.files[0]?.name === 'next.txt',
    '发送回执覆盖了下一条草稿或附件');

  window.__smoke.failNextReset();
  create.click();
  await flush();
  check(status.textContent === '新建失败' && !byId('detailError').hidden && !create.disabled && !send.disabled,
    '新建会话失败后没有显示错误或恢复操作');
  check(text.value === '下一条' && files.files[0]?.name === 'next.txt', '新建会话失败时清空了草稿或附件');

  create.click();
  check(create.disabled && send.disabled, '等待新会话确认时必须阻止重复请求');
  create.click();
  shortcut();
  text.value = '修改后的草稿';
  await flush();
  check(status.textContent === '已新建会话' && !create.disabled && !send.disabled, '重置确认后没有恢复操作');
  check(text.value === '修改后的草稿' && files.files[0]?.name === 'next.txt', '重置会话丢失了草稿或附件');
  files.value = '';
  files.dispatchEvent(new Event('change'));
  text.focus();
  shortcut();
  await flush();
  check(!text.value && status.textContent === '已发送', '键盘发送失败');
  text.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
  check(panel.inert && opener.getAttribute('aria-expanded') === 'false' && document.activeElement === opener,
    '收起详情面板后焦点没有返回入口');
  return window.__smoke.calls()
    .filter(({ action }) => ['ask', 'reset_session'].includes(action))
    .map(({ action, payload }) => [action, payload.text || '']);
}

function settingsFlow() {
  const byId = (id) => document.getElementById(id);
  byId('agentInput').value = 'claude';
  byId('modelInput').value = ' test-model ';
  byId('projectInput').value = '示例项目';
  byId('projectInput').dispatchEvent(new Event('input', { bubbles: true }));
  window.__smoke.emit({ type: 'snapshot', settings: { project: '后台旧项目' } });
  byId('saveButton').click();
  return window.__smoke.calls().find((call) => call.action === 'apply_settings')?.payload;
}

async function settingsLayout() {
  await document.fonts.ready;
  document.getElementById('workspaceInput').value = '/work/' + '很长的路径/'.repeat(30);
  const lines = (element) => {
    const range = document.createRange();
    range.selectNodeContents(element);
    return Array.from(range.getClientRects(), (rect) => rect.width);
  };
  if (document.documentElement.scrollWidth > innerWidth) throw new Error('设置页存在横向溢出');
  for (const button of document.querySelectorAll('.path-button')) {
    if (lines(button).length !== 1 || button.scrollWidth > button.clientWidth) {
      throw new Error('路径选择按钮文本换行或裁切');
    }
  }
  const caption = document.querySelector('.settings-caption');
  if (lines(caption).at(-1) <= parseFloat(getComputedStyle(caption).fontSize) * 1.1) {
    throw new Error('设置页说明文字末行只有一个字');
  }
}

export async function verifyPanelFlow(window, file) {
  const run = (flow) => window.webContents.executeJavaScript(`(${flow})()`);
  if (file === 'index.html') {
    assert.deepEqual(await run(detailFlow), [
      ['ask', '第一条'], ['reset_session', ''], ['reset_session', ''], ['ask', '修改后的草稿'],
    ]);
  }
  if (file === 'settings.html') {
    assert.deepEqual(await run(settingsFlow), {
      agent: 'claude', brain_model: 'test-model', workspace: '/work',
      project: '示例项目', state_dir: '/state',
    });
    const zoom = window.webContents.getZoomFactor();
    try {
      window.setContentSize(760, 590);
      await run(settingsLayout);
      window.setContentSize(620, 470);
      window.webContents.setZoomFactor(1.25);
      await run(settingsLayout);
    } finally {
      window.webContents.setZoomFactor(zoom);
    }
  }
}
