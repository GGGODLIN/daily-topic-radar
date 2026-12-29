#!/usr/bin/env python3
"""memory-conflict-wide.py — 每週跨批記憶矛盾補掃。

每日 memory-conflict 只把焦點筆記和少數相關筆記同批送檢，跨批的矛盾看不到。這支把新寫的筆記逐則丟給
SubQ Savant（全部記憶當固定前綴走快取），找出它和任何筆記的衝突；引文逐字核對後交 Magpie 判官，再寫報告。

子命令依序：select → scan → judge → report → commit-cursor。同一個 run 目錄可續跑：焦點、語料快照固定，
已成功的焦點不重問，判官也只讀這份快照。
"""
import argparse
import datetime as dt
import importlib.util
import json
import re
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
MEMORY = Path.home() / '.claude' / 'memory'
CLAUDE_REPO = Path.home() / '.claude'
CHECK_WORKFLOW = Path.home() / '.claude' / 'workflows' / 'memory-conflict-check.js'
RELAY = 'http://127.0.0.1:8317/v1'
# 經 Magpie 送：用量與花費記進 Magpie 帳本和其他模型一起統計；SubQ 的 key 由 Magpie 的 subq provider 管。
SUBQ_URL = RELAY + '/chat/completions'
SUBQ_MODEL = 'subq/subq-savant-1.5'
MAX_TOKENS = 200000
# 不帶固定的 key，上游很少認出相同前綴，每則都按冷價計。
CACHE_KEY = 'memory-conflict-wide'
KEYS_ENV = Path.home() / '.cli-proxy-api' / 'keys.env'
# 每百萬 token 牌價：輸入、快取輸入、輸出。
PRICE_IN, PRICE_CACHED, PRICE_OUT = 0.10, 0.01, 0.50
MIN_QUOTE = 8

# 現行筆記的範圍（排除索引、archive/ 與點開頭目錄、symlink）沿用每日檢查，兩個入口不各寫一份。
_spec = importlib.util.spec_from_file_location('memory_conflict', HERE / 'memory-conflict.py')
mc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mc)


def rules_text():
    wf = CHECK_WORKFLOW.read_text(encoding='utf-8')
    m = re.search(r'const RULES = `(.*?)`', wf, re.S)
    if not m:
        raise SystemExit(f'RULES not found in {CHECK_WORKFLOW}')
    return m.group(1)


def current_notes(root=MEMORY):
    return [Path(p) for p in mc.scan_tree(root)[0]]


def new_notes(since, until, notes, repo=CLAUDE_REPO):
    """since～until 之間在 git 新增、目前仍是現行筆記的 [(檔, 新增時間)]，舊到新；修改不算（批次修補會讓修改量灌水）。"""
    # quotepath 預設會把中文檔名輸出成跳脫字串，對不上現行筆記。
    out = subprocess.run(['git', '-C', str(repo), '-c', 'core.quotepath=false', 'log', f'--since={since}', f'--until={until}',
                          '--diff-filter=A', '--name-only', '--format=@%cI', '--', 'memory'],
                         capture_output=True, text=True, check=True).stdout
    live = {p.resolve() for p in notes}
    added, when = {}, None
    for line in out.splitlines():
        if line.startswith('@'):
            when = dt.datetime.fromisoformat(line[1:].replace('Z', '+00:00'))  # 排程的 Python 3.9 不認得 Z
        elif line.strip() and (p := (repo / line.strip()).resolve()) in live:
            added[p] = max(when, added.get(p, when))
    return sorted(added.items(), key=lambda x: x[1])


def take_oldest(focus, cap, until):
    """取最舊的 cap 則，回傳 (入選, 窗尾)。窗尾只推到最後入選那則，其餘留給下輪；跳到現在會讓沒問過的永久漏掉。"""
    if not cap or len(focus) <= cap:
        return [p for p, _ in focus], until
    last = focus[cap - 1][1]
    # 同一秒新增的一起收：git 的時間只到秒，窗尾切在中間會漏掉另一半。
    return [p for p, when in focus if when <= last], (last + dt.timedelta(seconds=1)).isoformat(timespec='seconds')


