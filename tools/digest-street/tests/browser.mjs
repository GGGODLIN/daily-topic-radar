// 用真的 Chrome 開轉換後的頁面，逐項檢查硬性要求。
// 用法：node tools/digest-street/tests/browser.mjs          最近三天 + 不尋常的日子，約 3 分鐘
//       node tools/digest-street/tests/browser.mjs --quick  只跑最近三天
import { mkdirSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { createRequire } from 'node:module';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { transform } from '../transform.mjs';
import { compare } from '../lib/compare.mjs';
import { variants } from './variants.mjs';

const pkg = process.env.PLAYWRIGHT_PKG;
if (!pkg) {
  console.error('請用 PLAYWRIGHT_PKG 指定 playwright 的 package.json 路徑');
  process.exit(64);
}
const { chromium } = createRequire(pkg)('playwright');

const MACHINE = /則訊號|活躍來源|\bfailures?\b|\bstale\b|\bfetched\b|workflow|KNOWN_ISSUES|fact-?check|payload|\bretry\b|writeback|PROBES|訊號量|key_urls|raw md|net[-_]new|HTTP 503/i;
const SCREENS = [[390, 844], [390, 664], [1280, 800], [1280, 680]];
const NAV = '<nav style="height:42px;display:flex;align-items:center;gap:12px;padding:0 16px;background:#222;color:#fff;font:14px sans-serif"><a href="/" style="color:#fff">首頁</a><a href="/reports/" style="color:#fff">日報</a></nav>';

/* ---------- 在頁面裡量 ---------- */

// 寬度要跟測試設定的比：手機模擬遇到過寬的內容，innerWidth 會跟著變大而看不出來
const probe = (vw) => {
  const vh = innerHeight;
  const shown = (el) => {
    for (let n = el; n && n !== document.documentElement; n = n.parentElement) {
      const c = getComputedStyle(n);
      if (c.display === 'none' || c.visibility === 'hidden' || Number(c.opacity) < 0.05) return false;
    }
    return true;
  };
  let text = '';
  let own = '';
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let t = walker.nextNode(); t; t = walker.nextNode()) {
    if (!t.nodeValue.trim() || ['SCRIPT', 'STYLE'].includes(t.parentElement.tagName)) continue;
    const r = document.createRange();
    r.selectNodeContents(t);
    const hit = [...r.getClientRects()].some((b) => b.width && b.height && b.bottom > 0 && b.top < vh && b.right > 0 && b.left < vw);
    if (!hit || !shown(t.parentElement)) continue;
    text += ` ${t.nodeValue.trim()}`;
    if (t.parentElement.closest('.say, main')) own += t.nodeValue.trim();
  }
  const wide = [...document.querySelectorAll('.jie *')].filter((n) => {
    if (n.closest('svg, .street, .tbl, pre, .dock')) return false;
    const b = n.getBoundingClientRect();
    return b.width && (b.right > vw + 1 || b.left < -1);
  }).slice(0, 3).map((n) => `${n.tagName}.${n.className}`);
  return { text, own: own.length, scrollW: document.documentElement.scrollWidth, vw, wide };
};

