"""网页端大脑消息的 Markdown 渲染测试。"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
CHAT = ROOT / "desktop-ui" / "chat"
UI_JS = ROOT / "cloudflare" / "test" / "chat-html.mjs"

CASES = {
    "unordered": "结论如下：\n- 第一项\n- 第二项",
    "line_breaks": "第一行\n第二行\n\n新段落",
    "headings": "# 一级标题\n\n### 三级标题",
    "fenced_code": "```python\nprint('<tag>')\n- not a list\n```",
    "inline": "**加粗**、*斜体*、~~删除~~、`inline <code>`、[链接](https://example.com/a?x=1&y=2)",
    "nested_emphasis": "**粗体中的 *斜体***\n\n*斜体中的 **粗体***\n\n*italic **bold** more*\n\n*a **b** c*",
    "list_formatting": "- **重点** 与 `code`\n- [文档](https://example.com/docs)\n  - 子项\n- [x] 完成",
    "crlf": "第一行\r\n\r\n- 项目\r\n- 第二项",
    "ordered_nested": "1. 第一步\n2. 第二步\n   - 子项 A\n   - 子项 B\n3. 第三步",
    "code_in_list": "- 运行：\n  ```js\n  const x = 1;\n  ```",
    "quote_rule_table": "> 引用第一行\n> 引用第二行\n\n---\n\n| 名称 | 状态 |\n| :--- | ---: |\n| 构建 | 通过 |",
    "task_and_image": "- [x] 已完成\n- [ ] 待办\n\n![截图](https://example.com/shot.png)",
    "unmatched_backticks": "文本 ``unmatched",
    "unclosed_formatting": "**没有闭合\n*也没有闭合\n~~没有闭合",
    "empty": "  \n\t\n",
    "xss": "<img src=x onerror=alert(1)>\n\n[危险](javascript:alert(1))\n\n[数据](data:text/html,<script>alert(1)</script>)\n\n<script>alert(1)</script>",
}

NODE_RUNNER = r"""
import { pathToFileURL } from "node:url";

