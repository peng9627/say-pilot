(function () {
  "use strict";

  const state = {
    sessions: new Map(),
    selectedKey: "",
    detailOpen: false,
    pointerInside: false,
    hoverSuppressed: false,
    connected: false,
    preview: false,
    actionPending: false,
    pendingLabel: "",
    actionError: "",
    windowDrag: null,
  };

  const elements = {
    app: document.getElementById("app"),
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
    detailError: document.getElementById("detailError"),
    detailToggleButton: document.getElementById("detailToggleButton"),
    interruptButton: document.getElementById("interruptButton"),
    closeSessionButton: document.getElementById("closeSessionButton"),
  };

  let collapseTimer = null;
  let nativeEventCleanup = [];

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

  function render() {
    const session = currentSession();
    const errorText = state.actionError || (session && (session.message || session.last_error || session.error)) || "";
    elements.messageText.textContent = compactText(session);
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
    elements.detailError.hidden = !errorText;
    if (errorText) {
      elements.detailError.textContent = errorText;
    }
    updateButtonState(session);
    renderSessionSelect();
  }

  function setDetailOpen(open) {
    const nextOpen = Boolean(open);
    if (state.detailOpen === nextOpen) {
      return;
    }
    state.detailOpen = nextOpen;
    elements.detailPanel.setAttribute("aria-hidden", String(!nextOpen));
    elements.detailPanel.inert = !nextOpen;
    elements.app.classList.toggle("detail-mode", state.detailOpen);
    if (hasNativeBridge()) {
      invoke("set_panel_mode", { mode: state.detailOpen ? "detail" : "compact" }).catch(() => {});
    }
  }

  function resetToCompact() {
    cancelAutoCollapse();
    state.pointerInside = false;
    state.hoverSuppressed = true;
    state.detailOpen = false;
    elements.detailPanel.setAttribute("aria-hidden", "true");
    elements.detailPanel.inert = true;
    elements.app.classList.remove("detail-mode");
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

  function applyPreviewAction(action) {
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
      const preferred = rows.find((row) => row && row.running) || rows[0];
      state.selectedKey = preferred ? String(preferred.session_key) : "";
    }
    if (!state.connected) {
      state.actionError = "";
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
    } else if (payload.type === "command_result") {
      if (payload.ok === false) {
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

  elements.brandButton.addEventListener("click", () => setDetailOpen(true));
  elements.messageButton.addEventListener("click", () => setDetailOpen(true));
  elements.dragHandle.addEventListener("pointerdown", beginWindowDrag);
  elements.dragHandle.addEventListener("pointermove", moveWindowDrag);
  elements.dragHandle.addEventListener("pointerup", finishWindowDrag);
  elements.dragHandle.addEventListener("pointercancel", finishWindowDrag);
  elements.dragHandle.addEventListener("lostpointercapture", finishWindowDrag);
  elements.app.addEventListener("pointerenter", (event) => {
    if (state.windowDrag || event.target === elements.dragHandle) {
      return;
    }
    state.pointerInside = true;
    if (state.hoverSuppressed) {
      return;
    }
    cancelAutoCollapse();
    setDetailOpen(true);
  });
  elements.app.addEventListener("pointermove", (event) => {
    if (state.windowDrag || event.target === elements.dragHandle || state.hoverSuppressed || (!event.movementX && !event.movementY)) {
      return;
    }
    cancelAutoCollapse();
    setDetailOpen(true);
  });
  elements.app.addEventListener("pointerleave", () => {
    state.pointerInside = false;
    state.hoverSuppressed = false;
    scheduleAutoCollapse();
  });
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
    state.selectedKey = event.target.value;
    render();
  });
  updateWindowButtons();
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && state.detailOpen) {
      event.preventDefault();
      setDetailOpen(false);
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
