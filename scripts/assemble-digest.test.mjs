// 用法：node --test scripts/assemble-digest.test.mjs
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import test from 'node:test';
import { assemble } from './assemble-digest.mjs';

const ROOT = new URL('../', import.meta.url);
const read = (path) => readFileSync(new URL(path, ROOT), 'utf8');
const days = readdirSync(new URL('reports/', ROOT)).filter((f) => /^digest-\d{4}-\d{2}-\d{2}\.html$/.test(f)).sort().slice(-20);
const body = (html) => html.slice(html.indexOf('<header class="page">'), html.lastIndexOf('</footer>') + 9);
const numbers = (html) => [...html.matchAll(/\bdata: \[(.*)\]/g)].map((m) => m[1].replaceAll(' ', ''));
const withNotes = read('templates/digest-body-example.html').replaceAll('YYYY-MM-DD', '2027-01-02').replace('（週幾）', '（週六）');
const example = withNotes.replace(/<!--[\s\S]*?-->\n?/g, '');

test('stripping and rebuilding recent digests keeps the content and chart numbers', () => {
  for (const day of days) {
    const original = read(`reports/${day}`);
    const page = assemble(body(original));
    assert.equal(body(page), body(original), day);
    assert.deepEqual(numbers(page), numbers(original), day);
    assert.equal(assemble(page), page, `${day} 重跑要相同`);
  }
});

test('the example body becomes a full page with its own date and charts', () => {
  const page = assemble(withNotes);
  const tight = (html) => html.replace(/\n\s*\n/g, '\n');
  assert.equal(tight(page), tight(assemble(example)));
  const shell = read('templates/digest-template.html');
  assert.match(page, /^<!DOCTYPE html>[\s\S]*<title>每日話題分析 — 2027-01-02<\/title>/);
  assert.equal(page.match(/<style>[\s\S]*<\/style>/)[0], shell.match(/<style>[\s\S]*<\/style>/)[0]);
  assert.deepEqual(numbers(page), ['1339,204,46', '26,22']);
  assert.match(page, /labels: \['LINUX DO', 'X', 'Reddit'\]/);
  assert.doesNotMatch(page, /2026-08-18|DeepSeek Harness/);
});

test('missing closing tags are repaired without touching the text', () => {
  const broken = example.replace('內文，<em>要強調的短句</em>。</li>', '內文，<em>要強調的短句。</li>').replace('    <li><strong>優惠名稱</strong>：還缺什麼。</li>\n  </ul>\n</section>', '    <li><strong>優惠名稱</strong>：還缺什麼。</li>\n  </ul>');
  const page = body(assemble(broken));
  for (const tag of ['section', 'em', 'ul', 'li', 'div']) assert.equal(page.match(new RegExp(`<${tag}[ >]`, 'g')).length, page.match(new RegExp(`</${tag}>`, 'g')).length, tag);
  assert.match(page, /還缺什麼。<\/li>\s*<\/ul>\s*<\/section><section class="fixed repo">/);
  assert.equal(page.replace(/<[^>]+>|\s/g, ''), body(broken).replace(/<[^>]+>|\s/g, ''));
});

test('labels cannot break out of the script and unusable input is refused', () => {
  const sneaky = assemble(example.replace('Reddit 46', "a'b&lt;/script&gt; 46"));
  assert.match(sneaky, /'a\\'b\\x3c\/script>'/);
  assert.throws(() => assemble(example.replace(/<div class="sub">LINUX[^<]*/, '<div class="sub">依數量排序')), /第 1 行圖表統計/);
  assert.throws(() => assemble(example.replace('</footer>', '')), /找不到完整/);
  assert.throws(() => assemble(example.replace('— 2027-01-02', '')), /找不到日期/);
});
