// Electron 直接使用当前桌面进程的 JSONL 桥接。浏览器只连接同源的 Worker。
const desktopBridge = globalThis.window?.__SAY_PILOT__;
const desktopMode = !!desktopBridge;

async function bridgeCommand(action, payload = {}) {
  const response = await desktopBridge.invoke('send_bridge_command', { action, payload });
  if (!response || response.ok === false) {
    throw new Error(response?.message || response?.error || '桌面服务暂不可用');
  }
  return response;
}

async function api(path, options = {}) {
  if (!desktopMode) {
    const response = await fetch(path, { credentials: 'same-origin', ...options });
    if (response.status === 401) { location.href = '/'; throw new Error('unauthorized'); }
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.message || ('请求失败：' + response.status));
    return data;
  }
  const body = options.body ? JSON.parse(options.body) : {};
  const route = path.split('?')[0];
  switch (route) {
    case '/api/conversations':
      return (await bridgeCommand('list_conversations', { limit: 200 })).history;
    case '/api/conversations/delete':
      return bridgeCommand('delete_conversation', { conversation_id: body.id });
    case '/api/new':
      return bridgeCommand('reset_session');
    case '/api/stop':
      return bridgeCommand('stop_brain');
    case '/api/approvals/decide':
      return bridgeCommand('decide_approval', { approval_id: body.id, decision: body.decision });
    case '/api/settings': {
      const { agent, brain_model, workspace, project } = body;
      return bridgeCommand('apply_settings', { agent, brain_model, workspace, project });
    }
    default:
      if (route.startsWith('/api/conversations/')) {
        return bridgeCommand('get_conversation', { conversation_id: decodeURIComponent(route.split('/').pop()) });
      }
      throw new Error('未知桌面操作');
  }
}

// 本地命令直接返回最终结果，Worker 的异步命令等待目标电脑确认。
async function commandResult(data, onProgress = undefined) {
  if (!data.ok) throw new Error(data.message || data.error || '操作失败');
  if (data.job_id) return pollJob(data.job_id, onProgress);
  if (desktopMode) return data;
  throw new Error('未收到电脑任务编号');
}