const contrast = () => {
  const cv = document.createElement('canvas').getContext('2d', { willReadFrequently: true });
  const memo = new Map();
  const rgba = (c) => {
    if (!memo.has(c)) {
      cv.clearRect(0, 0, 1, 1);
      cv.fillStyle = c;
      cv.fillRect(0, 0, 1, 1);
      const d = cv.getImageData(0, 0, 1, 1).data;
      memo.set(c, [d[0], d[1], d[2], d[3] / 255]);
    }
    return memo.get(c);
  };
  const over = (a, b) => [0, 1, 2].map((i) => a[i] * a[3] + b[i] * (1 - a[3]));
  const lum = (c) => c.map((v) => v / 255).map((v) => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4)).reduce((s, v, i) => s + v * [0.2126, 0.7152, 0.0722][i], 0);
  const bgOf = (el) => {
    const stack = [];
    for (let n = el; n; n = n.parentElement) {
      const c = rgba(getComputedStyle(n).backgroundColor);
      if (c[3] > 0) stack.push(c);
      if (c[3] >= 0.999) break;
    }
    return stack.reverse().reduce((b, c) => over(c, b), [255, 255, 255]);
  };
  const worst = new Map();
  const note = (key, ratio, big) => {
    const need = big ? 3 : 4.5;
    const cur = worst.get(key);
    if (!cur || ratio / need < cur.ratio / cur.need) worst.set(key, { ratio: Math.round(ratio * 100) / 100, need });
  };
  for (const el of document.querySelectorAll('.jie *')) {
    if (el.closest('svg, .street')) continue;
    const own = [...el.childNodes].some((n) => n.nodeType === 3 && n.nodeValue.trim());
    if (!own) continue;
    const cs = getComputedStyle(el);
    if (cs.display === 'none') continue;
    let op = 1;
    for (let n = el; n; n = n.parentElement) op *= Number(getComputedStyle(n).opacity);
    if (op < 0.05 && !el.closest('.dock')) continue;
    const bg = bgOf(el);
    const fg = over(rgba(cs.color), bg);
    const [a, b] = [lum(fg), lum(bg)].sort((x, y) => y - x);
    const size = parseFloat(cs.fontSize);
    note(`${el.tagName.toLowerCase()}${el.className && typeof el.className === 'string' ? `.${el.className.split(' ')[0]}` : ''}`, (a + 0.05) / (b + 0.05), size >= 24 || (size >= 18.66 && Number(cs.fontWeight) >= 700));
  }
  for (const s of document.querySelectorAll('.sl .sg')) {
    const cs = getComputedStyle(s);
    const fg = rgba(cs.getPropertyValue('--sf').trim());
    const bg = rgba(cs.getPropertyValue('--sb').trim());
    const [a, b] = [lum(fg), lum(bg)].sort((x, y) => y - x);
    note('招牌', (a + 0.05) / (b + 0.05), false);
  }
  return [...worst].map(([k, v]) => ({ k, ...v })).filter((x) => x.ratio < x.need).sort((x, y) => x.ratio - y.ratio);
};

/* ---------- 跑 ---------- */

const quick = process.argv.includes('--quick');
const dir = join(tmpdir(), `jie-${process.pid}`);
const DIST = join(dir, 'days');
mkdirSync(DIST, { recursive: true });
const REPORTS = new URL('../../../reports/', import.meta.url);
const days = readdirSync(REPORTS).filter((x) => /^digest-\d{4}-\d{2}-\d{2}\.html$/.test(x)).sort().slice(-3);
for (let round = 0; round < 2; round += 1) for (const f of days) writeFileSync(join(DIST, f), transform(readFileSync(new URL(f, REPORTS), 'utf8'), { outDir: DIST, fileName: f }));
const pages = [];
for (const f of days) pages.push({ name: f, file: resolve(DIST, f), real: true });
if (!quick) {
  Object.entries(variants).forEach(([name, src], i) => {
    const out = transform(src, {});
    const { problems } = compare(src, out);
    const file = join(dir, `v${i}.html`);
    writeFileSync(file, out);
    pages.push({ name, file, content: problems });
  });
}

const browser = await chromium.launch({ channel: 'chrome' });
let failed = 0;
const fail = (where, msg) => {
  failed += 1;
  process.stdout.write(`  ✗ ${where}：${msg}\n`);
};

