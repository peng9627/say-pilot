import { packager } from '@electron/packager';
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

const rendererFiles = ['index.html', 'styles.css', 'app.js', 'tray-icon.svg'];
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

function stageApplication() {
  fs.rmSync(staging, { recursive: true, force: true });
  fs.mkdirSync(staging, { recursive: true });
  copyFiles(rendererFiles, path.join(projectRoot, 'desktop-ui'), staging);
  copyFiles(electronFiles, electronDirectory, staging);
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
}

stageApplication();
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
  prune: true,
  appBundleId: 'com.saypilot.desktop',
  extendInfo: {
    LSUIElement: true,
    NSMicrophoneUsageDescription: 'say-pilot 需要使用麦克风接收语音指令。',
    NSAppleEventsUsageDescription: 'say-pilot 需要控制系统语音朗读回复。',
  },
});
console.log(JSON.stringify(paths));
