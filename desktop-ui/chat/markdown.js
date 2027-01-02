  function renderMarkdown(text) {
    const backtick = String.fromCharCode(96);
    const backslash = String.fromCharCode(92);
    const newline = String.fromCharCode(10);
    const cr = String.fromCharCode(13);
    const tab = String.fromCharCode(9);
    const punctuation = backslash + backtick + '*_{}[]()#+-.!>~|';
    const entities = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

    function escapeHtml(value) {
      return String(value).replace(/[&<>"']/g, (ch) => entities[ch]);
    }

    function isSpace(ch) {
      return !ch || ch.trim() === '';
    }

    function isWordChar(ch) {
      return !!ch && /[A-Za-z0-9]/.test(ch);
    }

    function leadingIndent(line) {
      let index = 0;
      let width = 0;
      while (index < line.length && (line[index] === ' ' || line[index] === tab)) {
        width += line[index] === tab ? 4 : 1;
        index += 1;
      }
      return { width, index };
    }

    function stripIndent(line, width) {
      let index = 0;
      let consumed = 0;
      while (index < line.length && consumed < width) {
        if (line[index] === ' ') { consumed += 1; index += 1; continue; }
        if (line[index] === tab) { consumed += 4; index += 1; continue; }
        break;
      }
      return line.slice(index);
    }

    function sanitizeUrl(value) {
      let raw = String(value || '').trim();
      if (raw[0] === '<' && raw[raw.length - 1] === '>') raw = raw.slice(1, -1).trim();
      if (!raw) return '';
      try {
        const parsed = new URL(raw);
        if (parsed.protocol === 'http:' || parsed.protocol === 'https:' || parsed.protocol === 'mailto:') return parsed.href;
      } catch (err) {
        return '';
      }
      return '';
    }

    function stripTitle(value) {
      const target = value.trim();
      const quote = target[target.length - 1];
      if (quote !== '"' && quote !== "'") return target;
      let pos = target.length - 2;
      while (pos >= 0 && target[pos] !== quote) pos -= 1;
      if (pos <= 0 || !isSpace(target[pos - 1])) return target;
      return target.slice(0, pos - 1).trim();
    }

    function findCodeEnd(source, from, count) {
      let pos = source.indexOf(backtick, from);
      while (pos >= 0) {
        let run = 1;
        while (source[pos + run] === backtick) run += 1;
        if (run === count) return pos;
        pos = source.indexOf(backtick, pos + run);
      }
      return -1;
    }

    function findBalanced(source, from, open, close) {
      let depth = 0;
      for (let index = from; index < source.length; index += 1) {
        if (source[index] === backslash) {
          index += 1;
          continue;
        }
        if (source[index] === open) depth += 1;
        else if (source[index] === close) {
          if (depth === 0) return index;
          depth -= 1;
        }
      }
      return -1;
    }

    function canOpenDelimiter(source, start, char, run) {
      if (isSpace(source[start + run])) return false;
      return !(char === '_' && isWordChar(source[start - 1]));
    }

    function canCloseDelimiter(source, start, char, run) {
      if (isSpace(source[start - 1])) return false;
      return !(char === '_' && isWordChar(source[start + run]));
    }

    function findDelimiterEnd(source, from, char, size) {
      const nested = [];
      for (let index = from; index < source.length; index += 1) {
        if (source[index] === backslash) {
          index += 1;
          continue;
        }
        if (source[index] === backtick) {
          let run = 1;
          while (source[index + run] === backtick) run += 1;
          const end = findCodeEnd(source, index + run, run);
          if (end >= 0) {
            index = end + run - 1;
            continue;
          }
          index += run - 1;
          continue;
        }
        if (source[index] !== char) continue;
        let run = 1;
        while (source[index + run] === char) run += 1;
        if (char === '~' && run < 2) {
          index += run - 1;
          continue;
        }
        const opens = canOpenDelimiter(source, index, char, run);
        const closes = canCloseDelimiter(source, index, char, run);
        if (closes) {
          const top = nested.length ? nested[nested.length - 1] : 0;
          if (top === run) {
            nested.pop();
            index += run - 1;
            continue;
          }
          if (run === size) return index;
          if (run < size) {
            if (opens) nested.push(run);
            index += run - 1;
            continue;
          }
          if (!nested.length) return index;
          return index + run - size;
        }
        if (opens) nested.push(run);
        index += run - 1;
      }
      return -1;
    }

    function renderInline(source) {
      let out = '';
      let index = 0;
      while (index < source.length) {
        const ch = source[index];
        if (ch === backslash && index + 1 < source.length && punctuation.indexOf(source[index + 1]) >= 0) {
          out += escapeHtml(source[index + 1]);
          index += 2;
          continue;
        }
        if (ch === backtick) {
          let count = 1;
          while (source[index + count] === backtick) count += 1;
          const end = findCodeEnd(source, index + count, count);
          if (end >= 0) {
            let code = source.slice(index + count, end).split(newline).join(' ');
            if (code.length >= 2 && code[0] === ' ' && code[code.length - 1] === ' ' && code.trim()) code = code.slice(1, -1);
            out += '<code>' + escapeHtml(code) + '</code>';
            index = end + count;
            continue;
          }
          out += escapeHtml(source.slice(index, index + count));
          index += count;
          continue;
        }
        if (ch === '!' && source[index + 1] === '[') {
          const labelEnd = findBalanced(source, index + 2, '[', ']');
          if (labelEnd > 0 && source[labelEnd + 1] === '(') {
            const targetEnd = findBalanced(source, labelEnd + 2, '(', ')');
            if (targetEnd > 0) {
              const label = source.slice(index + 2, labelEnd);
              const target = stripTitle(source.slice(labelEnd + 2, targetEnd));
              const url = sanitizeUrl(target);
              if (url) {
                out += '<a class="md-image-link" href="' + escapeHtml(url) + '" target="_blank" rel="noopener noreferrer">' + renderInline(label || url) + '</a>';
              } else {
                out += renderInline(label);
              }
              index = targetEnd + 1;
              continue;
            }
          }
        }
        if (ch === '[') {
          const labelEnd = findBalanced(source, index + 1, '[', ']');
          if (labelEnd > 0 && source[labelEnd + 1] === '(') {
            const targetEnd = findBalanced(source, labelEnd + 2, '(', ')');
            if (targetEnd > 0) {
              const label = source.slice(index + 1, labelEnd);
              const target = stripTitle(source.slice(labelEnd + 2, targetEnd));
              const url = sanitizeUrl(target);
              out += url
                ? '<a href="' + escapeHtml(url) + '" target="_blank" rel="noopener noreferrer">' + renderInline(label) + '</a>'
                : renderInline(label);
              index = targetEnd + 1;
              continue;
            }
          }
        }
        if (ch === '<') {
          const end = source.indexOf('>', index + 1);
          if (end > index + 1) {
            const display = source.slice(index + 1, end);
            const url = sanitizeUrl(display);
            if (url) {
              out += '<a href="' + escapeHtml(url) + '" target="_blank" rel="noopener noreferrer">' + escapeHtml(display) + '</a>';
              index = end + 1;
              continue;
            }
          }
        }
        if (ch === '*' || ch === '_' || ch === '~') {
          let count = 1;
          while (source[index + count] === ch) count += 1;
          if (ch === '~' && count < 2) {
            out += '~';
            index += 1;
            continue;
          }
          if (ch === '_' && index > 0 && (isWordChar(source[index - 1]) || (source[index - 1] === '_' && isWordChar(source[index - 2])))) {
            out += '_';
            index += 1;
            continue;
          }
          const size = ch === '~' ? 2 : Math.min(count, 3);
          if (isSpace(source[index + size])) {
            out += escapeHtml(source.slice(index, index + size));
            index += size;
            continue;
          }
          if (index + size < source.length) {
            const end = findDelimiterEnd(source, index + size, ch, size);
            if (end > index + size) {
              const inner = source.slice(index + size, end);
              if (inner.trim()) {
                let rendered = renderInline(inner);
                if (size === 2 && ch === '~') rendered = '<del>' + rendered + '</del>';
                else if (size === 3) rendered = '<strong><em>' + rendered + '</em></strong>';
                else if (size === 2) rendered = '<strong>' + rendered + '</strong>';
                else rendered = '<em>' + rendered + '</em>';
                out += rendered;
                index = end + size;
                continue;
              }
            }
          }
          out += escapeHtml(source.slice(index, index + size));
          index += size;
          continue;
        }
        out += escapeHtml(ch);
        index += 1;
      }
      return out;
    }

    function matchFence(line) {
      const indent = leadingIndent(line);
      if (indent.width > 3) return null;
      const ch = line[indent.index];
      if (ch !== '~' && ch !== backtick) return null;
      let length = 0;
      while (line[indent.index + length] === ch) length += 1;
      if (length < 3) return null;
      const info = line.slice(indent.index + length).trim();
      if (ch === backtick && info.indexOf(backtick) >= 0) return null;
      return { char: ch, length, info };
    }

    function isClosingFence(line, fence) {
      const indent = leadingIndent(line);
      if (indent.width > 3) return false;
      let length = 0;
      while (line[indent.index + length] === fence.char) length += 1;
      if (length < fence.length) return false;
      return line.slice(indent.index + length).trim() === '';
    }

    function matchHeading(line) {
      const indent = leadingIndent(line);
      if (indent.width > 3) return null;
      let level = 0;
      while (line[indent.index + level] === '#') level += 1;
      if (level < 1 || level > 6) return null;
      const restStart = indent.index + level;
      if (restStart < line.length && !isSpace(line[restStart])) return null;
      let content = line.slice(restStart).trim();
      let end = content.length;
      while (end > 0 && content[end - 1] === '#') end -= 1;
      if (end > 0 && end < content.length && isSpace(content[end - 1])) content = content.slice(0, end).trim();
      return { level, content };
    }

    function isRule(line) {
      const compact = line.trim().split(' ').join('').split(tab).join('');
      if (compact.length < 3) return false;
      const first = compact[0];
      if (first !== '-' && first !== '*' && first !== '_') return false;
      for (let index = 0; index < compact.length; index += 1) {
        if (compact[index] !== first) return false;
      }
      return true;
    }

    function isQuote(line) {
      const indent = leadingIndent(line);
      return indent.width <= 3 && line[indent.index] === '>';
    }

    function stripQuote(line) {
      const indent = leadingIndent(line);
      let rest = line.slice(indent.index + 1);
      if (rest[0] === ' ') rest = rest.slice(1);
      return rest;
    }

    function matchListItem(line) {
      const indent = leadingIndent(line);
      const rest = line.slice(indent.index);
      if (!rest) return null;
      let markerLength = 1;
      let ordered = false;
      let start = 1;
      if (rest[0] === '-' || rest[0] === '*' || rest[0] === '+') {
        if (rest.length > 1 && !isSpace(rest[1])) return null;
      } else {
        let digits = '';
        while (digits.length < 9 && rest[digits.length] >= '0' && rest[digits.length] <= '9') digits += rest[digits.length];
        if (!digits || (rest[digits.length] !== '.' && rest[digits.length] !== ')')) return null;
        if (rest.length > digits.length + 1 && !isSpace(rest[digits.length + 1])) return null;
        ordered = true;
        start = Math.max(1, Number(digits));
        markerLength = digits.length + 1;
      }
      let contentStart = markerLength;
      while (contentStart < rest.length && isSpace(rest[contentStart])) contentStart += 1;
      let content = rest.slice(contentStart);
      let task = null;
      if (content.length >= 3 && content[0] === '[' && content[2] === ']' && (content.length === 3 || isSpace(content[3]))) {
        const mark = content[1].toLowerCase();
        if (mark === ' ' || mark === 'x') {
          task = mark === 'x';
          let taskStart = 3;
          while (taskStart < content.length && isSpace(content[taskStart])) taskStart += 1;
          content = content.slice(taskStart);
        }
      }
      return { indent: indent.width, ordered, start, markerLength: contentStart, content, task };
    }

    function splitTableRow(line) {
      let value = line.trim();
      if (value[0] === '|') value = value.slice(1);
      if (value[value.length - 1] === '|') value = value.slice(0, -1);
      const cells = [];
      let cell = '';
      let inCode = false;
      for (let index = 0; index < value.length; index += 1) {
        const ch = value[index];
        if (ch === backslash && index + 1 < value.length) {
          cell += value[index + 1];
          index += 1;
          continue;
        }
        if (ch === backtick) {
          inCode = !inCode;
          cell += ch;
          continue;
        }
        if (ch === '|' && !inCode) {
          cells.push(cell.trim());
          cell = '';
          continue;
        }
        cell += ch;
      }
      cells.push(cell.trim());
      return cells;
    }

    function parseTableAlign(cell) {
      let value = cell.trim();
      if (value.length < 3) return null;
      const left = value[0] === ':';
      const right = value[value.length - 1] === ':';
      if (left) value = value.slice(1);
      if (right) value = value.slice(0, -1);
      if (value.length < 3) return null;
      for (let index = 0; index < value.length; index += 1) {
        if (value[index] !== '-') return null;
      }
      return left && right ? 'center' : (right ? 'right' : 'left');
    }

    function matchTable(lines, index) {
      if (index + 1 >= lines.length) return null;
      if (lines[index].indexOf('|') < 0 || lines[index + 1].indexOf('|') < 0) return null;
      const headers = splitTableRow(lines[index]);
      const aligns = splitTableRow(lines[index + 1]).map(parseTableAlign);
      if (!headers.length || headers.length !== aligns.length || aligns.some((value) => !value)) return null;
      return { headers, aligns };
    }

    function startsBlock(lines, index) {
      const line = lines[index];
      if (!line || !line.trim()) return false;
      if (matchFence(line) || matchHeading(line) || isRule(line) || isQuote(line) || matchTable(lines, index) || matchListItem(line)) return true;
      return leadingIndent(line).width >= 4;
    }

    function renderTable(lines, index) {
      const spec = matchTable(lines, index);
      let pos = index + 2;
      const rows = [];
      while (pos < lines.length && lines[pos].trim() && lines[pos].indexOf('|') >= 0 && !matchFence(lines[pos])) {
        const cells = splitTableRow(lines[pos]);
        if (cells.length) rows.push(cells);
        pos += 1;
      }
      function cell(tag, value, align) {
        const cls = align && align !== 'left' ? ' class="align-' + align + '"' : '';
        return '<' + tag + cls + '>' + renderInline(value || '') + '</' + tag + '>';
      }
      let html = '<div class="md-table-wrap"><table><thead><tr>';
      for (let col = 0; col < spec.headers.length; col += 1) html += cell('th', spec.headers[col], spec.aligns[col]);
      html += '</tr></thead><tbody>';
      for (const row of rows) {
        html += '<tr>';
        for (let col = 0; col < spec.headers.length; col += 1) html += cell('td', row[col] || '', spec.aligns[col]);
        html += '</tr>';
      }
      return { html: html + '</tbody></table></div>', next: pos };
    }

    function parseList(lines, start) {
      const roots = [];
      const stack = [];
      let index = start;
      let lastEntry = null;
      let lastIndent = 0;
      let lastContentIndent = 2;
      const firstItem = matchListItem(lines[start]);
      const rootIndent = firstItem ? firstItem.indent : 0;
      while (index < lines.length) {
        const line = lines[index];
        if (!line.trim()) {
          let next = index + 1;
          while (next < lines.length && !lines[next].trim()) next += 1;
          if (next >= lines.length) break;
          const nextItem = matchListItem(lines[next]);
          if (nextItem && nextItem.indent >= rootIndent) {
            index = next;
            continue;
          }
          if (lastEntry && leadingIndent(lines[next]).width >= lastIndent + 2) {
            lastEntry.lines.push('');
            index = next;
            continue;
          }
          break;
        }
        const item = matchListItem(line);
        if (item) {
          while (stack.length && item.indent < stack[stack.length - 1].indent) stack.pop();
          if (stack.length && item.indent === stack[stack.length - 1].indent && item.ordered !== stack[stack.length - 1].ordered) stack.pop();
          if (!stack.length || item.indent > stack[stack.length - 1].indent) {
            const node = { ordered: item.ordered, start: item.start, indent: item.indent, items: [] };
            if (stack.length) {
              const parent = stack[stack.length - 1];
              parent.items[parent.items.length - 1].children.push(node);
            } else {
              roots.push(node);
            }
            stack.push(node);
          }
          const entry = { lines: [item.content], children: [], task: item.task };
          stack[stack.length - 1].items.push(entry);
          lastEntry = entry;
          lastIndent = item.indent;
          lastContentIndent = item.indent + item.markerLength;
          index += 1;
          continue;
        }
        if (lastEntry) {
          const indent = leadingIndent(line);
          if (indent.width >= lastIndent + 2) {
            lastEntry.lines.push(stripIndent(line, Math.min(indent.width, lastContentIndent)));
            index += 1;
            continue;
          }
          if (!startsBlock(lines, index)) {
            lastEntry.lines.push(line.trim());
            index += 1;
            continue;
          }
        }
        break;
      }
      function renderList(node) {
        const tag = node.ordered ? 'ol' : 'ul';
        const startAttr = node.ordered && node.start !== 1 ? ' start="' + node.start + '"' : '';
        let html = '<' + tag + startAttr + '>';
        for (const entry of node.items) {
          let body = renderBlocks(entry.lines);
          if (body.indexOf('<p>') === 0 && body.indexOf('</p>') === body.length - 4) body = body.slice(3, -4);
          for (const child of entry.children) body += renderList(child);
          if (entry.task === null) {
            html += '<li>' + body + '</li>';
          } else {
            const checked = entry.task ? ' checked' : '';
            const label = entry.task ? '已完成' : '未完成';
            html += '<li class="task-item"><input class="task-check" type="checkbox" disabled' + checked + ' aria-label="' + label + '"><div class="task-body">' + body + '</div></li>';
          }
        }
        return html + '</' + tag + '>';
      }
      let html = '';
      for (const root of roots) html += renderList(root);
      return { html, next: index };
    }

    function renderBlocks(lines) {
      let html = '';
      let index = 0;
      while (index < lines.length) {
        const line = lines[index];
        if (!line.trim()) {
          index += 1;
          continue;
        }
        const fence = matchFence(line);
        if (fence) {
          const codeLines = [];
          index += 1;
          while (index < lines.length && !isClosingFence(lines[index], fence)) {
            codeLines.push(lines[index]);
            index += 1;
          }
          if (index < lines.length) index += 1;
          let language = '';
          for (let pos = 0; pos < fence.info.length; pos += 1) {
            if (isSpace(fence.info[pos])) break;
            language += fence.info[pos];
          }
          const cls = /^[A-Za-z0-9_+-]+$/.test(language) ? ' class="language-' + language + '"' : '';
          html += '<pre><code' + cls + '>' + escapeHtml(codeLines.join(newline)) + '</code></pre>';
          continue;
        }
        const heading = matchHeading(line);
        if (heading) {
          html += '<h' + heading.level + '>' + renderInline(heading.content) + '</h' + heading.level + '>';
          index += 1;
          continue;
        }
        if (isRule(line)) {
          html += '<hr>';
          index += 1;
          continue;
        }
        if (isQuote(line)) {
          const quoted = [];
          while (index < lines.length && isQuote(lines[index])) {
            quoted.push(stripQuote(lines[index]));
            index += 1;
          }
          html += '<blockquote>' + renderBlocks(quoted) + '</blockquote>';
          continue;
        }
        if (matchTable(lines, index)) {
          const parsed = renderTable(lines, index);
          html += parsed.html;
          index = parsed.next;
          continue;
        }
        if (leadingIndent(line).width >= 4) {
          const codeLines = [];
          while (index < lines.length) {
            if (!lines[index].trim()) {
              codeLines.push('');
              index += 1;
              continue;
            }
            if (leadingIndent(lines[index]).width < 4) break;
            codeLines.push(stripIndent(lines[index], 4));
            index += 1;
          }
          while (codeLines.length && codeLines[codeLines.length - 1] === '') codeLines.pop();
          html += '<pre><code>' + escapeHtml(codeLines.join(newline)) + '</code></pre>';
          continue;
        }
        if (matchListItem(line)) {
          const parsed = parseList(lines, index);
          html += parsed.html;
          index = parsed.next;
          continue;
        }
        const paragraph = [];
        while (index < lines.length && lines[index].trim() && !startsBlock(lines, index)) {
          paragraph.push(lines[index].trim());
          index += 1;
        }
        if (!paragraph.length) {
          paragraph.push(line.trim());
          index += 1;
        }
        html += '<p>' + paragraph.map((part) => renderInline(part)).join('<br>') + '</p>';
      }
      return html;
    }

    const normalized = String(text == null ? '' : text).split(cr + newline).join(newline).split(cr).join(newline);
    if (!normalized.trim()) return '';
    return renderBlocks(normalized.split(newline));
  }
