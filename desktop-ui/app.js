(function () {
  "use strict";

  const state = {
    sessions: new Map(),
    selectedKey: "",
    detailOpen: false,
    pointerInside: false,
    panelTransitioning: false,
    pendingPointerLeave: null,
    hoverSuppressed: false,
    connected: false,
    preview: false,
    actionPending: false,
    pendingLabel: "",
    actionError: "",
    windowDrag: null,
    approvals: [],
    selectedApprovalId: "",
    services: {
      cloud: { configured: false, started: false, running: false, url: "", error: "" },
    },
    exchangeAttachments: [],
    externalEvent: null,
  };

  /** @type {Record<string, any>} */
  const elements = {
    app: document.getElementById("app"),
    compactBar: document.querySelector(".compact-bar"),
    brandButton: document.getElementById("brandButton"),
    messageButton: document.getElementById("messageButton"),
    messageText: document.getElementById("messageText"),
    dragHandle: document.querySelector(".drag-handle"),
    statusDot: document.getElementById("statusDot"),
    toggleButton: document.getElementById("toggleButton"),
    toggleIcon: document.getElementById("toggleIcon"),
    compactHideButton: document.getElementById("compactHideButton"),
    compactQuitButton: document.getElementById("compactQuitButton"),
    detailPanel: document.getElementById("detailPanel"),
    detailTitle: document.getElementById("detailTitle"),
    sessionSelect: document.getElementById("sessionSelect"),
    detailStatus: document.getElementById("detailStatus"),
    deliveryStatus: document.getElementById("deliveryStatus"),
    partialText: document.getElementById("partialText"),
    latestText: document.getElementById("latestText"),
    providerText: document.getElementById("providerText"),
    responseText: document.getElementById("responseText"),
    responseMeta: document.getElementById("responseMeta"),
    activityCard: document.getElementById("activityCard"),
    activityMeta: document.getElementById("activityMeta"),
    activityText: document.getElementById("activityText"),
    externalCard: document.getElementById("externalCard"),
    externalMeta: document.getElementById("externalMeta"),
    externalText: document.getElementById("externalText"),
    approvalCard: document.getElementById("approvalCard"),
    approvalMeta: document.getElementById("approvalMeta"),
    approvalText: document.getElementById("approvalText"),
    approvalAcceptButton: document.getElementById("approvalAcceptButton"),
    approvalDeclineButton: document.getElementById("approvalDeclineButton"),
    settingsButton: document.getElementById("settingsButton"),
    detailError: document.getElementById("detailError"),
    detailToggleButton: document.getElementById("detailToggleButton"),
    stopBrainButton: document.getElementById("stopBrainButton"),
    exchangeInput: document.getElementById("exchangeInput"),
    exchangeAttachmentInput: document.getElementById("exchangeAttachmentInput"),
    exchangeAttachmentNames: document.getElementById("exchangeAttachmentNames"),
    exchangeNewConversationButton: document.getElementById("exchangeNewConversationButton"),
    exchangeSendButton: document.getElementById("exchangeSendButton"),
    exchangeStatus: document.getElementById("exchangeStatus"),
    localAppWindowButton: document.getElementById("localAppWindowButton"),
    cloudWebStatus: document.getElementById("cloudWebStatus"),
    cloudWebOpenButton: document.getElementById("cloudWebOpenButton"),
    interruptButton: document.getElementById("interruptButton"),
    closeSessionButton: document.getElementById("closeSessionButton"),
  };

  let collapseTimer = null;
  let panelTransitionTimer = null;
  let nativeEventCleanup = [];
  let detailOpener = elements.brandButton;
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");

  function clearNativeEventListeners() {
    const cleanup = nativeEventCleanup;
    nativeEventCleanup = [];
    for (const remove of cleanup) {
      try {
        remove();
      } catch (_error) {
        // 页面卸载时监听器可能已经由宿主清理，忽略重复清理即可。
      }
    }
  }

  function rememberNativeEventCleanup(remove) {
    if (typeof remove === "function") {
      nativeEventCleanup.push(remove);
    }
  }

  function currentSession() {
    return state.sessions.get(state.selectedKey) || null;
  }

  function eventSession(payload) {
    const key = String(payload && payload.session_key || "desktop");
    return state.sessions.get(key) || null;
  }

  function compactText(session) {
    if (state.actionPending) {
      return state.pendingLabel || "正在处理…";
    }
    if (state.actionError) {
      return state.actionError;
    }
    if (!session) {
      return state.preview ? "预览模式 · 点击图标查看详情" : "等待会话 · 点击图标查看详情";
    }
    const result = session.last_result;
    let response = "";
    if (result && typeof result === "object") {
      response = result.message || result.answer || "";
    }
    if (session.last_error || session.error) {
      return session.message || session.last_error || session.error;
    }
    if (session.last_event === "stopped") {
      return "已暂停 · 点击开始监听";
    }
    if (session.last_event === "answer" || session.last_event === "delta") {
      if (response) {
        return response;
      }
    }
    if (session.partial_transcript) {
      return session.partial_transcript;
    }
    if (session.last_transcript) {
      return session.last_transcript;
    }
    if (response) {
      return response;
    }
    if (session.sending) {
      return "正在生成回复 · 请稍候";
    }
    if (session.transcribing) {
      return "正在识别 · 请稍候";
    }
    if (session.running) {
      return "正在监听 · 静音时不发请求";
    }
    return "已暂停 · 点击开始监听";
  }

  function sessionStatus(session) {
    if (!session) {
      return "等待会话";
    }
    if (session.error || session.last_error) {
      return session.message || session.last_error || session.error;
    }
    if (session.sending) {
      return "正在发送";
    }
    if (session.transcribing) {
      return "正在识别";
    }
    if (session.running) {
      return "正在监听";
    }
    return "已暂停";
  }

  function displaySessionName(session) {
    if (!session) {
      return "语音会话";
    }
    const project = String(session.project || "未命名项目").trim();
    return project || "语音会话";
  }

  function updateButtonState(session) {
    const running = Boolean(session && session.running);
    const busy = state.actionPending || Boolean(session && (session.transcribing || session.sending));
    elements.toggleButton.disabled = state.actionPending;
    elements.toggleButton.classList.toggle("running", running);
    elements.toggleIcon.textContent = running ? "Ⅱ" : "▶";
    elements.toggleButton.title = running ? "暂停监听" : "开始监听";
    elements.toggleButton.setAttribute("aria-label", running ? "暂停监听" : "开始监听");
    elements.statusDot.className = "status-dot";
    if (state.actionError || (session && (session.error || session.last_error))) {
      elements.statusDot.classList.add("error");
    } else if (busy) {
      elements.statusDot.classList.add("busy");
    } else if (running) {
      elements.statusDot.classList.add("listening");
    }
  }

  function islandState(session) {
    if (state.actionError || (session && (session.error || session.last_error))) {
      return "error";
    }
    if (state.actionPending || (session && session.sending)) {
      return "sending";
    }
    if (session && session.transcribing) {
      return "transcribing";
    }
    if (session && session.running) {
      return "listening";
    }
    return "idle";
  }

  function syncIslandState(session) {
    const nextState = islandState(session);
    if (elements.app.dataset.islandState === nextState) {
      return;
    }
    elements.app.dataset.islandState = nextState;
    if (reducedMotion.matches) return;
    elements.app.classList.remove("island-state-change");
    void elements.app.offsetWidth;
    elements.app.classList.add("island-state-change");
    window.setTimeout(() => {
      elements.app.classList.remove("island-state-change");
    }, 520);
  }

  function setMessageText(value) {
    const nextText = value || "";
    if (elements.messageText.textContent === nextText) {
      return;
    }
    if (reducedMotion.matches) {
      elements.messageText.textContent = nextText;
      return;
    }
    elements.messageText.classList.remove("message-swap");
    void elements.messageText.offsetWidth;
    elements.messageText.textContent = nextText;
    elements.messageText.classList.add("message-swap");
    window.setTimeout(() => {
      elements.messageText.classList.remove("message-swap");
    }, 260);
  }

  function setText(element, value, muted) {
    element.textContent = value || "";
    element.classList.toggle("muted", Boolean(muted));
  }

  function renderSessionSelect() {
    const sessions = Array.from(state.sessions.values());
    elements.sessionSelect.replaceChildren();
    if (!sessions.length) {
      const option = document.createElement("option");
      option.value = "";
      option.textContent = "等待会话";
      elements.sessionSelect.append(option);
      elements.sessionSelect.disabled = true;
      return;
    }
    elements.sessionSelect.disabled = false;
    for (const session of sessions) {
      const option = document.createElement("option");
      option.value = session.session_key || "";
      option.textContent = `${displaySessionName(session)} · ${sessionStatus(session)}`;
      option.selected = option.value === state.selectedKey;
      elements.sessionSelect.append(option);
    }
  }

  function formatHistoryTime(value) {
    const stamp = Number(value);
    if (!Number.isFinite(stamp) || stamp <= 0) {
      return "";
    }
    try {
      return new Intl.DateTimeFormat("zh-CN", {
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        hour12: false,
      }).format(new Date(stamp * 1000));
    } catch (_error) {
      return "";
    }
  }

  function historySourceLabel(source) {
    const labels = { desktop: "桌面版", web: "网页", telegram: "Telegram", cli: "命令行" };
    return labels[String(source || "")] || String(source || "");
  }

  function formatInputPreview(text, attachments) {
    const message = String(text || "").trim();
    const names = Array.isArray(attachments)
      ? attachments.map((item) => String(item && item.name || "附件")).filter(Boolean)
      : [];
    const attachmentText = names.length ? `附件：${names.join("、")}` : "";
    return [message, attachmentText].filter(Boolean).join(" · ");
  }

  function render() {
    const session = currentSession();
    const selectedAgent = state.services && state.services.agents
      ? String(state.services.agents.selected || "")
      : "";
    const agentStatus = selectedAgent && state.services.agents[selectedAgent];
    const agentError = agentStatus && !agentStatus.available
      ? `找不到 ${selectedAgent} 命令行，请安装后重启桌面应用`
      : "";
    const errorText = state.actionError
      || (session && (session.message || session.last_error || session.error))
      || agentError
      || "";
    setMessageText(compactText(session));
    syncIslandState(session);
    elements.detailTitle.textContent = displaySessionName(session);
    elements.detailStatus.textContent = state.actionPending
      ? state.pendingLabel || "正在处理…"
      : state.actionError || sessionStatus(session);
    elements.detailStatus.className = "detail-status";
    if (!session && !state.actionPending && !state.actionError) {
      elements.detailStatus.classList.add("muted");
    } else if (state.actionError || (session && (session.error || session.last_error))) {
      elements.detailStatus.classList.add("error");
    }
    const partial = session && session.partial_transcript;
    setText(elements.partialText, partial || "等待你说话…", !partial);
    const latest = session && session.last_transcript;
    setText(elements.latestText, latest || "还没有识别内容", !latest);
    elements.providerText.textContent = session && session.stt_provider ? session.stt_provider : "";
    const result = session && session.last_result;
    let response = "等待大脑回复";
    let responseMeta = "";
    if (result && typeof result === "object") {
      response = result.message || result.answer || result.error || response;
      responseMeta = result.ok === false ? "失败" : result.streaming ? "生成中" : result.woke === false ? "已排队" : "已发送";
    }
    setText(elements.responseText, response, response === "等待大脑回复");
    elements.responseMeta.textContent = responseMeta;
    elements.deliveryStatus.textContent = session && session.sending ? "生成中" : "";
    const activities = session && Array.isArray(session.activities) ? session.activities : [];
    elements.activityCard.hidden = !activities.length;
    elements.activityMeta.textContent = activities.length ? `${activities.length} 项` : "";
    elements.activityText.replaceChildren();
    for (const activity of activities) {
      const item = document.createElement("div");
      item.className = "activity-item";
      const title = String(activity && activity.title || "处理中");
      const summary = String(activity && activity.summary || "");
      const status = String(activity && activity.status || "running");
      item.textContent = [title, summary, status].filter(Boolean).join(" · ");
      elements.activityText.append(item);
    }
    const external = state.externalEvent;
    elements.externalCard.hidden = !external;
    if (external) {
      const source = historySourceLabel(external.source);
      const stamp = formatHistoryTime(external.answer_at || external.user_at || external.at);
      elements.externalMeta.textContent = [source, stamp].filter(Boolean).join(" · ");
      const input = formatInputPreview(external.user_text, external.attachments);
      const output = external.error
        ? `大脑出错：${String(external.error)}`
        : String(external.answer || "");
      const externalActivities = Array.isArray(external.activities)
        ? external.activities.map((item) => String(item && (item.summary || item.title) || "")).filter(Boolean)
        : [];
      elements.externalText.textContent = [
        input ? `用户：${input}` : "",
        output ? `大脑：${output}` : "",
        externalActivities.length ? `进度：${externalActivities.join(" · ")}` : "",
      ].filter(Boolean).join("\n");
    } else {
      elements.externalMeta.textContent = "";
      elements.externalText.textContent = "";
    }
    elements.detailToggleButton.textContent = state.actionPending
      ? state.pendingLabel || "处理中…"
      : session && session.running
        ? "暂停监听"
        : "开始监听";
    elements.detailToggleButton.disabled = state.actionPending;
    const pinned = Boolean(session && (session.pinned || session.kind === "desktop"));
    elements.closeSessionButton.disabled = !session || pinned || state.actionPending;
    elements.closeSessionButton.title = pinned ? "桌面语音入口会保留" : "关闭会话";
    elements.interruptButton.disabled = !session || state.actionPending;
    elements.stopBrainButton.disabled = !session || !session.sending || state.actionPending;
    const approvals = Array.isArray(state.approvals) ? state.approvals : [];
    const approval = approvals.find((item) => String(item && item.id || "") === state.selectedApprovalId)
      || approvals[0]
      || null;
    state.selectedApprovalId = approval ? String(approval.id || "") : "";
    elements.approvalCard.hidden = !approval;
    elements.approvalAcceptButton.disabled = !approval || state.actionPending;
    elements.approvalDeclineButton.disabled = !approval || state.actionPending;
    elements.approvalMeta.textContent = approvals.length ? `${approvals.length} 项` : "";
    const focusedApproval = document.activeElement instanceof HTMLElement
      ? document.activeElement.dataset.approvalId
      : "";
    elements.approvalText.replaceChildren();
    for (const item of approvals) {
      const row = document.createElement("div");
      row.className = "approval-item";
      const title = String(item && item.title || "需要审批");
      const summary = String(item && (item.summary || item.reason) || "");
      row.textContent = summary ? `${title} · ${summary}` : title;
      const approvalId = String(item && item.id || "");
      row.dataset.approvalId = approvalId;
      row.setAttribute("role", "button");
      row.tabIndex = state.actionPending ? -1 : 0;
      row.setAttribute("aria-pressed", String(approvalId === state.selectedApprovalId));
      row.classList.toggle("selected", approvalId === state.selectedApprovalId);
      row.addEventListener("click", () => {
        if (!state.actionPending && approvalId) {
          state.selectedApprovalId = approvalId;
          render();
        }
      });
      row.addEventListener("keydown", (event) => {
        if ((event.key === "Enter" || event.key === " ") && !state.actionPending && approvalId) {
          event.preventDefault();
          state.selectedApprovalId = approvalId;
          render();
        }
      });
      elements.approvalText.append(row);
      if (focusedApproval && focusedApproval === approvalId && !state.actionPending) {
        row.focus({ preventScroll: true });
      }
    }
    elements.detailError.hidden = !errorText;
    if (errorText) {
      elements.detailError.textContent = errorText;
    }
    updateButtonState(session);
    renderSessionSelect();
    renderBridgeServices();
  }

  function renderBridgeServices() {
    const cloud = state.services && state.services.cloud ? state.services.cloud : {};
    if (elements.exchangeAttachmentNames) {
      elements.exchangeAttachmentNames.textContent = state.exchangeAttachments.length
        ? state.exchangeAttachments.map((item) => item.name).join("、")
        : "未选择附件";
      elements.exchangeAttachmentNames.title = elements.exchangeAttachmentNames.textContent;
    }
    elements.exchangeSendButton.disabled = state.actionPending || state.preview;
    elements.exchangeNewConversationButton.disabled = state.actionPending || state.preview;
    if (elements.cloudWebStatus) {
      if (!cloud.configured) {
        elements.cloudWebStatus.textContent = "未配置";
      } else if (cloud.error) {
        elements.cloudWebStatus.textContent = `操作失败：${cloud.error}`;
      } else if (cloud.running) {
        elements.cloudWebStatus.textContent = cloud.url ? `已连接 · ${cloud.url}` : "已连接";
      } else {
        elements.cloudWebStatus.textContent = "已配置";
      }
    }
    if (elements.cloudWebOpenButton) {
      elements.cloudWebOpenButton.disabled = !cloud.configured || state.actionPending;
    }
  }

  function displayDetail(open) {
    if (!open && elements.detailPanel.contains(document.activeElement)) {
      detailOpener.focus({ preventScroll: true });
    }
    state.detailOpen = open;
    elements.detailPanel.setAttribute("aria-hidden", String(!open));
    elements.detailPanel.inert = !open;
    elements.app.classList.toggle("detail-mode", open);
    elements.brandButton.setAttribute("aria-expanded", String(open));
    elements.messageButton.setAttribute("aria-expanded", String(open));
  }

  function setDetailOpen(open) {
    const nextOpen = Boolean(open);
    if (state.detailOpen === nextOpen) {
      return;
    }
    if (panelTransitionTimer !== null) {
      window.clearTimeout(panelTransitionTimer);
    }
    state.panelTransitioning = true;
    state.pendingPointerLeave = null;
    panelTransitionTimer = window.setTimeout(() => {
      panelTransitionTimer = null;
      state.panelTransitioning = false;
      const pendingLeave = state.pendingPointerLeave;
      state.pendingPointerLeave = null;
      if (!pendingLeave) {
        return;
      }
      if (!hasNativeBridge()) {
        state.pointerInside = false;
        scheduleAutoCollapse();
        return;
      }
      invoke("get_window_position").then((position) => {
        const width = state.detailOpen ? 440 : 320;
        const height = state.detailOpen ? window.innerHeight : 48;
        const left = state.detailOpen ? Number(position.x) : Number(position.x) + 120;
        const inside = pendingLeave.screenX >= left
          && pendingLeave.screenX <= left + width
          && pendingLeave.screenY >= Number(position.y)
          && pendingLeave.screenY <= Number(position.y) + height;
        state.pointerInside = inside;
        if (!inside) {
          scheduleAutoCollapse();
        }
      }).catch(() => {
        state.pointerInside = false;
        scheduleAutoCollapse();
      });
    }, reducedMotion.matches ? 0 : 560);
    displayDetail(nextOpen);
    if (hasNativeBridge()) {
      invoke("set_panel_mode", {
        mode: state.detailOpen ? "detail" : "compact",
        reducedMotion: reducedMotion.matches,
      }).catch(() => {});
    }
  }

  function decideApproval(decision) {
    const approvals = Array.isArray(state.approvals) ? state.approvals : [];
    const approval = approvals.find((item) => String(item && item.id || "") === state.selectedApprovalId)
      || approvals[0]
      || null;
    if (!approval || state.preview) {
      return;
    }
    state.actionPending = true;
    state.pendingLabel = decision === "accept" ? "正在允许…" : "正在拒绝…";
    render();
    const approvalId = String(approval.id || "");
    send("decide_approval", { approval_id: approvalId, decision }).then((result) => {
      if (!result || result.ok === false) {
        state.actionError = result && (result.message || result.error) || "审批操作失败";
      }
    }).catch((error) => {
      state.actionError = `审批操作失败：${error && error.message ? error.message : error}`;
    }).finally(() => {
      state.actionPending = false;
      state.pendingLabel = "";
      if (state.approvals.some((item) => String(item && item.id || "") === approvalId)) {
        state.selectedApprovalId = approvalId;
      }
      render();
    });
  }

  function stopBrain() {
    if (state.actionPending || state.preview) {
      return;
    }
    runSimpleAction("stop_brain", {}).catch((error) => showActionFailure(error, "停止大脑失败"));
  }

  function readExchangeFile(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve({ name: file.name, mime: file.type || "application/octet-stream", data: String(reader.result || "") });
      reader.onerror = () => reject(new Error(`读取附件失败：${file.name}`));
      reader.readAsDataURL(file);
    });
  }

  async function createConversation() {
    if (state.actionPending || state.preview) return;
    state.actionPending = true;
    state.pendingLabel = "正在新建会话…";
    state.actionError = "";
    elements.exchangeStatus.textContent = state.pendingLabel;
    render();
    try {
      const result = await send("reset_session", {});
      if (!result || !result.ok) {
        throw new Error(result && (result.message || result.error) || "后台没有确认新会话");
      }
      // 重置只切换大脑上下文，文字和附件仍供下一条消息使用。
      state.externalEvent = null;
      elements.exchangeStatus.textContent = "已新建会话";
      if (state.detailOpen && document.activeElement === document.body) {
        elements.exchangeInput.focus();
      }
    } catch (error) {
      elements.exchangeStatus.textContent = "新建失败";
      state.actionError = `新建会话失败：${error && error.message ? error.message : error}`;
    } finally {
      state.actionPending = false;
      state.pendingLabel = "";
      render();
    }
  }

  async function sendExchange() {
    if (state.actionPending || state.preview) {
      return;
    }
    const draft = elements.exchangeInput.value;
    const text = draft.trim();
    const selection = elements.exchangeAttachmentInput.files;
    const files = Array.from(selection || []);
    if (!text && !files.length) {
      state.actionError = "请输入文字或选择附件";
      render();
      return;
    }
    const maxAttachmentCount = 10;
    const maxAttachmentBytes = 8 * 1024 * 1024;
    const maxAttachmentTotalBytes = 20 * 1024 * 1024;
    if (files.length > maxAttachmentCount) {
      state.actionError = `最多一次发送 ${maxAttachmentCount} 个附件`;
      render();
      return;
    }
    const oversized = files.find((file) => Number(file.size || 0) > maxAttachmentBytes);
    if (oversized) {
      state.actionError = `附件不能超过 8 MB：${oversized.name || "未命名文件"}`;
      render();
      return;
    }
    const totalBytes = files.reduce((total, file) => total + Number(file.size || 0), 0);
    if (totalBytes > maxAttachmentTotalBytes) {
      state.actionError = "附件总大小不能超过 20 MB";
      render();
      return;
    }
    state.actionPending = true;
    state.pendingLabel = "正在发送给大脑…";
    state.actionError = "";
    if (elements.exchangeStatus) {
      elements.exchangeStatus.textContent = "正在发送…";
    }
    render();
    try {
      const attachments = await Promise.all(files.map(readExchangeFile));
      const result = await send("ask", { text, attachments, source: "desktop" });
      if (!result || result.ok === false) {
        state.actionError = result && (result.message || result.error) || "发送失败";
      } else {
        // 读取附件和等待回执期间，用户可能已经在起草下一条消息。
        if (elements.exchangeInput.value === draft) elements.exchangeInput.value = "";
        if (elements.exchangeAttachmentInput.files === selection) {
          elements.exchangeAttachmentInput.value = "";
          state.exchangeAttachments = [];
        }
        if (elements.exchangeStatus) {
          elements.exchangeStatus.textContent = result.queued ? "已排队" : "已发送";
        }
      }
    } catch (error) {
      state.actionError = `发送失败：${error && error.message ? error.message : error}`;
    } finally {
      if (state.actionError) elements.exchangeStatus.textContent = "发送失败";
      state.actionPending = false;
      state.pendingLabel = "";
      render();
    }
  }

  function openCloudWeb() {
    if (state.actionPending || state.preview) {
      return;
    }
    runSimpleAction("open_cloud_web", {}).catch((error) => showActionFailure(error, "打开云端网页失败"));
  }

  function openSettings() {
    if (state.preview) {
      return;
    }
    invoke("open_settings_window", {}).catch((error) => {
      showActionFailure(error, "打开设置窗口失败");
    });
  }

  function resetToCompact() {
    cancelAutoCollapse();
    if (panelTransitionTimer !== null) {
      window.clearTimeout(panelTransitionTimer);
      panelTransitionTimer = null;
    }
    state.panelTransitioning = false;
    state.pendingPointerLeave = null;
    state.pointerInside = false;
    state.hoverSuppressed = true;
    displayDetail(false);
  }

  function cancelAutoCollapse() {
    if (collapseTimer !== null) {
      window.clearTimeout(collapseTimer);
      collapseTimer = null;
    }
  }

  function scheduleAutoCollapse() {
    cancelAutoCollapse();
    collapseTimer = window.setTimeout(() => {
      collapseTimer = null;
      const activeInside = elements.app.contains(document.activeElement);
      if (!state.pointerInside && !activeInside) {
        setDetailOpen(false);
      }
    }, 260);
  }

  function electronBridge() {
    const bridge = window.__SAY_PILOT__;
    return bridge && typeof bridge.invoke === "function" ? bridge : null;
  }

  function hasNativeBridge() {
    return Boolean(electronBridge());
  }

  function invoke(command, payload) {
    const bridge = electronBridge();
    if (bridge) {
      return bridge.invoke(command, payload || {});
    }
    return Promise.resolve(null);
  }

  function finishWindowDrag(event) {
    const drag = state.windowDrag;
    if (!drag || (event && event.pointerId !== drag.pointerId)) {
      return;
    }
    state.windowDrag = null;
    if (elements.dragHandle.hasPointerCapture && elements.dragHandle.hasPointerCapture(drag.pointerId)) {
      elements.dragHandle.releasePointerCapture(drag.pointerId);
    }
  }

  function moveWindowDrag(event) {
    const drag = state.windowDrag;
    if (!drag || event.pointerId !== drag.pointerId) {
      return;
    }
    event.preventDefault();
    event.stopPropagation();
    drag.lastX = event.screenX;
    drag.lastY = event.screenY;
    if (drag.windowX === null || drag.pending) {
      return;
    }
    drag.pending = true;
    invoke("move_window", {
      x: drag.windowX + drag.lastX - drag.startX,
      y: drag.windowY + drag.lastY - drag.startY,
    }).catch(() => {}).finally(() => {
      drag.pending = false;
      if (state.windowDrag === drag && (drag.lastX !== event.screenX || drag.lastY !== event.screenY)) {
        moveWindowDrag({
          pointerId: drag.pointerId,
          screenX: drag.lastX,
          screenY: drag.lastY,
          preventDefault: () => {},
          stopPropagation: () => {},
        });
      }
    });
  }

  function beginWindowDrag(event) {
    if (event.button !== 0 || !hasNativeBridge()) {
      return;
    }
    event.preventDefault();
    event.stopPropagation();
    cancelAutoCollapse();
    state.hoverSuppressed = true;
    if (state.detailOpen) {
      setDetailOpen(false);
    }
    const drag = {
      pointerId: event.pointerId,
      startX: event.screenX,
      startY: event.screenY,
      lastX: event.screenX,
      lastY: event.screenY,
      windowX: null,
      windowY: null,
      pending: false,
    };
    state.windowDrag = drag;
    if (elements.dragHandle.setPointerCapture) {
      elements.dragHandle.setPointerCapture(event.pointerId);
    }
    invoke("get_window_position").then((position) => {
      if (state.windowDrag !== drag || !position) {
        return;
      }
      drag.windowX = Number(position.x);
      drag.windowY = Number(position.y);
      moveWindowDrag({
        pointerId: drag.pointerId,
        screenX: drag.lastX,
        screenY: drag.lastY,
        preventDefault: () => {},
        stopPropagation: () => {},
      });
    }).catch(() => {
      finishWindowDrag({ pointerId: drag.pointerId });
    });
  }

  function requestQuit() {
    if (!hasNativeBridge()) {
      return;
    }
    invoke("quit_app", {}).catch((error) => {
      showActionFailure(error, "退出失败");
    });
  }

  function requestHide() {
    if (!electronBridge()) {
      return;
    }
    invoke("hide_window", {}).catch((error) => {
      showActionFailure(error, "隐藏失败");
    });
  }

  function openLocalAppWindow() {
    if (!electronBridge()) {
      return;
    }
    invoke("open_local_app_window", {}).catch((error) => {
      showActionFailure(error, "打开本地应用失败");
    });
  }

  function updateWindowButtons() {
    const visible = Boolean(electronBridge());
    elements.compactHideButton.hidden = !visible;
    elements.compactQuitButton.hidden = !visible;
  }

  function send(action, payload) {
    if (state.preview) {
      applyPreviewAction(action, payload || {});
      return Promise.resolve({ ok: true, preview: true });
    }
    return invoke("send_bridge_command", { action, payload: payload || {} });
  }

  function applyPreviewAction(action, payload) {
    let session = currentSession();
    if (!session) {
      session = {
        session_key: "preview",
        project: "预览会话",
        running: false,
        status: "stopped",
      };
      state.sessions.set(session.session_key, session);
      state.selectedKey = session.session_key;
    }
    if (action === "toggle") {
      session.running = !session.running;
      session.status = session.running ? "listening" : "stopped";
    } else if (action === "close_session") {
      state.sessions.delete(session.session_key);
      state.selectedKey = "";
    }
    render();
  }

  function handleSnapshot(payload) {
    const rows = Array.isArray(payload && payload.sessions) ? payload.sessions : [];
    const next = new Map();
    for (const row of rows) {
      if (row && row.session_key) {
        next.set(String(row.session_key), row);
      }
    }
    state.sessions = next;
    if (!state.selectedKey || !state.sessions.has(state.selectedKey)) {
      const preferred = rows.find((row) => row && String(row.session_key || "") === "desktop")
        || rows.find((row) => row && row.running)
        || rows[0];
      state.selectedKey = preferred ? String(preferred.session_key) : "";
    }
    if (!state.connected) {
      state.actionError = "";
    }
    if (Array.isArray(payload && payload.approvals)) {
      state.approvals = payload.approvals;
    }
    if (payload && payload.services && typeof payload.services === "object") {
      state.services = payload.services;
    }
    state.connected = true;
    render();
  }

  function handleBridgeEvent(event) {
    const payload = event && event.payload ? event.payload : event;
    if (!payload) {
      return;
    }
    if (payload.type === "snapshot") {
      handleSnapshot(payload);
    } else if (payload.type === "external.exchange") {
      state.externalEvent = payload;
      render();
    } else if (payload.type === "exchange") {
      const session = eventSession(payload);
      if (session) {
        session.sending = false;
        session.transcribing = false;
        delete session.stream_text;
        const inputPreview = formatInputPreview(payload.user_text, payload.attachments);
        if (inputPreview) {
          session.last_transcript = inputPreview;
        }
        const answer = String(payload.answer || payload.error || "");
        if (answer) {
          session.last_result = { ok: !payload.error, message: answer };
          session.last_event = payload.error ? "error" : "answer";
          if (payload.error) {
            session.last_error = answer;
            session.message = answer;
          }
        }
        state.sessions.set(session.session_key, session);
        render();
      }
    } else if (payload.type === "brain.turn.started") {
      const session = eventSession(payload);
      if (session) {
        session.sending = true;
        session.last_event = "brain.turn.started";
        const inputPreview = formatInputPreview(payload.text, payload.attachments);
        if (inputPreview) {
          session.last_transcript = inputPreview;
        }
        session.stream_text = "";
        session.activities = [];
        state.sessions.set(session.session_key, session);
        render();
      }
    } else if (payload.type === "brain.text.delta") {
      const session = eventSession(payload);
      if (session) {
        session.sending = true;
        session.last_event = "delta";
        session.stream_text = String(session.stream_text || "") + String(payload.text || "");
        session.last_result = { ok: true, message: session.stream_text, streaming: true };
        state.sessions.set(session.session_key, session);
        render();
      }
    } else if (payload.type === "brain.activity") {
      const session = eventSession(payload);
      if (session) {
        const activities = Array.isArray(session.activities) ? session.activities.slice() : [];
        const activityId = String(payload.activity_id || payload.id || "");
        const nextActivity = Object.assign({}, payload, { activity_id: activityId });
        const existingIndex = activities.findIndex((item) => String(item && (item.activity_id || item.id) || "") === activityId);
        if (existingIndex >= 0) {
          activities[existingIndex] = nextActivity;
        } else {
          activities.push(nextActivity);
        }
        session.activities = activities.slice(-60);
        session.sending = true;
        session.last_event = "activity";
        state.sessions.set(session.session_key, session);
        render();
      }
    } else if (payload.type === "brain.turn.completed") {
      const session = eventSession(payload);
      if (session) {
        if (String(payload.error || "") === "已停止当前大脑轮次") {
          session.sending = false;
          session.transcribing = false;
          session.last_error = "";
          session.message = "已停止当前大脑轮次";
          session.last_event = "stopped";
          delete session.stream_text;
          state.sessions.set(session.session_key, session);
          render();
          return;
        }
        session.sending = false;
        session.transcribing = false;
        delete session.stream_text;
        if (payload.ok) {
          session.last_result = { ok: true, message: String(payload.answer || "") };
          session.last_event = "answer";
          session.last_error = "";
        } else {
          session.last_error = String(payload.error || "大脑处理失败");
          session.message = session.last_error;
          session.last_event = "error";
        }
        state.sessions.set(session.session_key, session);
        render();
      }
    } else if (payload.type === "brain.stopped") {
      const session = eventSession(payload);
      if (session) {
        session.sending = false;
        session.last_event = "stopped";
        state.sessions.set(session.session_key, session);
        render();
      }
    } else if (payload.type === "brain.steer" || payload.type === "brain.turn.queued") {
      const session = eventSession(payload);
      if (session) {
        session.sending = true;
        session.last_event = payload.type;
        const inputPreview = formatInputPreview(payload.text, payload.attachments);
        if (inputPreview) {
          session.last_transcript = inputPreview;
        }
        state.sessions.set(session.session_key, session);
        render();
      }
    } else if (payload.type === "command_result") {
      if (payload.action === "decide_approval" && payload.ok) {
        const decidedId = String(payload.approval_id || payload.id || "");
        state.approvals = state.approvals.filter((item) => String(item && item.id || "") !== decidedId);
        if (state.selectedApprovalId === decidedId) {
          state.selectedApprovalId = "";
        }
        render();
      } else if (payload.action === "reset_session" && payload.ok) {
        state.externalEvent = null;
        elements.exchangeStatus.textContent = "已新建会话";
        render();
      } else if (payload.action === "open_cloud_web" && payload.ok) {
        state.actionError = "";
        render();
      } else if (payload.ok === false) {
        state.actionError = payload.message || payload.error || "操作失败";
        render();
      }
    } else if (payload.type === "error") {
      if (payload.fatal) {
        state.connected = false;
      }
      state.actionError = payload.message || "无法连接语音后台";
      render();
    }
  }

  async function connect() {
    clearNativeEventListeners();
    const bridge = electronBridge();
    if (bridge && typeof bridge.onBridgeEvent === "function") {
      if (typeof bridge.onWindowCommand === "function") {
        rememberNativeEventCleanup(bridge.onWindowCommand((command) => {
          if (command === "compact") {
            resetToCompact();
          }
        }));
      }
      rememberNativeEventCleanup(bridge.onBridgeEvent(handleBridgeEvent));
      await send("snapshot", {});
      return;
    }
    state.preview = true;
    state.connected = true;
    render();
  }

  window.addEventListener("beforeunload", clearNativeEventListeners, { once: true });

  function showActionFailure(error, fallback) {
    state.actionError = `${fallback}：${error && error.message ? error.message : error}`;
    render();
  }

  function runSimpleAction(action, payload) {
    return send(action, payload).then((result) => {
      if (result && result.ok === false) {
        state.actionError = result.message || result.error || "操作失败";
        render();
      } else {
        state.actionError = "";
      }
      return result;
    });
  }

  async function toggleSelected() {
    if (state.actionPending) {
      return;
    }
    const session = currentSession();
    if (state.preview) {
      applyPreviewAction("toggle", {});
      return;
    }
    const starting = !(session && session.running);
    state.actionPending = true;
    state.pendingLabel = starting ? "正在启动监听…" : "正在暂停监听…";
    state.actionError = "";
    render();
    try {
      const result = await send("toggle", {
        session_key: session ? session.session_key : "desktop",
        thread_id: session ? session.thread_id : null,
        starting,
      });
      if (!result || result.ok === false) {
        state.actionError = (result && (result.message || result.error)) || "开始监听失败";
      }
    } catch (error) {
      state.actionError = `操作失败：${error && error.message ? error.message : error}`;
    } finally {
      state.actionPending = false;
      state.pendingLabel = "";
      render();
    }
  }

  function openDetail(event) {
    detailOpener = event.currentTarget;
    setDetailOpen(true);
    if (event.detail === 0) {
      const firstControl = elements.sessionSelect.disabled ? elements.exchangeInput : elements.sessionSelect;
      firstControl.focus();
    }
  }
  elements.brandButton.addEventListener("click", openDetail);
  elements.messageButton.addEventListener("click", openDetail);
  elements.dragHandle.addEventListener("pointerdown", beginWindowDrag);
  elements.dragHandle.addEventListener("pointermove", moveWindowDrag);
  elements.dragHandle.addEventListener("pointerup", finishWindowDrag);
  elements.dragHandle.addEventListener("pointercancel", finishWindowDrag);
  elements.dragHandle.addEventListener("lostpointercapture", finishWindowDrag);
  function handlePointerEnter(event) {
    if (state.windowDrag || event.target === elements.dragHandle) {
      return;
    }
    state.pointerInside = true;
    state.pendingPointerLeave = null;
    if (state.hoverSuppressed) {
      return;
    }
    cancelAutoCollapse();
    setDetailOpen(true);
  }

  function handlePointerLeave(event) {
    if (state.panelTransitioning) {
      state.pendingPointerLeave = {
        screenX: event.screenX,
        screenY: event.screenY,
      };
      return;
    }
    state.pointerInside = false;
    state.hoverSuppressed = false;
    scheduleAutoCollapse();
  }

  elements.compactBar.addEventListener("pointerenter", handlePointerEnter);
  elements.detailPanel.addEventListener("pointerenter", (event) => {
    if (!state.detailOpen) {
      return;
    }
    handlePointerEnter(event);
  });
  elements.app.addEventListener("pointerenter", (event) => {
    if (state.detailOpen) {
      handlePointerEnter(event);
    }
  });
  elements.app.addEventListener("pointermove", (event) => {
    if (state.windowDrag || event.target === elements.dragHandle || state.hoverSuppressed || (!event.movementX && !event.movementY)) {
      return;
    }
    if (!state.detailOpen && !elements.compactBar.contains(event.target)) {
      return;
    }
    cancelAutoCollapse();
    setDetailOpen(true);
  });
  elements.compactBar.addEventListener("pointerleave", (event) => {
    if (state.detailOpen && elements.app.contains(event.relatedTarget)) {
      return;
    }
    handlePointerLeave(event);
  });
  elements.app.addEventListener("pointerleave", handlePointerLeave);
  elements.app.addEventListener("focusout", () => {
    if (!state.pointerInside) {
      scheduleAutoCollapse();
    }
  });
  elements.toggleButton.addEventListener("click", (event) => {
    event.stopPropagation();
    toggleSelected();
  });
  elements.compactQuitButton.addEventListener("click", (event) => {
    event.stopPropagation();
    requestQuit();
  });
  elements.compactHideButton.addEventListener("click", (event) => {
    event.stopPropagation();
    requestHide();
  });
  elements.detailToggleButton.addEventListener("click", toggleSelected);
  elements.interruptButton.addEventListener("click", () => {
    const session = currentSession();
    if (session) {
      runSimpleAction("interrupt", { session_key: session.session_key }).catch((error) => {
        showActionFailure(error, "打断失败");
      });
    }
  });
  elements.closeSessionButton.addEventListener("click", () => {
    const session = currentSession();
    if (session) {
      runSimpleAction("close_session", {
        session_key: session.session_key,
        thread_id: session.thread_id,
      }).catch((error) => {
        showActionFailure(error, "关闭会话失败");
      });
    }
  });
  elements.sessionSelect.addEventListener("change", (event) => {
    state.selectedKey = /** @type {HTMLSelectElement} */ (event.target).value;
    render();
  });
  elements.localAppWindowButton.addEventListener("click", openLocalAppWindow);
  elements.approvalAcceptButton.addEventListener("click", () => decideApproval("accept"));
  elements.approvalDeclineButton.addEventListener("click", () => decideApproval("decline"));
  elements.stopBrainButton.addEventListener("click", stopBrain);
  elements.exchangeNewConversationButton.addEventListener("click", createConversation);
  elements.exchangeSendButton.addEventListener("click", sendExchange);
  elements.exchangeInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && (event.metaKey || event.ctrlKey) && !event.isComposing && !event.repeat) {
      event.preventDefault();
      sendExchange();
    }
  });
  elements.exchangeAttachmentInput.addEventListener("change", () => {
    state.exchangeAttachments = Array.from(elements.exchangeAttachmentInput.files || []).map((file) => ({ name: file.name }));
    render();
  });
  elements.cloudWebOpenButton.addEventListener("click", openCloudWeb);
  elements.settingsButton.addEventListener("click", openSettings);
  updateWindowButtons();
  document.addEventListener("keydown", (event) => {
    if (event.isComposing || event.repeat || event.defaultPrevented) return;
    if (event.key === "Escape" && state.detailOpen) {
      event.preventDefault();
      setDetailOpen(false);
    } else if (
      event.key === "Escape"
      && !state.detailOpen
      && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement && document.activeElement.tagName)
    ) {
      event.preventDefault();
      toggleSelected();
    }
  });

  render();
  connect().catch((error) => {
    if (!hasNativeBridge()) {
      state.preview = true;
    }
    state.actionError = `语音后台连接失败：${error.message || error}`;
    render();
  });
})();
