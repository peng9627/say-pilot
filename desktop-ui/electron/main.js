'use strict';

const { app, BrowserWindow, Tray, Menu, ipcMain, nativeImage, screen, systemPreferences, dialog } = require('electron');
const { spawn } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const readline = require('node:readline');

const COMPACT_SIZE = { width: 320, height: 48 };
const DETAIL_SIZE = { width: 440, height: 780 };
const PANEL_ANIMATION_MS = 560;
const FALLBACK_TRAY_ICON =
  'iVBORw0KGgoAAAANSUhEUgAAABIAAAASCAYAAABWzo5XAAAAd0lEQVR4nGNgGGyAEZ9k8YOj/5H5vQrWONUzEmMAOsBmIBOphuBSw0SqIbjUsjAQAHNs4uDslCOLcKpjIsc12PRghBEu12DjIwO8BpECmKhuUC+WtIEeuClofGQ9VHMRI7oAsbHXi+YDDBfhy08MeNRQLdMOPgAAS/QvSeTddiAAAAAASUVORK5CYII=';

let mainWindow = null;
let historyWindow = null;
let settingsWindow = null;
let tray = null;
let bridgeChild = null;
let bridgeStderr = '';
let bridgeStartupError = null;
let bridgeRestartTimer = null;
let bridgeRestartAttempts = 0;
let quitting = false;
let allowQuit = false;
let nextBridgeCommandId = 0;
const pendingBridgeCommands = new Map();
let panelAnimation = null;
const ALLOWED_BRIDGE_ACTIONS = new Set([
  'toggle', 'interrupt', 'close_session',
  'start_local_web', 'stop_local_web', 'toggle_local_web', 'open_local_web',
  'snapshot', 'get_settings', 'settings', 'apply_settings', 'save_settings',
  'ask', 'send_exchange', 'exchange', 'steer', 'brain_steer',
  'open_cloud_web', 'stop_brain',
  'list_conversations', 'conversation_list', 'get_conversation', 'conversation_detail',
  'delete_conversation', 'decide_approval', 'approval_decide', 'close_window',
  'select_directory',
]);

function rendererDirectory() {
  if (app.isPackaged) {
    return __dirname;
  }
  return path.resolve(__dirname, '..');
}

function initialBounds() {
  const area = screen.getPrimaryDisplay().workArea;
  return {
    x: Math.max(area.x, Math.round(area.x + area.width - COMPACT_SIZE.width - 16)),
    y: Math.max(area.y, Math.round(area.y + 12)),
    width: COMPACT_SIZE.width,
    height: COMPACT_SIZE.height,
  };
}

function createTrayIcon() {
  const directory = rendererDirectory();
  const iconPath = fs.existsSync(path.join(directory, 'tray-icon.png'))
    ? path.join(directory, 'tray-icon.png')
    : path.join(directory, 'tray-icon.svg');
  let image = nativeImage.createFromPath(iconPath);
  if (image.isEmpty()) {
    image = nativeImage.createFromDataURL('data:image/png;base64,' + FALLBACK_TRAY_ICON);
  }
  if (image.isEmpty()) {
    throw new Error('无法加载状态栏图标');
  }
  image = image.resize({ width: 18, height: 18 });
  return image;
}

function sendWindowCommand(command) {
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send('window-command', command);
  }
}

function openHistoryWindow() {
  if (historyWindow && !historyWindow.isDestroyed()) {
    if (historyWindow.isMinimized()) {
      historyWindow.restore();
    }
    historyWindow.show();
    historyWindow.focus();
    return;
  }
  historyWindow = new BrowserWindow({
    width: 980,
    height: 680,
    minWidth: 720,
    minHeight: 480,
    title: '大脑聊天记录',
    backgroundColor: '#0b1220',
    show: false,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      backgroundThrottling: false,
    },
  });
  historyWindow.once('ready-to-show', function () {
    historyWindow.show();
    historyWindow.focus();
  });
  historyWindow.on('closed', function () {
    historyWindow = null;
  });
  historyWindow.loadFile(path.join(rendererDirectory(), 'history.html'));
}

