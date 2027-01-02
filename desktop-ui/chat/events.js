// 本地窗口由桥接事件驱动。流式状态独立于当前查看的历史记录。
let liveTurn = '';
let liveSource = 'desktop';
const queuedTurns = new Set();
const visibleInputs = new Set();
let localName = '本机';
let desktopReady = false;
let opening = false;
let backlog = [];
let lastDesktopHistory = '';

function updateDesktopHost(settings = {}) {
  hostId = 'desktop';
  const project = String(settings.project || '');
  const host = {
    ...settings, id: hostId, host_id: hostId, host_name: localName,
    project_path: project, project: project.split(/[\\/]/).pop(), online: true,
  };
  hosts = [host];
  currentStatus = host;
  agentOnline = true;
  renderHostOptions();
  renderHostInfo(host);
}

function desktopHistoryChanged(history) {
  const key = JSON.stringify(history);
  if (lastDesktopHistory === key) return false;
  lastDesktopHistory = key;
  return true;
}

async function syncDesktopHistory(force = false) {
  try {
    const version = viewVersion;
    if (!await loadConversations({ force }) || version !== viewVersion) return;
    if (!isBusy() && !viewingId) await loadActiveMessages({ force });
  } catch (err) {
    setStatus('读取记录失败', 'offline');
  }
}

function updateDesktopBusy() {
  brainRunActive = !!liveTurn || queuedTurns.size > 0;
  currentStatus = { ...currentStatus, busy: brainRunActive };
  setStatus(liveTurn ? '思考中' : queuedTurns.size ? '已排队' : '在线', brainRunActive ? 'busy' : 'online');
  applyComposerState();
}

function appendDesktopInput(item, turnId) {
  const attachments = Array.isArray(item.attachments) ? item.attachments : [];
  if (!item.text && !attachments.length) return;
  const key = JSON.stringify([turnId, item.at, item.text, attachments.map(file => file.name)]);
  if (visibleInputs.has(key)) return;
  visibleInputs.add(key);
  appendMessage('user', item.text || '', { source: item.source || 'desktop', at: item.at, attachments });
}

function finishStream(turnId) {
  streamTexts.delete(turnId);
  streamActivities.delete(turnId);
  streamBubbles.delete(turnId);
}

function clearDesktopTurns() {
  liveTurn = '';
  queuedTurns.clear();
  visibleInputs.clear();
  streamTexts.clear();
  streamActivities.clear();
  streamBubbles.clear();
  brainRunActive = false;
  if (currentStatus) currentStatus.busy = false;
}

function onDesktopEvent(event) {
  if (event.type === 'error' && event.fatal) {
    desktopReady = false;
    clearDesktopTurns();
    hostId = '';
    setStatus('本机服务已断开', 'offline');
    applyComposerState();
    return;
  }
  if (opening) { backlog.push(event); return; }
  if (event.type === 'snapshot') {
    if (!desktopReady) { void initDesktop(); return; }
    if (event.settings) updateDesktopHost(event.settings);
    renderApprovals(event.approvals || []);
    if (event.history && desktopHistoryChanged(event.history) && !resetting) void syncDesktopHistory();
    applyComposerState();
    return;
  }
  if (event.type === 'external.exchange') return; // 后续快照会带上持久化后的历史摘要。
  if (event.type === 'command_result' && event.action === 'reset_session' && event.ok && !resetting) {
    resetChatView();
    applyComposerState();
    return;
  }
  const id = String(event.turn_id || '');
  if (!id || !desktopReady) return;
  if (event.type === 'brain.turn.queued') {
    queuedTurns.add(id);
    appendDesktopInput(event, id);
    updateDesktopBusy();
  } else if (event.type === 'brain.turn.started') {
    queuedTurns.delete(id);
    liveTurn = id;
    liveSource = event.source || 'desktop';
    appendDesktopInput(event, id);
    updateDesktopBusy();
  } else if (event.type === 'brain.steer') {
    appendDesktopInput(event, id);
  } else if (event.type === 'brain.turn.completed') {
    queuedTurns.delete(id);
    if (id === liveTurn) {
      if (event.answer || streamTexts.get(id) || event.activities?.length) {
        updateStreamBubble(id, event.answer || streamTexts.get(id), event.activities || streamActivities.get(id));
      }
      liveTurn = '';
    }
    if (event.error) appendMessage('error', event.error);
    finishStream(id);
    updateDesktopBusy();
    if (!brainRunActive) {
      visibleInputs.clear();
      void syncDesktopHistory();
    }
  } else if (id === liveTurn && event.type === 'brain.text.delta') {
    const text = (streamTexts.get(id) || '') + (event.text || '');
    streamTexts.set(id, text);
    updateStreamBubble(id, text);
  } else if (id === liveTurn && event.type === 'brain.activity') {
    const activities = (streamActivities.get(id) || []).filter(item => item.activity_id !== event.activity_id);
    activities.push(event);
    streamActivities.set(id, activities.slice(-60));
    updateStreamBubble(id, streamTexts.get(id) || '', streamActivities.get(id));
  }
}

async function initDesktop() {
  if (opening) return;
  opening = true;
  try {
    const state = await bridgeCommand('get_chat_state');
    localName = state.host_name || '本机';
    updateDesktopHost(state.settings);
    renderApprovals(state.approvals || []);
    if (state.history) {
      desktopHistoryChanged(state.history);
      applyConversations(state.history, true);
      await loadActiveMessages({ force: true });
    }
    desktopReady = true;
    const active = state.active;
    if (active?.turn_id) {
      liveTurn = active.turn_id;
      liveSource = active.source || 'desktop';
      for (const item of active.inputs || []) appendDesktopInput(item, liveTurn);
      streamTexts.set(liveTurn, active.stream_text || '');
      streamActivities.set(liveTurn, active.activities || []);
      if (active.stream_text || active.activities?.length) {
        updateStreamBubble(liveTurn, active.stream_text, active.activities);
      }
    }
    updateDesktopBusy();
  } catch (err) {
    setStatus(err.message || '本机不可用', 'offline');
  } finally {
    opening = false;
    const events = backlog;
    backlog = [];
    if (desktopReady) events.forEach(onDesktopEvent);
  }
}

async function sendDesktop(draft, text, attachments) {
  if (pendingSends) return;
  viewVersion++;
  pendingSends++;
  applyComposerState();
  try {
    await bridgeCommand('ask', { text, attachments, source: 'desktop' });
    if (input.value === draft) input.value = '';
    selectedAttachments = selectedAttachments.filter(item => !attachments.includes(item));
    renderAttachmentList();
    autoGrow();
  } catch (err) {
    appendMessage('error', err.message || '发送失败');
    setStatus('发送失败', 'offline');
  } finally {
    pendingSends--;
    applyComposerState();
    if (!viewingId) input.focus();
    if (!brainRunActive) await syncDesktopHistory();
  }
}