def already_asked(runs):
    """以前各輪問成功且已寫進報告的筆記。提前停止的那輪不推進窗尾，不排除就會每週重問最舊那幾則、後面的輪不到。"""
    asked = set()
    for report in runs.glob('*/report.md'):
        reported = load_json(report.parent / 'state.json', {}).get('reported')
        if reported is None:
            # 舊報告沒留清單：比報告晚落檔的答案無法確定寫進去了，寧可重問。
            written = report.stat().st_mtime_ns
            recs = (load_json(p, {}) for p in (report.parent / 'focus').glob('*.json') if p.stat().st_mtime_ns <= written)
            reported = [rec['focus'] for rec in recs if succeeded(rec)]
        asked.update(reported)
    return asked


def build_corpus(notes):
    parts = []
    for p in notes:
        lines = p.read_text(encoding='utf-8', errors='replace').splitlines()
        body = '\n'.join(f'{i}| {line}' for i, line in enumerate(lines, 1))
        parts.append(f'===== FILE: {p} =====\n{body}')
    return '\n\n'.join(parts)


def read_snapshot(corpus):
    """把語料快照還原成 {絕對路徑: 原文}；引文核對與判官都只讀這份，不讀跑到一半可能被改的現檔。"""
    snap = {}
    for block in re.split(r'(?:^|\n\n)===== FILE: ', corpus)[1:]:
        head, _, body = block.partition(' =====\n')
        snap[head] = '\n'.join(re.sub(r'^\d+\| ', '', line, count=1) for line in body.split('\n'))
    return snap


def build_prefix(rules, corpus, n_notes):
    # 規則與全部筆記放前段且每次逐字相同，讓上游快取命中；只有最後的 FOCUS 段會變。
    return f"""你是記憶檢查員，只讀不寫。下面是使用者全部 {n_notes} 則記憶筆記（每個檔以「===== FILE: <絕對路徑> =====」開頭，每行前面有「行號| 」前綴）。筆記之後會指定一個 FOCUS 檔，你的任務是找出 FOCUS 檔與其他任何筆記之間「之後的 agent 讀了會被誤導」的衝突。其他檔不限於與 FOCUS 互相連結或用詞相近的檔。

{rules}

回報規則：
- 只回報 file_a 是 FOCUS 檔的組合；file_b 是任何其他筆記。
- quote_a、quote_b 必須是從檔案逐字複製的原文片段（20–200 字），不要包含「行號| 」前綴，不要改寫、不要翻譯；做不到逐字就不要報這一條。
- line_a、line_b 填引文所在的行號；file_a、file_b 填 FILE 標頭裡的絕對路徑原樣。
- 寧缺勿濫：不確定就標 low；只有確定兩邊都是現行而且相反，才標 high。
- why_misleading 用一句繁體中文說明：留著這兩段，之後的 agent 會被誤導去做什麼；提及檔案時一律直呼具體筆記檔名。
直接輸出純 JSON 物件（不要加其他說明文字、不要 markdown 圍欄），格式為：
{{"findings": [{{"kind": "contradiction"|"stale_vs_current"|"duplicate", "file_a": "...", "line_a": 0, "quote_a": "...", "file_b": "...", "line_b": 0, "quote_b": "...", "why_misleading": "...", "confidence": "high"|"medium"|"low"}}]}}
沒有發現衝突時輸出 {{"findings": []}}。

以下是全部筆記：
{corpus}
"""


def focus_suffix(focus):
    return f'\n\n===== 任務 =====\nFOCUS 檔：{focus}\n請只找 FOCUS 檔與其他筆記之間的衝突，照上面的格式輸出 JSON。'


def call_cost(usage, fallback):
    """有 usage 照牌價算；沒有就以預留額度計，寧可高估也不記成 $0。"""
    if not usage:
        return fallback
    prompt = usage.get('prompt_tokens') or 0
    cached = (usage.get('prompt_tokens_details') or {}).get('cached_tokens') or 0
    out = usage.get('completion_tokens') or 0
    return ((prompt - cached) * PRICE_IN + cached * PRICE_CACHED + out * PRICE_OUT) / 1e6