function openSettingsWindow() {
  if (settingsWindow && !settingsWindow.isDestroyed()) {
    if (settingsWindow.isMinimized()) {
      settingsWindow.restore();
    }
    settingsWindow.show();
    settingsWindow.focus();
    return;
  }
  settingsWindow = new BrowserWindow({
    width: 760,
    height: 620,
    minWidth: 620,
    minHeight: 500,
    title: 'say-pilot 设置',
    backgroundColor: '#0b1220',
    show: false,
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      backgroundThrottling: false,
    },
  });
  settingsWindow.once('ready-to-show', function () {
    settingsWindow.show();
    settingsWindow.focus();
  });
  settingsWindow.on('closed', function () {
    settingsWindow = null;
  });
  settingsWindow.loadFile(path.join(rendererDirectory(), 'settings.html'));
}

function showMainWindow() {
  if (!mainWindow || mainWindow.isDestroyed()) {
    return;
  }
  setPanelMode('compact');
  sendWindowCommand('compact');
  mainWindow.show();
  mainWindow.focus();
  setTimeout(function () {
    if (!mainWindow || mainWindow.isDestroyed() || !mainWindow.isVisible()) {
      return;
    }
    setPanelMode('compact');
    sendWindowCommand('compact');
  }, 80);
  updateTrayMenu();
}

function hideMainWindow() {
  if (!mainWindow || mainWindow.isDestroyed()) {
    return;
  }
  setPanelMode('compact');
  mainWindow.hide();
  sendWindowCommand('compact');
  updateTrayMenu();
}

function toggleMainWindow() {
  if (!mainWindow || mainWindow.isDestroyed() || mainWindow.isVisible()) {
    hideMainWindow();
    return;
  }
  showMainWindow();
}

function updateTrayMenu() {
  if (!tray) {
    return;
  }
  const visible = Boolean(mainWindow && !mainWindow.isDestroyed() && mainWindow.isVisible());
  tray.setContextMenu(
    Menu.buildFromTemplate([
      {
        label: visible ? '隐藏 say-pilot' : '显示 say-pilot',
        click: visible ? hideMainWindow : showMainWindow,
      },
      { type: 'separator' },
      { label: '退出 say-pilot', click: () => app.quit() },
    ])
  );
}

function createTray() {
  tray = new Tray(createTrayIcon());
  tray.setToolTip('say-pilot');
  tray.on('click', toggleMainWindow);
  updateTrayMenu();
}

function broadcast(payload) {
  let delivered = false;
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send('bridge-event', payload);
    delivered = true;
  }
  if (historyWindow && !historyWindow.isDestroyed()) {
    historyWindow.webContents.send('bridge-event', payload);
    delivered = true;
  }
  if (payload && payload.fatal && !delivered) {
    bridgeStartupError = payload;
  }
}

function rejectBridgeCommands(message) {
  for (const pending of pendingBridgeCommands.values()) {
    clearTimeout(pending.timer);
    pending.reject(new Error(message));
  }
  pendingBridgeCommands.clear();
}

function settleBridgeCommand(payload) {
  if (!payload || payload.type !== 'command_result' || payload.id === undefined) {
    return;
  }
  const key = String(payload.id);
  const pending = pendingBridgeCommands.get(key);
  if (!pending) {
    return;
  }
  pendingBridgeCommands.delete(key);
  clearTimeout(pending.timer);
  pending.resolve(payload);
}

function firstExisting(candidates) {
  for (const candidate of candidates) {
    if (candidate && fs.existsSync(candidate)) {
      return candidate;
    }
  }
  return '';
}

function runtimeProjectRoot() {
  const configPath = path.join(app.getAppPath(), 'app-runtime-config.json');
  try {
    const config = JSON.parse(fs.readFileSync(configPath, 'utf8'));
    return typeof config.projectRoot === 'string' ? config.projectRoot.trim() : '';
  } catch (_error) {
    return '';
  }
}

