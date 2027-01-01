#!/usr/bin/env node
// 把查核過的日報轉成給人看的街道版。用法：node render.mjs <reports/digest-YYYY-MM-DD.html>
// 原檔不動，程式（查核、導讀、部落格目錄）繼續讀原檔；輸出在同層的 street/，不進 git。
import { existsSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import { basename, dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { compare } from './lib/compare.mjs';
import { transform } from './transform.mjs';

const NAME = /^digest-(\d{4}-\d{2}-\d{2})\.html$/;

const renderOne = (input, outDir) => {
  const out = join(outDir, basename(input));
  try {
    const source = readFileSync(input, 'utf8');
    const page = transform(source, { outDir, fileName: basename(input) });
    const { problems } = compare(source, page);
    if (problems.length) throw new Error(problems.slice(0, 3).join('；'));
    writeFileSync(`${out}.tmp`, page);
    renameSync(`${out}.tmp`, out);
    return out;
  } catch (error) {
    // 留著舊的會讓人讀到修正前的內容，所以轉不出來就刪掉，改看原檔
    rmSync(out, { force: true });
    throw error;
  }
};

export const render = (input) => {
  const day = NAME.exec(basename(input))?.[1];
  if (!day) throw new Error(`檔名不是 digest-YYYY-MM-DD.html：${input}`);
  const reports = dirname(resolve(input));
  const outDir = join(reports, 'street');
  mkdirSync(outDir, { recursive: true });
  const out = renderOne(input, outDir);
  // 前一天那頁產生時還沒有今天，補轉一次才會有「後一天」
  const before = `digest-${new Date(Date.parse(`${day}T00:00:00Z`) - 864e5).toISOString().slice(0, 10)}.html`;
  if (existsSync(join(outDir, before)) && existsSync(join(reports, before))) {
    try {
      renderOne(join(reports, before), outDir);
    } catch {
      // 前一天轉不出來不影響今天
    }
  }
  return out;
};

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  if (!process.argv[2]) {
    console.error('用法：node render.mjs <reports/digest-YYYY-MM-DD.html>');
    process.exit(64);
  }
  try {
    console.log(render(process.argv[2]));
  } catch (error) {
    console.error(error.message);
    process.exit(3);
  }
}
