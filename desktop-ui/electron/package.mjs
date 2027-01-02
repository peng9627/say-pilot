import { packager } from '@electron/packager';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const electronDirectory = path.dirname(fileURLToPath(import.meta.url));
const projectRoot = path.resolve(electronDirectory, '..', '..');
const staging = path.resolve(
  process.env.SAY_PILOT_STAGING || path.join(projectRoot, 'build', 'desktop-ui-electron')
);
const out = path.resolve(
  process.env.SAY_PILOT_OUT || path.join(projectRoot, 'dist', 'electron')
);
const platform = process.env.SAY_PILOT_PLATFORM || process.platform;
const arch = process.env.SAY_PILOT_ARCH || process.arch;
const electronVersion = process.env.SAY_PILOT_ELECTRON_VERSION || '44.13.3';

const rendererFiles = [
  'index.html',
  'styles.css',
  'app.js',
  'settings.html',
  'settings.css',
  'settings.js',
  'tray-icon.svg',
];
const electronFiles = ['main.js', 'preload.js'];

function copyFiles(files, sourceDirectory, destinationDirectory) {
  for (const file of files) {
    const source = path.join(sourceDirectory, file);
    const destination = path.join(destinationDirectory, file);
    if (!fs.existsSync(source)) {
      throw new Error(`找不到 Electron 打包文件：${source}`);
    }
    fs.copyFileSync(source, destination);
  }
}

function copyPythonSource(destinationDirectory) {
  const source = path.join(projectRoot, 'src', 'say_pilot');
  if (!fs.existsSync(path.join(source, 'voice', 'ui_bridge.py'))) {
    throw new Error(`找不到 Python bridge 源码：${source}`);
  }
  fs.mkdirSync(destinationDirectory, { recursive: true });
  fs.cpSync(source, path.join(destinationDirectory, 'say_pilot'), {
    recursive: true,
    filter: (entry) => {
      const name = path.basename(entry);
      return name !== '__pycache__' && name !== '.DS_Store';
    },
  });
}

function firstExisting(candidates) {
  return candidates.find((candidate) => candidate && fs.existsSync(candidate)) || '';
}

function bundledBridgePython() {
  return firstExisting([
    process.env.SAY_PILOT_BRIDGE_PYTHON,
    process.env.SAY_PILOT_PYTHON,
    process.platform === 'win32'
      ? path.join(projectRoot, '.venv', 'Scripts', 'python.exe')
      : path.join(projectRoot, '.venv', 'bin', 'python'),
  ]);
}

function buildBundledBridge() {
  const mode = String(process.env.SAY_PILOT_BUNDLE_BRIDGE || 'auto').trim().toLowerCase();
  if (mode === 'off') {
    return '';
  }
  const executableName = process.platform === 'win32'
    ? 'say-pilot-ui-bridge.exe'
    : 'say-pilot-ui-bridge';
  const explicitBundle = String(process.env.SAY_PILOT_BRIDGE_BUNDLE || '').trim();
  const bridgeDist = path.join(projectRoot, 'build', 'say-pilot-ui-bridge');
  const explicitPath = explicitBundle
    ? path.resolve(explicitBundle)
    : path.join(bridgeDist, executableName);
  if (explicitBundle && fs.existsSync(explicitPath)) {
    return path.dirname(explicitPath);
  }

  const python = bundledBridgePython();
  if (!python) {
    if (mode === 'required') {
      throw new Error('找不到用于构建内置 Python bridge 的解释器，请设置 SAY_PILOT_BRIDGE_PYTHON');
    }
    return '';
  }
  const probe = spawnSync(python, ['-m', 'PyInstaller', '--version'], {
    cwd: projectRoot,
    encoding: 'utf8',
  });
  if (probe.status !== 0) {
    if (mode === 'required') {
      throw new Error('当前 Python 环境没有安装 PyInstaller，无法生成内置 bridge');
    }
    return '';
  }

  fs.rmSync(bridgeDist, { recursive: true, force: true });
  const workPath = path.join(projectRoot, 'build', 'say-pilot-ui-bridge-work');
  const specPath = path.join(projectRoot, 'packaging', 'say_pilot_ui_bridge.spec');
  fs.rmSync(workPath, { recursive: true, force: true });
  const args = [
    '-m', 'PyInstaller', '--noconfirm', '--clean',
    '--distpath', bridgeDist,
    '--workpath', workPath,
    specPath,
  ];
  const buildEnv = Object.assign({}, process.env);
  if (platform === 'darwin') {
    buildEnv.SAY_PILOT_BRIDGE_TARGET_ARCH = arch === 'x64' ? 'x86_64' : arch;
  }
  const result = spawnSync(python, args, {
    cwd: projectRoot,
    stdio: 'inherit',
    env: buildEnv,
  });
  const bundlePath = path.join(bridgeDist, 'say-pilot-ui-bridge', executableName);
  if (result.status !== 0 || !fs.existsSync(bundlePath)) {
    if (mode === 'required') {
      throw new Error('PyInstaller 没有生成可用的 Python bridge');
    }
    return '';
  }
  return path.dirname(bundlePath);
}