function bundledPythonRoot() {
  if (!app.isPackaged) {
    return '';
  }
  const candidates = [
    path.join(process.resourcesPath, 'python-src'),
    path.join(app.getAppPath(), 'python-src'),
  ];
  for (const candidate of candidates) {
    if (fs.existsSync(path.join(candidate, 'say_pilot', 'voice', 'ui_bridge.py'))) {
      return candidate;
    }
  }
  return '';
}

function bundledBridgeExecutable() {
  if (!app.isPackaged) {
    return '';
  }
  const executable = process.platform === 'win32'
    ? 'say-pilot-ui-bridge.exe'
    : 'say-pilot-ui-bridge';
  const candidates = [
    path.join(process.resourcesPath, 'say-pilot-ui-bridge', executable),
    path.join(app.getAppPath(), 'say-pilot-ui-bridge', executable),
  ];
  return firstExisting(candidates);
}

function bundledAgentExecutable(name) {
  if (!app.isPackaged) {
    return '';
  }
  const root = path.join(process.resourcesPath, 'electron-agent-bundles', name);
  return firstExisting([
    path.join(root, name),
    path.join(root, 'bin', name),
    path.join(root, 'Contents', 'MacOS', name),
    path.join(root, `${name}.app`, 'Contents', 'MacOS', name),
    path.join(root, 'CodexCLI.app', 'Contents', 'MacOS', name),
    path.join(root, 'claude.app', 'Contents', 'MacOS', name),
  ]);
}

function bridgeEnvironment(projectRoot) {
  const env = Object.assign({}, process.env, {
    SAY_PILOT_PROJECT_ROOT: projectRoot,
  });
  const codex = bundledAgentExecutable('codex');
  const claude = bundledAgentExecutable('claude');
  if (codex) {
    env.SAY_PILOT_HUB_CODEX_BIN = codex;
  }
  if (claude) {
    env.SAY_PILOT_HUB_CLAUDE_BIN = claude;
  }
  return env;
}

function resolveBridgeLaunch() {
  const override = String(process.env.SAY_PILOT_DESKTOP_BRIDGE || '').trim();
  if (override && fs.existsSync(override)) {
    const executable = path.resolve(override);
    return {
      command: executable,
      args: [],
      cwd: path.dirname(executable),
      env: Object.assign({}, process.env),
    };
  }

  const bundledBridge = bundledBridgeExecutable();
  if (bundledBridge) {
    return {
      command: bundledBridge,
      args: [],
      cwd: app.getPath('userData'),
      env: bridgeEnvironment(app.getPath('userData')),
    };
  }

  const configuredProjectRoot = String(
    process.env.SAY_PILOT_PROJECT_ROOT || runtimeProjectRoot()
  ).trim();
  const projectRoot = configuredProjectRoot
    ? path.resolve(configuredProjectRoot)
    : (app.isPackaged ? '' : path.resolve(__dirname, '..', '..'));
  const sourceRoot = projectRoot
    ? path.join(projectRoot, 'src')
    : bundledPythonRoot();
  if (!sourceRoot) {
    throw new Error('找不到内置 Python 源码，请设置 SAY_PILOT_PROJECT_ROOT 指向 say-pilot 项目根目录');
  }
  const bridgeModule = path.join(sourceRoot, 'say_pilot', 'voice', 'ui_bridge.py');
  if (!fs.existsSync(bridgeModule)) {
    throw new Error('找不到语音桥接模块：' + bridgeModule);
  }
  const localPython = firstExisting([
    process.env.SAY_PILOT_PYTHON,
    process.platform === 'win32'
      ? path.join(projectRoot, '.venv', 'Scripts', 'python.exe')
      : path.join(projectRoot, '.venv', 'bin', 'python'),
  ]);
  const python = localPython || (process.platform === 'win32' ? 'python' : 'python3');
  return {
    command: python,
    args: ['-m', 'say_pilot.voice.ui_bridge'],
    cwd: projectRoot || app.getPath('userData'),
    env: Object.assign(bridgeEnvironment(projectRoot || app.getPath('userData')), {
      PYTHONPATH: [sourceRoot, process.env.PYTHONPATH].filter(Boolean).join(path.delimiter),
      SAY_PILOT_PYTHON: python,
    }),
  };
}

