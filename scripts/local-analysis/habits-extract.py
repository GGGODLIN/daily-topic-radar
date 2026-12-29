#!/usr/bin/env python3
"""habits-extract.py — habits channel（E 線）的確定性前段。

從使用者自己打的訊息切出最近 21 天、每 7 天一段共 3 段，交給 local-analysis.js 的 3 個
miner agent 各讀一段。只做抽取與切段，不判斷哪些是「習慣」——那是 miner 與 merge 的事。

資料來源：`ccsi events --vendor cc --since <起日> --kind text`（逐行 JSON）。
收進來的條件（都是試做時實測出的噪音來源）：
- role=user；path 含 `/projects/-Users-linhancheng-`；排除 `/subagents/`
- 排除系統前綴（`<`、`[SYSTEM`、`Caveat` 等）、含 task-notification／system-reminder、長度 >2000
- 排除代理轉貼：開頭是 `[main]`、`[watcher]`、`[playtest-monitor]`、`Heads up`（試做時 miner
  回報這些不是使用者本人打的）
- 依 (session, ts, 前 80 字) 去重
每段檔頭附 ≤6 字短回覆次數前 30 名（「可以」「a」這類佔大宗但單看沒資訊），正文只放 >6 字的訊息。

輸出是使用者的私人訊息：目錄 0700、檔案 0600；預設落在 reports/local-analysis/habits/，
該路徑被 social-info 的 .gitignore（`reports/local-analysis/`）排除。--out-dir 改到別處時
不會替你檢查是否被 ignore。

用法：
  python3 -I habits-extract.py [--date YYYY-MM-DD] [--out-dir DIR]
stdout 是一份 JSON（date／since／slices[]），exit 0。
exit 2 = 參數錯誤或 ccsi 失敗；exit 3 = 三段合計 0 則訊息（多半是索引或過濾壞了，不當成「沒有習慣」）。
"""

import argparse
import collections
import contextlib
import datetime as dt
import errno
import fcntl
import json
import os
import re
import runpy
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

HOME = Path.home()
DEFAULT_OUT_DIR = HOME / "code" / "social-info" / "reports" / "local-analysis" / "habits"
WINDOW_DAYS = 21
SEGMENT_DAYS = 7
SHORT_MAX_CHARS = 6
MAX_MESSAGE_CHARS = 2000
TOP_SHORT = 30
MAX_PART_BYTES = 48_000
MAX_PARTS_PER_SLICE = 20
PROJECT_MARK = "/projects/-Users-linhancheng-"

SKIP_PREFIXES = (
    "<",
    "[SYSTEM",
    "Caveat",
    "[Request interrupted",
    "Base directory for this skill",
    "Stop hook feedback",
    "This session is being continued",
    "(Re-invocation",
    "[main]",
    "[watcher]",
    "[playtest-monitor]",
    "Heads up",
)


# Restrict to ASCII digits so full-width Unicode digits do not bypass fromisoformat rejection.
_ISO_UTC_Z_RE = re.compile(
    r"^([0-9]{4}-[0-9]{2}-[0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.([0-9]{1,6}))?Z$"
)


def parse_iso_timestamp(ts):
    """解析 ISO 時間戳；回傳 (sort_key, utc_or_naive_date) 或非法時回 None。"""
    if not isinstance(ts, str):
        return None
    raw = ts.strip()
    if len(raw) < 10:
        return None
    m = _ISO_UTC_Z_RE.match(raw)
    if m is not None:
        date_s, hh, mm, ss, frac = m.groups()
        try:
            dt.date.fromisoformat(date_s)
        except ValueError:
            return None
        if int(hh) > 23 or int(mm) > 59 or int(ss) > 59:
            return None
        if frac is None:
            return (f"{date_s}T{hh}:{mm}:{ss}", date_s)
        micro = frac.ljust(6, "0")
        if micro == "000000":
            return (f"{date_s}T{hh}:{mm}:{ss}", date_s)
        return (f"{date_s}T{hh}:{mm}:{ss}.{micro}", date_s)
    if not DATE_RE.match(raw[:10]):
        return None
    try:
        dt.date.fromisoformat(raw[:10])
        if len(raw) == 10:
            parsed = dt.datetime.fromisoformat(raw)
        else:
            parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        utc = parsed.astimezone(dt.UTC)
        return (utc.replace(tzinfo=None).isoformat(), utc.date().isoformat())
    return (parsed.isoformat(), parsed.date().isoformat())


