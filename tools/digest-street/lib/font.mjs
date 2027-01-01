// 從整套 TrueType 字型挑出當天用到的字，組成 WOFF2。
// 只支援 assets/ 裡那一份（無複合字符、cmap format 4），不是通用子集器。
import { brotliCompressSync, constants } from 'node:zlib';

const KNOWN = { cmap: 0, head: 1, hhea: 2, hmtx: 3, maxp: 4, name: 5, 'OS/2': 6, post: 7, glyf: 10, loca: 11 };

const readTables = (buf) => {
  const count = buf.readUInt16BE(4);
  const tables = {};
  for (let i = 0; i < count; i += 1) {
    const p = 12 + i * 16;
    const offset = buf.readUInt32BE(p + 8);
    tables[buf.toString('latin1', p, p + 4).trim()] = buf.subarray(offset, offset + buf.readUInt32BE(p + 12));
  }
  return tables;
};

const readCmap = (cmap) => {
  const count = cmap.readUInt16BE(2);
  let sub = null;
  for (let i = 0; i < count; i += 1) {
    const at = cmap.readUInt32BE(4 + i * 8 + 4);
    if (cmap.readUInt16BE(at) === 4) sub = cmap.subarray(at);
  }
  const segs = sub.readUInt16BE(6) / 2;
  const end = 14;
  const start = end + segs * 2 + 2;
  const delta = start + segs * 2;
  const range = delta + segs * 2;
  return (code) => {
    for (let i = 0; i < segs; i += 1) {
      if (code > sub.readUInt16BE(end + i * 2)) continue;
      const s = sub.readUInt16BE(start + i * 2);
      if (code < s) return 0;
      const ro = sub.readUInt16BE(range + i * 2);
      const d = sub.readUInt16BE(delta + i * 2);
      if (!ro) return (code + d) & 0xffff;
      const gid = sub.readUInt16BE(range + i * 2 + ro + (code - s) * 2);
      return gid ? (gid + d) & 0xffff : 0;
    }
    return 0;
  };
};

const buildCmap = (codes) => {
  const segs = [];
  codes.forEach((c, i) => {
    const last = segs[segs.length - 1];
    if (last && c === last.end + 1) last.end = c;
    else segs.push({ start: c, end: c, delta: (i + 1 - c) & 0xffff });
  });
  segs.push({ start: 0xffff, end: 0xffff, delta: 1 });
  const n = segs.length;
  const len = 16 + n * 8;
  const b = Buffer.alloc(12 + len);
  b.writeUInt16BE(1, 2);
  b.writeUInt16BE(3, 4);
  b.writeUInt16BE(1, 6);
  b.writeUInt32BE(12, 8);
  const t = b.subarray(12);
  const pow = 2 ** Math.floor(Math.log2(n));
  [4, len, 0, n * 2, pow * 2, Math.log2(pow), (n - pow) * 2].forEach((v, i) => t.writeUInt16BE(v, i * 2));
  segs.forEach((s, i) => {
    t.writeUInt16BE(s.end, 14 + i * 2);
    t.writeUInt16BE(s.start, 16 + n * 2 + i * 2);
    t.writeUInt16BE(s.delta, 16 + n * 4 + i * 2);
  });
  return b;
};

const base128 = (v) => {
  const out = [v & 0x7f];
  for (let x = Math.floor(v / 128); x > 0; x = Math.floor(x / 128)) out.unshift((x & 0x7f) | 0x80);
  return Buffer.from(out);
};

const toWoff2 = (tables) => {
  const order = Object.keys(tables).sort((a, b) => KNOWN[a] - KNOWN[b]);
  const dir = [];
  for (const tag of order) {
    // glyf／loca 的變換版本 3 代表「沒有變換」，解碼端就直接照抄
    const version = tag === 'glyf' || tag === 'loca' ? 3 : 0;
    dir.push(Buffer.from([KNOWN[tag] | (version << 6)]), base128(tables[tag].length));
  }
  const directory = Buffer.concat(dir);
  const body = brotliCompressSync(Buffer.concat(order.map((t) => tables[t])), {
    params: { [constants.BROTLI_PARAM_MODE]: constants.BROTLI_MODE_FONT, [constants.BROTLI_PARAM_QUALITY]: 11 },
  });
  const size = 48 + directory.length + body.length;
  const total = Math.ceil(size / 4) * 4;
  const head = Buffer.alloc(48);
  head.write('wOF2', 0, 'latin1');
  head.writeUInt32BE(0x00010000, 4);
  head.writeUInt32BE(total, 8);
  head.writeUInt16BE(order.length, 12);
  head.writeUInt32BE(order.reduce((s, t) => s + Math.ceil(tables[t].length / 4) * 4, 12 + order.length * 16), 16);
  head.writeUInt32BE(body.length, 20);
  head.writeUInt16BE(1, 24);
  return Buffer.concat([head, directory, body, Buffer.alloc(total - size)]);
};

export const subsetFont = (ttf, chars) => {
  const t = readTables(ttf);
  const lookup = readCmap(t.cmap);
  const longLoca = t.head.readInt16BE(50) === 1;
  const locaAt = (g) => (longLoca ? t.loca.readUInt32BE(g * 4) : t.loca.readUInt16BE(g * 2) * 2);
  const metrics = t.hhea.readUInt16BE(34);
  const hmtxAt = (g) => {
    const m = Math.min(g, metrics - 1);
    const out = Buffer.alloc(4);
    out.writeUInt16BE(t.hmtx.readUInt16BE(m * 4), 0);
    out.writeInt16BE(g < metrics ? t.hmtx.readInt16BE(g * 4 + 2) : t.hmtx.readInt16BE(metrics * 4 + (g - metrics) * 2), 2);
    return out;
  };

  const codes = [...new Set([...chars].map((c) => c.codePointAt(0)))].filter((c) => c < 0xffff && lookup(c) > 0).sort((a, b) => a - b);
  const gids = [0, ...codes.map(lookup)];

  const glyphs = [];
  const loca = Buffer.alloc((gids.length + 1) * 4);
  let at = 0;
  gids.forEach((g, i) => {
    loca.writeUInt32BE(at, i * 4);
    const data = t.glyf.subarray(locaAt(g), locaAt(g + 1));
    const pad = (4 - (data.length % 4)) % 4;
    glyphs.push(data, Buffer.alloc(pad));
    at += data.length + pad;
  });
  loca.writeUInt32BE(at, gids.length * 4);

  const head = Buffer.from(t.head);
  head.writeUInt32BE(0, 8);
  head.writeInt16BE(1, 50);
  const hhea = Buffer.from(t.hhea);
  hhea.writeUInt16BE(gids.length, 34);
  const maxp = Buffer.from(t.maxp);
  maxp.writeUInt16BE(gids.length, 4);
  const post = Buffer.alloc(32);
  post.writeUInt32BE(0x00030000, 0);
  const os2 = Buffer.from(t['OS/2']);
  os2.writeUInt16BE(codes[0] ?? 0, 64);
  os2.writeUInt16BE(codes[codes.length - 1] ?? 0, 66);

  return {
    woff2: toWoff2({ cmap: buildCmap(codes), head, hhea, hmtx: Buffer.concat(gids.map(hmtxAt)), maxp, name: t.name, 'OS/2': os2, post, glyf: Buffer.concat(glyphs), loca }),
    kept: codes.length,
  };
};