function spawnBridge() {
  if (bridgeChild) {
    return;
  }
  let launch;
  try {
    launch = resolveBridgeLaunch();
  } catch (error) {
    broadcast({ type: 'error', fatal: true, message: '无法定位语音后台：' + error.message });
    return;
  }

  const child = spawn(launch.command, launch.args, {
    cwd: launch.cwd,
    env: launch.env,
    stdio: ['pipe', 'pipe', 'pipe'],
    windowsHide: true,
  });
  bridgeChild = child;
  bridgeStderr = '';
  if (child.stdin) {
    child.stdin.on('error', function () {});
  }
  if (child.stderr) {
    child.stderr.on('data', function (chunk) {
      bridgeStderr = (bridgeStderr + String(chunk)).slice(-2000);
    });
  }
  if (child.stdout) {
    const lines = readline.createInterface({ input: child.stdout, crlfDelay: Infinity });
    lines.on('line', function (line) {
      if (!line.trim()) {
        return;
      }
      try {
        const payload = JSON.parse(line);
        broadcast(payload);
        settleBridgeCommand(payload);
      } catch (_error) {
        // 语音后台偶尔会输出非 JSON 日志，忽略即可。
      }
    });
  }
  child.on('error', function (error) {
    rejectBridgeCommands('无法启动语音后台：' + error.message);
    broadcast({ type: 'error', fatal: true, message: '无法启动语音后台：' + error.message });
    scheduleBridgeRestart();
  });
  child.on('exit', function (code, signal) {
    if (bridgeChild === child) {
      bridgeChild = null;
    }
    if (!quitting) {
      const detail = bridgeStderr.trim().slice(-600);
      const suffix = detail ? '：' + detail : '';
      rejectBridgeCommands('语音后台已退出');
      broadcast({
        type: 'error',
        fatal: true,
        message: '语音后台已退出（' + String(signal || code) + '）' + suffix,
      });
      scheduleBridgeRestart();
    }
  });
}

function scheduleBridgeRestart() {
  if (quitting || bridgeRestartTimer || bridgeRestartAttempts >= 3) {
    return;
  }
  const delays = [500, 1500, 4000];
  const delay = delays[bridgeRestartAttempts] || delays[delays.length - 1];
  bridgeRestartAttempts += 1;
  bridgeRestartTimer = setTimeout(function () {
    bridgeRestartTimer = null;
    if (!quitting) {
      spawnBridge();
    }
  }, delay);
  bridgeRestartTimer.unref();
}

function sendBridge(payload) {
  const child = bridgeChild;
  if (!child || !child.stdin || !child.stdin.writable) {
    return Promise.reject(new Error('语音后台没有启动'));
  }
  const id = ++nextBridgeCommandId;
  const request = Object.assign({}, payload, { id });
  return new Promise(function (resolve, reject) {
    const key = String(id);
    const timer = setTimeout(function () {
      if (pendingBridgeCommands.delete(key)) {
        reject(new Error('语音后台响应超时'));
      }
    }, 30000);
    timer.unref();
    pendingBridgeCommands.set(key, { resolve, reject, timer });
    const line = JSON.stringify(request) + '\n';
    child.stdin.write(line, function (error) {
      if (error) {
        const pending = pendingBridgeCommands.get(key);
        if (!pending) {
          return;
        }
        pendingBridgeCommands.delete(key);
        clearTimeout(pending.timer);
        reject(error);
      }
    });
  });
}