def parse_user_message(event):
    """回傳 (ts, session, project, text)；不是使用者本人打的訊息回 None。"""
    if not isinstance(event, dict):
        return None
    if event.get("role") != "user":
        return None
    path = event.get("path")
    if not isinstance(path, str) or "/subagents/" in path or PROJECT_MARK not in path:
        return None
    raw_text = event.get("text")
    if not isinstance(raw_text, str):
        return None
    text = raw_text.strip()
    if not text or text.startswith(SKIP_PREFIXES) or len(text) > MAX_MESSAGE_CHARS:
        return None
    if "task-notification" in text or "system-reminder" in text:
        return None
    raw_ts = event.get("ts")
    if raw_ts is not None and not isinstance(raw_ts, str):
        return None
    raw_session = event.get("session")
    if raw_session is not None and not isinstance(raw_session, str):
        return None
    if "\n" not in path:
        project = path.rsplit(PROJECT_MARK, 1)[1].split("/", 1)[0]
    else:
        project = re.sub(r".*/projects/-Users-linhancheng-", "", path).split("/")[0]
    return (raw_ts or "", raw_session or "", project, text)


def _collect_messages_with_dates(events):
    seen = set()
    entries = []
    for event in events:
        parsed = parse_user_message(event)
        if parsed is None:
            continue
        ts, session, project, text = parsed
        key = (session, ts, text[:80])
        if key in seen:
            continue
        seen.add(key)
        parsed_ts = parse_iso_timestamp(ts)
        sort_ts = parsed_ts[0] if parsed_ts is not None else ts
        utc_date = parsed_ts[1] if parsed_ts is not None else None
        entries.append(((sort_ts, ts, session, project, text), utc_date, parsed))
    entries.sort(key=lambda item: item[0])
    return entries


def collect_messages(events):
    return [item[2] for item in _collect_messages_with_dates(events)]


def segment_bounds(date):
    """回傳三段 (start, end)，皆含頭尾；最後一段的 end 是 date 當天。"""
    if not isinstance(date, str) or not DATE_RE.match(date):
        raise ValueError(f"date must be YYYY-MM-DD: {date!r}")
    end = dt.date.fromisoformat(date)
    first = end - dt.timedelta(days=WINDOW_DAYS - 1)
    bounds = []
    for i in range(WINDOW_DAYS // SEGMENT_DAYS):
        start = first + dt.timedelta(days=i * SEGMENT_DAYS)
        bounds.append((start.isoformat(), (start + dt.timedelta(days=SEGMENT_DAYS - 1)).isoformat()))
    return bounds


def in_segment(message, start, end):
    parsed = parse_iso_timestamp(message[0])
    if parsed is None:
        return False
    return start <= parsed[1] <= end


def format_body_line(message):
    ts, session, project, text = message
    return f"{ts[:16]} | {session[:8]} | {project} | {text.replace(chr(10), ' ⏎ ')}"


def render_slice(index, start, end, messages):
    short = collections.Counter(m[3] for m in messages if len(m[3]) <= SHORT_MAX_CHARS)
    body = [m for m in messages if len(m[3]) > SHORT_MAX_CHARS]
    sessions = {m[1] for m in messages}
    top = "；".join(f"{text}×{n}" for text, n in short.most_common(TOP_SHORT))
    lines = [
        f"# 第 {index} 段：{start} ~ {end}，共 {len(messages)} 則使用者訊息、{len(sessions)} 個 session，"
        f"其中 >{SHORT_MAX_CHARS} 字的 {len(body)} 則收在正文",
        f"## 短回覆次數（≤{SHORT_MAX_CHARS} 字，前 {TOP_SHORT}）",
        top,
        "",
        "## 訊息全文（時間｜session｜專案｜內容）",
    ]
    for m in body:
        lines.append(format_body_line(m))
    return "\n".join(lines) + "\n", len(body), len(sessions)


def split_slice_parts(index, start, end, messages, max_part_bytes=MAX_PART_BYTES):
    """當單段全文超過 max_part_bytes 時，將正文拆成 <= max_part_bytes 的多個子批文字。"""
    short = collections.Counter(m[3] for m in messages if len(m[3]) <= SHORT_MAX_CHARS)
    body = [m for m in messages if len(m[3]) > SHORT_MAX_CHARS]
    sessions = {m[1] for m in messages}
    top = "；".join(f"{text}×{n}" for text, n in short.most_common(TOP_SHORT))
    body_lines = [format_body_line(m) + "\n" for m in body]
    line_sizes = [len(line.encode("utf-8")) for line in body_lines]

    def header(part_no, total_parts, part_len):
        lines = [
            f"# 第 {index} 段第 {part_no}/{total_parts} 批：{start} ~ {end}，"
            f"本批 {part_len} 則正文訊息（全段共 {len(messages)} 則使用者訊息、{len(sessions)} 個 session）",
        ]
        if part_no == 1:
            lines.extend([
                f"## 短回覆次數（全段 ≤{SHORT_MAX_CHARS} 字，前 {TOP_SHORT}，僅列於第 1 批）",
                top,
                "",
            ])
        lines.append("## 訊息全文（時間｜session｜專案｜內容）")
        return "\n".join(lines) + "\n"

    # 批號及總批數的位數會改變檔頭大小，需依實際批數檢查位元組。
    for total_parts in range(1, min(MAX_PARTS_PER_SLICE, len(body_lines)) + 1):
        spans = []
        first = 0
        for part_no in range(1, total_parts + 1):
            last = first
            used = 0
            header_base = len(header(part_no, total_parts, 0).encode("utf-8")) - 1
            while last < len(body_lines):
                next_size = used + line_sizes[last]
                if header_base + len(str(last - first + 1)) + next_size > max_part_bytes:
                    break
                used = next_size
                last += 1
            if last == first:
                break
            spans.append((first, last))
            first = last
        if first == len(body_lines) and len(spans) == total_parts:
            return [
                (part_no, header(part_no, total_parts, last - first) + "".join(body_lines[first:last]), last - first)
                for part_no, (first, last) in enumerate(spans, start=1)
            ]
    return []


def slice_material(index, start, end, messages, max_part_bytes):
    text, body_count, session_count = render_slice(index, start, end, messages)
    parts = []
    if len(text.encode('utf-8')) > max_part_bytes:
        parts = split_slice_parts(index, start, end, messages, max_part_bytes)
        if not parts:
            raise ValueError(f'第 {index} 段無法切成 {MAX_PARTS_PER_SLICE} 批以內且符合 --max-part-bytes')
    return text, body_count, session_count, parts


def write_private(path, text):
    # 明確拒絕 symlink 目標，避免將私人訊息寫到別處或覆蓋符號連結。
    if os.path.islink(path):
        raise OSError(errno.ELOOP, "refusing symlink target", str(path))
    directory = os.path.dirname(os.fspath(path)) or "."
    prefix = f".{os.path.basename(os.fspath(path))}."
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=prefix, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if os.path.islink(path):
            raise OSError(errno.ELOOP, "refusing symlink target", str(path))
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)