function stageAgentBundles() {
  const bundleRoot = path.join(projectRoot, 'build', 'electron-agent-bundles');
  fs.rmSync(bundleRoot, { recursive: true, force: true });
  const entries = [
    ['SAY_PILOT_CODEX_BUNDLE', 'codex'],
    ['SAY_PILOT_CLAUDE_BUNDLE', 'claude'],
  ];
  let copied = false;
  for (const [variable, bundleName] of entries) {
    const configured = String(process.env[variable] || '').trim();
    if (!configured) {
      continue;
    }
    const source = path.resolve(configured);
    if (!fs.existsSync(source)) {
      throw new Error(`${variable} 指向的路径不存在：${source}`);
    }
    const destination = path.join(bundleRoot, bundleName);
    if (fs.statSync(source).isDirectory()) {
      fs.cpSync(source, destination, {
        recursive: true,
        filter: (entry) => !['__pycache__', '.DS_Store'].includes(path.basename(entry)),
      });
    } else {
      fs.mkdirSync(destination, { recursive: true });
      fs.copyFileSync(source, path.join(destination, bundleName));
    }
    copied = true;
  }
  return copied ? bundleRoot : '';
}

function stageApplication() {
  fs.rmSync(staging, { recursive: true, force: true });
  fs.mkdirSync(staging, { recursive: true });
  copyFiles(rendererFiles, path.join(projectRoot, 'desktop-ui'), staging);
  copyFiles(electronFiles, electronDirectory, staging);
  const chat = path.join(staging, 'chat');
  fs.mkdirSync(chat);
  copyFiles(['index.html', 'chat.css', 'markdown.js', 'transport.js', 'events.js', 'chat.js'],
    path.join(projectRoot, 'desktop-ui', 'chat'), chat);
  copyPythonSource(path.join(staging, 'python-src'));
  fs.writeFileSync(
    path.join(staging, 'package.json'),
    `${JSON.stringify({
      name: 'say-pilot',
      version: '0.1.0',
      private: true,
      main: 'main.js',
    }, null, 2)}\n`,
    'utf8'
  );
  fs.writeFileSync(
    path.join(staging, 'app-runtime-config.json'),
    `${JSON.stringify({
      projectRoot: process.env.SAY_PILOT_PROJECT_ROOT || '',
    }, null, 2)}\n`,
    'utf8'
  );
}

const bundledBridge = buildBundledBridge();
const agentBundles = stageAgentBundles();
stageApplication();
const extraResources = [path.join(staging, 'python-src')];
if (agentBundles) {
  extraResources.push(agentBundles);
}

// Packager 的 extraResource 默认复制会把 PyInstaller 的相对链接指向构建机。
// afterAsar 的 buildPath 是 Resources/app，外层 .app 在此之后才重命名和签名。
async function copyBridge({ buildPath }) {
  const destination = path.join(path.dirname(buildPath), path.basename(bundledBridge));
  await fs.promises.cp(bundledBridge, destination, { recursive: true, verbatimSymlinks: true });
  if (platform === 'darwin') {
    const root = await fs.promises.realpath(destination);
    for (const entry of await fs.promises.readdir(root, { recursive: true, withFileTypes: true })) {
      if (!entry.isSymbolicLink()) continue;
      const link = path.join(entry.parentPath, entry.name);
      const target = await fs.promises.realpath(link);
      if (path.isAbsolute(await fs.promises.readlink(link)) || !target.startsWith(root + path.sep)) {
        throw new Error(`内置桥接程序含不可迁移的链接：${link}`);
      }
    }
  }
}

const paths = await packager({
  dir: staging,
  name: 'say-pilot',
  appVersion: '0.1.0',
  electronVersion,
  platform,
  arch,
  out,
  overwrite: true,
  asar: true,
  afterAsar: bundledBridge ? [copyBridge] : [],
  extraResource: extraResources,
  prune: true,
  appBundleId: 'com.saypilot.desktop',
  extendInfo: {
    LSUIElement: true,
    NSMicrophoneUsageDescription: 'say-pilot 需要使用麦克风接收语音指令。',
    NSAppleEventsUsageDescription: 'say-pilot 需要控制系统语音朗读回复。',
  },
});
console.log(JSON.stringify(paths));
