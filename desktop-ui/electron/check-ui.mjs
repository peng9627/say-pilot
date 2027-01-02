import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';

const directory = path.dirname(fileURLToPath(import.meta.url));
const rendererDirectory = path.resolve(directory, '..');
const checks = [
  { html: 'index.html', js: 'app.js' },
  { html: 'chat/index.html', js: 'chat/chat.js' },
  { html: 'settings.html', js: 'settings.js' },
];
const errors = [];

function read(relativePath) {
  return fs.readFileSync(path.join(rendererDirectory, relativePath), 'utf8');
}

function collectMatches(value, expression) {
  return [...value.matchAll(expression)].map((match) => match[1]);
}

for (const item of checks) {
  const html = read(item.html);
  const source = read(item.js);
  const ids = collectMatches(html, /\bid=["']([^"']+)["']/g);
  const references = collectMatches(source, /getElementById\(["']([^"']+)["']\)/g);
  const duplicates = ids.filter((id, index) => ids.indexOf(id) !== index);
  const missing = references.filter((id) => !ids.includes(id));
  for (const id of duplicates) {
    errors.push(`${item.html} 存在重复 id：${id}`);
  }
  for (const id of missing) {
    errors.push(`${item.js} 引用了不存在的 id：${id}`);
  }
}

const css = read('styles.css') + read('chat/chat.css') + read('settings.css');
let depth = 0;
for (const character of css) {
  if (character === '{') depth += 1;
  if (character === '}') depth -= 1;
  if (depth < 0) errors.push('styles.css 存在多余的右大括号');
}
if (depth !== 0) errors.push('styles.css 大括号不平衡');

const main = fs.readFileSync(path.join(directory, 'main.js'), 'utf8');
const allowedBlock = main.match(/const ALLOWED_BRIDGE_ACTIONS = new Set\(\[([\s\S]*?)\]\)/);
const allowed = new Set(collectMatches(allowedBlock ? allowedBlock[1] : '', /['"]([a-z_]+)['"]/g));
for (const item of checks) {
  const source = read(item.js) + (item.html === 'chat/index.html' ? read('chat/transport.js') : '');
  for (const action of collectMatches(source, /\b(?:send|bridgeCommand)\(["']([a-z_]+)["']/g)) {
    if (!allowed.has(action)) {
      errors.push(`${item.js} 使用了未加入 Electron 白名单的动作：${action}`);
    }
  }
}

const javascriptFiles = [
  'app.js', 'chat/chat.js', 'chat/transport.js', 'chat/events.js', 'chat/markdown.js', 'settings.js',
  'electron/main.js', 'electron/preload.js',
];
for (const file of javascriptFiles) {
  const result = spawnSync(process.execPath, ['--check', path.join(rendererDirectory, file)], { encoding: 'utf8' });
  if (result.status !== 0) {
    errors.push(`${file} 语法检查失败：${result.stderr.trim()}`);
  }
}

if (errors.length) {
  console.error(errors.join('\n'));
  process.exitCode = 1;
} else {
  console.log(`Electron UI 静态检查通过：${checks.length} 个页面、${javascriptFiles.length} 个脚本`);
}
