import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { app, BrowserWindow } from 'electron';
import { verifyPanelFlow } from './panel-flows.mjs';
import { verifyRendererFlow } from './renderer-flows.mjs';

const directory = path.dirname(fileURLToPath(import.meta.url));
const rendererDirectory = path.resolve(directory, '..', '..');
const preload = path.join(directory, 'ui-smoke-preload.cjs');
app.commandLine.appendSwitch('disable-gpu');
app.disableHardwareAcceleration();
app.commandLine.appendSwitch('force-prefers-reduced-motion');
const pages = [
  { file: 'index.html', ids: ['app', 'messageText', 'detailPanel', 'exchangeInput', 'localAppWindowButton'] },
  { file: 'chat/index.html', ids: ['convList', 'messages', 'archive', 'newChat', 'input', 'send', 'composerNewChat'] },
  { file: 'settings.html', ids: ['settingsForm', 'agentInput', 'saveButton'] },
];

if (process.env.SAY_PILOT_RUN_ELECTRON_UI !== '1') {
  for (const page of pages) {
    const html = await (await import('node:fs/promises')).readFile(path.join(rendererDirectory, page.file), 'utf8');
    const missing = page.ids.filter((id) => !new RegExp(`\\bid=["']${id}["']`).test(html));
    if (missing.length) {
      throw new Error(`${page.file} 缺少 DOM 节点：${missing.join(', ')}`);
    }
  }
  console.log(`Electron UI 契约冒烟测试通过：${pages.length} 个页面`);
  process.exit(0);
}

async function loadPage(page) {
  const window = new BrowserWindow({
    show: false,
    width: page.file === 'index.html' ? 440 : 900,
    height: page.file === 'index.html' ? 620 : 760,
    frame: page.file !== 'index.html',
    webPreferences: {
      preload,
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      backgroundThrottling: false,
    },
  });
  try {
    await window.loadFile(path.join(rendererDirectory, page.file));
    await new Promise((resolve) => setTimeout(resolve, 120));
    const result = await window.webContents.executeJavaScript(`(() => {
      const required = ${JSON.stringify(page.ids)};
      const missing = required.filter((id) => !document.getElementById(id));
      const app = document.getElementById('app');
      if (app && document.getElementById('brandButton')) {
        document.getElementById('brandButton').click();
      }
      return {
        missing,
        detailOpened: Boolean(app && app.classList.contains('detail-mode')),
      };
    })()`);
    if (result.missing.length) {
      throw new Error(`${page.file} 缺少 DOM 节点：${result.missing.join(', ')}`);
    }
    if (page.file === 'index.html' && !result.detailOpened) {
      throw new Error('index.html 点击品牌按钮后没有打开详情面板');
    }
    await verifyPanelFlow(window, page.file);
    await verifyRendererFlow(window, page.file);
  } finally {
    window.destroy();
  }
}

// Electron 在入口模块求值结束后才触发 ready，顶层等待会让两者互相等待。
async function runSmoke() {
  console.log('Electron UI 冒烟测试启动');
  // 每页单独建窗，销毁上一页后仍需继续运行。
  app.on('window-all-closed', () => {});
  app.on('will-finish-launching', () => console.log('Electron UI 即将完成启动'));
  app.on('ready', () => console.log('Electron UI 宿主已就绪'));
  await app.whenReady();
  for (const page of pages) {
    console.log(`正在加载 ${page.file}`);
    await loadPage(page);
  }
  console.log(`Electron UI 冒烟测试通过：${pages.length} 个页面`);
}

runSmoke().then(() => app.quit(), (error) => {
  console.error(error && error.stack ? error.stack : error);
  app.exit(1);
});