def ask_subq(prompt, key, effort, timeout=2400):
    """串流呼叫；推理期間串流不送資料，單次讀取逾時要放寬。上游約 30 分鐘會乾淨關閉串流且不給 finish_reason，要當失敗。"""
    body = {'model': SUBQ_MODEL, 'stream': True, 'max_tokens': MAX_TOKENS, 'reasoning_effort': effort,
            'prompt_cache_key': CACHE_KEY,
            'messages': [{'role': 'user', 'content': prompt}]}
    req = urllib.request.Request(SUBQ_URL, data=json.dumps(body).encode(),
                                 headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json',
                                          'User-Agent': 'memory-conflict-wide'})
    t0 = time.time()
    content, usage, finish, err = [], None, None, None
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            for raw in r:
                line = raw.decode('utf-8', 'replace').strip()
                if not line.startswith('data:'):
                    continue
                data = line[5:].strip()
                if data == '[DONE]':
                    break
                ev = json.loads(data)
                if ev.get('error'):
                    err = ev['error']
                if ev.get('usage'):
                    usage = ev['usage']
                for ch in ev.get('choices') or []:
                    d = ch.get('delta') or {}
                    if d.get('content'):
                        content.append(d['content'])
                    if ch.get('finish_reason'):
                        finish = ch['finish_reason']
    except urllib.error.HTTPError as e:
        err = {'http': e.code, 'body': e.read()[:300].decode('utf-8', 'replace')}
    except Exception as e:  # 逾時、連線中斷都記下來，報告要算失敗率
        err = {'exception': repr(e)[:300]}
    if not err and not finish:
        err = {'stream_closed_without_finish': True}
    return {'effort': effort, 'seconds': round(time.time() - t0, 1), 'finish': finish, 'usage': usage,
            'error': err, 'text': ''.join(content)}


def parse_findings(text):
    """只有合法的 {"findings": [物件…]} 算有答；空正文、截斷、格式錯都回 None。"""
    t = text or ''
    if '{' not in t:
        return None
    try:
        found = json.loads(t[t.find('{'):t.rfind('}') + 1]).get('findings')
    except Exception:
        return None
    if not isinstance(found, list) or not all(isinstance(x, dict) for x in found):
        return None
    return found


def succeeded(rec):
    return bool(rec) and not rec.get('error') and rec.get('finish') == 'stop' and parse_findings(rec.get('text')) is not None


def record_path(run, focus):
    # 可逆編碼：a/b.md 與 a__b.md 不會撞成同一份紀錄。
    rel = Path(focus).resolve().relative_to(MEMORY.resolve()).as_posix()
    return run / 'focus' / (rel.replace('%', '%25').replace('/', '%2F') + '.json')


def load_record(run, focus):
    rec = load_json(record_path(run, focus), None)
    return rec if rec and rec.get('focus') == focus else None


def write_atomic(path, text):
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(text, encoding='utf-8')
    tmp.replace(path)