async function ensureMicrophonePermission() {
  if (process.platform !== 'darwin' || !systemPreferences) {
    return { ok: true };
  }
  let status = 'unknown';
  try {
    status = systemPreferences.getMediaAccessStatus('microphone');
  } catch (error) {
    return {
      ok: false,
      error: 'MICROPHONE_PERMISSION_FAILED',
      message: '检查麦克风权限失败：' + error.message,
    };
  }
  if (status === 'granted') {
    return { ok: true };
  }
  if (status === 'not-determined') {
    try {
      const granted = await systemPreferences.askForMediaAccess('microphone');
      if (granted) {
        return { ok: true };
      }
    } catch (error) {
      return {
        ok: false,
        error: 'MICROPHONE_PERMISSION_FAILED',
        message: '请求麦克风权限失败：' + error.message,
      };
    }
  }
  return {
    ok: false,
    error: 'MICROPHONE_PERMISSION_DENIED',
    message: '未获得麦克风权限，请到系统设置 → 隐私与安全性 → 麦克风里开启 say-pilot',
  };
}

function setPanelMode(mode) {
  if (!mainWindow || mainWindow.isDestroyed()) {
    return;
  }
  if (panelAnimation) {
    clearInterval(panelAnimation);
    panelAnimation = null;
  }
  const size = mode === 'detail' ? DETAIL_SIZE : COMPACT_SIZE;
  const bounds = mainWindow.getBounds();
  const area = screen.getDisplayMatching(bounds).workArea;
  const maxX = Math.max(area.x, area.x + area.width - size.width);
  const maxY = Math.max(area.y, area.y + area.height - size.height);
  const rightEdge = bounds.x + bounds.width;
  const next = {
    x: Math.min(Math.max(rightEdge - size.width, area.x), maxX),
    y: Math.min(Math.max(bounds.y, area.y), maxY),
    width: size.width,
    height: size.height,
  };
  if (!mainWindow.isVisible() || (
    bounds.x === next.x &&
    bounds.y === next.y &&
    bounds.width === next.width &&
    bounds.height === next.height
  )) {
    mainWindow.setBounds(next, false);
    return;
  }

  const startedAt = Date.now();
  const tick = function () {
    if (!mainWindow || mainWindow.isDestroyed()) {
      if (panelAnimation) {
        clearInterval(panelAnimation);
        panelAnimation = null;
      }
      return;
    }
    const progress = Math.min(1, (Date.now() - startedAt) / PANEL_ANIMATION_MS);
    const eased = 1 - Math.pow(1 - progress, 3);
    const current = {
      x: Math.round(bounds.x + (next.x - bounds.x) * eased),
      y: Math.round(bounds.y + (next.y - bounds.y) * eased),
      width: Math.round(bounds.width + (next.width - bounds.width) * eased),
      height: Math.round(bounds.height + (next.height - bounds.height) * eased),
    };
    mainWindow.setBounds(current, false);
    if (progress >= 1) {
      clearInterval(panelAnimation);
      panelAnimation = null;
      mainWindow.setBounds(next, false);
    }
  };
  panelAnimation = setInterval(tick, 16);
  tick();
}

function registerIpc() {
  ipcMain.handle('say-pilot:command', async function (_event, command, payload) {
    const args = payload && typeof payload === 'object' ? payload : {};
    if (command === 'set_panel_mode') {
      setPanelMode(String(args.mode || 'compact'));
      return { ok: true };
    }
    if (command === 'hide_window') {
      hideMainWindow();
      return { ok: true };
    }
    if (command === 'open_history_window') {
      openHistoryWindow();
      return { ok: true };
    }
    if (command === 'open_settings_window') {
      openSettingsWindow();
      return { ok: true };
    }
    if (command === 'select_directory') {
      const owner = BrowserWindow.fromWebContents(_event.sender) || mainWindow;
      const result = await dialog.showOpenDialog(owner, {
        title: '选择目录',
        properties: ['openDirectory', 'createDirectory'],
      });
      return {
        ok: !result.canceled && result.filePaths.length > 0,
        path: result.canceled ? '' : String(result.filePaths[0] || ''),
      };
    }
    if (command === 'get_window_position') {
      if (!mainWindow || mainWindow.isDestroyed()) {
        return { x: 0, y: 0 };
      }
      const position = mainWindow.getPosition();
      return { x: position[0], y: position[1] };
    }
    if (command === 'move_window') {
      if (!mainWindow || mainWindow.isDestroyed()) {
        return { ok: false };
      }
      const x = Number(args.x);
      const y = Number(args.y);
      if (!Number.isFinite(x) || !Number.isFinite(y)) {
        return { ok: false };
      }
      mainWindow.setPosition(Math.round(x), Math.round(y), false);
      return { ok: true };
    }
    if (command === 'send_bridge_command') {
      const body = Object.assign({}, args.payload || {}, {
        action: String(args.action || ''),
      });
      if (!ALLOWED_BRIDGE_ACTIONS.has(body.action)) {
        return { ok: false, error: 'INVALID_BRIDGE_ACTION', message: '不允许的后台命令' };
      }
      if (body.action === 'toggle' && body.starting !== false) {
        const permission = await ensureMicrophonePermission();
        if (!permission.ok) {
          return permission;
        }
      }
      return sendBridge(body);
    }
    if (command === 'quit_app') {
      setImmediate(function () {
        app.quit();
      });
      return { ok: true };
    }
    throw new Error('未知界面命令：' + String(command));
  });
}

