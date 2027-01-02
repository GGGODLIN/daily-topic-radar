#!/usr/bin/env node
// 替日報內容套上固定外殼（樣式、主題切換、圖表、導覽）。用法：node scripts/assemble-digest.mjs <digest-YYYY-MM-DD.html>
// 寫稿的 AI 只交 <header class="page"> 到 </footer>；外殼一律取自 templates/digest-template.html。
// 就地改寫，可重複執行：已有外殼的檔會換成目前範本的外殼，內容不動。
import { readFileSync, renameSync, writeFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const TEMPLATE = new URL('../templates/digest-template.html', import.meta.url);
const START = '<header class="page">';
const END = '</footer>';
const VOID = new Set(['area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link', 'meta', 'source', 'track', 'wbr']);

const ORANGE = '#ffb46b';
const BLUE = '#7aa8ff';
const GREEN = '#6ed79c';
const PURPLE = '#b591ff';
const RED = '#ff8585';
const GREY = '#9aa0b4';
const SOURCE_COLORS = [[/LINUX DO|中文/i, ORANGE], [/Reddit|新來源/i, GREEN], [/^X$/, PURPLE], [/^GH |GitHub/i, BLUE]];
const THEME_COLORS = [GREEN, ORANGE, BLUE, RED, PURPLE];

const cut = (html, name) => {
  const from = html.indexOf(START);
  const to = html.lastIndexOf(END);
  if (from < 0 || to < from) throw new Error(`${name} 找不到完整的 ${START} … ${END}`);
  return { head: html.slice(0, from), body: html.slice(from, to + END.length), tail: html.slice(to + END.length) };
};

// 沒關的標籤會讓後面整段跑進前一段。在外層結束前補上；段落不會互相包，下一段開始前先關掉上一段
const closeTags = (html) => {
  const open = [];
  let out = '';
  let at = 0;
  for (const m of html.matchAll(/<(\/?)([a-z][a-z0-9]*)\b(?:"[^"]*"|'[^']*'|[^'">])*>/gi)) {
    out += html.slice(at, m.index);
    at = m.index + m[0].length;
    const tag = m[2].toLowerCase();
    if (VOID.has(tag) || m[0].endsWith('/>')) {
      out += m[0];
    } else if (!m[1]) {
      if (tag === 'section' || tag === 'footer') while (open.includes('section')) out += `</${open.pop()}>`;
      open.push(tag);
      out += m[0];
    } else if (open.includes(tag)) {
      while (open.at(-1) !== tag) out += `</${open.pop()}>`;
      open.pop();
      out += m[0];
    }
  }
  return out + html.slice(at) + open.reverse().map((tag) => `</${tag}>`).join('');
};

const ENTITIES = { '&amp;': '&', '&lt;': '<', '&gt;': '>', '&quot;': '"', '&#39;': "'", '&nbsp;': ' ' };
const plain = (html) => html.replace(/<[^>]+>/g, '').replace(/&(?:amp|lt|gt|quot|#39|nbsp);/g, (e) => ENTITIES[e]);

// 「LINUX DO 1339 ｜ X 204 ｜ … — 共 N items」→ 標籤與數字；圖表不另外填，才不會跟這行對不上
const readSub = (sub) => {
  const list = plain(sub).split(/[—–]/)[0];
  const separator = list.includes('｜') ? '｜' : '·';
  return list.split(separator).flatMap((part) => {
    const m = /^(.*?)\s*([\d,]+)\s*(?:[（(][^）)]*[）)])?\s*$/.exec(part.trim());
    return m?.[1] ? [{ label: m[1].trim(), value: Number(m[2].replaceAll(',', '')) }] : [];
  });
};

const chartRows = (body) => {
  const subs = [...body.matchAll(/<div class="sub">([\s\S]*?)<\/div>/g)].map((m) => readSub(m[1]));
  if (subs.length !== 2) throw new Error(`圖表統計行要有 2 行，實際 ${subs.length} 行`);
  subs.forEach((rows, i) => {
    if (rows.length < 2) throw new Error(`第 ${i + 1} 行圖表統計讀不到數字，格式要像「X 204 ｜ Reddit 46 — 共 N items」`);
  });
  return subs;
};

const fillCharts = (tail, [sources, themes]) => {
  const list = (values) => `[${values.map((v) => (typeof v === 'number' ? v : `'${v.replace(/[\\']/g, '\\$&').replaceAll('<', '\\x3c')}'`)).join(', ')}]`;
  const fills = [
    { rows: sources, colors: sources.map(({ label }) => SOURCE_COLORS.find(([re]) => re.test(label))?.[1] ?? GREY) },
    { rows: themes, colors: themes.map((_, i) => THEME_COLORS[i % THEME_COLORS.length]) },
  ];
  let i = 0;
  const out = tail.replace(/labels: \[.*\],(\s+datasets: \[\{\s+label: '[^']*',\s+)data: \[.*\],(\s+)backgroundColor: \[.*\]/g, (_, middle, gap) => {
    const { rows, colors } = fills[i];
    i += 1;
    return `labels: ${list(rows.map((r) => r.label))},${middle}data: ${list(rows.map((r) => r.value))},${gap}backgroundColor: ${list(colors)}`;
  });
  if (i !== 2) throw new Error(`範本裡要有 2 張圖，實際 ${i} 張`);
  return out;
};

export const assemble = (source, template = readFileSync(TEMPLATE, 'utf8')) => {
  const shell = cut(template, '範本');
  const body = closeTags(cut(source.replace(/<!--[\s\S]*?-->/g, ''), '日報內容').body);
  const title = /<h1[^>]*>([\s\S]*?)<\/h1>/.exec(body);
  const date = /\d{4}-\d{2}-\d{2}/.exec(plain(title?.[1] ?? ''))?.[0];
  if (!date) throw new Error('h1 裡找不到日期');
  const head = shell.head.replace(/<title>[^<]*<\/title>/, `<title>每日話題分析 — ${date}</title>`);
  return head + body + fillCharts(shell.tail, chartRows(body));
};

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const file = process.argv[2];
  if (!file) {
    console.error('用法：node scripts/assemble-digest.mjs <digest-YYYY-MM-DD.html>');
    process.exit(64);
  }
  try {
    const page = assemble(readFileSync(file, 'utf8'));
    writeFileSync(`${file}.tmp`, page);
    renameSync(`${file}.tmp`, file);
    if (!/今日判讀：/.test(plain(page))) console.log('⚠️  開頭沒有「今日判讀：」，網頁與部落格抓不到當天重點，請補上');
    console.log(`外殼已套上：${file}（${page.length.toLocaleString('en-US')} 字元）`);
  } catch (error) {
    console.error(`❌ ${error.message}`);
    process.exit(1);
  }
}
