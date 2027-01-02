
  const messages = document.getElementById('messages');
  const archive = document.getElementById('archive');
  const composerNewChat = /** @type {HTMLButtonElement} */ (document.getElementById('composerNewChat'));
  const attachButton = /** @type {HTMLButtonElement} */ (document.getElementById('attach'));
  const main = document.getElementById('main');
  const input = /** @type {HTMLTextAreaElement} */ (document.getElementById('input'));
  const sendButton = /** @type {HTMLButtonElement} */ (document.getElementById('send'));
  const stopBrainButton = /** @type {HTMLButtonElement} */ (document.getElementById('stopBrain'));
  const statusText = document.getElementById('status');
  const statusDot = document.getElementById('dot');
  const meta = document.getElementById('meta');
  const convList = document.getElementById('convList');
  const newChatButton = /** @type {HTMLButtonElement} */ (document.getElementById('newChat'));
  const historyBanner = document.getElementById('historyBanner');
  const backButton = /** @type {HTMLButtonElement} */ (document.getElementById('backToActive'));
  const hostSelect = /** @type {HTMLSelectElement} */ (document.getElementById('hostSelect'));
  const settingsOpen = /** @type {HTMLButtonElement} */ (document.getElementById('settingsOpen'));
  const settingsDialog = /** @type {HTMLDialogElement} */ (document.getElementById('settingsDialog'));
  const settingsForm = document.getElementById('settingsForm');
  const settingsCancel = /** @type {HTMLButtonElement} */ (document.getElementById('settingsCancel'));
  const settingsSave = /** @type {HTMLButtonElement} */ (document.getElementById('settingsSave'));
  const settingsHost = document.getElementById('settingsHost');
  const settingAgent = /** @type {HTMLSelectElement} */ (document.getElementById('settingAgent'));
  const settingModel = /** @type {HTMLInputElement} */ (document.getElementById('settingModel'));
  const settingWorkspace = /** @type {HTMLInputElement} */ (document.getElementById('settingWorkspace'));
  const settingProject = /** @type {HTMLInputElement} */ (document.getElementById('settingProject'));
  const projectOptions = document.getElementById('projectOptions');
  const settingsStatus = document.getElementById('settingsStatus');
  const settingsError = document.getElementById('settingsError');
  const approvalsBox = document.getElementById('approvals');
  const fileInput = /** @type {HTMLInputElement} */ (document.getElementById('fileInput'));
  const attachmentList = document.getElementById('attachmentList');

  const SOURCE_LABELS = { desktop: '桌面', web: '网页', telegram: 'Telegram', cli: '命令行' };
  let hosts = [];
  let hostId = '';
  let preferredHost = desktopMode ? '' : localStorage.getItem('saypilot.host') || '';
  let currentStatus = null;
  let resetting = false;
  let viewVersion = 0;
  let brainRunActive = false;
  let stopJobId = '';
  let settingsSaving = false;
  let refreshing = false;
  let activeId = '';
  let viewingId = '';
  let conversations = [];
  let agentOnline = false;
  let lastHostSignature = '';
  let lastConversationSignature = '';
  let lastMessageSignature = '';
  let detailsRequest = 0;
  let settingsProjectInitial = '';
  let settingsAgentInitial = 'codex';
  let approvalsSignature = '';
  let pendingSends = 0;
  let streamBubbles = new Map();
  let streamTexts = new Map();
  let streamActivities = new Map();
  let selectedAttachments = [];

  function isBusy() {
    return resetting || brainRunActive || pendingSends > 0 || !!stopJobId;
  }

  function setStatus(text, state) {
    statusText.textContent = text;
    statusDot.classList.toggle('busy', state === 'busy');
    statusDot.classList.toggle('offline', state === 'offline');
  }

  function scrollToBottom() { main.scrollTop = main.scrollHeight; }
  function sourceLabel(source) { return SOURCE_LABELS[source] || source || '未知来源'; }
  function hostLabel(host) { return host ? (host.host_name || host.name || host.host_id || host.id || '未命名电脑') : ''; }
  function formatTime(ts) {
    const value = Number(ts || 0);
    if (!value) return '';
    const date = new Date(value * 1000);
    const current = new Date();
    const pad = (number) => String(number).padStart(2, '0');
    const clock = pad(date.getHours()) + ':' + pad(date.getMinutes());
    if (date.toDateString() === current.toDateString()) return clock;
    const day = (date.getMonth() + 1) + '月' + date.getDate() + '日 ' + clock;
    if (date.getFullYear() === current.getFullYear()) return day;
    return date.getFullYear() + '年' + day;
  }
  function makeBadge(source) {
    const span = document.createElement('span');
    span.className = 'badge ' + (SOURCE_LABELS[source] ? source : 'cli');
    span.textContent = sourceLabel(source);
    return span;
  }
  /** @param {HTMLElement | DocumentFragment} [target] */
  function appendMessage(role, text, info, target = messages, batch = false) {
    const empty = batch ? null : target.querySelector('.empty');
    if (empty) empty.remove();
    const bubble = document.createElement('div');
    bubble.className = 'bubble ' + role;
    const messageInfo = info && typeof info === 'object' ? info : {};
    const body = document.createElement('div');
    body.className = 'bubble-text';
    if (role === 'assistant') {
      body.classList.add('markdown');
      body.innerHTML = renderMarkdown(text);
    } else {
      body.textContent = text;
    }
    bubble.appendChild(body);
    const attachments = Array.isArray(messageInfo.attachments) ? messageInfo.attachments : [];
    if (attachments.length) {
      const attachmentBox = document.createElement('div');
      attachmentBox.className = 'message-attachments';
      for (const item of attachments) {
        const chip = document.createElement('div');
        chip.className = 'message-attachment';
        const label = document.createElement('span');
        label.textContent = attachmentKind(item) + ' · ' + String(item.name || '附件');
        chip.appendChild(label);
        attachmentBox.appendChild(chip);
      }
      bubble.appendChild(attachmentBox);
    }
    if (Array.isArray(messageInfo.activities) && messageInfo.activities.length) {
      updateActivityList(bubble, messageInfo.activities);
    }
    if (messageInfo.source || messageInfo.at) {
      const footer = document.createElement('div');
      footer.className = 'bubble-meta';
      if (messageInfo.source) footer.appendChild(makeBadge(messageInfo.source));
      const time = formatTime(messageInfo.at);
      if (time) { const stamp = document.createElement('span'); stamp.textContent = time; footer.appendChild(stamp); }
      if (footer.childNodes.length) bubble.appendChild(footer);
    }
    target.appendChild(bubble);
    if (!batch && !viewingId) scrollToBottom();
    return bubble;
  }
  function updateBubbleTime(bubble, info) {
    if (!bubble || !info) return;
    let footer = bubble.querySelector('.bubble-meta');
    if (!footer) {
      footer = document.createElement('div');
      footer.className = 'bubble-meta';
      bubble.appendChild(footer);
    }
    footer.textContent = '';
    if (info.source) footer.appendChild(makeBadge(info.source));
    const time = formatTime(info.at);
    if (time) {
      const stamp = document.createElement('span');
      stamp.textContent = time;
      footer.appendChild(stamp);
    }
    if (!footer.childNodes.length) footer.remove();
  }
  function updateActivityList(bubble, activities) {
    if (!bubble) return;
    const previous = bubble.querySelector('.activity-list');
    if (previous) previous.remove();
    const items = Array.isArray(activities) ? activities : [];
    if (!items.length) return;
    const list = document.createElement('div');
    list.className = 'activity-list';
    for (const item of items) {
      const row = document.createElement('div');
      row.className = 'activity-item';
      const head = document.createElement('div');
      head.className = 'activity-head';
      const status = document.createElement('span');
      status.className = 'activity-status ' + String(item.status || 'running');
      const title = document.createElement('span');
      title.className = 'activity-title';
      title.textContent = String(item.title || item.kind || '处理中');
      head.appendChild(status);
      head.appendChild(title);
      row.appendChild(head);
      if (item.summary) {
        const summary = document.createElement('div');
        summary.className = 'activity-summary';
        summary.textContent = String(item.summary);
        row.appendChild(summary);
      }
      list.appendChild(row);
    }
    const footer = bubble.querySelector('.bubble-meta');
    if (footer) bubble.insertBefore(list, footer);
    else bubble.appendChild(list);
  }
  function renderEmpty(target) {
    if (target.children.length) return;
    const box = document.createElement('div');
    box.className = 'empty';
    const title = document.createElement('h2');
    title.textContent = hostId ? '直接说需求，大脑来分配' : '还没有可用的电脑';
    const sub = document.createElement('p');
    sub.textContent = hostId
      ? 'Codex 或 Claude 会在所选电脑上执行任务，你可以随时补充要求。'
      : '在本机启动 say-pilot，等待它连上后再刷新即可。';
    box.appendChild(title); box.appendChild(sub);
    if (hostId) {
      const samples = document.createElement('div');
      samples.className = 'samples';
      for (const prompt of ['看看工作区里有哪些项目', '让 codex 检查 say-pilot 的测试并修复失败', '让 claude 审查 say-pilot 当前工作区的改动']) {
        const button = document.createElement('button');
        button.type = 'button'; button.textContent = prompt;
        button.addEventListener('click', () => { input.value = prompt; input.focus(); autoGrow(); });
        samples.appendChild(button);
      }
      box.appendChild(samples);
    }
    target.appendChild(box);
  }
  function renderMessages(items, target = messages) {
    const fragment = document.createDocumentFragment();
    for (const item of items || []) {
      if (!item || (!item.text && !(Array.isArray(item.attachments) && item.attachments.length))) continue;
      const role = item.role === 'user' ? 'user' : (item.role === 'error' ? 'error' : 'assistant');
      appendMessage(role, item.text, { source: item.source, at: item.at, attachments: item.attachments, activities: item.activities }, fragment, true);
    }
    target.replaceChildren(fragment);
    renderEmpty(target);
    if (!target.hidden) scrollToBottom();
  }
  function renderConversations() {
    const focusedRow = document.activeElement?.closest('.conv-item');
    const focusId = focusedRow?.getAttribute('data-id');
    const focusAction = document.activeElement?.classList.contains('conv-del') ? '.conv-del' : '.conv-open';
    convList.textContent = '';
    if (!conversations.length) {
      const empty = document.createElement('div'); empty.className = 'conv-empty';
      empty.textContent = hostId ? '还没有聊天记录。发一句话，就会出现在这里。' : '连接电脑后，这里会显示聊天记录。';
      convList.appendChild(empty); return;
    }
    const selectedId = viewingId || activeId;
    for (const item of conversations) {
      const row = document.createElement('div');
      row.className = 'conv-item' + (item.id === selectedId ? ' selected' : '');
      row.setAttribute('role', 'listitem');
      row.dataset.id = item.id;
      const select = document.createElement('button');
      select.type = 'button'; select.className = 'conv-open';
      select.title = item.title || '新对话';
      select.setAttribute('aria-label', select.title + (item.id === activeId ? '，当前会话' : ''));
      select.setAttribute('aria-current', String(item.id === selectedId));
      select.addEventListener('click', () => openConversation(item.id));
      row.appendChild(select);
      const head = document.createElement('div'); head.className = 'conv-head';
      const title = document.createElement('div'); title.className = 'conv-title'; title.textContent = item.title || '新对话';
      head.appendChild(title);
      if (item.id === activeId) { const tag = document.createElement('span'); tag.className = 'conv-tag'; tag.textContent = '当前'; head.appendChild(tag); }
      const remove = document.createElement('button');
      remove.type = 'button'; remove.className = 'conv-del'; remove.textContent = '删除'; remove.disabled = isBusy();
      remove.title = '删除会话 ' + (item.title || '');
      remove.setAttribute('aria-label', remove.title);
      remove.addEventListener('click', (event) => deleteConversation(item, event));
      head.appendChild(remove);
      row.appendChild(head);
      const metaRow = document.createElement('div'); metaRow.className = 'conv-meta';
      const sources = Array.isArray(item.sources) && item.sources.length ? item.sources : ['desktop'];
      for (const source of sources) metaRow.appendChild(makeBadge(source));
      const time = formatTime(item.updated_at);
      if (time) { const stamp = document.createElement('span'); stamp.textContent = time; metaRow.appendChild(stamp); }
      const count = document.createElement('span'); count.textContent = (item.message_count || 0) + ' 条'; metaRow.appendChild(count);
      row.appendChild(metaRow);
      convList.appendChild(row);
      if (item.id === focusId) (focusAction === '.conv-del' ? remove : select).focus({ preventScroll: true });
    }
  }
  function applyComposerState() {
    const readonly = !!viewingId;
    const unavailable = !hostId || resetting;
    historyBanner.hidden = !readonly;
    messages.hidden = readonly;
    archive.hidden = !readonly;
    if (!readonly && archive.firstChild) archive.textContent = '';
    input.disabled = readonly || settingsSaving || unavailable;
    fileInput.disabled = attachButton.disabled = readonly || settingsSaving || unavailable;
    sendButton.disabled = readonly || settingsSaving || unavailable || (desktopMode && pendingSends > 0);
    stopBrainButton.hidden = !brainRunActive && !stopJobId && !(currentStatus && currentStatus.busy);
    stopBrainButton.disabled = !!stopJobId;
    newChatButton.disabled = composerNewChat.disabled = isBusy() || settingsSaving || unavailable;
    hostSelect.disabled = desktopMode || isBusy() || settingsSaving || !hosts.length;
    settingsOpen.disabled = unavailable || settingsSaving;
    for (const remove of convList.querySelectorAll('button.conv-del')) {
      if (remove instanceof HTMLButtonElement) remove.disabled = isBusy() || settingsSaving;
    }
    input.placeholder = !hostId
      ? '还没有可用的电脑，请先启动本机 App'
      : readonly
        ? '正在查看历史会话，点击“回到当前对话”后可继续输入'
        : '告诉大脑要做什么，例如：让 codex 检查 say-pilot 的测试…';
  }
  function attachmentKind(item) {
    const name = String(item && item.name || '').toLowerCase();
    const mime = String(item && item.mime || '').toLowerCase();
    if (mime.startsWith('image/') || /\.(bmp|gif|heic|jpe?g|png|webp)$/.test(name)) return '图片';
    if (mime === 'application/pdf' || name.endsWith('.pdf')) return 'PDF';
    return '文件';
  }
  function renderAttachmentList() {
    attachmentList.textContent = '';
    attachmentList.hidden = !selectedAttachments.length;
    for (const [index, item] of selectedAttachments.entries()) {
      const chip = document.createElement('div');
      chip.className = 'attachment-chip';
      const label = document.createElement('span');
      label.textContent = attachmentKind(item) + ' · ' + item.name;
      chip.appendChild(label);
      const remove = document.createElement('button');
      remove.type = 'button';
      remove.textContent = '×';
      remove.setAttribute('aria-label', '移除 ' + item.name);
      remove.addEventListener('click', () => {
        selectedAttachments.splice(index, 1);
        renderAttachmentList();
      });
      chip.appendChild(remove);
      attachmentList.appendChild(chip);
    }
  }
  function readAttachment(file) {
    return new Promise((resolve, reject) => {
      if (file.size > 8 * 1024 * 1024) {
        reject(new Error(file.name + ' 超过 8 MB'));
        return;
      }
      const reader = new FileReader();
      reader.onload = () => resolve({
        name: file.name,
        mime: file.type || 'application/octet-stream',
        size: file.size,
        data: String(reader.result || ''),
      });
      reader.onerror = () => reject(new Error('读取附件失败：' + file.name));
      reader.readAsDataURL(file);
    });
  }
  async function chooseAttachments(event) {
    const files = Array.from(event.target.files || []);
    event.target.value = '';
    if (!files.length) return;
    if (selectedAttachments.length + files.length > 10) {
      setStatus('最多添加 10 个附件', 'offline');
      return;
    }
    try {
      const items = await Promise.all(files.map(readAttachment));
      selectedAttachments.push(...items);
      renderAttachmentList();
    } catch (err) {
      setStatus(err.message || '读取附件失败', 'offline');
    }
  }
  function autoGrow() { input.style.height = 'auto'; input.style.height = Math.min(input.scrollHeight, 260) + 'px'; }
  function hostQuery() { return hostId ? '?host=' + encodeURIComponent(hostId) : ''; }
  function approvalSourceLabel(item) {
    if (item.source === 'task' || item.task_id) return '任务：' + (item.task_name || item.task_id || '未命名');
    return '大脑';
  }
  function renderApprovals(items) {
    const list = items || [];
    const signature = JSON.stringify(list.map((item) => [item.id, item.title, item.summary, item.reason, item.expires_at]));
    if (signature === approvalsSignature) return;
    approvalsSignature = signature;
    approvalsBox.textContent = '';
    approvalsBox.hidden = !list.length;
    for (const item of list) {
      const card = document.createElement('div');
      card.className = 'approval-card';
      const body = document.createElement('div');
      body.className = 'approval-body';
      const title = document.createElement('div');
      title.className = 'approval-title';
      title.textContent = '需要审批 · ' + (item.title || item.kind || '操作');
      body.appendChild(title);
      const metaRow = document.createElement('div');
      metaRow.className = 'approval-meta';
      const parts = [approvalSourceLabel(item)];
      if (item.agent) parts.push(item.agent);
      if (item.project) parts.push('项目：' + item.project);
      if (item.host_name) parts.push('电脑：' + item.host_name);
      metaRow.textContent = parts.join(' · ');
      body.appendChild(metaRow);
      if (item.summary) {
        const summary = document.createElement('div');
        summary.className = 'approval-summary';
        summary.textContent = item.summary;
        body.appendChild(summary);
      }
      if (item.reason) {
        const reason = document.createElement('div');
        reason.className = 'approval-reason';
        reason.textContent = '原因：' + item.reason;
        body.appendChild(reason);
      }
      card.appendChild(body);
      const actions = document.createElement('div');
      actions.className = 'approval-actions';
      const accept = document.createElement('button');
      accept.type = 'button';
      accept.className = 'approval-accept';
      accept.textContent = '允许';
      const decline = document.createElement('button');
      decline.type = 'button';
      decline.className = 'approval-decline';
      decline.textContent = '拒绝';
      accept.addEventListener('click', () => decideApproval(item.id, 'accept', accept, decline));
      decline.addEventListener('click', () => decideApproval(item.id, 'decline', accept, decline));
      actions.appendChild(accept);
      actions.appendChild(decline);
      card.appendChild(actions);
      approvalsBox.appendChild(card);
    }
  }
  async function decideApproval(id, decision, acceptButton, declineButton) {
    acceptButton.disabled = true;
    declineButton.disabled = true;
    try {
      const data = await api('/api/approvals/decide', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: id, decision: decision, host: hostId }),
      });
      if (!data.ok) throw new Error(data.message || data.error || '审批失败');
      approvalsSignature = '';
      await loadApprovals();
    } catch (err) {
      approvalsSignature = '';
      await loadApprovals();
      if (err.message !== 'unauthorized') setStatus('审批失败', 'offline');
    }
  }
  async function loadApprovals() {
    if (desktopMode) {
      const state = await bridgeCommand('get_chat_state');
      renderApprovals(state.approvals || []);
      return;
    }
    if (!hostId) { renderApprovals([]); return; }
    const requestedHost = hostId;
    try {
      const data = await api('/api/approvals' + hostQuery());
      if (requestedHost !== hostId) return;
      renderApprovals(data.approvals || []);
    } catch (err) { /* 未登录时 api 已跳转 */ }
  }
  function renderHostOptions() {
    const signature = JSON.stringify(hosts.map((host) => [host.id, hostLabel(host), !!host.online, host.agent || '', host.project || '']));
    if (signature === lastHostSignature && hostSelect.querySelectorAll('option').length === Math.max(1, hosts.length)) {
      hostSelect.value = hostId;
      return;
    }
    lastHostSignature = signature;
    hostSelect.textContent = '';
    if (!hosts.length) {
      const option = document.createElement('option'); option.value = ''; option.textContent = '没有已连接电脑';
      hostSelect.appendChild(option); hostSelect.disabled = true;
      return;
    }
    for (const host of hosts) {
      const option = document.createElement('option');
      option.value = host.id;
      option.textContent = hostLabel(host) + ' · ' + (host.agent || 'codex') + (host.online ? '' : '（离线）');
      hostSelect.appendChild(option);
    }
    hostSelect.value = hostId;
  }
  async function loadHosts() {
    const data = await api('/api/hosts');
    if (hostId && (pendingSends || resetting || stopJobId || settingsSaving)) return false;
    hosts = Array.isArray(data.hosts) ? data.hosts : [];
    const previous = hostId;
    let chosen = '';
    if (hosts.some((host) => host.id === hostId)) chosen = hostId;
    else if (preferredHost && hosts.some((host) => host.id === preferredHost)) chosen = preferredHost;
    else if (hosts.length) chosen = (hosts.find((host) => host.online) || hosts[0]).id;
    hostId = chosen;
    renderHostOptions();
    if (previous !== hostId) {
      viewVersion++;
      brainRunActive = false;
      viewingId = '';
      activeId = '';
      lastConversationSignature = '';
      lastMessageSignature = '';
      approvalsSignature = '';
      renderMessages([]);
    }
    return previous !== hostId;
  }
  function renderHostInfo(data) {
    const parts = ['大脑：' + (data.agent || 'codex'), '模型：' + (data.brain_model || '默认')];
    if (data.project) parts.push('项目：' + data.project);
    meta.textContent = parts.join(' · ');
    meta.title = '工作区：' + (data.workspace || '');
  }
  async function loadStatus() {
    const requestedHost = hostId;
    try {
      const data = await api('/api/status' + hostQuery());
      if (requestedHost !== hostId || resetting) return;
      currentStatus = data;
      agentOnline = !!data.online;
      if (!data.host_id) {
        meta.textContent = '还没有电脑连接';
        meta.title = '';
        setStatus('没有电脑', 'offline');
      } else {
        renderHostInfo(data);
        if (data.busy) brainRunActive = true;
        else if (!pendingSends && !stopJobId) brainRunActive = false;
        if (isBusy()) setStatus('思考中', 'busy');
        else if (!agentOnline) setStatus('离线', 'offline');
        else setStatus('在线', 'online');
      }
      applyComposerState();
    } catch (err) {
      if (err.message !== 'unauthorized') setStatus('连接异常', 'offline');
    }
  }
  async function loadConversations(options) {
    const force = !!(options && options.force);
    const requestedHost = hostId;
    const version = viewVersion;
    const data = await api('/api/conversations' + hostQuery());
    if (requestedHost !== hostId || version !== viewVersion || resetting) return false;
    applyConversations(data, force);
    return true;
  }
  function applyConversations(data, force) {
    activeId = data.active_id || '';
    conversations = data.conversations || [];
    if (viewingId && !conversations.some((item) => item.id === viewingId)) viewingId = '';
    const signature = JSON.stringify({
      activeId: activeId,
      items: conversations.map((item) => [item.id, item.title, item.sources, item.updated_at, item.message_count]),
    });
    if (force || signature !== lastConversationSignature) {
      lastConversationSignature = signature;
      renderConversations();
      applyComposerState();
    }
  }
  async function loadActiveMessages(options) {
    const force = !!(options && options.force);
    if (viewingId || isBusy()) return;
    if (!activeId) {
      if (force || lastMessageSignature) { lastMessageSignature = ''; renderMessages([]); }
      return;
    }
    const requestedHost = hostId;
    const requestedConversation = activeId;
    const request = ++detailsRequest;
    const version = viewVersion;
    const stale = () => request !== detailsRequest || requestedHost !== hostId || requestedConversation !== activeId ||
      version !== viewVersion || viewingId || isBusy();
    try {
      const data = await api('/api/conversations/' + encodeURIComponent(requestedConversation));
      if (stale()) return;
      const items = (data.conversation && data.conversation.messages) || [];
      const signature = JSON.stringify([requestedConversation, items]);
      if (force || signature !== lastMessageSignature) {
        lastMessageSignature = signature;
        renderMessages(items);
      }
    } catch (err) {
      if (!stale() && force && err.message !== 'unauthorized') renderMessages([]);
    }
  }
  async function refresh(options) {
    const force = !!(options && options.force);
    if (desktopMode) { await syncDesktopHistory(force); return; }
    if (refreshing || settingsSaving || resetting) return;
    refreshing = true;
    try {
      const hostChanged = await loadHosts();
      await loadStatus();
      await loadApprovals();
      await loadConversations({ force: force || hostChanged });
      if (!isBusy() && !viewingId) await loadActiveMessages({ force: force || hostChanged });
    } catch (err) {
      if (err.message !== 'unauthorized') setStatus('连接异常', 'offline');
    } finally {
      refreshing = false;
    }
  }
  async function showActive() {
    if (resetting) return;
    const version = ++viewVersion;
    viewingId = ''; applyComposerState();
    try {
      if (await loadConversations({ force: true })) await loadActiveMessages({ force: true });
    } catch (err) {
      if (version === viewVersion) setStatus('读取记录失败', 'offline');
    }
    if (version === viewVersion) { scrollToBottom(); input.focus(); }
  }
  async function openConversation(id) {
    if (resetting || settingsSaving || (!desktopMode && isBusy())) return;
    if (id === activeId) { await showActive(); return; }
    const version = ++viewVersion;
    try {
      const data = await api('/api/conversations/' + encodeURIComponent(id));
      if (version !== viewVersion || resetting || (!desktopMode && isBusy())) return;
      viewingId = id; historyBanner.hidden = false;
      renderConversations(); applyComposerState();
      renderMessages((data.conversation && data.conversation.messages) || [], archive);
    } catch (err) {
      if (version === viewVersion && err.message !== 'unauthorized') setStatus('读取失败', 'offline');
    }
  }
  async function deleteConversation(item, event) {
    event.stopPropagation();
    if (isBusy() || settingsSaving) return;
    const name = item.title || '新对话';
    if (!window.confirm('删除会话“' + name + '”？此操作不可恢复。')) return;
    try {
      const data = await api('/api/conversations/delete', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: item.id, host: hostId }),
      });
      if (!data.ok) throw new Error(data.message || data.error || '删除失败');
      if (viewingId === item.id) viewingId = '';
      if (activeId === item.id) activeId = '';
      lastConversationSignature = '';
      lastMessageSignature = '';
      await loadConversations({ force: true });
      await loadActiveMessages({ force: true });
    } catch (err) {
      if (err.message !== 'unauthorized') window.alert('删除失败：' + err.message);
    }
  }
  function resetChatView() {
    viewVersion++;
    if (desktopMode) clearDesktopTurns();
    viewingId = ''; activeId = ''; lastConversationSignature = ''; lastMessageSignature = '';
    renderMessages([]);
    renderConversations();
  }
  async function startNewChat() {
    if (isBusy() || settingsSaving || !hostId) return;
    resetting = true;
    viewVersion++;
    applyComposerState();
    setStatus('等待电脑开启新对话…', 'busy');
    try {
      const data = await api('/api/new', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ host: hostId }),
      });
      const result = await commandResult(data);
      if (!result.ok) throw new Error(result.message || result.error || '开启新对话失败');
      resetChatView();
      setStatus(agentOnline ? '在线' : '离线', agentOnline ? 'online' : 'offline');
    } catch (err) {
      if (err.message !== 'unauthorized') setStatus('未确认新对话：' + err.message, 'offline');
    } finally {
      resetting = false;
      applyComposerState();
      renderConversations();
      if (!viewingId) input.focus();
    }
  }
  function sleep(ms) { return new Promise((resolve) => setTimeout(resolve, ms)); }
  async function pollJob(jobId, onProgress = undefined) {
    const started = Date.now();
    while (Date.now() - started < 600000) {
      const data = await api('/api/jobs/' + encodeURIComponent(jobId));
      if (data.ok === false) throw new Error(data.message || data.error || '读取任务失败');
      const job = data.job || {};
      if (job.status === 'done') return job.result || {};
      if (job.status === 'error') throw new Error(job.error || '处理失败');
      if (typeof onProgress === 'function') onProgress(data);
      await sleep(600);
    }
    throw new Error('等待电脑响应超时');
  }
  function updateStreamBubble(jobId, text, activities = undefined) {
    let bubble = streamBubbles.get(jobId);
    if (!bubble) {
      bubble = appendMessage('assistant', '', { source: desktopMode ? liveSource : 'web', at: Date.now() / 1000, activities: activities || [] });
      streamBubbles.set(jobId, bubble);
    }
    const body = bubble.querySelector('.bubble-text');
    body.classList.add('markdown');
    body.innerHTML = renderMarkdown(text || '');
    if (activities !== undefined) updateActivityList(bubble, activities);
    if (!viewingId) scrollToBottom();
    return bubble;
  }
  async function stopBrain() {
    if (stopJobId) return;
    stopBrainButton.disabled = true;
    stopJobId = 'requesting';
    applyComposerState();
    try {
      const data = await api('/api/stop', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ host: hostId }),
      });
      if (!data.ok) throw new Error(data.message || data.error || '停止失败');
      stopJobId = data.job_id || '';
      if (stopJobId) {
        const jobId = stopJobId;
        pollJob(jobId).then((result) => {
          if (!result.ok) throw new Error(result.message || result.error || '停止失败');
          brainRunActive = false;
          setStatus('已停止', 'online');
        }).catch((err) => {
          if (err.message !== 'unauthorized') setStatus('停止失败', 'offline');
        }).finally(async () => {
          if (stopJobId === jobId) stopJobId = '';
          applyComposerState();
          await refresh({ force: true });
        });
      } else {
        brainRunActive = false;
        stopJobId = '';
      }
    } catch (err) {
      if (err.message !== 'unauthorized') setStatus('停止失败', 'offline');
      stopJobId = '';
    } finally {
      stopBrainButton.disabled = false;
      applyComposerState();
    }
  }
  function openSettings() {
    if (!hostId) return;
    const host = hosts.find((item) => item.id === hostId) || currentStatus || {};
    settingsHost.textContent = '将应用到电脑：' + hostLabel(host);
    settingAgent.value = host.agent === 'claude' ? 'claude' : 'codex';
    settingsAgentInitial = settingAgent.value;
    settingModel.value = host.brain_model || '';
    settingWorkspace.value = host.workspace || '';
    const workspacePath = String(host.workspace || '').replace(/\/+$/, '');
    const projectPath = String(host.project_path || '').replace(/\/+$/, '');
    settingsProjectInitial = projectPath && projectPath !== workspacePath
      ? projectPath
      : (projectPath ? '' : String(host.project || ''));
    settingProject.value = settingsProjectInitial;
    projectOptions.textContent = '';
    for (const value of (host.projects || [])) {
      const option = document.createElement('option'); option.value = value; projectOptions.appendChild(option);
    }
    settingsStatus.textContent = '';
    settingsError.textContent = '';
    settingsDialog.showModal();
  }
  async function saveSettings(event) {
    event.preventDefault();
    if (settingsSaving || !hostId) return;
    const workspace = settingWorkspace.value.trim();
    if (!workspace) {
      settingsError.textContent = '请填写工作区路径。';
      settingWorkspace.focus();
      return;
    }
    settingsSaving = true; settingsSave.disabled = true; settingsCancel.disabled = true;
    settingsError.textContent = ''; settingsStatus.textContent = '正在提交设置…';
    applyComposerState();
    try {
      const data = await api('/api/settings', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          host: hostId,
          agent: settingAgent.value,
          brain_model: settingModel.value.trim(),
          workspace: workspace,
          project: settingProject.value.trim(),
        }),
      });
      if (!data.ok) throw new Error(data.message || data.error || '提交设置失败');
      settingsStatus.textContent = '等待所选电脑应用设置…';
      const result = await commandResult(data, (job) => {
        settingsStatus.textContent = job.online === false ? '电脑当前离线，设置任务已排队…' : '等待所选电脑应用设置…';
      });
      if (!result.ok) throw new Error(result.message || result.error || '应用设置失败');
      settingsStatus.textContent = result.message || '设置已更新';
      settingsDialog.close();
      if (desktopMode && result.settings) updateDesktopHost(result.settings);
      if (result.new_session) resetChatView();
    } catch (err) {
      if (err.message !== 'unauthorized') settingsError.textContent = err.message;
    } finally {
      settingsSaving = false; settingsSave.disabled = false; settingsCancel.disabled = false;
      if (!settingsDialog.open) await refresh({ force: true });
      applyComposerState();
    }
  }
  async function send() {
    const draft = input.value;
    const text = draft.trim();
    const attachments = selectedAttachments.slice();
    if ((!text && !attachments.length) || viewingId || !hostId || resetting || settingsSaving) return;
    if (desktopMode) {
      await sendDesktop(draft, text, attachments);
      return;
    }
    const at = Date.now() / 1000;
    viewVersion++;
    pendingSends++;
    brainRunActive = true;
    input.value = ''; selectedAttachments = []; renderAttachmentList(); autoGrow(); applyComposerState(); renderConversations();
    appendMessage('user', text, { source: 'web', at: at, attachments: attachments });
    const typing = appendMessage('typing', '正在交给所选电脑的大脑…');
    let jobId = '';
    setStatus('思考中', 'busy');
    try {
      const data = await api('/api/ask', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: text, host: hostId, attachments: attachments }),
      });
      if (!data.ok || !data.job_id) throw new Error(data.message || data.error || '提交失败');
      jobId = data.job_id;
      if (data.online === false) typing.firstChild.textContent = '电脑当前离线，消息已排队；上线后会自动处理…';
      applyComposerState();
      const result = await pollJob(jobId, (job) => {
        const progress = job.job && job.job.progress;
        if (progress && (progress.text || (Array.isArray(progress.activities) && progress.activities.length))) {
          typing.remove();
          const previousText = String(streamTexts.get(jobId) || '');
          const nextText = String(progress.text || '');
          const textSnapshot = nextText.length >= previousText.length ? nextText : previousText;
          streamTexts.set(jobId, textSnapshot);
          const activities = Array.isArray(progress.activities) ? progress.activities : (streamActivities.get(jobId) || []);
          streamActivities.set(jobId, activities);
          updateStreamBubble(jobId, textSnapshot, activities);
        } else {
          const target = typing.firstChild;
          target.textContent = job.online === false ? '电脑当前离线，消息已排队；上线后会自动处理…' : '大脑思考中…';
        }
      });
      typing.remove();
      if (result.steered) {
        setStatus('思考中', 'busy');
      } else {
        brainRunActive = false;
        if (!result.ok) setStatus('出错', 'offline');
        else setStatus(agentOnline ? '在线' : '离线', agentOnline ? 'online' : 'offline');
      }
      if (result.conversation_id) activeId = result.conversation_id;
      if (!result.ok && !result.steered) {
        appendMessage('error', result.message || result.error || '处理失败', { source: 'web', at: Date.now() / 1000 });
      } else if (!result.steered) {
        const bubble = streamBubbles.get(jobId);
        const streamed = String(streamTexts.get(jobId) || '');
        const answer = String(result.answer || '');
        const finalAnswer = answer || streamed;
        const finalActivities = Array.isArray(result.activities)
          ? result.activities.slice(-60)
          : (streamActivities.get(jobId) || []);
        if (bubble && (finalAnswer || finalActivities.length)) {
          const body = bubble.querySelector('.bubble-text');
          body.innerHTML = renderMarkdown(finalAnswer);
          updateActivityList(bubble, finalActivities);
          updateBubbleTime(bubble, { source: 'web', at: result.answer_at || Date.now() / 1000 });
        } else if (finalAnswer) {
          appendMessage('assistant', finalAnswer, { source: 'web', at: result.answer_at || Date.now() / 1000 });
        }
      }
    } catch (err) {
      typing.remove();
      brainRunActive = false;
      if (!jobId && !input.value && !selectedAttachments.length) {
        input.value = draft;
        selectedAttachments = attachments;
        autoGrow();
        renderAttachmentList();
      }
      if (err.message !== 'unauthorized') {
        const prefix = jobId ? '消息已提交，读取进度失败：' : '未确认提交：';
        appendMessage('error', prefix + err.message, { source: 'web', at: Date.now() / 1000 });
        setStatus('连接异常', 'offline');
      }
      return;
    } finally {
      pendingSends--;
      streamTexts.delete(jobId);
      streamActivities.delete(jobId);
      streamBubbles.delete(jobId);
      applyComposerState(); renderConversations(); if (!viewingId) input.focus();
    }
    if (!isBusy()) {
      try {
        await loadConversations({ force: true });
        await loadActiveMessages();
      } catch (err) {
        if (err.message !== 'unauthorized') setStatus('聊天记录同步失败', 'offline');
      }
    }
  }
  sendButton.addEventListener('click', send);
  stopBrainButton.addEventListener('click', stopBrain);
  attachButton.addEventListener('click', () => fileInput.click());
  fileInput.addEventListener('change', chooseAttachments);
  input.addEventListener('input', autoGrow);
  input.addEventListener('keydown', (event) => { if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) { event.preventDefault(); send(); } });
  document.getElementById('logout').addEventListener('click', async () => {
    if (desktopMode) { window.close(); return; }
    try { await fetch('/api/logout', { method: 'POST', credentials: 'same-origin' }); } catch (err) {}
    location.href = '/';
  });
  newChatButton.addEventListener('click', startNewChat);
  composerNewChat.addEventListener('click', startNewChat);
  convList.addEventListener('keydown', event => {
    if (event.key === 'Escape') { event.preventDefault(); showActive(); return; }
    const keys = { ArrowUp: -1, ArrowLeft: -1, ArrowDown: 1, ArrowRight: 1, Home: -Infinity, End: Infinity };
    if (!(event.key in keys) || event.altKey || event.ctrlKey || event.metaKey) return;
    const buttons = Array.from(convList.querySelectorAll('.conv-open'));
    if (!(event.target instanceof Element)) return;
    const current = event.target.closest('.conv-item')?.querySelector('.conv-open');
    const index = buttons.indexOf(current);
    if (index < 0) return;
    event.preventDefault();
    const next = buttons[Math.min(buttons.length - 1, Math.max(0, index + keys[event.key]))];
    if (next instanceof HTMLElement) next.focus();
  });
  backButton.addEventListener('click', showActive);
  hostSelect.addEventListener('change', async () => {
    if (isBusy() || settingsSaving) { hostSelect.value = hostId; return; }
    viewVersion++;
    hostId = hostSelect.value;
    preferredHost = hostId;
    localStorage.setItem('saypilot.host', hostId);
    viewingId = ''; activeId = ''; lastConversationSignature = ''; lastMessageSignature = '';
    approvalsSignature = '';
    renderMessages([]);
    await refresh({ force: true });
  });
  settingsOpen.addEventListener('click', openSettings);
  settingsCancel.addEventListener('click', () => settingsDialog.close());
  settingsForm.addEventListener('submit', saveSettings);
  settingAgent.addEventListener('change', () => {
    if (settingAgent.value !== settingsAgentInitial) settingModel.value = '';
  });
  settingWorkspace.addEventListener('input', () => {
    if (settingProject.value.trim() === settingsProjectInitial) settingProject.value = '';
  });
  settingsDialog.addEventListener('cancel', (event) => { if (settingsSaving) event.preventDefault(); });
  init();
  async function init() {
    applyComposerState();
    if (desktopMode) {
      const unsubscribe = desktopBridge.onBridgeEvent(onDesktopEvent);
      window.addEventListener('pagehide', unsubscribe, { once: true });
      await initDesktop();
    } else {
      await refresh({ force: true });
      setInterval(() => { if (!document.hidden) refresh(); }, 2000);
    }
  }
