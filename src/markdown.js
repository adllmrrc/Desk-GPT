/* Safe Markdown renderer for Desk GPT. All model/text content is HTML-escaped first. */
(function () {
  'use strict';

  function escapeHtml(text) {
    return String(text == null ? '' : text)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function inline(raw) {
    const codes = [];
    let s = String(raw == null ? '' : raw);
    // Inline code placeholders are extracted before escaping.
    s = s.replace(/`([^`\n]+)`/g, function (_m, code) {
      codes.push(code);
      return '\u0001' + (codes.length - 1) + '\u0001';
    });
    s = escapeHtml(s);
    // Source citations such as [source: docs/file.pdf, page 1] or [Source: ...].
    s = s.replace(/\[source:\s*([^\]\n]+)\]/gi, function (_m, body) {
      return '<span class="citation" data-testid="citation">' + body.trim() + '</span>';
    });
    // Links: only http(s), opened in the default browser by app.js.
    s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, function (_m, label, url) {
      const cleanUrl = url.replace(/&amp;/g, '&');
      if (!/^https?:\/\//i.test(cleanUrl)) return label;
      return '<a href="' + escapeHtml(cleanUrl) + '" data-external="1" rel="noopener noreferrer">' + label + '</a>';
    });
    s = s.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    s = s.replace(/__([^_]+)__/g, '<strong>$1</strong>');
    s = s.replace(/~~([^~]+)~~/g, '<del>$1</del>');
    s = s.replace(/(^|[\s(])\*([^*\n]+)\*(?=$|[\s).,;:!?])/g, '$1<em>$2</em>');
    s = s.replace(/(^|[\s(])_([^_\n]+)_(?=$|[\s).,;:!?])/g, '$1<em>$2</em>');
    s = s.replace(/\u0001(\d+)\u0001/g, function (_m, idx) {
      return '<code>' + escapeHtml(codes[Number(idx)]) + '</code>';
    });
    return s;
  }

  function renderCodeBlock(code, lang) {
    const rawLang = String(lang || '').trim().slice(0, 24);
    const safeLang = escapeHtml(rawLang || 'code');
    const lineCount = String(code == null ? '' : code).split('\n').length;
    return (
      '<div class="code-block" data-testid="code-block">' +
      '<div class="code-head">' +
      '<span class="code-dots" aria-hidden="true"><i></i><i></i><i></i></span>' +
      '<span class="code-title">Bloc de code</span>' +
      '<span class="code-lang" data-testid="code-lang">' + safeLang + '</span>' +
      '<span class="code-lines" aria-hidden="true">' + lineCount + (lineCount > 1 ? ' lignes' : ' ligne') + '</span>' +
      '<button type="button" class="copy-btn" data-testid="copy-btn" title="Copier le code">' +
      '<span class="copy-icon" aria-hidden="true">⧉</span><span class="copy-label">Copier</span></button></div>' +
      '<pre><code>' + escapeHtml(code) + '</code></pre></div>'
    );
  }

  function isTableSeparator(line) {
    const t = line.trim();
    return /^\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?$/.test(t);
  }

  function splitTableRow(line) {
    let t = line.trim();
    if (t.startsWith('|')) t = t.slice(1);
    if (t.endsWith('|')) t = t.slice(0, -1);
    return t.split('|').map(function (c) { return c.trim(); });
  }

  function isBlockStart(line) {
    return (
      /^```/.test(line) ||
      /^#{1,6}\s+/.test(line) ||
      /^\s*([-*+]|\d+\.)\s+/.test(line) ||
      /^\s*>/.test(line) ||
      /^\s*(-{3,}|\*{3,}|_{3,})\s*$/.test(line) ||
      (line.indexOf('|') >= 0 && /^\s*\|?\s*:?-{2,}/.test(line))
    );
  }

  function render(markdown) {
    const text = String(markdown == null ? '' : markdown).replace(/\r\n?/g, '\n');
    const lines = text.split('\n');
    let html = '';
    let i = 0;

    while (i < lines.length) {
      const line = lines[i];

      // Fenced code blocks (also handle an unclosed fence while streaming).
      if (/^```/.test(line)) {
        const lang = line.slice(3).trim().split(/\s+/)[0] || '';
        i += 1;
        const codeLines = [];
        while (i < lines.length && !/^```\s*$/.test(lines[i])) {
          codeLines.push(lines[i]);
          i += 1;
        }
        if (i < lines.length) i += 1;
        html += renderCodeBlock(codeLines.join('\n'), lang);
        continue;
      }

      if (!line.trim()) {
        i += 1;
        continue;
      }

      // Headings.
      const heading = line.match(/^(#{1,6})\s+(.*)$/);
      if (heading) {
        const level = Math.min(heading[1].length, 4);
        html += '<h' + level + '>' + inline(heading[2]) + '</h' + level + '>';
        i += 1;
        continue;
      }

      // Horizontal rule.
      if (/^\s*(-{3,}|\*{3,}|_{3,})\s*$/.test(line)) {
        html += '<hr>';
        i += 1;
        continue;
      }

      // Table.
      if (line.indexOf('|') >= 0 && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
        const headers = splitTableRow(line);
        i += 2;
        const rows = [];
        while (i < lines.length && lines[i].trim() && lines[i].indexOf('|') >= 0) {
          rows.push(splitTableRow(lines[i]));
          i += 1;
        }
        let table = '<div class="table-wrap"><table><thead><tr>';
        headers.forEach(function (h) { table += '<th>' + inline(h) + '</th>'; });
        table += '</tr></thead><tbody>';
        rows.forEach(function (row) {
          table += '<tr>';
          for (let c = 0; c < headers.length; c += 1) {
            table += '<td>' + inline(row[c] == null ? '' : row[c]) + '</td>';
          }
          table += '</tr>';
        });
        table += '</tbody></table></div>';
        html += table;
        continue;
      }

      // Blockquote.
      if (/^\s*>/.test(line)) {
        const quote = [];
        while (i < lines.length && /^\s*>/.test(lines[i])) {
          quote.push(lines[i].replace(/^\s*>\s?/, ''));
          i += 1;
        }
        html += '<blockquote>' + quote.map(function (q) { return inline(q); }).join('<br>') + '</blockquote>';
        continue;
      }

      // Lists (simple flat lists with inline formatting).
      const listMatch = line.match(/^(\s*)([-*+]|\d+\.)\s+(.*)$/);
      if (listMatch) {
        const ordered = /\d+\./.test(listMatch[2]);
        const tag = ordered ? 'ol' : 'ul';
        let items = '';
        while (i < lines.length) {
          const m = lines[i].match(/^(\s*)([-*+]|\d+\.)\s+(.*)$/);
          if (!m) break;
          if (/\d+\./.test(m[2]) !== ordered) break;
          items += '<li>' + inline(m[3]) + '</li>';
          i += 1;
        }
        html += '<' + tag + '>' + items + '</' + tag + '>';
        continue;
      }

      // Paragraph: collect until blank line or another block element.
      const para = [line];
      i += 1;
      while (i < lines.length && lines[i].trim() && !isBlockStart(lines[i]) && !/^\s*>/.test(lines[i]) && !/^```/.test(lines[i])) {
        para.push(lines[i]);
        i += 1;
      }
      html += '<p>' + para.map(function (p) { return inline(p); }).join('<br>') + '</p>';
    }

    return html || '';
  }

  window.DeskMarkdown = { render: render, escapeHtml: escapeHtml };
})();
