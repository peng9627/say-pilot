'use strict';

const { contextBridge } = require('electron');

const listeners = new Set();
const calls = [];
let rejectReset = false;
const history = {
  active_id: 'current',
  conversations: [
    { id: 'current', title: '进行中', message_count: 1000 },
    { id: 'archive', title: '历史对话', message_count: 1 },
  ],
};
const snapshot = {
  type: 'snapshot',
  sessions: [{
    session_key: 'desktop',
    project: 'codex · smoke',
    running: false,
    status: 'stopped',
    pinned: true,
  }],
  history,
  approvals: [],
  services: {
    cloud: { configured: false, started: false, running: false, url: '', error: '' },
  },
};

function emit(payload) {
  for (const listener of listeners) {
    listener(payload);
  }
}

contextBridge.exposeInMainWorld('__smoke', { emit, calls: () => calls, failNextReset: () => { rejectReset = true; } });
contextBridge.exposeInMainWorld('__SAY_PILOT__', {
  async invoke(command, args) {
    if (command !== 'send_bridge_command') return { ok: true };
    // 与主进程的 IPC 格式一致，只转发 payload 内的参数。
    const { action, payload = {} } = args;
    calls.push({ action, payload });
    switch (action) {
      case 'get_chat_state':
        return {
          ok: true, history, approvals: [], active: {}, host_name: '测试电脑',
          settings: { agent: 'codex', workspace: '/work', project: '/work/demo' },
        };
      case 'list_conversations':
        return { ok: true, history };
      case 'snapshot':
        emit(snapshot);
        return { ok: true, history };
      case 'get_conversation': {
        const item = history.conversations.find((entry) => entry.id === payload.conversation_id);
        if (!item) return { ok: false };
        const messages = Array.from({ length: item.message_count }, (_, i) => ({
          role: i % 2 ? 'assistant' : 'user', source: 'desktop', at: 1700000000 + i,
          text: item.title + i,
        }));
        return { ok: true, conversation: { ...item, messages } };
      }
      case 'reset_session':
        if (rejectReset) {
          rejectReset = false;
          return { ok: false, message: '模拟失败' };
        }
        history.active_id = '';
        return { ok: true, history };
      case 'get_settings':
        return { ok: true, settings: { workspace: '/work', state_dir: '/state' } };
      case 'apply_settings':
        return { ok: true, settings: payload };
      default:
        return { ok: true };
    }
  },
  onBridgeEvent(callback) {
    if (typeof callback !== 'function') return () => {};
    listeners.add(callback);
    return () => listeners.delete(callback);
  },
  onWindowCommand() {
    return () => {};
  },
});
