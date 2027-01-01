// 內容比對：原頁的每段文字、每個連結、每組星等，轉換後都要在。
import { closest, findAll, hasClass, parse, textOf, walk } from './dom.mjs';

const squash = (s) => s.replace(/\s+/g, '');
const bodyOf = (html) => findAll(parse(html), (n) => n.tag === 'body')[0];
const skip = (n) => closest(n, (x) => ['script', 'style', 'svg'].includes(x.tag)) !== null;
const inHeader = (n) => closest(n, (x) => x.tag === 'header') !== null;

const LEAF = ['p', 'li', 'td', 'th', 'h1', 'h2', 'h3', 'h4', 'summary', 'footer', 'div', 'small', 'figcaption', 'blockquote', 'pre', 'dt', 'dd'];

// 一個「段落」＝底下不再有其他段落標籤的區塊
const paragraphs = (body) => findAll(body, (n) => LEAF.includes(n.tag) && !skip(n) && !findAll(n, (x) => LEAF.includes(x.tag)).length)
  .map((n) => ({ node: n, text: squash(textOf(n)) })).filter((p) => p.text);

const counts = (list) => list.reduce((m, k) => m.set(k, (m.get(k) ?? 0) + 1), new Map());

const sentences = (s) => s.split(/(?<=[。！？])/).filter(Boolean);

export const compare = (before, after) => {
  const a = bodyOf(before);
  const b = bodyOf(after);
  // 街景 SVG 和介面自己加的字不算進「新頁的內文」，免得替遺漏打掩護
  const added = (n) => closest(n, (x) => x.tag === 'svg' || ['bars', 'days', 'end'].some((c) => hasClass(x, c))) !== null;
  const textB = squash([...walk(b)].filter((n) => n.type === 'text' && !added(n) && !skip(n)).map(textOf).join(''));
  const problems = [];

  const want = [];
  for (const p of paragraphs(a)) {
    // 開頭那段允許按句拆開，其他段落要整段連續出現
    if (inHeader(p.node) && p.node.tag !== 'h1') {
      const label = /今日判讀：/;
      for (const part of p.text.split(label)) want.push(...sentences(part));
      if (label.test(p.text)) want.push('今日判讀：');
    } else want.push(p.text);
  }
  for (const [t, n] of counts(want)) {
    const found = textB.split(t).length - 1;
    if (found < n) problems.push(`文字少了（要 ${n} 次、只有 ${found} 次）：${t.slice(0, 60)}`);
  }

  const links = (root) => findAll(root, (n) => n.tag === 'a' && n.attrs.has('href') && !skip(n)).map((n) => `${n.attrs.get('href')} ⟶ ${squash(textOf(n))}`);
  const linksA = links(a);
  const linksB = counts(links(b));
  for (const [l, n] of counts(linksA)) if ((linksB.get(l) ?? 0) < n) problems.push(`連結少了：${l}`);

  const allA = squash([...walk(a)].filter((n) => n.type === 'text' && !skip(n)).map(textOf).join(''));
  const stars = (s) => (s.match(/★/g) ?? []).length;
  if (stars(textB) !== stars(allA)) problems.push(`星等數量不同：${stars(allA)} → ${stars(textB)}`);

  // 字元總帳：每個字出現的次數不能變少，多出來的就是介面文字
  const charsA = counts([...allA]);
  const charsB = counts([...textB]);
  for (const [c, n] of charsA) if ((charsB.get(c) ?? 0) < n) problems.push(`字元「${c}」少了 ${n - (charsB.get(c) ?? 0)} 個`);
  const extra = [...charsB].flatMap(([c, n]) => (n > (charsA.get(c) ?? 0) ? [`${c}×${n - (charsA.get(c) ?? 0)}`] : []));

  return { problems, stats: { paragraphs: want.length, links: linksA.length, stars: stars(allA), charsBefore: allA.length, charsAfter: textB.length, extra: extra.join(' ') } };
};