class _CcsiEventsError(RuntimeError):
    def __init__(self, returncode, stderr, yielded):
        super().__init__(f"ccsi events exit {returncode}: {stderr.strip()[:300]}")
        self.returncode = returncode
        self.stderr = stderr
        self.yielded = yielded


def _run_ccsi_events(cmd, strict=False):
    loads = json.loads
    # Route stderr to a TemporaryFile instead of PIPE so >64 KiB warnings cannot deadlock stdout.
    with tempfile.TemporaryFile(mode="w+b") as err_file, subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=err_file) as proc:
        yielded = False
        for raw_line in proc.stdout:
            yielded = True
            try:
                yield loads(raw_line)
            except UnicodeDecodeError:
                if strict:
                    raise RuntimeError('ccsi returned invalid UTF-8') from None
                try:
                    yield loads(raw_line.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
            except ValueError:
                if strict:
                    raise RuntimeError('ccsi returned invalid JSON') from None
                continue
        rc = proc.wait()
        if rc != 0:
            err_file.seek(0)
            stderr = err_file.read(4096).decode("utf-8", errors="replace")
            raise _CcsiEventsError(rc, stderr, yielded)


def ccsi_events(since, strict=False):
    binary = shutil.which("ccsi") or str(HOME / ".local" / "bin" / "ccsi")
    base_cmd = [binary, "events", "--vendor", "cc", "--since", since, "--kind", "text"]
    filtered_cmd = [*base_cmd, "--role", "user", "--exclude-subagents"]
    try:
        yield from _run_ccsi_events(filtered_cmd, strict)
    except _CcsiEventsError as err:
        # 舊版 ccsi 不支援 --role / --exclude-subagents 時自動回退至相容旗標。
        if err.returncode == 2 and not err.yielded and "unrecognized arguments" in err.stderr:
            yield from _run_ccsi_events(base_cmd, strict)
        else:
            raise


def file_events(path, strict=False):
    with open(path, encoding="utf-8", errors="strict" if strict else "replace") as f:
        for number, line in enumerate(f, 1):
            try:
                yield json.loads(line)
            except ValueError:
                if strict:
                    raise RuntimeError(f'events file contains invalid JSON at line {number}') from None
                continue


CACHE_VERSION = 1  # Bump when extraction, miner terms, or validation compatibility changes.
HABIT_CATEGORIES = {'回覆偏好', '派工習慣', '驗證姿態', '決策方式', '流程慣例', '後設偏好'}
RUN_RE = re.compile(r'incremental-[0-9a-f]{24}')
# 交集只供報告一行參考。2026-12-23 實測驗一場 Retro 收據就超過 2 分鐘，不設限會撞上呼叫端的指令逾時、整週沒報告。
OVERLAP_SECONDS = 45


def citation_index(messages):
    short = collections.Counter(m[3] for m in messages if len(m[3]) <= SHORT_MAX_CHARS)
    citations = [(m[0][:16], m[3].replace('\n', ' ⏎ ')) for m in messages if len(m[3]) > SHORT_MAX_CHARS]
    citations.extend(('檔頭統計', f'{text}×{n}') for text, n in short.most_common(TOP_SHORT))
    return citations


def valid_habits(items, minimum, limit, messages):
    if not isinstance(items, list) or len(items) > limit:
        return False
    citations = citation_index(messages)
    for item in items:
        if (not isinstance(item, dict) or set(item) != {'category', 'habit', 'count', 'evidence'}
                or item['category'] not in HABIT_CATEGORIES or not isinstance(item['habit'], str) or not item['habit'].strip()
                or type(item['count']) is not int or item['count'] < minimum
                or not isinstance(item['evidence'], list) or not 2 <= len(item['evidence']) <= 3):
            return False
        for evidence in item['evidence']:
            if (not isinstance(evidence, dict) or set(evidence) != {'ts', 'quote'}
                    or not isinstance(evidence['quote'], str) or not evidence['quote'].strip()
                    or not any(evidence['ts'] == ts and evidence['quote'] in text for ts, text in citations)):
                return False
    return True


def correct_citation_times(miner, segment):
    """就地校正抄錯的時間並回傳校正位置；引文文字對不上或不只一處時不動，留給 valid_miner 拒收。

    2026-12-22 約 820 則引文有 10 則文字正確、時間差 1～19 分鐘，一則不符就讓整週報告作廢。
    回傳值不含引文：workflow 會讓 agent 轉交它，不需要多一份使用者原文。
    """
    if segment['partition']:
        body = [m for m in segment['messages'] if len(m[3]) > SHORT_MAX_CHARS]
        short = [m for m in segment['messages'] if len(m[3]) <= SHORT_MAX_CHARS]
        groups, offset = [], 0
        for part, count in zip(miner['parts'], segment['partition'], strict=True):
            groups.append((part['part'], part['habits'], body[offset:offset + count] + ([] if offset else short)))
            offset += count
    else:
        groups = [(0, miner['habits'], segment['messages'])]
    corrections = []
    for part, items, messages in groups:
        citations = citation_index(messages)
        for i, item in enumerate(items):
            for j, evidence in enumerate(item['evidence']):
                found = {ts for ts, text in citations if evidence['quote'] in text}
                if len(found) == 1 and evidence['ts'] not in found:
                    evidence['ts'] = found.pop()
                    corrections.append({'segment': segment['index'], 'part': part, 'habit': i, 'evidence': j, 'ts': evidence['ts']})
    return corrections


def valid_miner(result, segment):
    index, messages, parts = segment['index'], segment['messages'], segment['partition']
    if not isinstance(result, dict) or result.get('segment') != index:
        return False
    if not parts:
        return set(result) == {'segment', 'habits'} and valid_habits(result['habits'], 3, 20, messages)
    if (set(result) != {'segment', 'part_count', 'parts'} or result['part_count'] != len(parts)
            or not isinstance(result['parts'], list) or len(result['parts']) != len(parts)):
        return False
    body = [m for m in messages if len(m[3]) > SHORT_MAX_CHARS]
    short = [m for m in messages if len(m[3]) <= SHORT_MAX_CHARS]
    offset = 0
    for i, (part, count) in enumerate(zip(result['parts'], parts, strict=True), 1):
        if (not isinstance(part, dict) or set(part) != {'part', 'habits'} or part['part'] != i
                or not valid_habits(part['habits'], 2, 15, body[offset:offset + count] + (short if i == 1 else []))):
            return False
        offset += count
    return offset == len(body)


def check_snapshot(snapshot):
    if (set(snapshot) != {'version', 'date', 'max_part_bytes', 'segments', 'reused', 'reuse_sources', 'states'}
            or type(snapshot['version']) is not int or snapshot['version'] != CACHE_VERSION
            or any(not isinstance(snapshot[key], list) or len(snapshot[key]) != 3 for key in ('segments', 'reused', 'reuse_sources', 'states'))):
        raise ValueError('unknown or incomplete snapshot')
    segment_bounds(snapshot['date'])
    if type(snapshot['max_part_bytes']) is not int or snapshot['max_part_bytes'] < 4000:
        raise ValueError('invalid part limit')
    return snapshot


def check_segment(directory, snapshot, index):
    segment = snapshot['segments'][index - 1]
    start, end = segment_bounds(snapshot['date'])[index - 1]
    if (set(segment) != {'index', 'start', 'end', 'messages', 'partition'}
            or (segment['index'], segment['start'], segment['end']) != (index, start, end)
            or not isinstance(segment['messages'], list)
            or not all(isinstance(m, list) and len(m) == 4 and all(isinstance(v, str) for v in m)
                       and in_segment(m, start, end) for m in segment['messages'])):
        raise ValueError('invalid frozen segment')
    text, _, _, parts = slice_material(index, start, end, segment['messages'], snapshot['max_part_bytes'])
    if [count for _, _, count in parts] != segment['partition']:
        raise ValueError('frozen partition changed')
    stem = f"{snapshot['date']}-habits-slice-{index}"
    materials = [(f'{stem}.txt', text), *((f'{stem}-part-{n}.txt', part) for n, part, _ in parts)]
    # Empty miner returns have no citations to detect a missing or replaced input file.
    if any((directory / name).is_symlink() or (directory / name).read_bytes() != content.encode('utf-8')
           for name, content in materials):
        raise ValueError('frozen slice material changed')
    return segment


def check_receipt(receipt):
    if (set(receipt) != {'version', 'miners', 'fresh'} or type(receipt['version']) is not int or receipt['version'] != CACHE_VERSION
            or any(not isinstance(receipt[key], list) or len(receipt[key]) != 3 for key in ('miners', 'fresh'))):
        raise ValueError('unknown or incomplete miner receipt')


def check_miner(snapshot, receipt, segment):
    i = segment['index'] - 1
    miner, fresh, reused = receipt['miners'][i], receipt['fresh'][i], snapshot['reused'][i]
    source = snapshot['reuse_sources'][i]
    state = snapshot['states'][i]
    if state not in ('reused', 'new', 'changed', 'unavailable') or (state == 'reused') != (reused is not None):
        raise ValueError('invalid frozen state')
    if reused is None:
        if source is not None:
            raise ValueError('unexpected reuse source')
    elif (not isinstance(source, dict) or set(source) != {'run', 'segment', 'start', 'end'}
          or not RUN_RE.fullmatch(source['run']) or source['segment'] not in (1, 2, 3)
          or (source['start'], source['end']) != (segment['start'], segment['end'])):
        raise ValueError('invalid reuse source window')
    if type(fresh) is not bool or (fresh and (miner is None or reused is not None)):
        raise ValueError('invalid miner receipt')
    if miner is not None and not valid_miner(miner, segment):
        raise ValueError('miner result or citation does not match frozen segment')
    if not fresh and miner != reused:
        raise ValueError('reused miner differs from snapshot')
    return miner, fresh


def cache_history(out_dir):
    history, unavailable = [], []
    for directory in sorted(out_dir.glob('incremental-*')):
        try:
            if directory.is_symlink() or not RUN_RE.fullmatch(directory.name):
                raise ValueError('unsupported run directory')
            snapshot_path, receipt_path = directory / 'snapshot.json', directory / 'miners.json'
            if snapshot_path.is_symlink() or receipt_path.is_symlink():
                raise ValueError('refusing symlink receipt')
            snapshot = check_snapshot(json.loads(snapshot_path.read_text(encoding='utf-8')))
            receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
            check_receipt(receipt)
        except (OSError, ValueError, TypeError, KeyError, IndexError):
            unavailable.append(directory.name)
            continue
        for index in range(1, 4):
            try:
                segment = check_segment(directory, snapshot, index)
                miner, fresh = check_miner(snapshot, receipt, segment)
                if miner is not None:
                    history.append((directory.name, segment, miner, fresh))
            except (OSError, ValueError, TypeError, KeyError, IndexError):
                unavailable.append(f'{directory.name}:segment-{index}')
    return history, unavailable


class OverlapTimeout(Exception):
    """不能是 OSError 等常見型別：verified_events 會逐場吞掉那些錯誤再跑下一場。"""


@contextlib.contextmanager
def time_limit(seconds):
    def expire(_signum, _frame):
        raise OverlapTimeout
    previous = signal.signal(signal.SIGALRM, expire)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def overlap_counts(records):
    keys = ('previous_body_messages', 'matched_body_messages', 'previous_body_reads', 'matched_body_reads')
    return {key: sum(row[key] for row in records) for key in keys}


def reading_overlap(history, slices, reports_root):
    current = [(row['start'], row['end']) for row in slices]
    assigned, counts = {}, collections.Counter()
    for _, prior, _, fresh in sorted(history, key=lambda row: (row[1]['start'], row[1]['end'])):
        if not fresh:
            continue
        original = prior['start'], prior['end']
        for stamp, session, _, text in prior['messages']:
            if len(text) <= SHORT_MAX_CHARS:
                continue
            normalized, date = parse_iso_timestamp(stamp)
            if date > current[-1][1]:
                continue
            zoned = dt.datetime.fromisoformat(stamp.strip().replace('Z', '+00:00')).tzinfo is not None
            key = session, normalized, text, zoned
            window = next((span for span in current if span[0] <= date <= span[1]), original)
            assigned.setdefault(key, window)
            counts[key] += 1

    points = collections.defaultdict(list)
    unknown = []
    if assigned:
        evidence = runpy.run_path(str(Path(__file__).with_name('distill-evidence.py')))
        correction = runpy.run_path(str(Path(__file__).with_name('correction_ledger.py')))
        retro = correction['retro_module']()
        first = min(stamp for _, stamp, _, _ in assigned)
        last = max(stamp for _, stamp, _, _ in assigned)
        start = dt.datetime.fromisoformat(first).replace(tzinfo=dt.UTC) - dt.timedelta(microseconds=1)
        end = dt.datetime.fromisoformat(last).replace(tzinfo=dt.UTC)
        try:
            with time_limit(OVERLAP_SECONDS):
                events, unknown = evidence['verified_events'](retro, reports_root, start, end, versions=True)
        except OverlapTimeout:
            events, unknown = [], ['timeout']
        for entry in events:
            event = entry['event']
            if event['human'] and event['label'] in ('user', 'user-queued'):
                when, _ = parse_iso_timestamp(event['event_time'])
                points[(event['session'], when, event['text'].strip(), True)].append(entry['references'][0])

    groups = {span: [] for span in current}
    for key, span in sorted(assigned.items()):
        groups.setdefault(span, []).append(key)
    overlap = {}
    for span, keys in groups.items():
        matches = [key for key in keys if len(points[key]) == 1]
        overlap[span] = {'start': span[0], 'end': span[1],
                         'previous_body_messages': len(keys), 'matched_body_messages': len(matches),
                         'previous_body_reads': sum(counts[key] for key in keys), 'matched_body_reads': sum(counts[key] for key in matches),
                         'status': 'observed' if keys and len(matches) == len(keys) and not unknown else 'partial',
                         'references': [points[key][0] for key in matches]}
    return [overlap.pop(span) for span in current], [overlap[span] for span in sorted(overlap)]


def incremental_plan(out_dir, slices, per_slice):
    history, unavailable = cache_history(out_dir)
    segments, reused, states, reuse_sources = [], [], [], []
    for slice_entry, msgs in zip(slices, per_slice, strict=True):
        segment = {key: slice_entry[key] for key in ('index', 'start', 'end')}
        segment['messages'] = [list(m) for m in msgs]
        segment['partition'] = [p['body_messages'] for p in slice_entry.get('parts', [])]
        segments.append(segment)
        old = [(run, prior, miner, fresh) for run, prior, miner, fresh in history
               if (prior['start'], prior['end']) == (segment['start'], segment['end'])]
        match = next((item for item in old if item[1]['messages'] == segment['messages']
                      and item[1]['partition'] == segment['partition']), None)
        if match:
            reused.append({**match[2], 'segment': segment['index']})
            reuse_sources.append({'run': match[0], 'segment': match[1]['index'], 'start': match[1]['start'], 'end': match[1]['end']})
            states.append('reused')
        else:
            reused.append(None)
            reuse_sources.append(None)
            states.append('changed' if old else 'unavailable' if unavailable else 'new')
            present = collections.Counter(tuple(m[:3]) for m in msgs)
            if any(collections.Counter(tuple(m[:3]) for m in prior['messages']) - present for _, prior, _, _ in old):
                states[-1] = 'missing'
    return segments, reused, states, unavailable, reuse_sources, history


def save_miners(out_dir, run):
    if not RUN_RE.fullmatch(run) or out_dir.is_symlink() or (out_dir / run).is_symlink():
        raise ValueError('invalid habits run')
    directory = out_dir / run
    data = json.load(sys.stdin)
    target = directory / 'miners.json'
    # Same-run retry may race with a prior save. Serialize on the immutable snapshot, then compare the receipt.
    with os.fdopen(os.open(directory / 'snapshot.json', os.O_RDONLY | os.O_NOFOLLOW), encoding='utf-8') as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        snapshot = check_snapshot(json.load(handle))
        if 'missing' in snapshot['states']:
            raise ValueError('source window is incomplete')
        check_receipt(data)
        corrections = []
        for index in range(1, 4):
            segment = check_segment(directory, snapshot, index)
            if data['fresh'][index - 1] is False and data['miners'][index - 1] is None:
                data['miners'][index - 1] = snapshot['reused'][index - 1]
            if data['fresh'][index - 1] is True and data['miners'][index - 1] is not None:
                corrections += correct_citation_times(data['miners'][index - 1], segment)
            check_miner(snapshot, data, segment)
        if target.exists():
            with os.fdopen(os.open(target, os.O_RDONLY | os.O_NOFOLLOW), encoding='utf-8') as existing:
                if json.load(existing) != data:
                    raise ValueError('miner receipt already saved with different results')
        else:
            write_private(target, json.dumps(data, ensure_ascii=False) + '\n')
    print(json.dumps({'run': run, 'saved': True, 'corrections': corrections}))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--date", default=dt.date.today().isoformat())
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    parser.add_argument("--max-part-bytes", type=int, default=MAX_PART_BYTES)
    # 測試用：讀 ndjson 檔取代 ccsi，讓切段與過濾能用固定資料驗。
    parser.add_argument("--events-file", default=None)
    parser.add_argument('--incremental', action='store_true')
    parser.add_argument('--reports-root', default=str(DEFAULT_OUT_DIR.parent / 'retro-workflow'))
    parser.add_argument('--save-run', help='Save validated miner results from JSON stdin for an incremental run')
    args = parser.parse_args(argv)
    if args.save_run:
        try:
            return save_miners(Path(args.out_dir), args.save_run)
        except (OSError, ValueError, TypeError, KeyError, IndexError) as err:
            print(f'習慣回件未保存：{err}', file=sys.stderr)
            return 2
    if args.max_part_bytes < 4_000:
        print(f"--max-part-bytes 必須 >= 4000：{args.max_part_bytes}", file=sys.stderr)
        return 2

    try:
        bounds = segment_bounds(args.date)
    except (ValueError, OverflowError):
        print(f"--date 必須是可回看 {WINDOW_DAYS} 天的 YYYY-MM-DD：{args.date}", file=sys.stderr)
        return 2

    try:
        events = file_events(args.events_file, args.incremental) if args.events_file else ccsi_events(bounds[0][0], args.incremental)
        entries = _collect_messages_with_dates(events)
    except (OSError, RuntimeError, UnicodeError) as err:
        print(f"抽取失敗：{err}", file=sys.stderr)
        return 2

    per_slice = [[] for _ in bounds]
    for _sort_key, utc_date, msg in entries:
        if utc_date is None:
            continue
        for idx, (s, e) in enumerate(bounds):
            if s <= utc_date <= e:
                per_slice[idx].append(msg)
                break
    if not any(per_slice):
        print("三段合計 0 則訊息：疑似 ccsi 索引或過濾條件壞了，不寫檔", file=sys.stderr)
        return 3

    out_dir = Path(args.out_dir)
    if out_dir.is_symlink():
        raise OSError(errno.ELOOP, "refusing symlink out_dir", str(out_dir))
    if out_dir.exists() and not out_dir.is_dir():
        raise OSError(errno.ENOTDIR, "out_dir is not a directory", str(out_dir))
    cache_root = out_dir
    run = None
    if args.incremental:
        run = 'incremental-' + secrets.token_hex(12)
        out_dir = cache_root / run
    planned_writes = []
    planned_paths = set()
    slices = []
    for i, ((start, end), msgs) in enumerate(zip(bounds, per_slice, strict=True), start=1):
        try:
            text, body_count, session_count, parts = slice_material(i, start, end, msgs, args.max_part_bytes)
        except ValueError as err:
            print(err, file=sys.stderr)
            return 2
        path = out_dir / f"{args.date}-habits-slice-{i}.txt"
        planned_writes.append((path, text))
        planned_paths.add(path)
        slice_entry = {
            "index": i,
            "start": start,
            "end": end,
            "path": str(path),
            "total_messages": len(msgs),
            "body_messages": body_count,
            "sessions": session_count,
        }
        if parts:
            parts_meta = []
            for part_no, part_text, part_body_count in parts:
                part_path = out_dir / f"{args.date}-habits-slice-{i}-part-{part_no}.txt"
                planned_writes.append((part_path, part_text))
                planned_paths.add(part_path)
                parts_meta.append({
                    "part": part_no,
                    "path": str(part_path),
                    "body_messages": part_body_count,
                })
            slice_entry["parts"] = parts_meta
        slices.append(slice_entry)

    # 預檢所有目標路徑與同日既有 part 檔，任一為 symlink 就於零寫入前拒寫。
    stale_parts = []
    for i in range(1, len(bounds) + 1):
        for existing in out_dir.glob(f"{args.date}-habits-slice-{i}-part-*.txt"):
            if existing.is_symlink():
                raise OSError(errno.ELOOP, "refusing symlink part file", str(existing))
            if existing not in planned_paths:
                stale_parts.append(existing)
    for target_path, _ in planned_writes:
        if target_path.is_symlink():
            raise OSError(errno.ELOOP, "refusing symlink target", str(target_path))

    packet = {'date': args.date, 'since': bounds[0][0], 'slices': slices}
    if run:
        segments, reused, states, unavailable, reuse_sources, history = incremental_plan(cache_root, slices, per_slice)
        overlap, historical = reading_overlap(history, slices, args.reports_root)
        if any(state != 'reused' for state in states) and any(cache_root.glob('*-habits-slice-*.txt')):
            unavailable.append('legacy slices without miner receipts')
        snapshot = {'version': CACHE_VERSION, 'date': args.date, 'max_part_bytes': args.max_part_bytes,
                    'segments': segments, 'reused': reused, 'reuse_sources': reuse_sources, 'states': states}
        planned_writes.append((out_dir / 'snapshot.json', json.dumps(snapshot, ensure_ascii=False) + '\n'))
        if all(miner is not None for miner in reused):
            receipt = {'version': CACHE_VERSION, 'miners': reused, 'fresh': [False] * len(reused)}
            planned_writes.append((out_dir / 'miners.json', json.dumps(receipt, ensure_ascii=False) + '\n'))
        overlap_path = out_dir / 'overlap.json'
        planned_writes.append((overlap_path, json.dumps({'version': CACHE_VERSION, 'segments': overlap,
                                                        'historical': historical}, ensure_ascii=False) + '\n'))
        overlap_summary = [{**overlap_counts([record]), 'status': record['status'], 'reference_path': str(overlap_path)}
                           for record in overlap]
        # 兩段沿用結果約 6 萬字，放進 stdout 會超過 agent 指令輸出上限被截斷，所以只傳路徑。
        reused_paths = [None if miner is None else out_dir / f'reused-segment-{i}.json' for i, miner in enumerate(reused, 1)]
        planned_writes.extend((path, json.dumps(miner, ensure_ascii=False, indent=1) + '\n')
                              for path, miner in zip(reused_paths, reused, strict=True) if path)
        packet['incremental'] = {'version': CACHE_VERSION, 'run': run, 'reused': [path and str(path) for path in reused_paths],
                                 'states': states, 'overlap': overlap_summary, 'unavailable': unavailable}
        if historical:
            packet['incremental']['historical_overlap'] = {
                **overlap_counts(historical), 'reference_path': str(overlap_path),
                'status': 'partial' if any(row['status'] == 'partial' for row in historical) else 'observed',
            }
        cache_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(cache_root, 0o700)
    out_dir.mkdir(mode=0o700, parents=True, exist_ok=not run)
    os.chmod(out_dir, 0o700)
    for target_path, content in planned_writes:
        write_private(target_path, content)
    for stale in stale_parts:
        with contextlib.suppress(FileNotFoundError):
            stale.unlink()
    print(json.dumps(packet, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
