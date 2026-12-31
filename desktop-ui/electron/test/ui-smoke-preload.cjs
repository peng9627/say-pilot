'use strict';

const { contextBridge } = require('electron');

const listeners = new Set();
const snapshot = {
  type: 'snapshot',
  sessions: [{
    session_key: 'desktop',
    project: 'codex · smoke',
    running: false,
    status: 'stopped',
    pinned: true,
  }],
  history: { active_id: '', conversations: [], conversation: null },
  approvals: [],
  services: {
    cloud: { configured: false, started: false, running: false, url: '', error: '' },
    local_web: { configured: false, running: false, url: '', error: '' },
  },
};

function emit(payload) {
  for (const listener of listeners) {
    listener(payload);
  }
}

contextBridge.exposeInMainWorld('__SAY_PILOT__', {
  invoke(command, payload) {
    if (command === 'send_bridge_command' && payload && payload.action === 'snapshot') {
      setTimeout(() => emit(snapshot), 0);
    }
    if (command === 'send_bridge_command' && payload && payload.action === 'get_settings') {
      return Promise.resolve({ ok: true, settings: {} });
    }
    return Promise.resolve({ ok: true });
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