for (const pg of pages) {
  const start = failed;
  for (const p of pg.content ?? []) fail('內容', p);
  for (const [w, h] of SCREENS) {
    for (const mode of pg.real ? ['dark', 'light'] : ['dark']) {
      const ctx = await browser.newContext({ viewport: { width: w, height: h }, isMobile: w < 700, hasTouch: w < 700 });
      const p = await ctx.newPage();
      const where = `${w}×${h} ${mode}`;
      p.on('pageerror', (e) => fail(where, `程式錯誤 ${e.message}`));
      p.on('console', (m) => m.type() === 'error' && fail(where, `console ${m.text()}`));
      p.on('request', (r) => !/^(file|data|blob):/.test(r.url()) && fail(where, `對外連線 ${r.url()}`));
      await p.addInitScript((m) => localStorage.setItem('social-info-theme', m), mode);
      await p.goto(`file://${pg.file}`);
      await p.evaluate(() => document.fonts.ready);
      await p.waitForTimeout(120);
      const top = await p.evaluate(probe, w);
      const hit = MACHINE.exec(top.text);
      if (hit) fail(where, `第一屏出現機器狀態「${hit[0]}」`);
      const bare = await p.$$eval('.say a.s', (as) => as.filter((a) => a.querySelectorAll('.tie').length !== 1).length);
      if (bare) fail(where, `${bare} 句判讀少了小窗`);
      // 整天只有系統段時，本來就沒有內容可以放上第一屏
      if (top.own < 12 && pg.name !== '只剩標題和系統段') fail(where, `第一屏沒有當天內容（${top.own} 字）`);
      const height = await p.evaluate(() => document.documentElement.scrollHeight);
      for (let i = 0; i <= 6; i += 1) {
        await p.evaluate((y) => scrollTo({ top: y, behavior: 'instant' }), (height * i) / 6);
        await p.waitForTimeout(30);
        const r = await p.evaluate(probe, w);
        if (r.scrollW > r.vw) fail(where, `頁面可以左右捲動 ${r.scrollW} > ${r.vw}`);
        if (r.wide.length) fail(where, `超出畫面 ${r.wide.join(' ')}`);
      }
      if (pg.real && h >= 800) for (const c of await p.evaluate(contrast)) fail(where, `對比不足 ${JSON.stringify(c)}`);
      await ctx.close();
    }
  }

  // 網站會在 <body> 後面插一條 42px 導覽列
  {
    const html = readFileSync(pg.file, 'utf8').replace('<body>', `<body>${NAV}`);
    const file = join(dir, 'nav.html');
    writeFileSync(file, html);
    for (const [w, h] of [[390, 664], [1280, 800]]) {
      const p = await browser.newPage({ viewport: { width: w, height: h } });
      await p.goto(`file://${file}`);
      await p.evaluate(() => document.fonts.ready);
      await p.waitForTimeout(150);
      const r = await p.evaluate(() => {
        const say = document.querySelector('.say').getBoundingClientRect();
        const svg = document.querySelector('.town svg')?.getBoundingClientRect();
        const nav = document.querySelector('nav').getBoundingClientRect();
        const roofs = [...document.querySelectorAll('.b')].map((b) => b.getBoundingClientRect().top);
        return { navTop: nav.top, navBottom: nav.bottom, head: document.querySelector('.mast').getBoundingClientRect().top, sayBottom: say.bottom, townTop: svg ? Math.min(...roofs) : innerHeight, vh: innerHeight, townBottom: svg?.bottom ?? innerHeight };
      });
      if (r.head < r.navBottom) fail(`導覽列 ${w}`, `標題被蓋住 ${JSON.stringify(r)}`);
      if (pg.real && r.sayBottom > r.townTop + 2) fail(`導覽列 ${w}`, `判讀被街景蓋住 ${JSON.stringify(r)}`);
      if (Math.abs(r.townBottom - r.vh) > 2) fail(`導覽列 ${w}`, `街景沒有站在畫面底 ${JSON.stringify(r)}`);
      await p.close();
    }
  }

  // 關掉 JavaScript
  {
    const ctx = await browser.newContext({ viewport: { width: 390, height: 844 }, javaScriptEnabled: false });
    const p = await ctx.newPage();
    await p.goto(`file://${pg.file}`);
    // 每個有字的元素都要排得出來；收在 <details> 裡的、介面自己的隱藏連結除外
    const hidden = await p.locator('.jie *').evaluateAll((ns) => ns.filter((n) => !n.closest('svg, details, .day[hidden]') && [...n.childNodes].some((c) => c.nodeType === 3 && c.nodeValue.trim()) && !n.getClientRects().length).map((n) => `${n.tagName} ${n.textContent.trim().slice(0, 30)}`));
    if (hidden.length) fail('無 JS', `看不到 ${hidden.length} 段：${hidden[0]}`);
    const house = p.locator('.street .b').last();
    if (await house.count()) {
      const want = await house.getAttribute('href');
      await house.focus();
      await p.keyboard.press('Enter');
      await p.waitForTimeout(150);
      if (!p.url().endsWith(want)) fail('無 JS', `點樓沒有跳到 ${want}`);
    }
    await ctx.close();
  }
  process.stdout.write(`${failed === start ? '✓' : '✗'} ${pg.name}\n`);
}

