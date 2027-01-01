// 不尋常的日子：從真實樣本改出來的輸入，用來確認工具不會壞、也不會丟東西。
import { readFileSync } from 'node:fs';

const base = readFileSync(new URL('../../../reports/digest-2027-01-01.html', import.meta.url), 'utf8');
const cut = (s, from, to) => {
  const i = s.indexOf(from);
  const j = s.indexOf(to, i);
  if (i < 0 || j < 0) throw new Error(`找不到片段：${from.slice(0, 40)}`);
  return s.slice(0, i) + s.slice(j);
};
const dropSection = (s, title) => {
  const t = s.indexOf(title);
  const i = s.lastIndexOf('<section', t);
  const j = s.indexOf('</section>', t) + 10;
  if (t < 0 || i < 0) throw new Error(`找不到段落：${title}`);
  return s.slice(0, i) + s.slice(j);
};
const sectionsOnly = (s, keep) => s.replace(/<section[\s\S]*?<\/section>/g, (x) => (keep.test(x) ? x : ''));
const before = (s, mark, add) => s.replace(mark, `${add}\n${mark}`);
const LABEL = '<strong>今日判讀：</strong>';

const odd = `
<section class="fixed alert"><h2>🚨 緊急通報 <span class="tag">臨時</span></h2>
  <p>某個<a href="https://example.com/advisory?a=1&amp;b=2">常用套件</a>被植入後門，今天就要處理。</p>
  <p>第二段沒有清單，只有文字 &lt;script&gt; 與 R&amp;D。</p>
  <div class="grid"><div><h4>小標</h4><p>巢狀內容</p></div><dl><dt>名詞</dt><dd>解釋</dd></dl></div>
  <img src="https://example.com/a.png" alt="事件時間線"><pre>npm ls   --all</pre>
</section>
<section class="quote-of-day"><h3>今日一句</h3><blockquote>先量，再改。</blockquote></section>
<div class="note">沒有標題的散裝段落，<a href="https://example.com/x">附一個連結</a>。</div>
<p>緊接著的第二段散裝文字。</p>`;

export const variants = {
  沒有今日判讀: cut(base, LABEL, '</div>\n</header>'),
  只有今日判讀: cut(base, '1,917 則訊號', LABEL),
  判讀標籤是純文字: base.replace(LABEL, '今日判讀：'),
  開頭整段不見: base.replace(/<div class="meta">[\s\S]*?<\/div>\n<\/header>/, '</header>'),
  少掉好幾個固定段: ['Anthropic / Claude 動態', 'AI／開發工具羊毛', 'GitHub 倉庫觀察', 'Matt Pocock 動態', '系統當天動態'].reduce(dropSection, base),
  固定段是空的: base.replace(/(<section class="fixed[^"]*">\s*<h2>[\s\S]*?<\/h2>)[\s\S]*?(<\/section>)/g, '$1$2'),
  沒見過的段落: before(base, '<section class="fixed">', odd),
  完全沒有主軸也沒有判讀: sectionsOnly(cut(base, LABEL, '</div>\n</header>'), /class="fixed/),
  只剩標題和系統段: sectionsOnly(cut(base, LABEL, '</div>\n</header>'), /fixed system/),
  沒有統計卡與圖表: base.replace(/<div class="stat-row">[\s\S]*?<section/, '<section').replace(/<script>\nwindow[\s\S]*?<\/script>/, ''),
  圖表資料讀不到: base.replace(/labels: \[/g, 'labels: makeLabels(['),
  多一個來源異常警告段: before(base, '<section class="fixed purple">', '<section class="fixed alert"><h2>🚨 來源失敗 <span class="tag">KNOWN_ISSUES</span></h2><ul><li><strong>36kr_feed</strong>：HTTP 503，連續失敗 9 次</li></ul></section>'),
  沒有外層容器: base.replace('<div class="wrap">', '').replace('</div>\n<script>', '<script>'),
  省略結尾標籤: base.replace(/<\/li>/g, '').replace(/<\/p>/g, ''),
  主軸編號用頓號: base.replace(/<h2>(\d+)\. /g, '<h2>$1、'),
  標題包在容器裡: base.replace(/(<h1>[\s\S]*?<\/h1>)/, '<div class="header-top">$1<div class="header-actions">今天共八條</div></div>'),
  圖表盒裡有文字: base.replace('<div class="chart-box"><canvas id="sourceChart"', '<div class="chart-box"><p>資料截至早上八點。</p><canvas id="sourceChart"'),
  日期不合理: base.replace(/2027-01-01/g, '2027-13-45'),
  沒有日期: base.replace(/2027-01-01/g, '今日').replace(/2027\/1\/1/g, '今日'),
};
