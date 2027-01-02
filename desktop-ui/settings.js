(() => {
  "use strict";

  const bridge = window.__SAY_PILOT__;
  /** @type {Record<string, any>} */
  const elements = {
    form: document.getElementById("settingsForm"),
    agent: document.getElementById("agentInput"),
    model: document.getElementById("modelInput"),
    workspace: document.getElementById("workspaceInput"),
    project: document.getElementById("projectInput"),
    stateDir: document.getElementById("stateDirInput"),
    save: document.getElementById("saveButton"),
    cancel: document.getElementById("cancelButton"),
    error: document.getElementById("settingsError"),
    status: document.getElementById("settingsStatus"),
  };
  const pathInputs = {
    workspace: elements.workspace,
    project: elements.project,
    stateDir: elements.stateDir,
  };
  let removeBridgeEvent = null;
  let editing = false;

  function showMessage(element, message) {
    element.textContent = String(message || "");
    element.hidden = !message;
  }

  function invoke(command, payload) {
    if (!bridge || typeof bridge.invoke !== "function") {
      return Promise.reject(new Error("当前窗口没有连接到桌面后台"));
    }
    return bridge.invoke(command, payload || {});
  }

  function applyValues(settings) {
    const values = settings && typeof settings === "object" ? settings : {};
    elements.agent.value = values.agent === "claude" ? "claude" : "codex";
    elements.model.value = String(values.brain_model || "");
    elements.workspace.value = String(values.workspace || "");
    elements.project.value = String(values.project || "");
    elements.stateDir.value = String(values.state_dir || "");
  }

  function setBusy(busy) {
    for (const field of elements.form.querySelectorAll("input, select, button")) {
      field.disabled = Boolean(busy);
    }
    elements.form.setAttribute("aria-busy", String(Boolean(busy)));
  }

  function loadSettings() {
    showMessage(elements.error, "");
    showMessage(elements.status, "正在读取当前设置…");
    invoke("send_bridge_command", { action: "get_settings" }).then((result) => {
      if (!result || result.ok === false) {
        throw new Error(result && (result.message || result.error) || "读取设置失败");
      }
      if (!editing) applyValues(result.settings);
      showMessage(elements.status, "");
    }).catch((error) => {
      showMessage(elements.status, "");
      showMessage(elements.error, error && error.message ? error.message : error);
    });
  }

  function saveSettings(event) {
    event.preventDefault();
    if (elements.save.disabled) return;
    showMessage(elements.error, "");
    showMessage(elements.status, "");
    const workspace = elements.workspace.value.trim();
    const stateDir = elements.stateDir.value.trim();
    if (!workspace || !stateDir) {
      showMessage(elements.error, "工作区和状态目录不能为空。");
      (workspace ? elements.stateDir : elements.workspace).focus();
      return;
    }
    setBusy(true);
    invoke("send_bridge_command", {
      action: "apply_settings",
      payload: {
        agent: elements.agent.value,
        brain_model: elements.model.value.trim(),
        workspace,
        project: elements.project.value.trim(),
        state_dir: stateDir,
      },
    }).then((result) => {
      if (!result || result.ok === false) {
        throw new Error(result && (result.message || result.error) || "保存设置失败");
      }
      applyValues(result.settings);
      editing = false;
      showMessage(elements.status, result.new_session ? "设置已保存，已开启新会话。" : "设置已保存。");
    }).catch((error) => {
      showMessage(elements.error, error && error.message ? error.message : error);
    }).finally(() => setBusy(false));
  }

  function chooseDirectory(target) {
    const input = pathInputs[target];
    if (!input) {
      return;
    }
    invoke("select_directory", {}).then((result) => {
      if (result && result.ok && result.path) {
        input.value = result.path;
        editing = true;
        input.focus();
      }
    }).catch((error) => {
      showMessage(elements.error, error && error.message ? error.message : error);
    });
  }

  elements.form.addEventListener("submit", saveSettings);
  elements.form.addEventListener("input", () => {
    editing = true;
    showMessage(elements.status, "");
  });
  elements.cancel.addEventListener("click", () => window.close());
  document.querySelectorAll("[data-pick-target]").forEach((button) => {
    const targetButton = /** @type {HTMLElement} */ (button);
    targetButton.addEventListener("click", () => chooseDirectory(targetButton.dataset.pickTarget));
  });
  if (bridge && typeof bridge.onBridgeEvent === "function") {
    removeBridgeEvent = bridge.onBridgeEvent((payload) => {
      if (!editing && !elements.save.disabled && payload && payload.type === "snapshot" && payload.settings) {
        applyValues(payload.settings);
      }
    });
  }
  window.addEventListener("beforeunload", () => {
    if (typeof removeBridgeEvent === "function") {
      removeBridgeEvent();
      removeBridgeEvent = null;
    }
  }, { once: true });
  loadSettings();
})();
