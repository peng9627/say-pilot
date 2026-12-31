import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { app, BrowserWindow } from 'electron';

const directory = path.dirname(fileURLToPath(import.meta.url));
const rendererDirectory = path.resolve(directory, '..', '..');
const preload = path.join(directory, 'ui-smoke-preload.cjs');
app.commandLine.appendSwitch('disable-gpu');
app.disableHardwareAcceleration();
const pages = [
  { file: 'index.html', ids: ['app', 'messageText', 'detailPanel', 'exchangeInput'] },
  { file: 'history.html', ids: ['historyStatus', 'conversationItems', 'conversationDetail'] },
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
    width: 900,
    height: 760,
    webPreferences: {
      preload,
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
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
  } finally {
    window.destroy();
  }
}

try {
  console.log('Electron UI 冒烟测试启动');
  app.on('will-finish-launching', () => console.log('Electron UI 即将完成启动'));
  app.on('ready', () => console.log('Electron UI 宿主已就绪'));
  await app.whenReady();
  for (const page of pages) {
    console.log(`正在加载 ${page.file}`);
    await loadPage(page);
  }
  console.log(`Electron UI 冒烟测试通过：${pages.length} 个页面`);
} catch (error) {
  console.error(error && error.stack ? error.stack : error);
  process.exitCode = 1;
} finally {
  app.quit();
}
