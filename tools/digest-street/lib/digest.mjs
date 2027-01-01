// 讀懂一份日報：把原頁拆成「天空、街上的段落、地下機房」三堆。只搬節點，不改字。
import { append, closest, detach, el, find, findAll, hasClass, isBlank, isEl, replaceWith, text, textOf, walk } from './dom.mjs';

export const clean = (s) => s.replace(/\s+/g, ' ').trim();
const EMOJI = /[\p{Extended_Pictographic}\u{1F1E6}-\u{1F1FF}\uFE0F\u200D]/gu;

/* ---------- 哪些字是機器狀態 ---------- */

// 單看一句就能斷定是機器狀態的字眼；「檢查」「來源」這類正文也會用的字不放進來
const MACHINE = /則訊號|活躍來源|active sources?|\bfailures?\b|\bempty\b|\bstale\b|\bfetched\b|dedup|net[-_]new|workflow|fact-?check|KNOWN_ISSUES|\bretry\b|payload|raw md|極簡版|標準版|writeback|回寫|PROBES|全量分|條主軸/i;
// 已經在「今日判讀」之後的句子，只有出現這些內部欄位名才搬走
const MACHINE_HARD = /KNOWN_ISSUES|payload|net[-_]new|raw md|活躍來源|fetched=|writeback/i;
const MACHINE_TITLE = /系統(當天|當日|今日)?(動態|狀態|紀錄|報告)|pipeline|KNOWN_ISSUES|PROBES|writeback|回寫|fact-?check|抓取(統計|失敗|狀態|紀錄|結果)|來源(失敗|異常|狀態|健康|統計|抓取)|失敗(的)?來源|執行(紀錄|狀態|統計)|workflow/i;
const MACHINE_TOKENS = [/raw md/i, /KNOWN_ISSUES/i, /net[-_]new/i, /fetched/i, /\bstale\b/i, /payload/i, /\bretry\b|重試/i, /HTTP \d{3}/i, /writeback|回寫/i, /\bitems\b/i, /活躍來源|active source/i, /workflow/i, /fetch_failures|failure/i];

const machineScore = (s) => MACHINE_TOKENS.filter((re) => re.test(s)).length;

/* ---------- 句子 ---------- */

const ENDS = '。！？';
const CLOSERS = '」』）】"”';

const splitText = (s, ends = ENDS) => {
  const out = [];
  let buf = '';
  for (let i = 0; i < s.length; i += 1) {
    buf += s[i];
    if (!ends.includes(s[i])) continue;
    while (i + 1 < s.length && (CLOSERS.includes(s[i + 1]) || ends.includes(s[i + 1]))) buf += s[(i += 1)];
    out.push(buf);
    buf = '';
  }
  if (buf) out.push(buf);
  return out;
};

const endsSentence = (s) => new RegExp(`[${ENDS}][${CLOSERS}${ENDS}]*\\s*$`).test(s);

const toSentences = (nodes) => {
  const out = [[]];
  const push = (node, done) => {
    out[out.length - 1].push(node);
    if (done) out.push([]);
  };
  for (const n of nodes) {
    if (n.type === 'text') for (const part of splitText(n.value)) push(text(part), endsSentence(part));
    else push(n, endsSentence(textOf(n)));
  }
  // 只有換行標籤、沒有字的不算一句，不然會多出一扇空窗
  return out.filter((s) => s.some((n) => clean(textOf(n))));
};

// 有些日子把所有重點用分號或直線串成一長句，照句號切只會剩一條
const splitClauses = (sentence) => {
  const out = [[]];
  for (const n of sentence) {
    const parts = n.type === 'text' ? splitText(n.value, '；｜').map(text) : [n];
    for (const part of parts) {
      out[out.length - 1].push(part);
      if (/[；｜]\s*$/.test(textOf(part))) out.push([]);
    }
  }
  return out.filter((s) => s.some((n) => !isBlank(n)));
};

