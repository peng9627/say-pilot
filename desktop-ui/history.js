(function () {
  "use strict";

  const state = {
    activeId: "",
    conversations: [],
    selectedId: "",
    conversation: null,
    loading: false,
    deleting: false,
    error: "",
    conversationRequestId: 0,
    snapshotRequestId: 0,
  };

  /** @type {Record<string, any>} */
  const elements = {
    status: document.getElementById("historyStatus"),
    count: document.getElementById("conversationCount"),
    list: document.getElementById("conversationItems"),
    detail: document.getElementById("conversationDetail"),
    refresh: document.getElementById("refreshButton"),
    delete: document.getElementById("deleteButton"),
  };

  function bridge() {
    return window.__SAY_PILOT__ || null;
  }

  function formatTime(value) {
    const stamp = Number(value || 0) * 1000;
    if (!Number.isFinite(stamp) || stamp <= 0) return "时间未知";
    try {
      return new Intl.DateTimeFormat("zh-CN", {
        year: "numeric", month: "2-digit", day: "2-digit",
        hour: "2-digit", minute: "2-digit",
      }).format(new Date(stamp));
    } catch (_error) {
      return "时间未知";
    }
  }

  function sourceLabel(value) {
    return ({ desktop: "桌面版", web: "网页", telegram: "Telegram", cli: "命令行" })[String(value || "")] || String(value || "未知来源");
  }

  function messageRole(value) {
    const role = String(value || "assistant");
    return ["user", "assistant", "error"].includes(role) ? role : "assistant";
  }

  function setStatus(text) {
    elements.status.textContent = text;
  }

  function applyHistory(history) {
    const source = history && typeof history === "object" ? history : {};
    const previous = state.conversation;
    state.activeId = String(source.active_id || "");
    state.conversations = Array.isArray(source.conversations) ? source.conversations : [];
    if (!state.selectedId || !state.conversations.some((item) => String(item && item.id || "") === state.selectedId)) {
      state.selectedId = state.activeId || String(state.conversations[0] && state.conversations[0].id || "");
    }
    if (state.selectedId !== String(state.conversation && state.conversation.id || "")) {
      state.conversation = null;
    }
    render();
    const selected = state.conversations.find((item) => String(item && item.id || "") === state.selectedId);
    const needsReload = Boolean(
      previous &&
      selected &&
      String(previous.id || "") === state.selectedId &&
      (Number(previous.updated_at || 0) !== Number(selected.updated_at || 0) ||
        Number((previous.messages || []).length) !== Number(selected.message_count || 0))
    );
    if (needsReload && !state.loading && !state.deleting) {
      loadConversation(state.selectedId, true);
    }
  }

  function renderList() {
    elements.count.textContent = String(state.conversations.length);
    elements.list.textContent = "";
    if (!state.conversations.length) {
      const empty = document.createElement("div");
      empty.className = "list-empty";
      empty.textContent = "还没有聊天记录";
      elements.list.appendChild(empty);
      return;
    }
    for (const item of state.conversations) {
      if (!item || !item.id) continue;
      const button = document.createElement("button");
      button.type = "button";
      button.className = "conversation-item" + (String(item.id) === state.selectedId ? " selected" : "");
      button.setAttribute("role", "option");
      button.setAttribute("aria-selected", String(item.id) === state.selectedId ? "true" : "false");
      const title = document.createElement("span");
      title.className = "conversation-title";
      title.textContent = String(item.title || "新对话");
      const meta = document.createElement("span");
      meta.className = "conversation-meta";
      const sources = Array.isArray(item.sources) ? item.sources.map(sourceLabel).join("、") : "桌面版";
      meta.textContent = `${Number(item.message_count || 0)} 条消息 · ${sources} · ${formatTime(item.updated_at)}`;
      button.append(title, meta);
      button.addEventListener("click", () => loadConversation(String(item.id)));
      elements.list.appendChild(button);
    }
  }

  function renderDetail() {
    elements.delete.disabled = !state.selectedId || state.deleting || !state.conversation;
    if (!state.selectedId) {
      elements.detail.className = "detail-empty";
      elements.detail.textContent = "选择左侧会话查看完整内容";
      return;
    }
    if (!state.conversation) {
      elements.detail.className = "detail-empty";
      elements.detail.textContent = state.loading ? "正在读取记录…" : "点击会话读取详情";
      return;
    }
    elements.detail.className = "";
    elements.detail.textContent = "";
    const heading = document.createElement("div");
    heading.className = "detail-heading";
    const title = document.createElement("h2");
    title.textContent = String(state.conversation.title || "聊天记录");
    const meta = document.createElement("div");
    meta.className = "detail-meta";
    const sources = Array.isArray(state.conversation.sources) ? state.conversation.sources.map(sourceLabel).join("、") : "桌面版";
    meta.textContent = `${Array.isArray(state.conversation.messages) ? state.conversation.messages.length : 0} 条消息 · ${sources} · ${formatTime(state.conversation.updated_at)}`;
    heading.append(title, meta);
    elements.detail.appendChild(heading);
    for (const message of Array.isArray(state.conversation.messages) ? state.conversation.messages : []) {
      if (!message || (!message.text && !Array.isArray(message.attachments))) continue;
      const item = document.createElement("article");
      const roleName = messageRole(message.role);
      item.className = `message ${roleName}`;
      const role = document.createElement("div");
      role.className = "message-role";
      role.textContent = `${roleName === "user" ? "你" : roleName === "error" ? "错误" : "大脑"} · ${sourceLabel(message.source)} · ${formatTime(message.at)}`;
      const bubble = document.createElement("div");
      bubble.className = "message-bubble";
      bubble.textContent = String(message.text || "");
      item.append(role, bubble);
      if (Array.isArray(message.attachments) && message.attachments.length) {
        const attachmentList = document.createElement("div");
        attachmentList.className = "attachment-list";
        for (const attachment of message.attachments) {
          const chip = document.createElement("span");
          chip.className = "attachment-chip";
          chip.textContent = `${String(attachment && attachment.kind || "附件")} · ${String(attachment && attachment.name || "未命名")}`;
          attachmentList.appendChild(chip);
        }
        item.appendChild(attachmentList);
      }
      elements.detail.appendChild(item);
    }
  }

  function render() {
    renderList();
    renderDetail();
    elements.refresh.disabled = state.loading || state.deleting;
    if (state.error) setStatus(state.error);
    else if (state.loading) setStatus("正在读取记录…");
    else setStatus(state.conversations.length ? "记录已同步" : "还没有聊天记录");
  }

  async function invoke(action, payload) {
    const current = bridge();
    if (!current || typeof current.invoke !== "function") throw new Error("当前页面没有连接到 Electron");
    return current.invoke("send_bridge_command", { action, payload: payload || {} });
  }

  async function loadSnapshot() {
    const requestId = ++state.snapshotRequestId;
    state.loading = true;
    state.error = "";
    render();
    try {
      const result = await invoke("snapshot", {});
      if (!result || result.ok === false) throw new Error(result && result.message || "读取聊天记录失败");
      if (requestId !== state.snapshotRequestId) return;
      applyHistory(result.history || {});
      const selectedId = state.selectedId;
      if (selectedId) await loadConversation(selectedId, true);
    } catch (error) {
      if (requestId === state.snapshotRequestId) {
        state.error = error && error.message ? error.message : String(error);
      }
    } finally {
      if (requestId === state.snapshotRequestId) {
        state.loading = false;
        render();
      }
    }
  }

  async function loadConversation(id, silent) {
    const conversationId = String(id || "");
    if (!conversationId) return;
    const requestId = ++state.conversationRequestId;
    state.selectedId = conversationId;
    state.conversation = null;
    state.error = "";
    if (!silent) state.loading = true;
    render();
    try {
      const result = await invoke("get_conversation", { conversation_id: conversationId });
      if (!result || result.ok === false) throw new Error(result && result.message || "读取聊天记录失败");
      if (requestId !== state.conversationRequestId || state.selectedId !== conversationId) return;
      state.conversation = result.conversation || null;
    } catch (error) {
      if (requestId === state.conversationRequestId && state.selectedId === conversationId) {
        state.error = error && error.message ? error.message : String(error);
      }
    } finally {
      if (requestId === state.conversationRequestId && state.selectedId === conversationId) {
        if (!silent) state.loading = false;
        render();
      }
    }
  }

  async function deleteSelected() {
    if (!state.selectedId || state.deleting) return;
    if (!window.confirm("删除这条聊天记录？此操作不可撤销。")) return;
    state.deleting = true;
    state.error = "";
    render();
    try {
      const result = await invoke("delete_conversation", { conversation_id: state.selectedId });
      if (!result || result.ok === false) throw new Error(result && result.message || "删除聊天记录失败");
      state.conversation = null;
      applyHistory(result.history || {});
    } catch (error) {
      state.error = error && error.message ? error.message : String(error);
    } finally {
      state.deleting = false;
      render();
    }
  }

  function handleBridgeEvent(event) {
    const payload = event && event.payload ? event.payload : event;
    if (!payload) return;
    if (payload.type === "snapshot" && payload.history) {
      applyHistory(payload.history);
      return;
    }
    if (payload.type === "external.exchange") {
      if (!state.loading && !state.deleting) loadSnapshot();
      return;
    }
    if (payload.type === "error" && payload.message) {
      state.error = String(payload.message);
      render();
    }
  }

  elements.refresh.addEventListener("click", loadSnapshot);
  elements.delete.addEventListener("click", deleteSelected);
  const currentBridge = bridge();
  if (currentBridge && typeof currentBridge.onBridgeEvent === "function") {
    currentBridge.onBridgeEvent(handleBridgeEvent);
  }
  loadSnapshot();
}());
