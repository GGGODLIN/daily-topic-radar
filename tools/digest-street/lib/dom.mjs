// 夠用就好的 HTML 解析器：文字與屬性一律保留原始字元（含實體），輸出時原封寫回。

const VOID = new Set(['area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'param', 'source', 'track', 'wbr']);
const RAW = new Set(['script', 'style', 'textarea', 'title', 'noscript', 'xmp', 'iframe']);
const BLOCK = new Set(['address', 'article', 'aside', 'blockquote', 'details', 'div', 'dl', 'fieldset', 'figure', 'footer', 'form', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'header', 'hr', 'main', 'nav', 'ol', 'p', 'pre', 'section', 'table', 'ul']);

// 起始標籤出現時，哪些還開著的標籤要先關掉（HTML 允許省略結尾標籤）
const IMPLIED_END = {
  li: { close: ['li'], stop: ['ul', 'ol', 'menu'] },
  dt: { close: ['dt', 'dd'], stop: ['dl'] },
  dd: { close: ['dt', 'dd'], stop: ['dl'] },
  tr: { close: ['tr', 'td', 'th'], stop: ['table', 'thead', 'tbody', 'tfoot'] },
  td: { close: ['td', 'th'], stop: ['tr', 'table'] },
  th: { close: ['td', 'th'], stop: ['tr', 'table'] },
  tbody: { close: ['thead', 'tbody', 'tfoot', 'tr', 'td', 'th'], stop: ['table'] },
  tfoot: { close: ['thead', 'tbody', 'tr', 'td', 'th'], stop: ['table'] },
  option: { close: ['option'], stop: ['select', 'datalist'] },
};

export const text = (value) => ({ type: 'text', value });
export const el = (tag, attrs = {}, children = []) => {
  const node = { type: 'el', tag, attrs: new Map(Object.entries(attrs).filter(([, v]) => v !== undefined && v !== false && v !== null).map(([k, v]) => [k, v === true ? null : String(v)])), children: [], parent: null };
  append(node, ...children);
  return node;
};
export const raw = (html) => ({ type: 'raw', value: html });

export const append = (parent, ...nodes) => {
  for (const n of nodes.flat()) {
    if (n === null || n === undefined) continue;
    const child = typeof n === 'string' ? text(n) : n;
    detach(child);
    child.parent = parent;
    parent.children.push(child);
  }
  return parent;
};

export const detach = (node) => {
  if (!node.parent) return node;
  const i = node.parent.children.indexOf(node);
  if (i >= 0) node.parent.children.splice(i, 1);
  node.parent = null;
  return node;
};

export const insertBefore = (ref, ...nodes) => {
  const { parent } = ref;
  for (const n of nodes) {
    detach(n);
    parent.children.splice(parent.children.indexOf(ref), 0, n);
    n.parent = parent;
  }
};

export const replaceWith = (node, ...nodes) => {
  insertBefore(node, ...nodes);
  detach(node);
};

const parseAttrs = (src) => {
  const attrs = new Map();
  const re = /([^\s=/>"']+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+)))?/g;
  for (const m of src.matchAll(re)) {
    const name = m[1].toLowerCase();
    const value = m[2] ?? (m[3] !== undefined ? m[3].replace(/"/g, '&quot;') : undefined) ?? m[4] ?? null;
    if (!attrs.has(name)) attrs.set(name, value);
  }
  return attrs;
};

const findTagEnd = (html, from) => {
  let quote = '';
  for (let i = from; i < html.length; i += 1) {
    const c = html[i];
    if (quote) {
      if (c === quote) quote = '';
    } else if (c === '"' || c === "'") quote = c;
    else if (c === '>') return i;
  }
  return -1;
};

export const parse = (html) => {
  const root = { type: 'root', children: [], parent: null };
  let cur = root;
  let i = 0;
  const open = (node) => {
    node.parent = cur;
    cur.children.push(node);
  };
  const addText = (value) => {
    if (!value) return;
    const last = cur.children[cur.children.length - 1];
    if (last?.type === 'text') last.value += value;
    else open(text(value));
  };
  const closeImplied = (tag) => {
    const rule = IMPLIED_END[tag];
    if (rule) {
      for (let n = cur; n !== root && !rule.stop.includes(n.tag); n = n.parent) {
        if (rule.close.includes(n.tag)) cur = n.parent;
      }
    }
    if (BLOCK.has(tag)) {
      for (let n = cur; n !== root; n = n.parent) {
        if (n.tag === 'p') {
          cur = n.parent;
          break;
        }
        if (BLOCK.has(n.tag) || n.tag === 'li' || n.tag === 'td') break;
      }
    }
  };

  while (i < html.length) {
    const lt = html.indexOf('<', i);
    if (lt < 0) {
      addText(html.slice(i));
      break;
    }
    if (lt > i) addText(html.slice(i, lt));
    if (html.startsWith('<!--', lt)) {
      const end = html.indexOf('-->', lt + 4);
      const stop = end < 0 ? html.length : end + 3;
      open({ type: 'comment', value: html.slice(lt, stop) });
      i = stop;
      continue;
    }
    if (html[lt + 1] === '!' || html[lt + 1] === '?') {
      const end = html.indexOf('>', lt);
      const stop = end < 0 ? html.length : end + 1;
      open({ type: 'doctype', value: html.slice(lt, stop) });
      i = stop;
      continue;
    }
    const closing = /^<\/([A-Za-z][^\s/>]*)/.exec(html.slice(lt, lt + 80));
    if (closing) {
      const tag = closing[1].toLowerCase();
      const end = html.indexOf('>', lt);
      for (let n = cur; n !== root; n = n.parent) {
        if (n.tag === tag) {
          cur = n.parent;
          break;
        }
      }
      i = end < 0 ? html.length : end + 1;
      continue;
    }
    const opening = /^<([A-Za-z][^\s/>]*)/.exec(html.slice(lt, lt + 80));
    const end = opening ? findTagEnd(html, lt + opening[0].length) : -1;
    if (!opening || end < 0) {
      addText('<');
      i = lt + 1;
      continue;
    }
    const tag = opening[1].toLowerCase();
    const inner = html.slice(lt + opening[0].length, end);
    closeImplied(tag);
    const node = { type: 'el', tag, attrs: parseAttrs(inner.replace(/\/\s*$/, '')), children: [], parent: null };
    open(node);
    i = end + 1;
    if (VOID.has(tag)) continue;
    if (RAW.has(tag)) {
      const close = html.slice(i).search(new RegExp(`</${tag}\\s*>`, 'i'));
      const stop = close < 0 ? html.length : i + close;
      if (stop > i) node.children.push({ type: 'text', value: html.slice(i, stop), parent: node });
      i = close < 0 ? html.length : html.indexOf('>', stop) + 1;
      continue;
    }
    cur = node;
  }
  return root;
};

export const serialize = (node) => {
  if (Array.isArray(node)) return node.map(serialize).join('');
  if (node.type === 'text' || node.type === 'raw' || node.type === 'comment' || node.type === 'doctype') return node.value;
  const inner = node.children.map(serialize).join('');
  if (node.type === 'root') return inner;
  const attrs = [...node.attrs].map(([k, v]) => (v === null ? ` ${k}` : ` ${k}="${String(v).replace(/"/g, '&quot;')}"`)).join('');
  return VOID.has(node.tag) ? `<${node.tag}${attrs}>` : `<${node.tag}${attrs}>${inner}</${node.tag}>`;
};

const NAMED = { amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: '\u00a0', middot: '·', hellip: '…', mdash: '—', ndash: '–', times: '×', rarr: '→', larr: '←' };
const decode = (s) => s.replace(/&(#x[0-9a-f]+|#\d+|[a-z]+);/gi, (all, body) => {
  if (body[0] === '#') {
    const code = /^#x/i.test(body) ? parseInt(body.slice(2), 16) : parseInt(body.slice(1), 10);
    return Number.isFinite(code) && code > 0 && code < 0x110000 ? String.fromCodePoint(code) : all;
  }
  return NAMED[body.toLowerCase()] ?? all;
});
export const escape = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');

export const textOf = (node) => {
  if (!node) return '';
  if (node.type === 'text') return decode(node.value);
  if (node.type === 'el' && (node.tag === 'script' || node.tag === 'style')) return '';
  return (node.children ?? []).map(textOf).join('');
};

export const isEl = (n, tag) => n?.type === 'el' && (!tag || n.tag === tag);
export const classes = (n) => (n?.attrs?.get('class') ?? '').split(/\s+/).filter(Boolean);
export const hasClass = (n, c) => classes(n).includes(c);
export const addClass = (n, ...cs) => {
  n.attrs.set('class', [...new Set([...classes(n), ...cs])].join(' '));
  return n;
};
export const isBlank = (n) => n.type === 'comment' || (n.type === 'text' && !n.value.trim());

export function* walk(node) {
  for (const c of [...(node.children ?? [])]) {
    yield c;
    yield* walk(c);
  }
}
export const findAll = (node, test) => [...walk(node)].filter((n) => isEl(n) && test(n));
export const find = (node, test) => {
  for (const n of walk(node)) if (isEl(n) && test(n)) return n;
  return null;
};
export const closest = (node, test, limit = null) => {
  for (let n = node.parent; n && n !== limit; n = n.parent) if (isEl(n) && test(n)) return n;
  return null;
};