const itemize = (sentences) => (sentences.length < 3 ? sentences.flatMap(splitClauses) : sentences);

const LABEL = /(今日|本日|當日|今天)(的)?(判讀|重點|結論)\s*[：:]/;

const splitAtLabel = (nodes) => {
  for (let i = 0; i < nodes.length; i += 1) {
    const n = nodes[i];
    const m = LABEL.exec(textOf(n));
    if (!m) continue;
    if (n.type === 'text') {
      const at = n.value.search(LABEL);
      const label = LABEL.exec(n.value)?.[0] ?? '';
      const before = n.value.slice(0, at);
      const after = n.value.slice(at + label.length);
      return { before: [...nodes.slice(0, i), ...(before ? [text(before)] : [])], label: text(label), after: [...(after ? [text(after)] : []), ...nodes.slice(i + 1)] };
    }
    // 標籤跟內文包在同一個元素裡時，整個元素留給判讀，不硬拆
    if (clean(textOf(n)) === clean(m[0])) return { before: nodes.slice(0, i), label: n, after: nodes.slice(i + 1) };
    return { before: nodes.slice(0, i), label: null, after: nodes.slice(i) };
  }
  return null;
};

const splitOpening = (nodes) => {
  const cut = splitAtLabel(nodes);
  const sky = [];
  const machine = [];
  const sentenceText = (s) => s.map(textOf).join('');
  if (!cut) {
    for (const s of toSentences(nodes)) (MACHINE.test(sentenceText(s)) ? machine : sky).push(s);
    return { label: null, sky: itemize(sky), machine };
  }
  // 有「今日判讀」的日子，標籤前面都是統計，不必再猜哪一句是機器狀態
  const before = toSentences(cut.before);
  const only = cut.label && toSentences(cut.after).length > 0;
  for (const s of before) (only || MACHINE.test(sentenceText(s)) ? machine : sky).push(s);
  const early = sky.length;
  const told = [];
  for (const s of toSentences(cut.after)) (MACHINE_HARD.test(sentenceText(s)) ? machine : told).push(s);
  sky.push(...itemize(told));
  return { label: cut.label, labelAt: early, sky, machine };
};

/* ---------- 段落 ---------- */

const HEADING = /^h[1-4]$/;
const headingOf = (n) => find(n, (x) => x.tag === 'h2') ?? find(n, (x) => HEADING.test(x.tag));

const titleOf = (h) => {
  if (!h) return '';
  const tags = findAll(h, (n) => hasClass(n, 'tag')).map((n) => textOf(n));
  let s = textOf(h);
  for (const t of tags) s = s.replace(t, '');
  return clean(s);
};

const isWrapper = (n) => isEl(n) && ['div', 'main', 'article'].includes(n.tag)
  && (hasClass(n, 'wrap') || n.tag === 'main' || n.children.some((c) => isEl(c, 'section') || isEl(c, 'header')));

const flatten = (node) => node.children.flatMap((c) => {
  if (isBlank(c) || ['script', 'style', 'link', 'meta', 'title'].includes(c.tag)) return [];
  return isWrapper(c) ? flatten(c) : [c];
});

const isStats = (n) => hasClass(n, 'stat-row') || hasClass(n, 'stat-card') || find(n, (x) => hasClass(x, 'stat-card')) !== null;
const isCharts = (n) => hasClass(n, 'chart-row') || hasClass(n, 'chart-card') || find(n, (x) => hasClass(x, 'chart-card') || x.tag === 'canvas') !== null;
const isNumbered = (title) => /^\d+\s*[.、．]/.test(title);

const isMachineBlock = (node, title) => {
  if (hasClass(node, 'system')) return true;
  if (isNumbered(title)) return false;
  if (MACHINE_TITLE.test(title)) return true;
  // 沒見過的段落才看內文比例；已知的固定段也會提到 raw md，不能這樣判
  return !LANDMARKS.some((l) => l.test.test(title)) && machineScore(textOf(node)) >= 4;
};

