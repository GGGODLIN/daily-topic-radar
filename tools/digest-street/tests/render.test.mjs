// 用法：node --test tools/digest-street/tests/render.test.mjs
import assert from 'node:assert/strict';
import { copyFileSync, existsSync, mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { compare } from '../lib/compare.mjs';
import { render } from '../render.mjs';
import { transform } from '../transform.mjs';
import { variants } from './variants.mjs';

const REPORTS = new URL('../../../reports/', import.meta.url);
const recent = readdirSync(REPORTS).filter((f) => /^digest-\d{4}-\d{2}-\d{2}\.html$/.test(f)).sort().slice(-7);
const read = (f) => readFileSync(new URL(f, REPORTS), 'utf8');
const lines = (page) => page.match(/<(?:a|span) class="s"/g)?.length ?? 0;
const opening = (html) => `<html><head><title>每日話題分析 — 2026-12-20</title></head><body><header class="page"><h1>每日話題分析 — 2026-12-20（週日）</h1><div class="meta">${html}</div></header><section class="theme"><h2>1. 主題</h2><ul><li><strong>甲</strong>：內文</li></ul></section></body></html>`;

test('recent digests keep every word, link and star', () => {
  for (const f of recent) assert.deepEqual(compare(read(f), transform(read(f))).problems, [], f);
});

test('unusual days still convert without losing text', () => {
  for (const [name, html] of Object.entries(variants)) assert.deepEqual(compare(html, transform(html)).problems, [], name);
});

test('highlights are listed one per line whether joined by full stops, semicolons or bars', () => {
  const count = (html) => lines(transform(opening(html)));
  assert.equal(count('<strong>今日判讀：</strong>甲事。乙事。丙事。'), 3);
  assert.equal(count('<strong>今日判讀：</strong><strong>甲事</strong>；<strong>乙事</strong>，細節；丙事。'), 3);
  assert.equal(count('<strong>甲事</strong> ｜ <strong>乙事</strong> ｜ <strong>丙事</strong>'), 3);
  assert.equal(count('<strong>今日判讀：</strong>甲事；補充。乙事。丙事。'), 3);
  assert.equal(count('抽出 8 條主軸。<br><strong>今日重點：</strong>甲事；乙事。'), 2);
  assert.equal(count('工作席數與耗時未提供。<strong>今日判讀：</strong>甲事。乙事。丙事。'), 3, '標籤前的統計不算重點');
});

test('render leaves the source alone, links neighbours and drops a stale page on failure', () => {
  const dir = mkdtempSync(join(tmpdir(), 'street-'));
  try {
    const [a, b] = ['digest-2026-12-30.html', 'digest-2026-12-31.html'].map((f) => {
      copyFileSync(new URL(f, REPORTS), join(dir, f));
      return join(dir, f);
    });
    render(a);
    const out = render(b);
    assert.equal(readFileSync(b, 'utf8'), read('digest-2026-12-31.html'));
    assert.match(readFileSync(out, 'utf8'), /rel="prev" href="digest-2026-12-30\.html" aria/);
    assert.match(readFileSync(join(dir, 'street/digest-2026-12-30.html'), 'utf8'), /rel="next" href="digest-2026-12-31\.html" aria/);
    rmSync(b);
    assert.throws(() => render(b));
    assert.equal(existsSync(out), false);
    writeFileSync(join(dir, 'notes.html'), '');
    assert.throws(() => render(join(dir, 'notes.html')));
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