/* ---------- 功能 ---------- */

{
  const start = failed;
  const file = resolve(DIST, days.at(-1));
  const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
  const p = await ctx.newPage();
  await p.goto(`file://${file}`);
  await p.waitForTimeout(300);
  const mode = () => p.evaluate(() => document.documentElement.getAttribute('data-mode'));
  const was = await mode();
  await p.click('.moon button');
  const now = await mode();
  await p.reload();
  if (was === now || (await mode()) !== now) fail('日夜切換', `${was} → ${now} → 重新整理後 ${await mode()}`);

  // 街上每一棟都要能帶到對應的段落
  const targets = await p.$$eval('.street .b', (bs) => bs.map((b) => b.dataset.b));
  for (const id of targets) {
    await p.evaluate(() => scrollTo({ top: 0, behavior: 'instant' }));
    await p.waitForTimeout(60);
    await p.evaluate((t) => document.querySelector(`.b[data-b="${t}"] .hit`).dispatchEvent(new MouseEvent('click', { bubbles: true, cancelable: true })), id);
    await p.waitForFunction((t) => { const y = document.getElementById(t).getBoundingClientRect().top; const end = scrollY + innerHeight >= document.documentElement.scrollHeight - 2; return (y > -5 && y < 140) || end; }, id, { timeout: 4000 }).catch(() => fail('跳段', id));
  }

  await p.evaluate(() => document.querySelector('main table').scrollIntoView({ block: 'center', behavior: 'instant' }));
  const shown = () => p.$$eval('main table.repos tbody tr', (rs) => rs.filter((r) => !r.hidden).length);
  const all = await shown();
  await p.click('.tools button:nth-of-type(2)');
  const trial = await shown();
  await p.click('.tools button:nth-of-type(4)');
  const fresh = await shown();
  await p.click('.tools button:nth-of-type(1)');
  await p.keyboard.press('Escape');
  await p.evaluate(() => document.activeElement.blur());
  await p.keyboard.press('/');
  await p.keyboard.type('mcp');
  const found = await shown();
  if (!(trial > 0 && trial < all && fresh > 0 && fresh < all && found > 0 && found < all)) fail('倉庫表', JSON.stringify({ all, trial, fresh, found }));

  // 鍵盤：Tab 走得到街景、表格工具、窗戶
  await p.evaluate(() => { scrollTo({ top: 0, behavior: 'instant' }); document.activeElement.blur(); });
  const seen = new Set();
  for (let i = 0; i < 60; i += 1) {
    await p.keyboard.press('Tab');
    seen.add(await p.evaluate(() => { const a = document.activeElement; return a.closest('.street') ? 'street' : a.closest('.moon') ? 'moon' : a.closest('.say') ? 'say' : a.closest('.days') ? 'days' : a.classList.contains('win') ? 'win' : a.tagName; }));
  }
  for (const k of ['moon', 'say', 'street', 'win', 'days']) if (!seen.has(k)) fail('鍵盤', `Tab 60 次走不到 ${k}（${[...seen].join(',')}）`);
  process.stdout.write(`${failed === start ? '✓' : '✗'} 功能 ${JSON.stringify({ all, trial, fresh, found, tabs: [...seen] })}\n`);
  await ctx.close();
}