/* ---------- 招牌 ---------- */

// 固定段每天同一棟樓、同一塊招牌，看久了靠位置和顏色就認得
const LANDMARKS = [
  { test: /anthropic|claude\s*動態/i, name: 'Anthropic', sign: 'purple', paint: 7 },
  { test: /選題雷達/, name: '選題雷達', sign: 'teal', paint: 4, roof: 'dish' },
  { test: /新來源/, name: '新來源', sign: 'whitered', paint: 1, roof: 'mast' },
  { test: /羊毛/, name: '羊毛', sign: 'hot', paint: 3, shop: 'awning' },
  { test: /github\s*倉庫/i, name: 'GitHub', sign: 'black', paint: 9, roof: 'tanks' },
  { test: /agent\s*skills/i, name: 'Skills', sign: 'green', paint: 6 },
  { test: /matt\s*pocock/i, name: 'Matt', sign: 'blue', paint: 4 },
  { test: /poteto|pstack/i, name: 'poteto', sign: 'yellow', paint: 8, shop: 'awning' },
];

const SIGNS = ['yellow', 'red', 'white', 'blue', 'green', 'orange', 'pink', 'whitered'];
const PAINTS = [1, 2, 3, 4, 5, 6, 8];

const width = (s) => [...s].reduce((n, c) => n + (/[\x20-\x7e]/.test(c) ? 0.56 : 1), 0);

