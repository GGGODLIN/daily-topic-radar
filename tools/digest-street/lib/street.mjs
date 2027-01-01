// 街景產生器：把「段落清單」畫成一條街。每段一棟樓，每則一扇窗。
// 只輸出 SVG 字串；顏色全部走 CSS 變數，日夜切換不必重畫。

const GROUND = 300;
const ROAD = 44;
const TOP = 26;

const hash = (s) => {
  let h = 2166136261;
  for (const ch of String(s)) {
    h ^= ch.codePointAt(0);
    h = Math.imul(h, 16777619);
  }
  return h >>> 0;
};

const makeRng = (seed) => {
  let a = hash(seed);
  const next = () => {
    a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
  return {
    next,
    int: (lo, hi) => lo + Math.floor(next() * (hi - lo + 1)),
    pick: (arr) => arr[Math.floor(next() * arr.length)],
    chance: (p) => next() < p,
  };
};

const esc = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
const n1 = (v) => Math.round(v * 10) / 10;
const rect = (x, y, w, h, cls, extra = '') => `<rect x="${n1(x)}" y="${n1(y)}" width="${n1(w)}" height="${n1(h)}" class="${cls}"${extra}/>`;
const path = (d, cls, extra = '') => `<path d="${d}" class="${cls}"${extra}/>`;

/* ---------- 直式招牌 ---------- */

const tokenize = (name) => {
  const out = [];
  // 相鄰的英數字當成同一串：三個字以內橫著擠一格，再長就整串轉 90 度，跟真的直式招牌一樣
  const re = /[A-Za-z0-9.+#&/-]+(?: [A-Za-z0-9.+#&/-]+)*|\s+|[^\sA-Za-z0-9.+#&/-]/gu;
  for (const [t] of name.matchAll(re)) {
    if (/^\s+$/.test(t)) out.push({ k: 'sp', len: 0.16 });
    else if (/^[A-Za-z0-9.+#&/-]/.test(t)) {
      if ([...t].length <= 3) out.push({ k: 'box', t, len: 1 });
      else out.push({ k: 'rot', t, len: 0.2 + [...t].reduce((s, c) => s + (/[mwMW]/.test(c) ? 0.86 : /[iljI.\- ]/.test(c) ? 0.3 : /[A-Z]/.test(c) ? 0.68 : 0.57), 0) });
    } else out.push({ k: 'ch', t, len: 1.06 });
  }
  return out;
};

const signLength = (name) => tokenize(name).reduce((s, t) => s + t.len, 0);

const signText = (name, cx, top, fs) => {
  let y = top;
  let out = '';
  for (const t of tokenize(name)) {
    const len = t.len * fs;
    const mid = y + len / 2;
    if (t.k === 'ch') out += `<text x="${n1(cx)}" y="${n1(mid + fs * 0.37)}" font-size="${fs}">${esc(t.t)}</text>`;
    if (t.k === 'box') {
      const size = [...t.t].length === 1 ? fs : [...t.t].length === 2 ? fs * 0.86 : fs * 0.62;
      out += `<text x="${n1(cx)}" y="${n1(mid + size * 0.36)}" font-size="${n1(size)}">${esc(t.t)}</text>`;
    }
    if (t.k === 'rot') out += `<text transform="translate(${n1(cx - fs * 0.34)} ${n1(mid)}) rotate(90)" font-size="${fs}">${esc(t.t)}</text>`;
    y += len;
  }
  return out;
};

const sign = (b, x, top, maxH) => {
  const len = signLength(b.name);
  const fs = Math.max(9, Math.min(18, Math.floor(((maxH - 16) / len) * 2) / 2));
  const w = Math.round(fs * 1.42);
  const h = len * fs + 14;
  const bulbs = Array.from({ length: b.stars ?? 0 }, (_, i) => `<circle cx="${n1(x + w / 2 + (i - ((b.stars ?? 0) - 1) / 2) * 6)}" cy="${n1(top - 5)}" r="2" class="bulb"/>`).join('');
  return {
    w,
    h,
    svg: `<g class="sg" style="--sb:var(--s-${b.sign}-b);--sf:var(--s-${b.sign}-f)">`
      + rect(x - 5, top + 10, 6, 2, 'iron') + rect(x - 5, top + h - 14, 6, 2, 'iron')
      + rect(x - 3, top - 3, w + 6, h + 6, 'glow', ' rx="5"')
      + rect(x, top, w, h, 'sb', ' rx="2.5"') + rect(x + 1.8, top + 1.8, w - 3.6, h - 3.6, 'sr', ' rx="1.4"')
      + bulbs
      + `<g class="st">${signText(b.name, x + w / 2, top + 7, fs)}</g></g>`,
  };
};

/* ---------- 窗 ---------- */

const GRILLE = [
  (x, y, w, h) => `M${n1(x + w / 2)} ${n1(y)}V${n1(y + h)}`,
  (x, y, w, h) => `M${n1(x)} ${n1(y + h * 0.36)}H${n1(x + w)}M${n1(x + w / 2)} ${n1(y + h * 0.36)}V${n1(y + h)}`,
  (x, y, w, h) => `M${n1(x + w / 2)} ${n1(y)}V${n1(y + h)}M${n1(x)} ${n1(y + h / 2)}H${n1(x + w)}`,
  (x, y, w, h) => `M${n1(x)} ${n1(y + h * 0.7)}H${n1(x + w)}M${n1(x + w / 3)} ${n1(y + h * 0.7)}V${n1(y + h)}M${n1(x + (w * 2) / 3)} ${n1(y + h * 0.7)}V${n1(y + h)}`,
  (x, y, w, h) => {
    const cx = x + w / 2;
    const cy = y + h / 2;
    const r = Math.min(w, h) * 0.3;
    return `M${n1(cx)} ${n1(y)}V${n1(cy - r)}M${n1(cx)} ${n1(cy + r)}V${n1(y + h)}M${n1(x)} ${n1(cy)}H${n1(cx - r)}M${n1(cx + r)} ${n1(cy)}H${n1(x + w)}M${n1(cx - r)} ${n1(cy)}a${n1(r)} ${n1(r)} 0 1 0 ${n1(2 * r)} 0a${n1(r)} ${n1(r)} 0 1 0 ${n1(-2 * r)} 0`;
  },
];

const windowAt = (it, x, y, w, h, style, rng) => {
  const arch = style.arch ? Math.min(w / 2, 9) : 0;
  const shape = arch
    ? `M${n1(x)} ${n1(y + h)}V${n1(y + arch)}a${n1(w / 2)} ${n1(arch)} 0 0 1 ${n1(w)} 0V${n1(y + h)}z`
    : `M${n1(x)} ${n1(y)}h${n1(w)}v${n1(h)}h${n1(-w)}z`;
  const sill = style.sill ? rect(x - 2, y + h, w + 4, 2.4, 'trim') : '';
  const bars = style.grille >= 0 ? path(GRILLE[style.grille](x, y, w, h), 'bar') : '';
  const d = n1(0.1 + rng.next() * 1.1);
  return `<g class="w l${it.level ?? 2}" data-w="${esc(it.id)}" style="--d:${d}s">${path(shape, 'g')}${bars}${sill}</g>`;
};

const layoutWindows = (items, cols) => {
  const rows = Math.max(1, Math.ceil(items.length / cols));
  let spare = rows * cols - items.length;
  const cells = [];
  let r = 0;
  let c = 0;
  for (const it of items) {
    let span = 1;
    if (spare > 0 && c + 2 <= cols) {
      span = 2;
      spare -= 1;
    }
    cells.push({ it, r, c, span });
    c += span;
    if (c >= cols) {
      c = 0;
      r += 1;
    }
  }
  return { rows: Math.max(rows, r + (c > 0 ? 1 : 0)), cells };
};

/* ---------- 屋頂 ---------- */

const waterTower = (x, y, s = 1) => {
  const w = 15 * s;
  const h = 15 * s;
  return path(`M${n1(x + 2)} ${n1(y)}v${n1(-5 * s)}M${n1(x + w - 2)} ${n1(y)}v${n1(-5 * s)}M${n1(x + w / 2)} ${n1(y)}v${n1(-5 * s)}`, 'iron-l')
    + path(`M${n1(x)} ${n1(y - 5 * s)}v${n1(-h + 3)}a${n1(w / 2)} ${n1(5 * s)} 0 0 1 ${n1(w)} 0v${n1(h - 3)}z`, 'tank')
    + path(`M${n1(x)} ${n1(y - 5 * s - h * 0.33)}h${n1(w)}M${n1(x)} ${n1(y - 5 * s - h * 0.62)}h${n1(w)}`, 'tank-l');
};

const shed = (x, y, w, h, tint) => {
  const roof = `M${n1(x - 4)} ${n1(y - h + 7)}L${n1(x - 4)} ${n1(y - h + 3)}L${n1(x + w * 0.55)} ${n1(y - h - 7)}L${n1(x + w + 4)} ${n1(y - h + 3)}V${n1(y - h + 7)}z`;
  let ribs = '';
  for (let i = 5; i < w; i += 5) ribs += `M${n1(x + i)} ${n1(y)}v${n1(-h + 7)}`;
  return rect(x, y - h + 6, w, h - 6, 'shed', ` style="--c:var(--t-${tint})"`) + path(ribs, 'rib') + path(roof, 'shed-r', ` style="--c:var(--t-${tint})"`);
};

const antenna = (x, y, h) => path(`M${n1(x)} ${n1(y)}v${n1(-h)}M${n1(x - 6)} ${n1(y - h + 3)}h12M${n1(x - 4)} ${n1(y - h + 7)}h8M${n1(x - 2.5)} ${n1(y - h + 11)}h5`, 'iron-l');
const plants = (x, y, n) => Array.from({ length: n }, (_, i) => rect(x + i * 9, y - 5, 6, 5, 'pot') + path(`M${n1(x + i * 9 + 3)} ${n1(y - 5)}m-4 0a4 5 0 0 1 8 0z`, 'leaf')).join('');
const dish = (x, y, r = 13) => path(`M${n1(x)} ${n1(y)}v${n1(-r)}`, 'iron-t') + path(`M${n1(x - r)} ${n1(y - r - r * 0.9)}A${n1(r * 1.15)} ${n1(r * 1.15)} 0 0 0 ${n1(x + r * 0.9)} ${n1(y - r + r * 0.55)}z`, 'tank') + path(`M${n1(x)} ${n1(y - r - 2)}L${n1(x + r * 0.75)} ${n1(y - r * 2.1)}`, 'iron-l') + `<circle cx="${n1(x + r * 0.78)}" cy="${n1(y - r * 2.15)}" r="2.2" class="bulb"/>`;

const gable = (w, y, style) => {
  if (style === 'curve') return path(`M0 ${n1(y)}v-6q${n1(w * 0.16)} 0 ${n1(w * 0.2)} -8q${n1(w * 0.06)} -12 ${n1(w * 0.3)} -12t${n1(w * 0.3)} 12q${n1(w * 0.04)} 8 ${n1(w * 0.2)} 8v6z`, 'wall') + `<circle cx="${n1(w / 2)}" cy="${n1(y - 13)}" r="4.5" class="trim"/>`;
  if (style === 'step') return path(`M0 ${n1(y)}v-7h${n1(w * 0.18)}v-7h${n1(w * 0.16)}v-7h${n1(w * 0.32)}v7h${n1(w * 0.16)}v7h${n1(w * 0.18)}v7z`, 'wall') + rect(w * 0.4, y - 15, w * 0.2, 7, 'trim');
  if (style === 'tri') return path(`M-2 ${n1(y)}v-5h${n1(w * 0.1)}L${n1(w / 2)} ${n1(y - 20)}L${n1(w * 0.9 + 2)} ${n1(y - 5)}h${n1(w * 0.1)}v5z`, 'wall') + `<circle cx="${n1(w / 2)}" cy="${n1(y - 10)}" r="3.4" class="trim"/>`;
  return rect(-3, y - 6, w + 6, 6, 'trim');
};

/* ---------- 一樓 ---------- */

const shutter = (x, y, w, h) => {
  let l = '';
  for (let i = 4; i < h; i += 4) l += `M${n1(x)} ${n1(y + i)}h${n1(w)}`;
  return rect(x, y, w, h, 'shut') + path(l, 'shut-l');
};

const awning = (x, y, w, tint) => {
  const n = Math.max(3, Math.round(w / 9));
  const s = w / n;
  let a = '';
  let b = '';
  for (let i = 0; i < n; i += 1) {
    const d = `M${n1(x + i * s)} ${n1(y)}h${n1(s)}v9a${n1(s / 2)} 4 0 0 1 ${n1(-s)} 0z`;
    if (i % 2) b += d;
    else a += d;
  }
  return path(a, 'aw', ` style="--c:var(--t-${tint})"`) + path(b, 'aw2');
};

const groundFloor = (w, h, b, rng) => {
  const y = -h;
  const inner = w - 12;
  if (b.closed) return rect(0, y, w, h, 'base') + shutter(6, y + 9, inner, h - 9) + rect(4, y + 5, inner + 4, 4, 'trim');
  const open = rect(6, y + 9, inner, h - 9, 'shop');
  const kind = b.shop ?? rng.pick(['arcade', 'awning', 'half', 'door']);
  const tint = rng.pick(['a', 'b', 'c', 'd']);
  if (kind === 'awning') return rect(0, y, w, h, 'base') + open + rect(6 + inner * 0.62, y + 15, inner * 0.3, h - 15, 'door') + awning(2, y + 5, w - 4, tint);
  if (kind === 'half') return rect(0, y, w, h, 'base') + open + shutter(6, y + 9, inner * 0.46, h - 9) + rect(4, y + 5, inner + 4, 5, 'band', ` style="--c:var(--t-${tint})"`);
  if (kind === 'door') return rect(0, y, w, h, 'base') + rect(8, y + 13, inner * 0.5, h - 21, 'shop') + rect(w - 8 - inner * 0.3, y + 11, inner * 0.3, h - 11, 'door') + rect(4, y + 4, inner + 4, 5, 'band', ` style="--c:var(--t-${tint})"`);
  const cols = w > 90 ? 3 : 2;
  const gap = inner / cols;
  let arches = '';
  for (let i = 0; i < cols; i += 1) arches += `M${n1(6 + i * gap + 2)} 0v${n1(-h + 20)}a${n1(gap / 2 - 2)} ${n1(Math.min(11, gap / 2 - 2))} 0 0 1 ${n1(gap - 4)} 0v${n1(h - 20)}z`;
  return rect(0, y, w, h, 'base') + path(arches, 'shop') + rect(0, y, w, 3.5, 'trim');
};

/* ---------- 一棟樓 ---------- */

const facade = (b, rng) => {
  const n = b.items.length;
  const dense = n > 16;
  const cols = dense ? Math.ceil(Math.sqrt(n * 1.55)) : n <= 2 ? 1 : n <= 6 ? 2 : n <= 9 ? 3 : 4;
  const cw = dense ? 15 : 21;
  const pad = dense ? 9 : 8;
  const { rows, cells } = layoutWindows(b.items, cols);
  const w = Math.max(b.closed ? 50 : 54, cols * cw + pad * 2);
  const base = rng.int(40, 48);
  // 店名長的樓要夠高，招牌才掛得完整
  const room = signLength(b.name) * 12 + 44;
  const target = b.closed ? Math.max(rng.int(78, 92), room) : Math.max(118, Math.min(252, Math.max(b.tall, room)));
  const floor = n ? Math.max(dense ? 20 : 25, Math.min(46, (target - base - 8) / rows)) : 0;
  const body = n ? rows * floor + 8 : target - base;
  const h = base + body;
  const arch = !dense && rng.chance(0.28);
  const style = { arch, sill: !dense && rng.chance(0.6), grille: dense ? 0 : rng.int(0, GRILLE.length - 1) };
  const ww = (span) => span * cw - (dense ? 5 : 7);
  const wh = Math.min(floor - (dense ? 7 : 10), dense ? 13 : 28);
  const x0 = (w - cols * cw) / 2;

  let svg = rect(0, -h, w, h, 'wall');
  const deco = rng.pick(['bands', 'bands', 'tile', 'pilaster']);
  if (deco === 'bands') for (let r = 1; r <= rows; r += 1) svg += rect(0, -h + 4 + r * floor - 1, w, 1.6, 'line');
  if (deco === 'tile') {
    let d = '';
    for (let y = 6; y < body; y += 6) d += `M0 ${n1(-h + y)}h${n1(w)}`;
    svg += path(d, 'tile');
  }
  if (deco === 'pilaster') svg += rect(0, -h, 4, body, 'line') + rect(w - 4, -h, 4, body, 'line');
  svg += rect(w * 0.72, -h, w * 0.28, h, 'dim');

  for (const { it, r, c, span } of cells) {
    const x = x0 + c * cw + (dense ? 2.5 : 3.5);
    const y = -h + 6 + r * floor + (floor - wh) / 2;
    svg += windowAt(it, x, y, ww(span), wh, style, rng);
  }
  if (b.closed) svg += shutter(x0 + 4, -h + 12, w - x0 * 2 - 8, Math.max(8, body - 20));
  if (!dense && !b.closed && floor > 30) {
    for (let i = 0; i < 2; i += 1) {
      if (!rng.chance(0.6)) continue;
      const r = rng.int(0, rows - 1);
      const x = x0 + rng.int(0, cols - 1) * cw + 5;
      const y = -h + 6 + (r + 1) * floor - 6;
      svg += rect(x, y, 11, 7, 'ac') + `<circle cx="${n1(x + 4)}" cy="${n1(y + 3.5)}" r="2.3" class="ac-f"/>`;
    }
  }
  svg += groundFloor(w, base, b, rng);

  let roofTop = h;
  const g = b.roof ?? rng.pick(['flat', 'flat', 'curve', 'step', 'tri', 'shed', 'shed']);
  if (g === 'shed') {
    const sw = w * (0.55 + rng.next() * 0.25);
    const sh = rng.int(20, 30);
    svg += gable(w, -h, 'flat') + shed(rng.chance(0.5) ? 4 : w - sw - 4, -h - 5, sw, sh, rng.pick(['a', 'b', 'c', 'd']));
    roofTop += sh + 10;
  } else if (g === 'dish') {
    svg += gable(w, -h, 'flat') + dish(w * 0.45, -h - 5, 14);
    roofTop += 34;
  } else if (g === 'mast') {
    svg += gable(w, -h, 'flat') + path(`M${n1(w / 2 - 9)} ${n1(-h - 5)}L${n1(w / 2)} ${n1(-h - 52)}L${n1(w / 2 + 9)} ${n1(-h - 5)}M${n1(w / 2 - 6)} ${n1(-h - 20)}h12M${n1(w / 2 - 4)} ${n1(-h - 32)}h8M${n1(w / 2 - 6)} ${n1(-h - 20)}l10 -12M${n1(w / 2 + 6)} ${n1(-h - 20)}l-10 -12`, 'iron-t') + `<circle cx="${n1(w / 2)}" cy="${n1(-h - 53)}" r="3" class="beacon"/>`;
    roofTop += 54;
  } else if (g === 'tanks') {
    svg += gable(w, -h, 'flat');
    for (let i = 0; i < 4; i += 1) svg += waterTower(10 + i * ((w - 34) / 3), -h - 5, 1);
    roofTop += 22;
  } else {
    svg += gable(w, -h, g);
    roofTop += g === 'flat' ? 5 : 20;
    if (g === 'flat') {
      if (rng.chance(0.75)) svg += waterTower(rng.chance(0.5) ? 6 : w - 24, -h - 5, 1);
      if (rng.chance(0.45)) svg += antenna(w / 2 + rng.int(-4, 8), -h - 5, rng.int(18, 30));
      else if (rng.chance(0.5)) svg += plants(w / 2 - 6, -h - 5, 2);
    }
  }
  return { svg, w, h, roofTop };
};

/* ---------- 街上的東西 ---------- */

const scooter = (x, c) => `<g transform="translate(${n1(x)} ${GROUND})" style="--c:var(--t-${c})">`
  + '<circle cx="4.5" cy="-4" r="4" class="tyre"/><circle cx="23" cy="-4" r="4" class="tyre"/><circle cx="4.5" cy="-4" r="1.4" class="hub"/><circle cx="23" cy="-4" r="1.4" class="hub"/>'
  + '<path d="M1 -8q1 -6 7 -6h5v5h4l3 -12h-3v-2h5l1 3l2 10q2 1 2 4h-4q-1 -4 -5 -3l-3 4h-7q0 -5 -5 -5t-5 4z" class="scoot"/><path d="M4 -15h9v2h-9z" class="seat"/></g>';

const tree = (x, s, rng) => {
  const r = 15 * s;
  const lean = rng.int(-2, 2);
  return path(`M${n1(x)} ${GROUND}q${lean} ${n1(-16 * s)} ${n1(lean / 2)} ${n1(-30 * s)}`, 'trunk')
    + `<g class="crown"><circle cx="${n1(x)}" cy="${n1(GROUND - 40 * s)}" r="${n1(r)}"/><circle cx="${n1(x - r * 0.8)}" cy="${n1(GROUND - 32 * s)}" r="${n1(r * 0.72)}"/><circle cx="${n1(x + r * 0.85)}" cy="${n1(GROUND - 33 * s)}" r="${n1(r * 0.7)}"/></g>`;
};

const pole = (x, h) => path(`M${n1(x)} ${GROUND}V${n1(GROUND - h)}M${n1(x - 11)} ${n1(GROUND - h + 8)}h22M${n1(x - 8)} ${n1(GROUND - h + 16)}h16`, 'pole') + rect(x + 2, GROUND - h + 24, 8, 13, 'box', ' rx="2"');
const wires = (x1, x2, h) => [8, 16].map((o, i) => `M${n1(x1)} ${n1(GROUND - h + o)}Q${n1((x1 + x2) / 2)} ${n1(GROUND - h + o + 18 + i * 5)} ${n1(x2)} ${n1(GROUND - h + o)}`).join('');

const farRow = (W, rng, lo, hi, cls, step) => {
  let d = `M-400 ${GROUND}`;
  let x = -400;
  while (x < W + 400) {
    const w = rng.int(step, step * 2.2);
    const h = rng.int(lo, hi);
    d += `V${GROUND - h}`;
    if (rng.chance(0.2)) d += `h${n1(w * 0.4)}v-12h${n1(w * 0.2)}v12h${n1(w * 0.4)}`;
    else d += `h${w}`;
    x += w;
  }
  return path(`${d}V${GROUND}z`, cls);
};

const hills = (W, rng) => {
  let d = `M-400 ${GROUND}V${GROUND - 120}`;
  let x = -400;
  while (x < W + 400) {
    const w = rng.int(190, 330);
    const h = rng.int(40, 110);
    d += `q${n1(w / 2)} ${-h} ${w} ${rng.int(-10, 10)}`;
    x += w;
  }
  return path(`${d}V${GROUND}z`, 'hill');
};

const zebra = (x) => Array.from({ length: 6 }, (_, i) => `M${n1(x + i * 13)} ${GROUND + 11}h7l-3 ${ROAD - 18}h-7z`).join('');
const dashes = (W) => {
  let d = '';
  for (let x = -380; x < W + 380; x += 74) d += `M${x} ${GROUND + ROAD - 5}h34v2.4h-34z`;
  return d;
};

/* ---------- 節日 ---------- */

const lunar = (iso) => {
  const parts = new Intl.DateTimeFormat('en-u-ca-chinese', { timeZone: 'UTC', month: 'numeric', day: 'numeric' }).formatToParts(new Date(`${iso}T04:00:00Z`));
  const get = (t) => parts.find((p) => p.type === t)?.value ?? '';
  return `${get('month')}/${get('day')}`;
};
const nextDay = (iso) => new Date(Date.parse(`${iso}T00:00:00Z`) + 864e5).toISOString().slice(0, 10);

export const festivalOf = (iso) => {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(iso ?? '')) return null;
  const solar = iso.slice(5);
  const moon = lunar(iso);
  if (/^1\/[1-5]$/.test(moon) || lunar(nextDay(iso)) === '1/1') return 'spring';
  if (moon === '1/15') return 'lantern';
  if (moon === '8/15') return 'moon';
  if (solar === '12-31' || solar === '01-01') return 'newyear';
  if (solar === '12-24' || solar === '12-25') return 'xmas';
  return null;
};

// 遠景的 101
const tower = (x) => {
  let d = `M${x - 27} ${GROUND}L${x - 18} ${GROUND - 100}H${x + 18}L${x + 27} ${GROUND}z`;
  for (let i = 0; i < 8; i += 1) {
    const y = GROUND - 100 - i * 21;
    d += `M${x - 14.5} ${y}L${x - 19} ${y - 20}H${x + 19}L${x + 14.5} ${y}z`;
  }
  const t = GROUND - 100 - 168;
  return `${d}M${x - 10} ${t}v-12h20v12zM${x - 5.5} ${t - 12}v-11h11v11zM${x - 1.6} ${t - 22}l1.1 -34h1l1.1 34z`;
};

const burst = (x, y, r, tone, delay) => {
  let rays = '';
  let tips = '';
  const n = 14;
  for (let i = 0; i < n; i += 1) {
    const a = (i / n) * Math.PI * 2;
    const [c, v] = [Math.cos(a), Math.sin(a)];
    const k = i % 2 ? 0.72 : 1;
    rays += `M${n1(c * r * 0.34)} ${n1(v * r * 0.34)}L${n1(c * r * 0.82 * k)} ${n1(v * r * 0.82 * k)}`;
    tips += `<circle cx="${n1(c * r * k)}" cy="${n1(v * r * k)}" r="${n1(1.6 + r * 0.012)}"/>`;
  }
  return `<g transform="translate(${n1(x)} ${n1(y)})"><g class="boom" style="--c:${tone};--d:${delay}s"><path d="${rays}"/>${tips}</g></g>`;
};

const FIRE = ['#ffcf5c', '#ff8a6b', '#8fe3c0', '#ffe9a8', '#f3a6c8'];
const fireworks = (x, rng) => `<g class="night-only">${[[0, 4, 46], [-74, 46, 34], [82, 38, 38], [-36, -34, 28], [48, -42, 30]].map(([dx, y, r], i) => burst(x + dx + rng.int(-8, 8), y + rng.int(-6, 6), r, FIRE[(i + rng.int(0, 1)) % FIRE.length], 0.5 + i * 0.28)).join('')}</g>`;

const garland = (W, rng) => {
  let out = '';
  for (let x = -40; x < W; x += 210) {
    const dip = rng.int(20, 30);
    out += `<path class="string" d="M${x} 122Q${x + 105} ${122 + dip * 2} ${x + 210} 122"/>`;
    for (let i = 1; i < 6; i += 1) {
      const t = i / 6;
      const px = x + 210 * t;
      const py = 122 + dip * 4 * t * (1 - t);
      out += `<g transform="translate(${n1(px)} ${n1(py)})"><ellipse class="lamp-r" cy="8" rx="7" ry="6.400"/><path class="lamp-t" d="M-3 1.500h6M-3 14.500h6M0 15v5"/></g>`;
    }
  }
  return out;
};

const skyLanterns = (W, rng) => Array.from({ length: 13 }, () => {
  const k = 0.6 + rng.next() * 0.8;
  return `<g transform="translate(${rng.int(40, W - 40)} ${rng.int(-60, 120)}) scale(${n1(k)})"><path class="sl-b" d="M-9 -12q9 -7 18 0l-3 22h-12z"/><path class="sl-f" d="M-4 7h8v3h-8z"/></g>`;
}).join('');

const bulbs = (houses, shift) => houses.map((b) => {
  let d = '';
  const n = Math.floor(b.w / 9);
  for (let i = 0; i <= n; i += 1) d += `<circle class="xm${i % 3}" cx="${n1(b.x + shift + (b.w * i) / n)}" cy="${n1(b.roof + 4 + (i % 2) * 2.5)}" r="1.9"/>`;
  return d;
}).join('');

/* ---------- 對外 ---------- */

// 第一屏的天空：晚上是星星、白天是雲。用百分比定位，什麼螢幕都鋪得滿
export const drawAir = (seed) => {
  const rng = makeRng(`${seed}/air`);
  const stars = Array.from({ length: 46 }, () => `<circle class="star" cx="${n1(rng.next() * 100)}%" cy="${n1(rng.next() ** 1.3 * 78)}%" r="${rng.chance(0.18) ? 1.5 : 0.9}" opacity="${n1(0.2 + rng.next() * 0.5)}"/>`).join('');
  const puff = (w) => {
    const h = w * 0.2;
    return `<path class="cloud" d="M0 0a${n1(h * 0.8)} ${n1(h * 0.8)} 0 0 1 ${n1(w * 0.12)} ${n1(-h * 1.3)}a${n1(h * 1.25)} ${n1(h * 1.25)} 0 0 1 ${n1(w * 0.42)} ${n1(-h * 0.35)}a${n1(h * 0.95)} ${n1(h * 0.95)} 0 0 1 ${n1(w * 0.3)} ${n1(h * 0.5)}a${n1(h * 0.6)} ${n1(h * 0.6)} 0 0 1 ${n1(w * 0.16)} ${n1(h * 1.15)}z"/>`;
  };
  const clouds = [[64 + rng.int(0, 10), 9.5, 140], [rng.int(24, 48), 64 + rng.int(0, 7), 210], [78 + rng.int(0, 8), 60 + rng.int(0, 5), 130]]
    .map(([x, y, w]) => `<svg x="${x}%" y="${y}%" overflow="visible"><g>${puff(w)}</g></svg>`).join('');
  return `<svg class="air" aria-hidden="true"><g class="stars-far">${stars}</g><g class="clouds">${clouds}</g></svg>`;
};

// 段落之間的電線，停幾隻鳥；隻數和位置每天、每段都不同
const sag = (x, top, dip) => top + dip * (1 - ((x - 590) / 590) ** 2);
const bird = (x, y, flip, small) => `<g transform="translate(${n1(x)} ${n1(y)}) scale(${(flip ? -1 : 1) * small} ${small})"><path class="bd" d="M-9 -3c0 -7 6 -11 12 -11c1 -4 8 -5 9 0l4 1.500l-4 1.500c0 6 -4 10 -10 10l-4 .5l-10 4z"/><circle class="be" cx="8.500" cy="-14.500" r="1"/></g>`;
export const drawWire = (seed) => {
  const rng = makeRng(`${seed}/wire`);
  const dips = [rng.int(20, 30), rng.int(12, 20)];
  const lines = dips.map((d, i) => `M0 ${18 + i * 11}Q590 ${18 + i * 11 + d * 2} 1180 ${18 + i * 11}`).join('');
  const count = rng.pick([0, 1, 2, 2, 3, 4]);
  let x = rng.int(140, 980);
  let birds = '';
  for (let i = 0; i < count; i += 1) {
    birds += bird(x, sag(x, 18, dips[0]), rng.chance(0.5), 0.9 + rng.next() * 0.25);
    x += rng.int(24, 46);
  }
  return `<svg class="wire-sep" viewBox="0 0 1180 74" preserveAspectRatio="xMidYMid slice" aria-hidden="true"><path class="wl" d="${lines}"/>${birds}</svg>`;
};

// 地下剖面：路基、管線、人孔，還有一樣每天不同的埋藏物
const BURIED = [
  // 骨頭
  '<path class="b1" d="M-20 -3a6 6 0 1 1 -6 -7a6 6 0 1 1 9 4h34a6 6 0 1 1 9 -4a6 6 0 1 1 -6 7a6 6 0 1 1 6 7a6 6 0 1 1 -9 -4h-34a6 6 0 1 1 -9 4a6 6 0 1 1 6 -7z"/>',
  // 菊石
  '<circle class="b1" r="18"/><path class="b2" d="M0 0a4 4 0 0 1 8 0a8 8 0 0 1 -16 0a12 12 0 0 1 24 0M-18 0h6M-13 -13l5 5M0 -18v6M13 -13l-4 4M-12 13l4 -4M0 18v-6"/>',
  // 磁碟片
  '<path class="b1" d="M-17 -17h29l5 5v29h-34z"/><path class="b3" d="M-9 -17h17v11h-17zM-11 3h22v14h-22z"/><path class="b1" d="M2 -15h4v7h-4z"/>',
  // 老電腦
  '<path class="b1" d="M-17 -20h34v34h-34zM-13 14h26v5h-26z"/><path class="b3" d="M-12 -15h24v18h-24z"/><path class="b2" d="M4 9h8"/>',
  // 陶罐
  '<path class="b1" d="M-8 -20h16v5q12 6 10 18q-2 14 -12 17h-12q-10 -3 -12 -17q-2 -12 10 -18z"/><path class="b2" d="M-17 -1l6 5l6 -5l6 5l6 -5l6 5l5 -5"/>',
  // 睡著的老鼠
  '<path class="b1" d="M-20 8q0 -18 20 -18q18 0 20 14q0 6 -6 6h-30q-4 0 -4 -2z"/><circle class="b1" cx="12" cy="-8" r="6"/><path class="b2" d="M15 2q2 2 5 0M-20 8q-12 2 -10 -8"/>',
  // 遊戲手把
  '<path class="b1" d="M-18 -9h36q8 2 8 14q0 8 -7 8q-5 0 -8 -8h-22q-3 8 -8 8q-7 0 -7 -8q0 -12 8 -14z"/><path class="b2" d="M-12 -4v8M-16 0h8M10 -2h.1M15 2h.1"/>',
];

export const drawDig = (seed) => {
  const rng = makeRng(`${seed}/dig`);
  const W = 1200;
  const stones = (y, h, n, cls) => Array.from({ length: n }, () => `<ellipse class="${cls}" cx="${rng.int(-300, W + 300)}" cy="${n1(y + rng.next() * h)}" rx="${n1(1.5 + rng.next() * 3.5)}" ry="${n1(1.2 + rng.next() * 2)}"/>`).join('');
  // 手機只看得到中間四百多單位，所以好玩的東西都擺在中段
  const right = rng.chance(0.5);
  const shaft = right ? rng.int(660, 780) : rng.int(420, 540);
  const valve = right ? rng.int(430, 490) : rng.int(710, 770);
  let joints = '';
  for (let x = -260; x < W + 300; x += 150) joints += `M${x} 69v18`;
  let rungs = '';
  for (let y = 12; y < 100; y += 11) rungs += `M${shaft - 9} ${y}h18`;
  const spot = right ? rng.int(520, 600) : rng.int(600, 680);
  return `<svg class="dig" viewBox="0 0 ${W} 150" preserveAspectRatio="xMidYMin slice" aria-hidden="true">`
    + rect(-400, 0, W + 800, 16, 'd-bed') + stones(1, 13, 130, 'd-stone')
    + stones(28, 110, 46, 'd-peb')
    + path(`M-400 78H${W + 400}`, 'd-pipe') + path(joints, 'd-joint')
    + path(`M${valve} 78V58`, 'd-stem') + `<circle class="d-wheel" cx="${valve}" cy="52" r="10"/><path class="d-wheel" d="M${valve - 10} 52h20M${valve} 42v20"/>`
    + rect(shaft - 21, 0, 42, 116, 'd-shaft') + path(`M${shaft - 9} 0v104M${shaft + 9} 0v104`, 'd-rail') + path(rungs, 'd-rail') + rect(shaft - 24, 0, 48, 5, 'd-lid')
    + `<g class="d-find" transform="translate(${spot} 118) rotate(${rng.int(-24, 24)})">${rng.pick(BURIED)}</g></svg>`;
};

export const drawStreet = (buildings, { seed, minWidth = 1180, links = true }) => {
  const rng = makeRng(seed);
  const fest = festivalOf(seed);
  const placed = [];
  let x = 34;
  for (const b of buildings) {
    const own = makeRng(`${seed}/${b.id}/${b.name}`);
    const f = facade(b, own);
    const top = GROUND - f.roofTop;
    const signMax = Math.min(f.h - 26, 214);
    // 招牌掛在兩棟中間，兩邊各壓住一點牆，街才會密
    const signTop = Math.max(TOP, GROUND - f.h + 4 - (b.closed ? 0 : own.int(0, 14)));
    const sg = sign(b, x + f.w - 5, signTop, signMax);
    placed.push({ ...b, x, w: f.w, top, h: f.h, roof: GROUND - f.h, full: f.w + sg.w - 5, svg: f.svg, sign: sg.svg });
    x += f.w + sg.w - 11 + (own.chance(0.35) ? own.int(3, 10) : 0);
    if (own.chance(0.18)) {
      placed.push({ gap: 'tree', x: x + 15, s: 0.9 + own.next() * 0.4, rng: own });
      x += 27;
    }
  }
  const W = Math.max(minWidth, Math.ceil(x + 26));
  const H = GROUND + ROAD;
  const shift = (W - (x + 26)) / 2;

  const houses = placed.filter((p) => !p.gap).map((p) => ({ ...p, cool: !p.closed && rng.chance(0.28) }));
  const trees = placed.filter((p) => p.gap).map((t) => tree(t.x, t.s, t.rng)).join('');
  const poles = [];
  for (let px = -60; px < W + 300; px += 236) poles.push(px + rng.int(-16, 16));
  const poleH = 168;
  const scoots = houses.filter((_, i) => i % 2 === 0).map((p) => {
    const c = rng.int(1, 3);
    return Array.from({ length: c }, (_, i) => scooter(p.x + 4 + i * 19, rng.pick(['a', 'b', 'c', 'd']))).join('');
  }).join('');

  // 101 不是天天看得到；跨年一定在，煙火從它後面放
  const far = makeRng(`${seed}/far`);
  const low = houses.filter((b) => b.x > W * 0.22 && b.x < W * 0.66).sort((a, b) => b.top - a.top)[far.int(0, 1)];
  const tx = Math.round(low ? low.x + shift + low.w / 2 : W * 0.45);
  const show101 = fest === 'newyear' || far.chance(0.4);
  const svg = `<g class="far">${hills(W, rng)}${fest === 'newyear' ? fireworks(tx, far) : ''}${fest === 'lantern' ? skyLanterns(W, far) : ''}${show101 ? path(tower(tx), 'far3') : ''}${farRow(W, rng, 70, 190, 'far1', 46)}${farRow(W, rng, 40, 130, 'far2', 34)}</g>`
    + `<g transform="translate(${n1(shift)} 0)">`
    + `<g class="wires">${path(poles.slice(1).map((p, i) => wires(poles[i], p, poleH)).join(''), 'wire')}${poles.map((p) => pole(p, poleH)).join('')}</g>`
    + trees
    + houses.map((b) => `<a class="b${b.closed ? ' shut-b' : ''}${b.cool ? ' cool' : ''}" href="#${esc(b.id)}" data-b="${esc(b.id)}" data-x="${Math.round(b.x + shift + b.w / 2)}" data-roof="${Math.round(b.roof)}" aria-label="${esc(b.title)}" style="--wall:var(--f-${b.paint})"><g transform="translate(${n1(b.x)} ${GROUND})"><rect x="-3" y="${n1(-b.h - 24)}" width="${n1(b.full + 6)}" height="${n1(b.h + 24)}" class="hit"/>${b.svg}</g></a>`).join('')
    + (fest === 'spring' ? garland(W, far) : '')
    + houses.map((b) => `<a class="sl" href="#${esc(b.id)}" data-b="${esc(b.id)}" tabindex="-1" aria-hidden="true">${b.sign}</a>`).join('')
    + scoots
    + '</g>'
    + (fest === 'xmas' ? bulbs(houses, shift) : '')
    + rect(-400, GROUND, W + 800, 5, 'kerb')
    + rect(-400, GROUND + 5, W + 800, ROAD + 260, 'road')
    + path(zebra(W * (0.18 + rng.next() * 0.6)), 'mark')
    + path(dashes(W), 'mark');

  return { W, H, svg: links ? svg : svg.replace(/<a class="(b|sl)[^"]*"[^>]*?(style="[^"]*")?>/g, (m, c, style) => `<g class="${c}" ${style ?? ''}>`).replace(/<\/a>/g, '</g>') };
};
