'use strict';

const { app, BrowserWindow, Tray, Menu, ipcMain, nativeImage, screen, systemPreferences } = require('electron');
const { spawn } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const readline = require('node:readline');

const COMPACT_SIZE = { width: 320, height: 48 };
const DETAIL_SIZE = { width: 440, height: 600 };

let mainWindow = null;
let tray = null;
let bridgeChild = null;
let bridgeStderr = '';
let quitting = false;
let allowQuit = false;
let nextBridgeCommandId = 0;
const pendingBridgeCommands = new Map();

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

function showMainWindow() {
  if (!mainWindow || mainWindow.isDestroyed()) {
    return;
  }
  setPanelMode('compact');
  sendWindowCommand('compact');
  mainWindow.showInactive();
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
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send('bridge-event', payload);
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

  if (app.isPackaged && process.resourcesPath) {
    const backendDir = path.join(process.resourcesPath, 'say-pilot-ui-bridge');
    const executable = path.join(
      backendDir,
      process.platform === 'win32' ? 'say-pilot-ui-bridge.exe' : 'say-pilot-ui-bridge'
    );
    if (fs.existsSync(executable)) {
      return {
        command: executable,
        args: [],
        cwd: app.getPath('home'),
        env: Object.assign({}, process.env),
      };
    }
  }

  const projectRoot = path.resolve(
    String(process.env.SAY_PILOT_PROJECT_ROOT || '').trim() || path.resolve(__dirname, '..', '..')
  );
  const localPython = firstExisting([
    process.platform === 'win32'
      ? path.join(projectRoot, '.venv', 'Scripts', 'python.exe')
      : path.join(projectRoot, '.venv', 'bin', 'python'),
    process.env.SAY_PILOT_PYTHON,
  ]);
  const python = localPython || (process.platform === 'win32' ? 'python' : 'python3');
  const pythonPath = [path.join(projectRoot, 'src'), process.env.PYTHONPATH]
    .filter(Boolean)
    .join(path.delimiter);
  return {
    command: python,
    args: ['-m', 'say_pilot.voice.ui_bridge'],
    cwd: projectRoot,
    env: Object.assign({}, process.env, {
      PYTHONPATH: pythonPath,
      SAY_PILOT_PROJECT_ROOT: projectRoot,
      SAY_PILOT_PYTHON: python,
    }),
  };
}

function spawnBridge() {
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
    }
  });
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
  mainWindow.setBounds(next, false);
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
      sandbox: false,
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
    spawnBridge();
    createTray();
    createWindow();
  });
}