const shortName = (title) => {
  const plain = clean(title.replace(/^\d+\s*[.、．]\s*/, '').replace(EMOJI, ''));
  const first = plain.split(/[：，,。;；｜|（(]/)[0].trim() || plain;
  if (width(first) <= 11) return first || '…';
  let out = '';
  for (const c of first) {
    if (width(out + c) > 10) break;
    out += c;
  }
  return `${out.trim()}…`;
};

const bigrams = (s) => {
  const out = new Map();
  const add = (t) => out.set(t, (out.get(t) ?? 0) + 1);
  const low = s.toLowerCase();
  for (const [w] of low.matchAll(/[a-z0-9][a-z0-9.+#-]*/g)) if (w.length > 1) add(w.replace(/[.]+$/, ''));
  for (const [run] of low.matchAll(/[\u3400-\u9fff]+/g)) for (let i = 0; i + 1 < run.length; i += 1) add(run.slice(i, i + 2));
  return out;
};

const overlap = (label, body) => {
  const a = [...bigrams(label).keys()];
  return a.length ? a.filter((t) => body.has(t)).length / a.length : 0;
};

// 圖表標籤是原作者自己取的短名，拿來當招牌最準：先對 key URLs 數，再用字面相似度分開同分的
const nameThemes = (themes, labels) => {
  const pairs = [];
  themes.forEach((t, i) => {
    const count = Number(/(\d+)\s*key/i.exec(textOf(t.heading))?.[1] ?? NaN);
    const head = bigrams(t.title);
    const body = bigrams(textOf(t.node));
    labels.forEach((l, j) => pairs.push({ i, j, score: (l.value === count ? 1.5 : 0) + overlap(l.label, head) * 1.2 + overlap(l.label, body) }));
  });
  pairs.sort((a, b) => b.score - a.score);
  const byTheme = new Map();
  const used = new Set();
  for (const p of pairs) {
    if (p.score < 1 || byTheme.has(p.i) || used.has(p.j)) continue;
    byTheme.set(p.i, labels[p.j].label);
    used.add(p.j);
  }
  return themes.map((t, i) => byTheme.get(i) ?? shortName(t.title));
};

/* ---------- 圖表資料 ---------- */

const parseArray = (src) => [...src.matchAll(/'((?:[^'\\]|\\.)*)'|"((?:[^"\\]|\\.)*)"|(-?\d+(?:\.\d+)?)/g)].map((m) => (m[3] !== undefined ? Number(m[3]) : (m[1] ?? m[2]).replace(/\\(.)/g, '$1')));

const readCharts = (doc) => {
  const js = findAll(doc, (n) => n.tag === 'script').map((s) => s.children.map((c) => c.value).join('')).join('\n');
  const out = new Map();
  const ids = [...js.matchAll(/getElementById\(\s*['"]([\w-]+)['"]\s*\)/g)];
  ids.forEach((m, i) => {
    const part = js.slice(m.index, ids[i + 1]?.index ?? js.length);
    const labels = /labels\s*:\s*\[([^\]]*)\]/.exec(part);
    const data = /\bdata\s*:\s*\[([^\]]*)\]/.exec(part);
    if (!labels || !data) return;
    const values = parseArray(data[1]);
    out.set(m[1], parseArray(labels[1]).map((label, k) => ({ label: String(label), value: Number(values[k] ?? 0) })));
  });
  return out;
};

const chartFromSub = (card) => {
  const sub = find(card, (n) => hasClass(n, 'sub'));
  if (!sub) return [];
  return textOf(sub).split('—')[0].split('｜').map((s) => /^(.*?)\s+([\d,]+)\s*$/.exec(s.trim())).filter(Boolean).map((m) => ({ label: m[1], value: Number(m[2].replace(/,/g, '')) }));
};

export const chartRows = (card, charts) => {
  const canvas = find(card, (n) => n.tag === 'canvas');
  return charts.get(canvas?.attrs.get('id')) ?? chartFromSub(card);
};

/* ---------- 條目 ---------- */

const STARS = /^\s*(★{1,5})(?!\s*\d)/;

const levelOf = (node) => {
  if (node.tag === 'tr') {
    if (find(node, (n) => hasClass(n, 'verdict'))) return 3;
    if (find(node, (n) => hasClass(n, 'verdict-watch'))) return 2;
    return find(node, (n) => hasClass(n, 'verdict-skip')) ? 0 : 2;
  }
  const m = STARS.exec(textOf(node));
  return m ? Math.min(3, m[1].length) : 2;
};

const collectItems = (section) => {
  const folded = (n) => closest(n, (x) => x.tag === 'details', section) !== null;
  const lis = findAll(section, (n) => n.tag === 'li' && !folded(n) && !closest(n, (x) => x.tag === 'li', section));
  const rows = findAll(section, (n) => n.tag === 'tr' && !folded(n) && n.children.some((c) => isEl(c, 'td')));
  const found = [...lis, ...rows];
  if (found.length) return found;
  return findAll(section, (n) => n.tag === 'p' && !folded(n) && !['summary', 'empty', 'voice'].some((c) => hasClass(n, c)) && clean(textOf(n)).length > 0);
};

const wrapStars = (node) => {
  const first = node.children.find((c) => !isBlank(c));
  if (first?.type !== 'text') return;
  const m = /^(\s*)(★{1,5})(?!\s*\d)/.exec(first.value);
  if (!m) return;
  const rest = first.value.slice(m[0].length);
  replaceWith(first, text(m[1]), el('span', { class: 'stars' }, [text(m[2])]), text(rest));
};

// 「★★★ <strong>標題</strong>：內文」→ 標題（含冒號）一行、內文一行；字照舊相連
const splitLead = (li) => {
  const kids = li.children;
  const at = kids.findIndex((c) => isEl(c, 'strong') || isEl(c, 'b'));
  if (at < 0 || at > 1) return false;
  if (at === 1 && !(kids[0].type === 'text' && [...clean(kids[0].value)].length <= 6)) return false;
  const next = kids[at + 1];
  const colon = next?.type === 'text' ? /^\s*[：:]/.exec(next.value)?.[0] ?? '' : '';
  if (!colon && !/[：:]\s*$/.test(textOf(kids[at]))) return false;
  if (!kids.slice(at + 1).some((c) => clean(textOf(c)).replace(/^[：:]/, ''))) return false;
  const leadNodes = kids.slice(0, at + 1);
  const restNodes = kids.slice(at + 1);
  if (colon) {
    next.value = next.value.slice(colon.length);
    leadNodes.push(text(colon));
  }
  const lead = el('span', { class: 'lead' });
  const rest = el('span', { class: 'rest' });
  append(lead, ...leadNodes);
  append(rest, ...restNodes);
  li.children = [];
  append(li, lead, rest);
  wrapStars(lead);
  return true;
};

/* ---------- 判讀句 → 條目 ---------- */

const linkSentences = (sky, sections) => {
  const docs = sections.flatMap((s) => s.items.map((it) => ({ id: it.id, grams: bigrams(textOf(it.node)), lead: bigrams(it.leadText) })));
  const df = new Map();
  for (const d of docs) for (const t of d.grams.keys()) df.set(t, (df.get(t) ?? 0) + 1);
  const idf = (t) => Math.log(1 + docs.length / (df.get(t) ?? docs.length));
  return sky.map((s) => {
    // 一句常講兩件事，粗體才是主詞，所以粗體裡的字加倍計分
    const strong = bigrams(s.filter((n) => isEl(n, 'strong')).map(textOf).join(' '));
    const grams = [...bigrams(s.map(textOf).join('')).keys()].map((t) => ({ t, w: idf(t) * (strong.has(t) ? 2 : 1) }));
    const total = grams.reduce((n, g) => n + g.w, 0) || 1;
    const scored = docs.map((d) => ({ id: d.id, score: grams.reduce((n, g) => n + (d.grams.has(g.t) ? g.w : 0) + (d.lead.has(g.t) ? g.w * 0.35 : 0), 0) / total }));
    scored.sort((a, b) => b.score - a.score);
    const best = scored[0];
    return best && best.score >= 0.34 ? { to: best.id, score: best.score, next: scored[1]?.score ?? 0 } : { to: null, score: best?.score ?? 0, next: 0 };
  });
};

/* ---------- 對外 ---------- */

const hash = (s) => [...s].reduce((h, c) => (Math.imul(h, 31) + c.codePointAt(0)) | 0, 7) >>> 0;

export const readDigest = (doc, date) => {
  const body = find(doc, (n) => n.tag === 'body') ?? doc;
  const charts = readCharts(doc);
  const blocks = flatten(body);

  const header = blocks.find((b) => isEl(b, 'header')) ?? blocks.find((b) => isEl(b) && b.tag !== 'section' && find(b, (n) => n.tag === 'h1')) ?? null;
  const h1 = header ? find(header, (n) => n.tag === 'h1') : blocks.find((b) => isEl(b, 'h1')) ?? null;

  if (h1) detach(h1);

  const sky = { label: null, labelAt: 0, sentences: [] };
  const machine = [];
  const opening = header ? header.children.filter((c) => !isBlank(c)) : [];
  for (const part of opening) {
    const nodes = isEl(part) ? [...part.children] : [part];
    const cut = splitOpening(nodes);
    if (cut.label) {
      sky.label = cut.label;
      sky.labelAt = sky.sentences.length + cut.labelAt;
    }
    sky.sentences.push(...cut.sky);
    if (cut.machine.length) machine.push(append(el('p', { class: 'gauge-note' }), ...cut.machine.flat()));
  }

  const content = [];
  let loose = null;
  for (const b of blocks) {
    if (b === header || b === h1) continue;
    if (isEl(b) && (isStats(b) || isCharts(b)) && b.tag !== 'section') {
      machine.push(b);
      loose = null;
      continue;
    }
    if (isEl(b, 'footer')) {
      machine.push(b);
      continue;
    }
    const heading = isEl(b) ? headingOf(b) : null;
    const title = titleOf(heading);
    if (isEl(b, 'section') || heading) {
      if (isMachineBlock(b, title)) machine.push(b);
      else content.push({ node: b, heading, title });
      loose = null;
      continue;
    }
    // 沒有標題的散裝內容：併成一個段落留在原來的位置
    if (machineScore(textOf(b)) >= 2) {
      machine.push(b);
      continue;
    }
    if (!loose) {
      loose = { node: el('section', { class: 'loose' }), heading: null, title: '' };
      content.push(loose);
    }
    append(loose.node, b);
  }
  machine.sort((a, b) => Number(isEl(a, 'footer')) - Number(isEl(b, 'footer')));

  const themeLabels = [...charts.entries()].find(([id]) => /theme/i.test(id))?.[1] ?? [];
  const themes = content.filter((c) => isNumbered(c.title));
  const names = nameThemes(themes, themeLabels);
  const spin = hash(date ?? 'x');
  let signAt = spin % SIGNS.length;
  let paintAt = (spin >>> 5) % PAINTS.length;

  content.forEach((c, i) => {
    const mark = isNumbered(c.title) ? undefined : LANDMARKS.find((l) => l.test.test(c.title));
    c.id = c.node.attrs.get('id') ?? `s${i + 1}`;
    c.theme = isNumbered(c.title);
    c.title = c.title || clean(textOf(c.node)).slice(0, 24);
    c.name = mark?.name ?? (c.theme ? names[themes.indexOf(c)] : shortName(c.title));
    c.sign = mark?.sign ?? SIGNS[(signAt += 1) % SIGNS.length];
    c.paint = mark?.paint ?? PAINTS[(paintAt += 1) % PAINTS.length];
    c.roof = mark?.roof;
    c.shop = mark?.shop;
    c.size = clean(textOf(c.node)).length;
    c.items = collectItems(c.node).map((node, k) => {
      const level = levelOf(node);
      const id = node.attrs.get('id') ?? `${c.id}-${k + 1}`;
      const hasLead = node.tag === 'li' && splitLead(node);
      const leadText = hasLead ? clean(textOf(node.children[0])).replace(/[：:]$/, '') : clean(textOf(node.tag === 'tr' ? node.children.find((x) => isEl(x, 'td')) : node)).slice(0, 60);
      return { id, node, level, leadText, hasLead };
    });
    c.voices = findAll(c.node, (n) => hasClass(n, 'voice'));
    for (const v of c.voices) {
      const strong = v.children.findIndex((x) => isEl(x, 'strong'));
      const after = v.children[strong + 1];
      const m = after?.type === 'text' ? /^(\s*)(★{1,5})/.exec(after.value) : null;
      if (!m) continue;
      c.stars = Math.max(c.stars ?? 0, Math.min(3, m[2].length));
      replaceWith(after, text(m[1]), el('span', { class: 'stars' }, [text(m[2])]), text(after.value.slice(m[0].length)));
    }
    c.closed = c.items.length === 0;
  });
  const maxSize = Math.max(1, ...content.filter((c) => c.items.length <= 16).map((c) => c.size));
  for (const c of content) c.tall = 112 + 142 * Math.min(1, c.size / maxSize);

  const links = linkSentences(sky.sentences, content);
  return { h1, sky, links, content, machine, charts };
};

export const externalToLinks = (root) => {
  for (const n of [...walk(root)]) {
    if (!isEl(n)) continue;
    const src = n.attrs.get('src') ?? n.attrs.get('data');
    if (['img', 'iframe', 'video', 'audio', 'embed', 'object'].includes(n.tag) && /^(https?:)?\/\//i.test(src ?? '')) {
      replaceWith(n, el('a', { href: src }, [text(n.attrs.get('alt') || src)]));
    } else if (['script', 'style', 'link'].includes(n.tag)) detach(n);
    else if (/url\(\s*['"]?(https?:)?\/\//i.test(n.attrs.get('style') ?? '')) n.attrs.delete('style');
  }
};
