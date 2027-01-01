#!/usr/bin/env node
// 每日科技日報 → 一條街。用法：node transform.mjs <輸入.html> <輸出.html>
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { basename, dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { brotliDecompressSync } from 'node:zlib';
import { addClass, append, closest, el, escape, find, findAll, hasClass, insertBefore, isBlank, isEl, parse, raw, replaceWith, serialize, text, textOf } from './lib/dom.mjs';
import { compare } from './lib/compare.mjs';
import { chartRows, clean, externalToLinks, readDigest } from './lib/digest.mjs';
import { subsetFont } from './lib/font.mjs';
import { drawAir, drawDig, drawStreet, drawWire, festivalOf } from './lib/street.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const asset = (name) => readFileSync(join(HERE, name));
const memo = (fn) => {
  let v;
  return () => (v ??= fn());
};
const signFont = memo(() => brotliDecompressSync(asset('assets/sign-800.ttf.br')));
export const css = memo(() => asset('theme.css').toString('utf8'));
const js = memo(() => asset('theme.js').toString('utf8'));

/* ---------- 日期 ---------- */

const findDate = (...sources) => {
  for (const s of sources) {
    const m = /(\d{4})-(\d{2})-(\d{2})/.exec(s ?? '');
    if (m && !Number.isNaN(Date.parse(`${m[0]}T00:00:00Z`))) return m[0];
  }
  return null;
};
const shiftDay = (iso, by) => new Date(Date.parse(`${iso}T00:00:00Z`) + by * 864e5).toISOString().slice(0, 10);
const shortDay = (iso) => `${Number(iso.slice(5, 7))}/${Number(iso.slice(8, 10))}`;
export const weekday = (iso) => (iso ? new Date(`${iso}T00:00:00Z`).getUTCDay() : 1);

/* ---------- 月亮：用日期算當晚真的月相 ---------- */

const moonPhase = (iso) => {
  const days = (Date.parse(`${iso ?? '2027-01-01'}T13:00:00Z`) - Date.parse('2000-01-06T18:14:00Z')) / 864e5;
  return (((days % 29.530588853) + 29.530588853) % 29.530588853) / 29.530588853;
};
const moonPath = (phase, r) => {
  const k = Math.cos(2 * Math.PI * phase);
  const rx = Math.max(0.01, Math.abs(k) * r).toFixed(2);
  const waxing = phase < 0.5;
  const outer = `M0 ${-r}A${r} ${r} 0 0 ${waxing ? 1 : 0} 0 ${r}`;
  const inner = waxing ? (k > 0 ? 0 : 1) : (k > 0 ? 1 : 0);
  return `${outer}A${rx} ${r} 0 0 ${inner} 0 ${-r}z`;
};
export const moonSvg = (iso) => `<svg viewBox="-50 -50 100 100" aria-hidden="true"><circle class="m-sun" r="40"/><circle class="m-dim" r="40"/><path class="m-lit" d="${moonPath(moonPhase(iso), 40)}"/></svg>`;

/* ---------- 各區塊 ---------- */

const splitTitle = (h1) => {
  const only = h1.children.filter((c) => !isBlank(c));
  const m = only.length === 1 && only[0].type === 'text' ? /^(\s*)(.*?)(\d{4}-\d{2}-\d{2}.*?)(\s*)$/s.exec(only[0].value) : null;
  if (!m) return h1;
  h1.children = [];
  return append(h1, el('span', { class: 'h-name' }, [text(m[2])]), el('span', { class: 'h-date' }, [text(m[3])]));
};

// 句尾兩個字跟小窗綁在一起，窗才不會自己掉到下一行
const tieEnd = (nodes) => {
  const last = nodes[nodes.length - 1];
  if (last?.type === 'el' && last.children.length) {
    tieEnd(last.children);
    return;
  }
  const m = last?.type === 'text' ? /^(.*?)([^\s&;]{1,2})(\s*)$/su.exec(last.value) : null;
  if (!m) {
    nodes.push(el('span', { class: 'tie' }));
    return;
  }
  const tail = el('span', { class: 'tie' }, [text(m[2])]);
  const holder = last.parent ?? { children: nodes };
  const at = holder.children.indexOf(last);
  last.value = m[1];
  tail.parent = last.parent;
  holder.children.splice(at + 1, 0, tail, ...(m[3] ? [text(m[3])] : []));
};

const skyText = (digest) => {
  const { sky, links, content } = digest;
  // 用 div 不用 p：開頭那段萬一夾了區塊元素，瀏覽器會把 p 從中間拆開
  const p = el('div', { class: 'say' });
  if (sky.sentences.length) {
    sky.sentences.forEach((nodes, i) => {
      if (sky.label && i === sky.labelAt) append(p, el('span', { class: 'say-label' }, [sky.label]));
      const nested = nodes.some((n) => isEl(n) && (n.tag === 'a' || find(n, (x) => x.tag === 'a')));
      const { to } = links[i];
      if (to && !nested) tieEnd(nodes);
      append(p, to && !nested ? el('a', { class: 's', href: `#${to}`, 'data-to': to }, nodes) : el('span', { class: 's' }, nodes));
    });
    return p;
  }
  // 沒有「今日判讀」的日子，天空改放各段標題，第一屏仍然是當天的內容
  if (sky.label) append(p, el('span', { class: 'say-label' }, [sky.label]));
  const open = content.filter((c) => !c.closed);
  const pool = open.some((c) => c.theme) ? open.filter((c) => c.theme) : open.length ? open : content;
  for (const c of pool.slice(0, 9)) {
    const words = [el('strong', {}, [text(escape(c.title.replace(/^\d+\s*[.、．]\s*/, '')))])];
    tieEnd(words);
    append(p, el('a', { class: 's', href: `#${c.id}`, 'data-to': c.items[0]?.id }, words));
  }
  addClass(p, 'titles');
  return p;
};

const wrapTable = (table) => {
  const box = table.parent;
  const alone = isEl(box, 'div') && box.children.filter((c) => !isBlank(c)).length === 1;
  const holder = alone ? addClass(box, 'tbl') : el('div', { class: 'tbl' });
  if (!alone) {
    insertBefore(table, holder);
    append(holder, table);
  }
  // 手機上把每一列攤成一張卡，欄名用 data-l 帶著；沒有表頭或欄數對不上的表，就留在框裡橫捲
  const heads = findAll(table, (n) => n.tag === 'th' && closest(n, (x) => x.tag === 'thead', table)).map((n) => clean(textOf(n)));
  const rows = findAll(table, (n) => n.tag === 'tr').map((r) => r.children.filter((c) => isEl(c, 'td'))).filter((r) => r.length);
  if (!heads.length || rows.some((r) => r.length !== heads.length)) return;
  addClass(table, 'stack', ...(heads.length === 4 && /star/i.test(heads[1]) ? ['repos'] : []));
  for (const r of rows) r.forEach((td, i) => td.attrs.set('data-l', escape(heads[i])));
};

const renderSection = (c) => {
  const { node } = c;
  if (node.tag !== 'section') node.tag = 'section';
  addClass(node, 'sec', ...(c.closed ? ['closed'] : []), ...(c.theme ? ['numbered'] : []), ...(c.voices.length === 1 && c.items.length ? ['aside'] : []));
  node.attrs.set('id', c.id);
  node.attrs.set('style', `--sb:var(--s-${c.sign}-b);--sf:var(--s-${c.sign}-f);--wall:var(--f-${c.paint})`);
  externalToLinks(node);
  if (c.heading) addClass(c.heading, 'sec-h');
  for (const t of findAll(node, (n) => n.tag === 'table')) wrapTable(t);
  for (const it of c.items) {
    it.node.attrs.set('id', it.id);
    addClass(it.node, 'it', `v${it.level}`);
    if (it.node.tag !== 'tr') it.node.children.unshift({ ...raw('<i class="win" aria-hidden="true"></i>'), parent: it.node });
  }
  // 直式招牌用 CSS 的 attr() 畫，原頁的文字不會多出一份
  node.children.unshift({ ...raw(`<a class="post" href="#${escape(c.id)}" tabindex="-1" aria-hidden="true" data-name="${escape(c.name)}"></a>`), parent: node });
  return node;
};

const renderCharts = (block, charts) => {
  for (const canvas of findAll(block, (n) => n.tag === 'canvas')) {
    const card = closest(canvas, (n) => hasClass(n, 'chart-card')) ?? canvas.parent;
    const rows = chartRows(card, charts);
    const max = Math.max(1, ...rows.map((r) => r.value));
    const bars = rows.map((r) => `<div class="bar"><span class="bar-l">${escape(r.label)}</span><span class="bar-t"><i style="width:${((r.value / max) * 100).toFixed(2)}%"></i></span><span class="bar-v">${r.value.toLocaleString('en-US')}</span></div>`).join('');
    const box = el('div', { class: 'bars', role: 'img', 'aria-label': canvas.attrs.get('aria-label') ?? undefined }, [raw(bars)]);
    replaceWith(canvas, box);
  }
  return block;
};

const renderUnder = (digest, seed) => {
  const inner = el('div', { class: 'under-in' });
  for (const b of digest.machine) {
    externalToLinks(b);
    append(inner, renderCharts(b, digest.charts));
  }
  for (const t of findAll(inner, (n) => n.tag === 'table')) wrapTable(t);
  return el('section', { class: 'under', 'aria-label': '系統狀態' }, [raw(drawDig(seed)), inner]);
};

const neighbours = (date, outDir) => (date ? [[-1, 'prev'], [1, 'next']].map(([by, rel]) => {
  const iso = shiftDay(date, by);
  const file = `digest-${iso}.html`;
  return { rel, iso, file, known: Boolean(outDir) && existsSync(join(outDir, file)) };
}) : []);

const dayLink = (d) => `<a class="day ${d.rel}" rel="${d.rel}" href="${d.file}"${d.known ? '' : ' hidden'} aria-label="${d.rel === 'prev' ? '前一天' : '後一天'} ${d.iso}">${shortDay(d.iso)}</a>`;

/* ---------- 字型 ---------- */

const ASCII = Array.from({ length: 95 }, (_, i) => String.fromCharCode(32 + i)).join('');

export const fontFace = (chars) => {
  const { woff2 } = subsetFont(signFont(), `${ASCII}，。、：；！？（）「」『』《》—…·／★›‹←→${chars}`);
  return `/* Chiron GoRound TC (c) 2025 The Chiron GoRound TC Project Authors, SIL OFL 1.1 */\n@font-face{font-family:"Jie";src:url(data:font/woff2;base64,${woff2.toString('base64')}) format("woff2");font-weight:800;font-display:block}`;
};

const signChars = (root, digest) => {
  const nodes = findAll(root, (n) => /^h[1-4]$/.test(n.tag) || n.tag === 'th' || ['lead', 'say-label', 'day', 'label', 'value'].some((c) => hasClass(n, c)));
  const strongs = findAll(root, (n) => n.tag === 'strong' && closest(n, (x) => hasClass(x, 'say') || hasClass(x, 'voice')));
  const repos = findAll(root, (n) => n.tag === 'a' && closest(n, (x) => x.tag === 'td'));
  return [...nodes, ...strongs, ...repos].map(textOf).join('') + digest.content.map((c) => c.name).join('') + '一扇窗是一則，讀過就熄燈';
};

/* ---------- 組頁 ---------- */

const HEAD_JS = "(function(d){d.classList.add('js');try{var s=localStorage.getItem('social-info-theme');if(s==='light'||s==='dark')d.setAttribute('data-mode',s);if(localStorage.getItem('jie-skim')==='1')d.classList.add('skim')}catch(e){}})(document.documentElement)";

export const readDay = (source, fileName = '') => {
  const doc = parse(source);
  const title = clean(textOf(find(doc, (n) => n.tag === 'title')));
  const h1Text = clean(textOf(find(doc, (n) => n.tag === 'h1')));
  const date = findDate(title, h1Text, fileName);
  return { doc, title, h1Text, date, digest: readDigest(doc, date) };
};

export const transform = (source, { outDir = null, fileName = '' } = {}) => {
  const { doc, title, h1Text, date, digest } = readDay(source, fileName);
  const near = neighbours(date, outDir);

  const h1 = splitTitle(digest.h1 ?? el('h1', {}, [text(escape(title || date || '日報'))]));
  addClass(h1, 'mast');
  const sky = el('header', { class: 'sky' }, [
    raw(drawAir(date ?? title)),
    el('div', { class: 'sky-top' }, [
      h1,
      raw(`<nav class="days" aria-label="前後一天">${near.map(dayLink).join('')}</nav>`),
      raw(`<div class="moon">${moonSvg(date)}</div>`),
    ]),
    skyText(digest),
  ]);

  const street = digest.content.length ? drawStreet(digest.content, { seed: date ?? title }) : null;
  const streetNav = street
    ? raw(`<nav class="street" aria-label="段落"><div class="town" style="--w:${street.W};--h:${street.H}"><svg viewBox="0 0 ${street.W} ${street.H}" width="${street.W}" height="${street.H}">${street.svg}</svg></div></nav>`)
    : null;

  const main = el('main', {}, digest.content.flatMap((c, i) => [i ? raw(drawWire(`${date ?? title}/${c.id}`)) : null, renderSection(c)]));
  const under = renderUnder(digest, date ?? title);
  const end = raw(`<nav class="end" aria-label="前後一天">${near.map(dayLink).join('')}</nav>`);
  const page = el('div', { class: 'jie', id: 'top' }, [sky, streetNav, main, end, under]);

  const srcHtml = find(doc, (n) => n.tag === 'html');
  const metas = findAll(doc, (n) => n.tag === 'meta' && closest(n, (x) => x.tag === 'head') && n.attrs.get('name') !== 'viewport' && !n.attrs.has('charset'));
  const icon = find(doc, (n) => n.tag === 'link' && /icon/.test(n.attrs.get('rel') ?? '') && /^data:/.test(n.attrs.get('href') ?? ''));
  const head = [
    '<meta charset="UTF-8">',
    '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">',
    ...metas.map(serialize),
    icon ? serialize(icon) : '',
    `<title>${escape(title || h1Text)}</title>`,
    `<script>${HEAD_JS}</script>`,
    `<style>${fontFace(signChars(page, digest))}\n${css()}</style>`,
  ].filter(Boolean).join('\n');

  return `<!DOCTYPE html>
<html lang="${srcHtml?.attrs.get('lang') ?? 'zh-Hant'}" data-mode="${srcHtml?.attrs.get('data-mode') ?? 'dark'}" data-dow="${weekday(date)}"${date ? ` data-date="${date}"` : ''}${festivalOf(date) ? ` data-fest="${festivalOf(date)}"` : ''}>
<head>
${head}
</head>
<body>
${serialize(page)}
<script>
${js()}
</script>
</body>
</html>
`;
};

/* ---------- 命令列 ---------- */

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const [input, output] = process.argv.slice(2);
  if (!input || !output) {
    console.error('用法：node transform.mjs <輸入.html> <輸出.html>');
    process.exit(64);
  }
  const outDir = dirname(resolve(output));
  mkdirSync(outDir, { recursive: true });
  const source = readFileSync(input, 'utf8');
  const page = transform(source, { outDir, fileName: basename(input) });
  writeFileSync(output, page);
  // 每天無人看著跑，所以轉完自己對一次帳；少了字或連結就回 3，讓呼叫端改用原頁
  const { problems } = compare(source, page);
  if (problems.length) {
    console.error(`內容對不上 ${problems.length} 處：\n${problems.slice(0, 10).join('\n')}`);
    process.exitCode = 3;
  }
}