function createWindow() {
  mainWindow = new BrowserWindow({
    x: initialBounds().x,
    y: initialBounds().y,
    width: COMPACT_SIZE.width,
    height: COMPACT_SIZE.height,
    frame: false,
    transparent: true,
    backgroundColor: '#00000000',
    resizable: false,
    movable: true,
    minimizable: false,
    maximizable: false,
    fullscreenable: false,
    alwaysOnTop: true,
    skipTaskbar: true,
    hasShadow: false,
    show: false,
    title: 'say-pilot',
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      backgroundThrottling: false,
    },
  });

  if (process.platform === 'darwin') {
    mainWindow.setAlwaysOnTop(true, 'floating');
    mainWindow.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true });
  } else {
    mainWindow.setAlwaysOnTop(true);
  }

  mainWindow.once('ready-to-show', function () {
    mainWindow.showInactive();
    updateTrayMenu();
  });
  mainWindow.webContents.on('did-finish-load', function () {
    if (bridgeStartupError && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send('bridge-event', bridgeStartupError);
      bridgeStartupError = null;
    }
  });
  mainWindow.on('show', updateTrayMenu);
  mainWindow.on('hide', updateTrayMenu);
  mainWindow.on('closed', function () {
    mainWindow = null;
    updateTrayMenu();
  });
  mainWindow.loadFile(path.join(rendererDirectory(), 'index.html'));
}

function shutdownBridge() {
  const child = bridgeChild;
  if (!child) {
    return Promise.resolve();
  }
  /** @type {Promise<void>} */
  return new Promise(function (resolve) {
    let settled = false;
    const finish = function () {
      if (!settled) {
        settled = true;
        resolve();
      }
    };
    child.once('exit', finish);
    try {
      if (child.stdin && child.stdin.writable) {
        child.stdin.write(JSON.stringify({ action: 'close_window' }) + '\n');
        child.stdin.end();
      }
    } catch (_error) {
      finish();
    }
    const timer = setTimeout(function () {
      try {
        child.kill();
      } catch (_error) {}
      finish();
    }, 2500);
    timer.unref();
  });
}

const hasLock = app.requestSingleInstanceLock();
if (!hasLock) {
  app.quit();
} else {
  app.on('second-instance', function () {
    showMainWindow();
  });

  app.on('before-quit', function (event) {
    if (allowQuit) {
      return;
    }
    event.preventDefault();
    if (quitting) {
      return;
    }
    quitting = true;
    shutdownBridge().finally(function () {
      allowQuit = true;
      app.quit();
    });
  });

  app.on('window-all-closed', function () {
    app.quit();
  });

  app.whenReady().then(function () {
    if (process.platform === 'darwin' && app.dock) {
      app.dock.hide();
    }
    registerIpc();
    createTray();
    spawnBridge();
    createWindow();
  });
}