const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const payload = JSON.parse(Buffer.concat(chunks).toString("utf8"));
const cloudflare = await import(pathToFileURL(payload.uiPath).href);
const templates = {
  cloudflare: cloudflare.APP_HTML,
  desktop: payload.desktopHtml,
};
const outputs = {};
const wiring = {};
const syntax = {};
for (const [name, html] of Object.entries(templates)) {
  const scripts = [...html.matchAll(/<script[^>]*>([\s\S]*?)<\/script>/gi)].map((match) => match[1]);
  if (!scripts.length) throw new Error(name + ": missing inline script");
  try {
    for (const script of scripts) new Function(script);
    syntax[name] = true;
  } catch (error) {
    throw new Error(name + ": invalid inline script: " + error.message);
  }
  const start = html.indexOf("function renderMarkdown(text) {");
  const end = html.indexOf("  return renderBlocks(normalized.split(newline));", start);
  const endBrace = html.indexOf("}", end) + 1;
  if (start < 0 || end < 0) throw new Error(name + ": missing renderMarkdown or appendMessage");
  const render = new Function(html.slice(start, endBrace) + "; return renderMarkdown;")();
  outputs[name] = {};
  for (const [caseName, source] of Object.entries(payload.cases)) {
    outputs[name][caseName] = render(source);
  }
  wiring[name] = {
    assistantMarkdown:
      html.includes("if (role === 'assistant') {") &&
      html.includes("body.classList.add('markdown');") &&
      html.includes("body.innerHTML = renderMarkdown(text);"),
    plainTextFallback: html.includes("body.textContent = text;"),
    assistantWhiteSpace:
      html.includes(".bubble.assistant { align-self: flex-start;") &&
      html.includes("white-space: normal;"),
    taskLayoutStyles:
      /li\.task-item > input\.task-check \{[^}]*min-height: 0;/.test(html) &&
      html.includes(".bubble.assistant .bubble-text li.task-item > .task-body { grid-column: 2;"),
  };
}
for (const caseName of Object.keys(payload.cases)) {
  if (outputs.cloudflare[caseName] !== outputs.desktop[caseName]) {
    throw new Error("renderer mismatch for " + caseName);
  }
}
process.stdout.write(JSON.stringify({ outputs, wiring, syntax }));
"""


@pytest.fixture(scope="module")
def rendered():
    node = shutil.which("node")
    if not node:
        pytest.skip("需要 Node.js 运行网页内嵌的 Markdown 渲染器")
    payload = json.dumps(
        {
            "uiPath": str(UI_JS),
            "desktopHtml": "<style>" + (CHAT / "chat.css").read_text(encoding="utf-8") + "</style>" + "".join(
                "<script>" + (CHAT / name).read_text(encoding="utf-8") + "</script>"
                for name in ("markdown.js", "transport.js", "events.js", "chat.js")
            ),
            "cases": CASES,
        },
        ensure_ascii=False,
    )
    proc = subprocess.run(
        [node, "--input-type=module", "-e", NODE_RUNNER],
        input=payload,
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    return json.loads(proc.stdout)


def test_unordered_list_and_line_breaks(rendered):
    output = rendered["outputs"]["cloudflare"]["unordered"]
    assert "<ul><li>第一项</li><li>第二项</li></ul>" in output
    assert "- 第一项" not in output

    output = rendered["outputs"]["cloudflare"]["line_breaks"]
    assert "<p>第一行<br>第二行</p><p>新段落</p>" == output


def test_headings_and_fenced_code(rendered):
    output = rendered["outputs"]["cloudflare"]["headings"]
    assert "<h1>一级标题</h1><h3>三级标题</h3>" == output

    output = rendered["outputs"]["cloudflare"]["fenced_code"]
    assert '<pre><code class="language-python">print(&#39;&lt;tag&gt;&#39;)\n- not a list</code></pre>' == output


def test_inline_markdown_and_links(rendered):
    output = rendered["outputs"]["cloudflare"]["inline"]
    assert "<strong>加粗</strong>" in output
    assert "<em>斜体</em>" in output
    assert "<del>删除</del>" in output
    assert "<code>inline &lt;code&gt;</code>" in output
    assert '<a href="https://example.com/a?x=1&amp;y=2" target="_blank" rel="noopener noreferrer">链接</a>' in output


def test_nested_emphasis(rendered):
    output = rendered["outputs"]["cloudflare"]["nested_emphasis"]
    assert "<strong>粗体中的 <em>斜体</em></strong>" in output
    assert "<em>斜体中的 <strong>粗体</strong></em>" in output
    assert "<em>italic <strong>bold</strong> more</em>" in output
    assert "<em>a <strong>b</strong> c</em>" in output


def test_list_item_formatting_and_crlf(rendered):
    output = rendered["outputs"]["cloudflare"]["list_formatting"]
    assert "<strong>重点</strong>" in output
    assert "<code>code</code>" in output
    assert '<a href="https://example.com/docs" target="_blank" rel="noopener noreferrer">文档</a>' in output
    assert "<ul><li><strong>重点</strong> 与 <code>code</code></li>" in output
    assert "<ul><li>子项</li></ul></li>" in output
    assert 'aria-label="已完成"><div class="task-body">完成</div></li>' in output

    output = rendered["outputs"]["cloudflare"]["crlf"]
    assert output == "<p>第一行</p><ul><li>项目</li><li>第二项</li></ul>"


def test_ordered_nested_lists_and_code_in_list(rendered):
    output = rendered["outputs"]["cloudflare"]["ordered_nested"]
    assert "<ol><li>第一步</li><li>第二步<ul><li>子项 A</li><li>子项 B</li></ul></li><li>第三步</li></ol>" == output

    output = rendered["outputs"]["cloudflare"]["code_in_list"]
    assert '<ul><li><p>运行：</p><pre><code class="language-js">const x = 1;</code></pre></li></ul>' == output


def test_quote_rule_and_table(rendered):
    output = rendered["outputs"]["cloudflare"]["quote_rule_table"]
    assert "<blockquote><p>引用第一行<br>引用第二行</p></blockquote><hr>" in output
    assert '<div class="md-table-wrap"><table><thead><tr><th>名称</th><th class="align-right">状态</th></tr></thead>' in output
    assert '<tbody><tr><td>构建</td><td class="align-right">通过</td></tr></tbody></table></div>' in output


def test_raw_html_and_unsafe_links_are_escaped(rendered):
    output = rendered["outputs"]["cloudflare"]["xss"]
    assert "&lt;img src=x onerror=alert(1)&gt;" in output
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in output
    assert "<img" not in output
    assert "<script" not in output
    assert 'href="javascript:' not in output
    assert 'href="data:' not in output
    assert "危险" in output
    assert "数据" in output


def test_task_list_image_and_unmatched_backticks(rendered):
    output = rendered["outputs"]["cloudflare"]["task_and_image"]
    assert '<li class="task-item"><input class="task-check" type="checkbox" disabled checked aria-label="已完成"><div class="task-body">已完成</div></li>' in output
    assert '<li class="task-item"><input class="task-check" type="checkbox" disabled aria-label="未完成"><div class="task-body">待办</div></li>' in output
    assert '<a class="md-image-link" href="https://example.com/shot.png" target="_blank" rel="noopener noreferrer">截图</a>' in output
    assert "![截图]" not in output

    output = rendered["outputs"]["cloudflare"]["unmatched_backticks"]
    assert output == "<p>文本 ``unmatched</p>"


def test_unclosed_formatting_and_empty_input(rendered):
    output = rendered["outputs"]["cloudflare"]["unclosed_formatting"]
    assert output == "<p>**没有闭合<br>*也没有闭合<br>~~没有闭合</p>"
    assert rendered["outputs"]["cloudflare"]["empty"] == ""


@pytest.mark.parametrize("name", ["cloudflare", "desktop"])
def test_message_roles_use_expected_rendering(rendered, name):
    wiring = rendered["wiring"][name]
    assert wiring["assistantMarkdown"] is True
    assert wiring["plainTextFallback"] is True
    assert wiring["assistantWhiteSpace"] is True
    assert wiring["taskLayoutStyles"] is True
    assert rendered["syntax"][name] is True
