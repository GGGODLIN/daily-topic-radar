(() => {
  const root = document.documentElement;
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => [...r.querySelectorAll(s)];
  const clamp = (v, lo = 0, hi = 1) => Math.min(hi, Math.max(lo, v));
  const lerp = (a, b, t) => a + (b - a) * t;
  const calm = matchMedia('(prefers-reduced-motion: reduce)');
  const make = (tag, attrs = {}, html = '') => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
    n.innerHTML = html;
    return n;
  };
  const store = {
    get: (k) => { try { return localStorage.getItem(k); } catch (e) { return null; } },
    set: (k, v) => { try { localStorage.setItem(k, v); } catch (e) {} },
    drop: (k) => { try { localStorage.removeItem(k); } catch (e) {} },
  };
  const date = root.dataset.date ?? '';
  const jump = (el) => el?.scrollIntoView({ behavior: calm.matches ? 'auto' : 'smooth', block: 'start' });

  // 網站外加的導覽列若是浮在上面（不佔位），就把天空往下讓
  const bar = document.body.firstElementChild;
  if (bar && !bar.contains($('.jie')) && /fixed|absolute/.test(getComputedStyle(bar).position)) document.body.style.paddingTop = `${bar.offsetHeight}px`;

  /* ---------- 日夜 ---------- */

  const flip = () => {
    const next = root.getAttribute('data-mode') === 'light' ? 'dark' : 'light';
    root.setAttribute('data-mode', next);
    store.set('social-info-theme', next);
  };
  const moon = $('.moon');
  const moonButton = () => {
    const b = make('button', { type: 'button', 'aria-label': '切換深色／淺色', title: '切換深色／淺色' });
    b.append($('svg', moon).cloneNode(true));
    b.addEventListener('click', flip);
    return b;
  };
  moon.replaceChildren(moonButton());

  /* ---------- 燈：讀過熄掉，按窗戶就留著 ---------- */

  const KEY = `jie:${date}`;
  const saved = (() => { try { return JSON.parse(store.get(KEY) ?? '{}'); } catch (e) { return {}; } })();
  const off = new Set(saved.off ?? []);
  const kept = new Set(saved.kept ?? []);
  const items = $$('main .it');
  const panes = new Map($$('.street .w').map((w) => [w.dataset.w, w]));
  const lines = new Map();
  for (const a of $$('.say a.s')) if (a.dataset.to) lines.set(a.dataset.to, [...(lines.get(a.dataset.to) ?? []), a]);

  const paint = (id) => {
    for (const n of [document.getElementById(id), panes.get(id), ...(lines.get(id) ?? [])]) {
      n?.classList.toggle('off', off.has(id) && !kept.has(id));
      n?.classList.toggle('kept', kept.has(id));
    }
    $(`[id="${CSS.escape(id)}"] > .win`)?.setAttribute('aria-pressed', String(kept.has(id)));
  };
  let saving = 0;
  const flush = () => {
    if (!saving) return;
    clearTimeout(saving);
    saving = 0;
    store.set(KEY, JSON.stringify({ off: [...off], kept: [...kept] }));
  };
  const save = () => { saving ||= setTimeout(flush, 300); };
  addEventListener('pagehide', flush);
  const worth = items.filter((it) => !it.classList.contains('v0')).map((it) => it.id);
  const tally = () => root.classList.toggle('all-read', worth.length > 0 && worth.every((id) => off.has(id) || kept.has(id)));
  const markRead = (id) => {
    if (off.has(id)) return;
    store.set('jie-hint', '1');
    off.add(id);
    paint(id);
    tally();
    save();
  };

  // 只留最近 45 天的紀錄，免得愈積愈多
  if (date) {
    const limit = new Date(Date.parse(date) - 45 * 864e5).toISOString().slice(0, 10);
    try {
      for (const k of Object.keys(localStorage)) if (/^jie:\d{4}/.test(k) && k.slice(4) < limit) store.drop(k);
    } catch (e) {}
  }

  for (const it of items) {
    const win = $(':scope > .win', it);
    if (win) {
      const name = ($(':scope > .lead', it) ?? it).textContent.trim().slice(0, 40);
      const b = make('button', { type: 'button', class: 'win', 'aria-pressed': 'false', title: '留燈' });
      b.setAttribute('aria-label', `留燈：${name}`);
      b.addEventListener('click', () => {
        if (kept.delete(it.id)) off.add(it.id);
        else kept.add(it.id);
        paint(it.id);
        save();
      });
      win.replaceWith(b);
    }
    if (off.has(it.id) || kept.has(it.id)) paint(it.id);
  }
  tally();

  const since = new Map();
  const watch = new IntersectionObserver((entries) => {
    for (const e of entries) {
      const { id } = e.target;
      if (e.isIntersecting) {
        since.set(id, e.time);
        continue;
      }
      const from = since.get(id);
      since.delete(id);
      // 從上緣離開、而且真的停留過，才算讀過；跳轉時一閃而過的不算
      const gone = e.boundingClientRect.bottom <= (e.rootBounds?.top ?? 0) + 1;
      const folded = root.classList.contains('skim') && !e.target.classList.contains('open') && e.target.querySelector('.lead');
      if (from !== undefined && gone && !folded && e.time - from > 900) markRead(id);
    }
  }, { rootMargin: '-12% 0px -18% 0px' });
  items.forEach((it) => watch.observe(it));

  /* ---------- 略讀：只留標題 ---------- */

  const foldable = items.filter((it) => $(':scope > .rest', it));
  // 支援的瀏覽器收起來也搜得到；不支援的就單純藏起來
  const FOLD = 'onbeforematch' in HTMLElement.prototype ? 'until-found' : '';
  const setOpen = (it, open) => {
    it.classList.toggle('open', open);
    const rest = $(':scope > .rest', it);
    const lead = $(':scope > .lead', it);
    if (root.classList.contains('skim')) {
      if (open) rest.removeAttribute('hidden');
      else rest.setAttribute('hidden', FOLD);
      lead.setAttribute('role', 'button');
      lead.setAttribute('tabindex', '0');
      lead.setAttribute('aria-expanded', String(open));
    } else {
      rest.removeAttribute('hidden');
      for (const a of ['role', 'tabindex', 'aria-expanded']) lead.removeAttribute(a);
    }
  };
  const setSkim = (on) => {
    const anchor = items.find((it) => it.getBoundingClientRect().bottom > innerHeight * 0.2);
    const before = anchor?.getBoundingClientRect().top ?? 0;
    root.classList.toggle('skim', on);
    store.set('jie-skim', on ? '1' : '0');
    foldable.forEach((it) => setOpen(it, false));
    if (anchor && scrollY > innerHeight * 0.5) scrollBy({ top: anchor.getBoundingClientRect().top - before, behavior: 'instant' });
  };
  for (const it of foldable) {
    const lead = $(':scope > .lead', it);
    const toggle = () => {
      if (!root.classList.contains('skim')) return;
      const open = !it.classList.contains('open');
      setOpen(it, open);
      if (open) markRead(it.id);
    };
    lead.addEventListener('click', toggle);
    lead.addEventListener('keydown', (e) => {
      if (e.key !== 'Enter' && e.key !== ' ') return;
      e.preventDefault();
      toggle();
    });
    $(':scope > .rest', it).addEventListener('beforematch', () => setOpen(it, true));
  }
  if (root.classList.contains('skim')) foldable.forEach((it) => setOpen(it, false));

  const reveal = () => {
    const it = location.hash.length > 1 ? document.getElementById(decodeURIComponent(location.hash.slice(1))) : null;
    if (it && foldable.includes(it)) setOpen(it, true);
  };
  addEventListener('hashchange', reveal);
  reveal();

  /* ---------- 街：首屏是整條街，往下捲就退成腳邊的小鎮 ---------- */

  const street = $('.street');
  const sections = $$('main > .sec');
  let setCurrent = () => {};
  if (street) {
    const town = $('.town', street);
    const svg = $('svg', town);
    const W = Number(svg.getAttribute('width'));
    const H = Number(svg.getAttribute('height'));
    const say = $('.say');
    const end = $('.end');
    const under = $('.under');
    const houses = new Map($$('.b', svg).map((b) => [b.dataset.b, b]));
    const signs = new Map($$('.sl', svg).map((b) => [b.dataset.b, b]));

    const cap = make('div', { class: 'cap', 'aria-hidden': 'true' });
    const cat = make('div', { class: 'cat', 'aria-hidden': 'true' }, '<svg viewBox="0 0 34 30" width="34" height="30"><g class="up"><path class="c-tail" d="M25 27c6 0 7-5 6-9s-4-4-4-1"/><path class="c-body" d="M6 29c-1-8 2-12 6-13l10 1c4 2 5 7 4 12z"/><path class="c-head" d="M4 5l4 3h7l4-3v8c0 4-3 6-7.500 6S4 17 4 13z"/><path class="c-belly" d="M10 29c-1-5 1-8 3-9 3 1 4 4 3 9z"/><path class="c-eye" d="M8 11.500v2M14.500 11.500v2"/><path class="hat-moon" d="M2.500 8.500c0-10 17-10 17 0q-8.500 3-17 0zM11 1.200l-1.500-3.200M11 1.200l2-2.700"/><g class="hat-xmas"><path d="M4.500 7q3-10 12-9q-1 4 1 9z"/><path class="fur" d="M3.500 5.500h15v3.400h-15z"/><circle class="fur" cx="17" cy="-1.500" r="2.300"/></g></g><g class="nap"><path class="c-body" d="M3 29c-2-9 5-14 14-14 10 0 16 6 15 14z"/><path class="c-head" d="M3 18l4 2.500h6l4-2.500v7c0 3-3 4.500-7 4.500s-7-1.500-7-4.500z"/><path class="c-eye" d="M6 25q1.300 1.300 2.600 0M11.600 25q1.300 1.300 2.600 0"/></g></svg>');
    const dock = make('div', { class: 'dock' }, '<a class="chip"></a><span class="dock-r"></span>');
    const peek = make('button', { type: 'button', class: 'peek', 'aria-expanded': 'false', 'aria-label': '看整條街', title: '看整條街' });
    const chip = $('.chip', dock);
    const skimButton = make('button', { type: 'button', class: 'skim-b', 'aria-label': '只看標題', title: '只看標題', 'aria-pressed': String(root.classList.contains('skim')) }, '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 6h16M4 12h16M4 18h16"/><path class="thin" d="M4 9h11M4 15h11M4 21h11"/></svg>');
    skimButton.addEventListener('click', () => {
      setSkim(!root.classList.contains('skim'));
      skimButton.setAttribute('aria-pressed', String(root.classList.contains('skim')));
      measure();
    });
    $('.dock-r', dock).append(skimButton, moonButton());
    // 縮放動畫掛在內層：外層寬度不變，可捲範圍才不會在動畫途中被夾小
    const stage = make('div', { class: 'stage' });
    stage.append(svg, cat);
    town.append(stage);
    street.append(cap);
    street.before(dock);
    street.after(peek);

    let vw = 0;
    let vh = 0;
    let s0 = 1;
    let s1 = 0.16;
    let sE = 1;
    let scale = 1;
    let lift = 0;
    let safe = 0;
    let open = false;
    let seat = null;

    const sit = (id, hop = true) => {
      const b = houses.get(id);
      if (!b) return;
      const k = clamp(15 / (30 * scale), 1, 3.6);
      const to = `translate(${Number(b.dataset.x) - 17}px, ${Number(b.dataset.roof) - 29}px) scale(${k.toFixed(3)})`;
      const from = cat.style.transform;
      cat.style.transform = to;
      if (!hop || seat === id || !from || calm.matches) {
        seat = id;
        return;
      }
      const a = houses.get(seat);
      seat = id;
      if (!a) return;
      const top = Math.min(Number(a.dataset.roof), Number(b.dataset.roof)) - 60;
      const mid = `translate(${(Number(a.dataset.x) + Number(b.dataset.x)) / 2 - 17}px, ${top}px) scale(${k.toFixed(3)})`;
      cat.animate([{ transform: from, easing: 'ease-out' }, { transform: mid, easing: 'ease-in' }, { transform: to }], { duration: 460 });
    };

    const place = () => {
      // 畫面太矮、判讀底下沒有空位時，一開始就用收合的小鎮，不蓋住字
      const p = s0 <= s1 * 1.05 ? 1 : clamp(scrollY / (vh * 0.5));
      const e = p * p * (3 - 2 * p);
      const ground = under.getBoundingClientRect().top;
      const q = clamp((vh - ground + H * sE) / (H * sE));
      const s = Math.max(lerp(s0, s1, e), lerp(s1, sE, q));
      lift = Math.max(safe, vh - ground);
      const docked = e > 0.96 && q < 0.02;
      const resized = Math.abs(s - scale) > 0.001;
      scale = s;
      if (open) return;
      // 縮放途中交給合成器，停下來再重新描邊，兩邊都要：途中不卡、停住不糊
      town.style.willChange = (e > 0 && e < 1) || (q > 0 && q < 1) ? 'transform' : 'auto';
      town.style.transform = `translate3d(0, ${-lift}px, 0) scale(${s})`;
      const shade = Math.min(clamp((e - 0.55) / 0.4), 1 - q);
      dock.style.opacity = String(shade);
      dock.style.visibility = shade > 0.02 ? 'visible' : 'hidden';
      root.classList.toggle('docked', docked);
      street.style.setProperty('--far', String(1 - Math.min(clamp(e * 1.3), 1 - q)));
      cap.style.bottom = `${lift + 42 * s * 0.5 - 15}px`;
      cap.hidden = s < 0.62;
      if (resized && seat) sit(seat, false);
    };

    const measure = () => {
      vw = root.clientWidth;
      vh = innerHeight;
      safe = parseFloat(getComputedStyle(dock).paddingBottom) || 0;
      const small = vw < 720;
      const bottom = say.getBoundingClientRect().bottom + scrollY;
      s1 = Math.min((small ? 43 : 60) / H, (vw - (small ? 190 : 420)) / W);
      root.style.setProperty('--road-h', `${(44 * s1).toFixed(1)}px`);
      s0 = clamp(Math.min(vw / W, 1.25, (vh - safe - bottom - 14) / H), s1, 1.25);
      sE = Math.min(vw / W, 1.25, (vh * 0.56) / H);
      end.style.paddingBottom = `${Math.round(H * sE + 26)}px`;
      place();
    };

    /* 點小鎮：整條街升上來挑 */
    const rise = (on, focus = false) => {
      if (on === open) return;
      const a = svg.getBoundingClientRect();
      open = on;
      root.classList.toggle('street-open', on);
      peek.setAttribute('aria-expanded', String(on));
      if (on) {
        const so = Math.max(Math.min(vw / W, 1.25), vw < 720 ? 0.94 : 0.8);
        scale = so;
        town.style.transform = 'none';
        town.style.width = `${W * so}px`;
        town.style.height = `${H * so}px`;
        town.style.setProperty('--left', `${Math.max(0, (vw - W * so) / 2)}px`);
        cap.style.bottom = `${42 * so * 0.5 - 15}px`;
        cap.hidden = false;
        const b = houses.get(seat);
        if (b) street.scrollLeft = Number(b.dataset.x) * so - vw / 2;
        cat.style.zoom = String(so);
        if (focus) b?.focus({ preventScroll: true });
      } else {
        for (const k of ['width', 'height', 'transform']) town.style[k] = '';
        cat.style.zoom = '';
        street.scrollLeft = 0;
        say1('');
        place();
      }
      if (seat) sit(seat, false);
      const b = svg.getBoundingClientRect();
      if (calm.matches || !a.width || !b.width) return;
      const unit = on ? 1 : scale;
      stage.animate([
        { transform: `translate(${(a.left - b.left) / unit}px, ${(a.top - b.top) / unit}px) scale(${a.width / b.width})` },
        { transform: 'none' },
      ], { duration: on ? 340 : 260, easing: 'cubic-bezier(.2,.8,.2,1)' });
    };
    peek.addEventListener('click', (e) => rise(!open, e.detail === 0));
    street.addEventListener('click', (e) => {
      const a = e.target.closest('a');
      if (open) rise(false);
      if (!a) return;
      e.preventDefault();
      const pane = e.target.closest('.w');
      const id = (pane && !matchMedia('(pointer: coarse)').matches && pane.dataset.w) || a.dataset.b;
      history.pushState(null, '', `#${id}`);
      reveal();
      jump(document.getElementById(id));
    });
    street.addEventListener('focusin', (e) => {
      if (!open && root.classList.contains('docked') && e.target.matches(':focus-visible')) rise(true);
    });
    street.addEventListener('focusout', (e) => {
      if (open && e.relatedTarget && !street.contains(e.relatedTarget)) rise(false);
    });
    addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && open) {
        rise(false);
        peek.focus();
      }
    });

    /* 指到哪扇窗，路面就寫那一則的標題 */
    const hint = store.get('jie-hint') ? '' : '一扇窗是一則，讀過就熄燈';
    const say1 = (t) => {
      cap.textContent = t || hint;
      cap.classList.toggle('on', Boolean(t || hint));
    };
    const titleOf = (id) => {
      const n = document.getElementById(id);
      const h = n?.matches('.sec') ? $('.sec-h', n) : $('.lead', n ?? undefined) ?? $('td', n ?? undefined) ?? n;
      if (!h) return '';
      const c = h.cloneNode(true);
      $$('.tag, small, .stars', c).forEach((x) => x.remove());
      return c.textContent.replace(/\s+/g, ' ').replace(/[：:]\s*$/, '').trim();
    };
    let lit = null;
    const point = (b, pane) => {
      if (lit !== b) {
        for (const m of [houses, signs]) {
          m.get(lit)?.classList.remove('on');
          m.get(b)?.classList.add('on');
        }
        lit = b;
        if (b) sit(b);
      }
      $$('.w.at', svg).forEach((w) => w !== pane && w.classList.remove('at'));
      pane?.classList.add('at');
      say1(pane ? titleOf(pane.dataset.w) : b ? titleOf(b) : '');
    };
    // 掛在外層而不是 svg：Chrome 會把有焦點監聽的 svg 本身也排進 Tab 順序
    for (const type of ['pointerover', 'focusin']) {
      stage.addEventListener(type, (e) => {
        if (type === 'pointerover' && e.pointerType === 'touch') return;
        const a = e.target.closest('a');
        point(a?.dataset.b ?? null, e.target.closest('.w'));
      });
    }
    stage.addEventListener('pointerleave', () => point(null, null));
    stage.addEventListener('focusout', () => point(null, null));
    for (const a of $$('.say a.s')) {
      const pane = panes.get(a.dataset.to);
      const b = pane?.closest('.b')?.dataset.b ?? a.getAttribute('href').slice(1);
      for (const t of ['pointerenter', 'focus']) a.addEventListener(t, () => point(b, pane));
      for (const t of ['pointerleave', 'blur']) a.addEventListener(t, () => point(null, null));
    }

    let now = null;
    setCurrent = (sec) => {
      if (!sec || now === sec.id) return;
      now = sec.id;
      const post = $('.post', sec);
      chip.textContent = post.dataset.name;
      chip.href = `#${sec.id}`;
      chip.style.cssText = sec.getAttribute('style');
    };

    const list = [...houses.keys()].filter((id) => panes.size === 0 || $('.w', houses.get(id)));
    const home = list[[...date].reduce((n, c) => n * 7 + c.charCodeAt(0), 3) % Math.max(1, list.length)];
    say1('');
    measure();
    if (home) sit(home, false);
    root.classList.add('ready');

    let tick = 0;
    const onScroll = () => {
      tick ||= requestAnimationFrame(() => {
        tick = 0;
        place();
        spy();
        // 收成小鎮時貓跟著目前的段落走，回到頂端就回家
        if (!open && root.classList.contains('docked')) {
          if (now && seat !== now) sit(now);
        } else if (scrollY < 4 && home && !lit && seat !== home) sit(home);
      });
    };
    addEventListener('scroll', onScroll, { passive: true });
    addEventListener('resize', () => {
      // 手機網址列收合也會觸發 resize，寬度沒變就不要把打開的街關掉
      if (open && root.clientWidth !== vw) rise(false);
      measure();
    });
    document.fonts?.ready.then(measure);
  }

  /* ---------- 目前在哪一段 ---------- */

  let current = 0;
  const spy = () => {
    const line = innerHeight * 0.38;
    current = 0;
    sections.forEach((s, i) => { if (s.getBoundingClientRect().top <= line) current = i; });
    setCurrent(sections[current]);
  };
  if (!street) addEventListener('scroll', spy, { passive: true });
  spy();

  addEventListener('keydown', (e) => {
    if (e.metaKey || e.ctrlKey || e.altKey || /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement?.tagName ?? '')) return;
    if (e.key === 'j' || e.key === 'k') {
      const before = scrollY < innerHeight * 0.5 && e.key === 'j' ? -1 : current;
      const to = e.key === 'j' ? before + 1 : before - 1;
      if (to < 0) scrollTo({ top: 0, behavior: calm.matches ? 'auto' : 'smooth' });
      else jump(sections[Math.min(sections.length - 1, to)]);
    }
    if (e.key === '/') {
      const box = $('.tools input');
      if (!box) return;
      e.preventDefault();
      box.focus();
    }
  });

  /* ---------- 倉庫表：篩選與搜尋 ---------- */

  $$('main table').forEach((table, n) => {
    const rows = $$('tr', table).filter((r) => $('td', r));
    if (rows.length < 4 || !$('.verdict, .verdict-watch, .verdict-skip', table)) return;
    const tests = {
      全部: () => true,
      '📥 試用': (r) => Boolean($('.verdict', r)),
      '⭐ star 追': (r) => Boolean($('.verdict-watch', r)),
      '隱藏 🔁 重現': (r) => !/🔁|resurface/i.test(r.textContent),
    };
    let active = '全部';
    const tools = make('div', { class: 'tools' });
    const input = make('input', { type: 'search', name: `repo-${n + 1}`, placeholder: '搜尋（按 /）', 'aria-label': '搜尋倉庫' });
    const count = make('span', { class: 'n', 'aria-live': 'polite' });
    const apply = () => {
      const q = input.value.trim().toLowerCase();
      let shown = 0;
      for (const r of rows) {
        const ok = tests[active](r) && (!q || r.textContent.toLowerCase().includes(q));
        r.hidden = !ok;
        shown += ok ? 1 : 0;
      }
      count.textContent = `${shown} / ${rows.length}`;
      for (const b of $$('button', tools)) b.setAttribute('aria-pressed', String(b.textContent === active));
    };
    for (const label of Object.keys(tests)) {
      const b = make('button', { type: 'button' });
      b.textContent = label;
      b.addEventListener('click', () => {
        active = label;
        apply();
      });
      tools.append(b);
    }
    tools.append(input, count);
    input.addEventListener('input', apply);
    input.addEventListener('keydown', (e) => {
      if (e.key !== 'Escape') return;
      input.value = '';
      apply();
      input.blur();
    });
    (table.closest('.tbl') ?? table).before(tools);
    apply();
  });

  /* ---------- 前後一天 ---------- */

  // 已知的鄰居在轉檔時就寫進頁面了；正式站再問一次，補上後來才產生的那天
  if (date && /^https?:$/.test(location.protocol) && location.pathname.includes('/reports/')) {
    for (const rel of ['prev', 'next']) {
      const links = $$(`.day.${rel}`);
      if (!links.length) continue;
      fetch(links[0].href, { method: 'HEAD' })
        .then((r) => links.forEach((a) => { a.hidden = !r.ok; }))
        .catch(() => {});
    }
    const a = make('a', { href: `${date}.md` });
    a.textContent = `📄 原始 ${date}.md`;
    ($('.under footer') ?? $('.under-in')).append(' ', a);
  }
})();