def load_json(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def cmd_select(a):
    run = Path(a.run_dir)
    if (run / 'focus.json').exists():
        print(json.dumps({'resume': str(run)}))
        return
    run.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now().astimezone()
    cursor = load_json(Path(a.cursor), {}) if a.cursor else {}
    since = cursor.get('window_end') or (now - dt.timedelta(days=a.days)).isoformat(timespec='seconds')
    until = now.isoformat(timespec='seconds')
    notes = current_notes()
    asked = already_asked(run.parent)
    focus = [(p, when) for p, when in new_notes(since, until, notes) if str(p) not in asked]
    kept, until = take_oldest(focus, a.cap, until)
    # focus.json 是續跑標記，最後才寫；語料、規則、窗口都先落檔，中斷後重跑會從頭初始化。
    write_atomic(run / 'corpus.txt', build_corpus(notes))
    write_atomic(run / 'rules.txt', rules_text())
    state = {'window_start': since, 'window_end': until, 'selected': len(kept),
             'left_for_next_run': len(focus) - len(kept), 'notes_in_corpus': len(notes)}
    write_atomic(run / 'state.json', json.dumps(state, ensure_ascii=False, indent=1))
    write_atomic(run / 'focus.json', json.dumps([str(p) for p in kept], ensure_ascii=False, indent=1))
    print(json.dumps(state, ensure_ascii=False))


def spent_so_far(run):
    # 每次嘗試送出前就以預留額落檔，回來再換成實際金額；中斷在途的那次也照預留額算，不會漏記。
    return sum(at.get('cost', 0) for p in (run / 'focus').glob('*.json') for at in load_json(p, {}).get('attempts', []))


def cmd_scan(a):
    run = Path(a.run_dir)
    (run / 'focus').mkdir(exist_ok=True)
    focus = json.loads((run / 'focus.json').read_text())
    corpus = (run / 'corpus.txt').read_text(encoding='utf-8')
    prefix = build_prefix((run / 'rules.txt').read_text(encoding='utf-8'), corpus, corpus.count('===== FILE: '))
    key = relay_key()
    # 實測約 3.1 bytes 一個 token；每次送出前預留冷讀輸入加輸出上限，快取失效或重試時才不會衝過預算。
    reserve = len(prefix.encode('utf-8')) / 3.0 * PRICE_IN / 1e6 + MAX_TOKENS * PRICE_OUT / 1e6
    spent = spent_so_far(run)
    warmed = any(succeeded(load_json(p, {})) for p in (run / 'focus').glob('*.json'))
    consecutive_fail, stop_reason = 0, None
    for f in focus[:a.limit or None]:
        out = record_path(run, f)
        rec = load_record(run, f) or {'focus': f, 'attempts': []}
        if succeeded(rec):
            continue
        for i, effort in enumerate([a.effort] + ([a.retry_effort] if a.retry_effort else [])):
            if i:
                time.sleep(65)
            if spent + reserve > a.budget:
                stop_reason = f'budget: spent ${spent:.2f} + reserve ${reserve:.2f} > ${a.budget:.2f}'
                break
            pending = {'effort': effort, 'pending': True, 'cost': reserve}
            write_atomic(out, json.dumps({**rec, 'attempts': rec['attempts'] + [pending]}, ensure_ascii=False, indent=1))
            res = ask_subq(prefix + focus_suffix(f), key, effort)
            done = {k: res[k] for k in ('effort', 'seconds', 'finish', 'usage', 'error')}
            done['cost'] = call_cost(res['usage'], reserve)
            spent += done['cost']
            rec = {'focus': f, 'attempts': rec['attempts'] + [done],
                   **{k: res[k] for k in ('effort', 'seconds', 'finish', 'usage', 'error', 'text')}}
            write_atomic(out, json.dumps(rec, ensure_ascii=False, indent=1))
            if succeeded(rec):
                break
        if stop_reason:
            break
        u = rec.get('usage') or {}
        cached = (u.get('prompt_tokens_details') or {}).get('cached_tokens') or 0
        hit = cached / u['prompt_tokens'] if u.get('prompt_tokens') else None
        print(json.dumps({'focus': Path(f).name, 'ok': succeeded(rec), 'attempts': len(rec['attempts']),
                          'cache_hit': hit, 'spent': round(spent, 4), 'error': rec.get('error')}, ensure_ascii=False), flush=True)
        if not succeeded(rec):
            consecutive_fail += 1
            if consecutive_fail >= 3:
                stop_reason = '3 consecutive failed focus notes'
                break
        else:
            consecutive_fail = 0
            # 前綴已熱卻沒命中快取，之後每則都按冷價計、費用放大約 8 倍，先停。
            if warmed and hit is not None and hit < a.min_cache_hit:
                stop_reason = f'cache hit {hit:.2f} < {a.min_cache_hit}'
                break
            warmed = True
        time.sleep(a.gap)
    state = load_json(run / 'state.json', {})
    # 每則都問過（成功或重試後仍失敗）才算掃完；提前停止或 --limit 試跑都不推進游標。
    complete = not stop_reason and not a.limit and all(load_record(run, f) for f in focus)
    state.update({'spent_usd': round(spent_so_far(run), 4), 'scan_stop_reason': stop_reason, 'scan_complete': complete})
    write_atomic(run / 'state.json', json.dumps(state, ensure_ascii=False, indent=1))


def norm(s):
    return re.sub(r'\s+', '', s or '')


def candidates(run, snap):
    """只收成功焦點的發現：file_a 必須是該焦點、file_b 必須是快照裡的筆記、引文逐字出自各自的檔；回傳 (保留, 統計)。"""
    kept, seen = [], set()
    stats = {'raw': 0, 'malformed': 0, 'outside_corpus': 0, 'misquote': 0, 'duplicate': 0}
    for p in sorted((run / 'focus').glob('*.json')):
        rec = load_json(p, {})
        if not succeeded(rec):
            continue
        for x in parse_findings(rec['text']):
            stats['raw'] += 1
            if not all(isinstance(x.get(k), str) for k in ('file_a', 'file_b', 'quote_a', 'quote_b')):
                stats['malformed'] += 1
                continue
            fa, fb = x['file_a'], x['file_b']
            if fa != rec['focus'] or fb not in snap or fb == fa:
                stats['outside_corpus'] += 1
                continue
            qa, qb = norm(x.get('quote_a')), norm(x.get('quote_b'))
            if len(qa) < MIN_QUOTE or len(qb) < MIN_QUOTE or qa not in norm(snap[fa]) or qb not in norm(snap[fb]):
                stats['misquote'] += 1
                continue
            k = tuple(sorted([(fa, qa), (fb, qb)]))
            if k in seen:
                stats['duplicate'] += 1
                continue
            seen.add(k)
            kept.append(x)
    return kept, stats


JUDGE_PROMPT = """你是記憶矛盾判官，只依規則判斷。下面是一條「兩則記憶筆記衝突」的候選，以及兩個檔的完整內容。

{rules}

判斷時注意：同一個檔後段帶日期的更正行若已處理前段，就不算問題；兩個檔都要讀完。

=== 候選 ===
{candidate}

=== 檔案 A：{file_a} ===
{text_a}

=== 檔案 B：{file_b} ===
{text_b}

只回傳一個 JSON 物件，不要其他文字：
{{"verdict": "real" 或 "not", "kind": "contradiction"|"stale_vs_current"|"duplicate"|"none", "impact": "high"|"low"|"", "stale_file": "仍寫舊前提的檔名或空字串", "reason": "一到兩句繁體中文，依哪一條規則"}}"""


def relay_key():
    for line in KEYS_ENV.read_text(encoding='utf-8').splitlines():
        if line.startswith('CLIPROXY_KEY_CC='):
            return line.split('=', 1)[1].strip().strip('"\'')
    raise SystemExit(f'CLIPROXY_KEY_CC not found in {KEYS_ENV}')


def call_relay(alias, prompt, key, timeout=600):
    body = json.dumps({'model': alias, 'max_tokens': 16000, 'messages': [{'role': 'user', 'content': prompt}]}).encode()
    req = urllib.request.Request(RELAY + '/chat/completions', data=body, headers={
        'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key, 'User-Agent': 'memory-conflict-wide'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
        content = data['choices'][0]['message']['content'] or ''
        verdict = json.loads(content[content.find('{'):content.rfind('}') + 1])
    except urllib.error.HTTPError as e:
        return None, f'http {e.code}'
    except Exception as e:
        return None, f'{type(e).__name__}: {e}'[:300]
    if not isinstance(verdict, dict) or verdict.get('verdict') not in ('real', 'not'):
        return None, 'invalid verdict'
    return verdict, None


def cmd_judge(a):
    run = Path(a.run_dir)
    snap = read_snapshot((run / 'corpus.txt').read_text(encoding='utf-8'))
    kept, stats = candidates(run, snap)
    rules, key = (run / 'rules.txt').read_text(encoding='utf-8'), relay_key()
    rows = []
    for x in kept:
        prompt = JUDGE_PROMPT.format(rules=rules, candidate=json.dumps(x, ensure_ascii=False, indent=1),
                                     file_a=x['file_a'], text_a=snap[x['file_a']], file_b=x['file_b'], text_b=snap[x['file_b']])
        verdict, err = call_relay(a.model, prompt, key)
        rows.append({'candidate': x, 'verdict': verdict, 'error': err})
    write_atomic(run / 'judged.json', json.dumps({'stats': stats, 'rows': rows}, ensure_ascii=False, indent=1))
    print(json.dumps({**stats, 'judged': len(rows), 'real': sum(1 for r in rows if (r['verdict'] or {}).get('verdict') == 'real')}))


def link(path):
    return f'[{Path(path).name}](file://{path})'


def cmd_report(a):
    run = Path(a.run_dir)
    state = load_json(run / 'state.json', {})
    focus = json.loads((run / 'focus.json').read_text())
    recs = [load_record(run, f) for f in focus]
    answered = sum(1 for r in recs if succeeded(r))
    failed = sum(1 for r in recs if r and not succeeded(r))
    judged = load_json(run / 'judged.json', {'stats': {}, 'rows': []})
    st, rows = judged['stats'], judged['rows']
    real = [r for r in rows if (r['verdict'] or {}).get('verdict') == 'real']
    not_real = sum(1 for r in rows if (r['verdict'] or {}).get('verdict') == 'not')
    judge_err = sum(1 for r in rows if r['error'])
    lines = [f'# 每週跨批記憶矛盾補掃 {a.date}', '',
             f'- 焦點：{state.get("window_start")} 到 {state.get("window_end")} 新寫的筆記 {state.get("selected")} 則（超過上限，留到下輪 {state.get("left_for_next_run", 0)} 則），'
             f'全庫 {state.get("notes_in_corpus")} 則當背景。',
             f'- SubQ：有答 {answered}、失敗 {failed}、未問 {len(focus) - answered - failed}；花費約 ${state.get("spent_usd", 0):.2f}（依 usage 與牌價估算，缺 usage 的嘗試以預留額計）。'
             + (f' 提前停止：{state["scan_stop_reason"]}。' if state.get('scan_stop_reason') else ''),
             f'- 候選：原始 {st.get("raw", 0)} 條，檔案不在快照或非焦點 {st.get("outside_corpus", 0)}、引文不符 {st.get("misquote", 0)}、重複 {st.get("duplicate", 0)}；'
             f'送判官 {len(rows)} 條，判真 {len(real)}、不算 {not_real}、判官出錯 {judge_err}。', '']
    if real:
        lines += ['## 需要更正', '']
        for i, r in enumerate(real, 1):
            x, v = r['candidate'], r['verdict']
            icon = '🔴' if v.get('impact') == 'high' else '🟡'
            lines += [f'### W{i:02d} {icon}｜{v.get("kind")}｜{link(x["file_a"])} ↔ {link(x["file_b"])}',
                      f'- 仍寫舊前提：{v.get("stale_file") or "未標"}',
                      f'- 判官：{v.get("reason")}',
                      f'- 誤導：{x.get("why_misleading")}',
                      f'- 引文：「{x.get("quote_a")}」（第 {x.get("line_a")} 行）／「{x.get("quote_b")}」（第 {x.get("line_b")} 行）', '']
    write_atomic(Path(a.out), '\n'.join(lines) + '\n')
    # 每日摘要只撈正式的 report.md，草稿不算已報告。報告落檔後才記清單：中斷在兩步之間只會重問，不會漏報。
    if Path(a.out).resolve() == (run / 'report.md').resolve():
        state['reported'] = [r['focus'] for r in recs if succeeded(r)]
        write_atomic(run / 'state.json', json.dumps(state, ensure_ascii=False, indent=1))
    print(a.out)


def cmd_commit_cursor(a):
    """整輪掃完且報告寫好才推進窗尾；沒掃完就停在原處，下輪從同一起點補選還沒問過的。不往回推。"""
    run = Path(a.run_dir)
    state = load_json(run / 'state.json', {})
    old = load_json(Path(a.cursor), {}).get('window_end')
    if not (run / 'report.md').exists() or not state.get('scan_complete'):
        print(f'cursor unchanged: {run} has no report or scan is incomplete')
        return
    if old and dt.datetime.fromisoformat(old) >= dt.datetime.fromisoformat(state['window_end']):
        print(f'cursor unchanged: {old} is not older than {state["window_end"]}')
        return
    write_atomic(Path(a.cursor), json.dumps({'window_end': state['window_end'], 'run': str(run)}, ensure_ascii=False))
    print(f'cursor -> {state["window_end"]}')


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    s = sub.add_parser('select')
    s.add_argument('--run-dir', required=True)
    s.add_argument('--cursor')
    s.add_argument('--days', type=int, default=7)
    s.add_argument('--cap', type=int, default=80)
    s.set_defaults(fn=cmd_select)
    s = sub.add_parser('scan')
    s.add_argument('--run-dir', required=True)
    s.add_argument('--budget', type=float, default=3.0)
    s.add_argument('--effort', default='high')
    s.add_argument('--retry-effort', default='medium')
    s.add_argument('--min-cache-hit', type=float, default=0.9)
    s.add_argument('--gap', type=float, default=35)
    s.add_argument('--limit', type=int, default=0)
    s.set_defaults(fn=cmd_scan)
    s = sub.add_parser('judge')
    s.add_argument('--run-dir', required=True)
    s.add_argument('--model', default='group/sol-luna-high')
    s.set_defaults(fn=cmd_judge)
    s = sub.add_parser('report')
    s.add_argument('--run-dir', required=True)
    s.add_argument('--date', default=dt.date.today().isoformat())
    s.add_argument('--out', required=True)
    s.set_defaults(fn=cmd_report)
    s = sub.add_parser('commit-cursor')
    s.add_argument('--run-dir', required=True)
    s.add_argument('--cursor', required=True)
    s.set_defaults(fn=cmd_commit_cursor)
    a = ap.parse_args(argv)
    a.fn(a)


if __name__ == '__main__':
    main()