/* ---------- 街景互動：升起來點樓、熄燈、留燈、只看標題、前後一天 ---------- */

{
  const start = failed;
  const names = days;
  const server = createServer((req, res) => {
    const name = decodeURIComponent(req.url.split('?')[0]).replace(/^\/reports\//, '');
    try {
      const body = readFileSync(resolve(DIST, name));
      res.writeHead(200, { 'content-type': 'text/html; charset=utf-8' });
      res.end(req.method === 'HEAD' ? undefined : body);
    } catch {
      res.writeHead(404);
      res.end();
    }
  });
  await new Promise((ok) => { server.listen(0, '127.0.0.1', ok); });
  const site = `http://127.0.0.1:${server.address().port}/reports`;
  const facts = {};

  for (const [w, h] of [[390, 664], [1280, 800]]) {
    const ctx = await browser.newContext({ viewport: { width: w, height: h }, isMobile: w < 700, hasTouch: w < 700 });
    const p = await ctx.newPage();
    p.on('pageerror', (e) => fail(`互動 ${w}`, e.message));
    await p.goto(`${site}/${names[1]}`);
    await p.waitForTimeout(400);

    const days = await p.$$eval('.sky .day', (as) => as.filter((a) => !a.hidden).map((a) => a.getAttribute('href')));
    if (days.join() !== [names[0], names[2]].join()) fail(`前後一天 ${w}`, days.join());
    const rawLink = await p.$$eval('.under a', (as) => as.map((a) => a.getAttribute('href')).filter((x) => /\.md$/.test(x)));
    if (rawLink.length !== 1) fail(`原始檔連結 ${w}`, JSON.stringify(rawLink));

    // 每一棟都從收合的小鎮點進去
    const ids = await p.$$eval('.b', (bs) => bs.map((b) => b.dataset.b));
    for (const id of ids) {
      // 先讀到那一段再打開街：那棟樓要已經在畫面裡，貓也要坐在它上面（滑鼠先移開，免得貓去追滑鼠）
      if (w >= 700) await p.mouse.move(4, 4);
      await p.evaluate((t) => scrollTo({ top: document.getElementById(t).getBoundingClientRect().top + scrollY - 60, behavior: 'instant' }), id);
      await p.waitForTimeout(90);
      await p.evaluate(() => document.querySelector('.peek').click());
      await p.waitForTimeout(480);
      const near = await p.evaluate((t) => {
        const r = document.querySelector(`.b[data-b="${t}"] .wall`).getBoundingClientRect();
        const c = document.querySelector('.cat').getBoundingClientRect();
        return { left: r.left, right: r.right, cat: c.left + c.width / 2, vw: innerWidth };
      }, id);
      if (near.left < -2 || near.right > near.vw + 2 || near.cat < near.left - 12 || near.cat > near.right + 12) fail(`升街位置 ${w}`, `${id} ${JSON.stringify(near)}`);
      await p.evaluate(() => scrollTo({ top: innerHeight * 1.5, behavior: 'instant' }));
      const at = await p.evaluate((t) => {
        const b = document.querySelector(`.b[data-b="${t}"]`);
        const st = document.querySelector('.street');
        st.scrollLeft += b.getBoundingClientRect().left - innerWidth / 2;
        const r = b.querySelector('.hit').getBoundingClientRect();
        return { x: r.left + Math.min(20, r.width / 4), y: r.bottom - 12 };
      }, id);
      if (w < 700) await p.touchscreen.tap(at.x, at.y);
      else await p.mouse.click(at.x, at.y);
      const ok = await p.waitForFunction((t) => {
        const inside = (n) => n === document.getElementById(t) || document.getElementById(t).contains(n);
        const hash = document.getElementById(decodeURIComponent(location.hash.slice(1)));
        const y = hash?.getBoundingClientRect().top ?? 9999;
        return hash && inside(hash) && !document.documentElement.classList.contains('street-open') && y > -5 && y < innerHeight * 0.7;
      }, id, { timeout: 4000 }).then(() => true, () => false);
      if (!ok) fail(`升街點樓 ${w}`, `${id} 沒有到位（${await p.evaluate(() => location.hash)}）`);
    }

    // 慢慢讀過一段：窗戶熄掉，重新整理後還記得；一路衝過去的不算讀過
    await p.evaluate(() => { localStorage.clear(); location.hash = ''; });
    await p.reload();
    await p.waitForTimeout(300);
    await p.evaluate(() => scrollTo({ top: document.querySelector('#s9').offsetTop, behavior: 'instant' }));
    await p.waitForTimeout(500);
    const rushed = await p.$$eval('.it.off', (n) => n.length);
    await p.evaluate(() => scrollTo({ top: document.querySelector('#s2').getBoundingClientRect().top + scrollY - 60, behavior: 'instant' }));
    const until = await p.evaluate(() => document.querySelector('#s3').getBoundingClientRect().top + scrollY);
    for (let y = await p.evaluate(() => scrollY); y < until; y += h * 0.45) {
      await p.evaluate((t) => scrollTo({ top: t, behavior: 'instant' }), y);
      await p.waitForTimeout(950);
    }
    await p.waitForTimeout(500);
    const state = () => p.evaluate(() => ({ off: document.querySelectorAll('#s2 .it.off').length, all: document.querySelectorAll('#s2 .it').length, panes: document.querySelectorAll('.b[data-b="s2"] .w.off').length }));
    const read = await state();
    await p.reload();
    await p.waitForTimeout(300);
    const again = await state();
    if (rushed !== 0) fail(`熄燈 ${w}`, `快速跳過也被算成讀過 ${rushed} 則`);
    if (read.off < read.all - 1 || read.panes !== read.off || again.off !== read.off) fail(`熄燈 ${w}`, JSON.stringify({ read, again }));

    // 留燈
    await p.evaluate(() => document.querySelector('#s2 .it .win').scrollIntoView({ block: 'center', behavior: 'instant' }));
    await p.click('#s2 .it .win');
    await p.reload();
    await p.waitForTimeout(200);
    const kept = await p.evaluate(() => ({ li: document.querySelector('#s2 .it').className, pane: document.querySelector('.b[data-b="s2"] .w').getAttribute('class'), pressed: document.querySelector('#s2 .it .win').getAttribute('aria-pressed') }));
    if (!/kept/.test(kept.li) || !/kept/.test(kept.pane) || kept.pressed !== 'true') fail(`留燈 ${w}`, JSON.stringify(kept));

    // 只看標題：收起來、點開一則、再切回全文
    await p.evaluate(() => scrollTo({ top: document.querySelector('#s4').getBoundingClientRect().top + scrollY - 60, behavior: 'instant' }));
    await p.waitForTimeout(200);
    await p.click('.skim-b');
    const vis = () => p.$$eval('#s4 .rest', (ns) => ns.filter((n) => n.getBoundingClientRect().height > 4 && !n.hasAttribute('hidden')).length);
    const folded = await vis();
    await p.click('#s4 .it .lead');
    const one = await vis();
    await p.click('.skim-b');
    const full = await vis();
    if (folded !== 0 || one !== 1 || full < 3) fail(`只看標題 ${w}`, JSON.stringify({ folded, one, full }));
    facts[w] = { days: days.length, houses: ids.length, read, folded, one, full };
    await ctx.close();
  }
  server.close();
  process.stdout.write(`${failed === start ? '✓' : '✗'} 街景互動 ${JSON.stringify(facts)}\n`);
}

await browser.close();
rmSync(dir, { recursive: true, force: true });
process.stdout.write(failed ? `\n${failed} 項沒過\n` : '\n全部通過\n');
process.exit(failed ? 1 : 0);
