#!/usr/bin/env python3
"""tool-latency-extract.py — 工具耗時週對週趨勢（2026-11-10 建，/daily-local 的 tool-latency channel）。

問題：harness 自己的腳本會隨 session 紀錄變多而越跑越慢，沒人會發現。2026-11-10 量到
/self-closeout 用的 closeout-provenance.py 每次中位數從約 4 秒爬到 12–14 秒，90 天跑了 3,860 次，
摩擦紀錄與 git 歷史都沒有任何一筆提到慢。

做法：唯讀掃主 session jsonl，tool_result 時間戳減 tool_use 時間戳，依「實際跑的腳本或程式」分組，
比較「執行日前 7 天」與「再前 7 天」，只報變慢最多的前 3 項；沒有就輸出 __SILENT__。

與 tool-reliability channel 的關係（使用者 2026-11-10 拍板另開 channel、不動 tool-reliability）：
那支 2026-08-01 決定「不收 latency」，理由一是並行工具共用時間戳會失真，二是沒門檻沒消費者就別收。
- 理由一：2026-11-10 實測最近 40 份主 session，多工具訊息 1,544 則時間戳各異、8 則相同，共用時間戳
  已不成立；但同批工具若依序執行，後面那個會吃到前面的執行時間，所以這裡只計「單獨發出」的呼叫。
- 理由二：消費者是 digest，訊號是週對週趨勢而不是絕對門檻；變慢條件只用來擋雜訊，避免每週硬湊 3 項。
機制只負責提醒；看到變慢後的深挖（量為什麼慢、最便宜修法、前後量測、證明結果不變）由使用者手動決定。

用法：
  python3 tool-latency-extract.py --report [--date YYYY-MM-DD]

--date 可回溯（例如拿舊日期驗證抓不抓得到已知的變慢）；檔案只用 mtime 擋掉不可能含視窗內事件的舊檔。
"""

import argparse
import datetime as dt
import json
import os
import pwd
import re
import shlex
import statistics
import sys
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

if getattr(sys.flags, "safe_path", False) or sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

sys.path.insert(0, str(Path(pwd.getpwuid(os.getuid()).pw_dir) / ".claude" / "scripts" / "lib"))
from ccsi_transcripts import CcsiError, TranscriptSourcesUnavailable, check_transcript_sources, list_transcripts
from session_jsonl import transcript_skip_notice, transcripts_under_root

WINDOW_DAYS = 7
CAP_SECONDS = 15 * 60
MIN_CALLS = 10
MIN_GROWTH = 0.20
MIN_EXTRA_SECONDS = 60
TOP_N = 3
TOP_TABLE = 10
# 耗時不是工具本身慢：等人回應的是人的反應時間，委派類是被委派工作的工作量
# （2026-11-10 回溯實測：沒排除時 Agent 中位數隨前景／背景派工比例從 0.2 秒跳到 33 秒，佔滿榜首）
EXCLUDED_TOOLS = {"AskUserQuestion", "ExitPlanMode", "Agent", "Task", "TaskOutput", "Workflow"}
INTERPRETERS = {"python", "python3", "bash", "sh", "zsh", "node", "bun", "deno", "ruby", "perl", "tsx", "osascript"}
PACKAGE_RUNNERS = {"pnpm", "npm", "yarn", "npx", "bunx", "uv", "uvx"}
SUBCOMMAND_TOOLS = {"git", "gh", "docker", "brew", "launchctl", "herdr", "hc", "ccsi", "semble"}
SKIP_PROGRAMS = {"cd", "set", "export", "true", ":", "pushd", "popd"}
# 常見的開場動作：後面還有別的程式就取後面那個，整串只有它們才用它們分組
PREFIX_PROGRAMS = {"echo", "printf", "mkdir", "source", "."}
SHELL_KEYWORDS = {"for", "while", "until", "if", "case", "select", "do", "then", "else", "elif", "done", "fi", "esac", "{", "}"}
# 沒有固定身分的分組：每次內容不同的即興腳本、多工具串接複合命令、迴圈、agent 自選長短的 sleep；留在總表但不參加變慢排名
# （2026-11-10 回溯 4 個週二，這幾類佔滿前 3 名，把真正變慢的 closeout-provenance.py 擠出榜外）
NO_IDENTITY = {"(loop/control)", "(compound)", "sleep", "bash (empty)"}
MIN_DELTA_SECONDS = 0.5
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
SCRIPT_EXT = re.compile(r"\.(?:py|sh|mjs|cjs|js|ts|rb|pl)$")
SUBCMD_WORD = re.compile(r"^[a-z][a-z0-9_-]{2,20}$")
VERSIONED_PYTHON3 = re.compile(r"python3\.\d+")
SHORT_FLAGS = re.compile(r"-[A-Za-z]+")
# 帶路徑／參數值的通用選項旗標不當模式分組；其餘長旗標（如 --plan vs --self-repos）代表執行模式，拆開避免雙峰混組失真
VALUE_FLAGS = {
  "--repo", "--cwd", "--dir", "--directory", "--out", "--out-dir", "--output", "--file", "--path",
  "--date", "--since", "--until", "--cursor", "--run-dir", "--fix-dir", "--ticket-file", "--worktree",
  "--model", "--workers", "--cap", "--limit", "--session", "--format", "--json", "--quiet", "--verbose",
}
SKIP_RESULT_RE = re.compile(
  r'(?:^Unreviewed\b|"status"\s*:\s*"skip"|\bskip\s+empty-diff\b|^__SILENT__\s*$)',
  re.M,
)
HEREDOC_START = re.compile(r"(?<!<)<<(?!<)-?\s*(?:'([^']+)'|\"([^\"]+)\"|([A-Za-z_][A-Za-z0-9_]*))")


def strip_heredocs(command):
  lines = command.splitlines()
  if "<<" not in command:
    return "\n".join(lines)
  out, i = [], 0
  in_single = False
  in_double = False
  while i < len(lines):
    line = lines[i]
    delims = []
    parts = []
    pos = 0
    j = 0
    escaped = False
    n = len(line)
    while j < n:
      ch = line[j]
      if escaped:
        escaped = False
        j += 1
        continue
      if not in_single and ch == "\\":
        escaped = True
        j += 1
        continue
      if not in_double and ch == "'":
        in_single = not in_single
        j += 1
        continue
      if not in_single and ch == '"':
        in_double = not in_double
        j += 1
        continue
      if not in_single and not in_double and line.startswith("<<", j):
        m = HEREDOC_START.match(line, j)
        if m:
          parts.append(line[pos:m.start()])
          pos = m.end()
          delims.append(m.group(1) or m.group(2) or m.group(3))
          j = m.end()
          continue
      j += 1
    parts.append(line[pos:])
    out.append("".join(parts))
    for delim in delims:
      i += 1
      while i < len(lines) and lines[i].strip() != delim:
        i += 1
    i += 1
  return "\n".join(out)


def parse_ts(ts):
  if not isinstance(ts, str) or not ts:
    return None
  try:
    parsed = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
  except ValueError:
    return None
  return parsed if parsed.tzinfo is not None else None


SUBSTITUTION_START = re.compile(r"\$\(|`")


def strip_substitutions(command):
  # `S=$(date +%s)` 不先拿掉會被切成 `+%s)` 這種假分組；內層常有括號（python3 -c "...(...)"），所以要成對計數
  out, end, n = [], 0, len(command)
  while match := SUBSTITUTION_START.search(command, end):
    i = match.start()
    if end < i:
      out.append(command[end:i])
    out.append("X")
    if command[i] == "$":
      depth, end = 1, match.end()
      while end < n and depth:
        depth += {"(": 1, ")": -1}.get(command[end], 0)
        end += 1
    else:
      closing = command.find("`", match.end())
      end = n if closing < 0 else closing + 1
  if not out:
    return command
  out.append(command[end:])
  return "".join(out)


SHELL_QUOTING = re.compile(r"[\\'\"]")
# Match shlex's whitespace even when the command contains Unicode whitespace.
SHELL_WORD = re.compile(r"[^ \t\r\n]+")


def _tokens(segment):
  if not SHELL_QUOTING.search(segment):
    return SHELL_WORD.findall(segment)
  try:
    return shlex.split(segment, comments=False, posix=True)
  except ValueError:
    return segment.split()


def _script_qualifier(args):
  if args and SUBCMD_WORD.match(args[0]) and args[0] not in ("true", "false"):
    return args[0]
  i = 0
  while i < len(args):
    tok = args[i]
    flag = tok.split("=", 1)[0]
    if flag in VALUE_FLAGS:
      i += 1 if "=" in tok else 2
      continue
    if flag.startswith("--") and len(flag) > 3:
      return flag
    i += 1
  return None


def _program_key(tokens):
  while tokens and (ASSIGNMENT.match(tokens[0]) or tokens[0] in ("env", "command", "time", "exec", "nohup")):
    tokens = tokens[1:]
  if not tokens:
    return None
  if tokens[0] in SHELL_KEYWORDS:
    return "(loop/control)"
  prog = os.path.basename(tokens[0])
  if prog in SKIP_PROGRAMS:
    return None
  if prog.startswith("python3.") and VERSIONED_PYTHON3.fullmatch(prog):
    prog = "python3"
  if prog in INTERPRETERS:
    if prog in ("bash", "sh", "zsh"):
      inline_flags, has_module = {"c"}, False
    elif prog in ("python", "python3"):
      inline_flags, has_module = {"c"}, True
    else:
      inline_flags, has_module = {"e"}, False
    rest = tokens[1:]
    while rest:
      tok = rest[0]
      if tok == "-" or tok.startswith("<<"):
        return f"{prog} (inline)"
      if SHORT_FLAGS.fullmatch(tok):
        last = tok[-1]
        if last in inline_flags:
          return f"{prog} (inline)"
        if has_module and last == "m":
          return f"{prog} -m {rest[1]}" if len(rest) > 1 else f"{prog} (inline)"
        rest = rest[1:]
        continue
      if tok.startswith("-"):
        rest = rest[1:]
        continue
      break
    if not rest:
      return f"{prog} (inline)"
    script = os.path.basename(rest[0])
    qual = _script_qualifier(rest[1:])
    return f"{script} {qual}" if qual else script
  if prog in PACKAGE_RUNNERS:
    rest = [t for t in tokens[1:] if not t.startswith("-")]
    if rest and rest[0] in ("run", "exec", "x"):
      rest = rest[1:]
    return f"{prog} {rest[0]}" if rest else prog
  if prog in SUBCOMMAND_TOOLS:
    rest = [t for t in tokens[1:] if not t.startswith("-")]
    if prog == "git" and len(tokens) > 2 and tokens[1] == "-C":
      rest = [t for t in tokens[3:] if not t.startswith("-")]
    return f"{prog} {rest[0]}" if rest else prog
  if "/" in tokens[0] or SCRIPT_EXT.search(prog):
    qual = _script_qualifier(tokens[1:])
    return f"{prog} {qual}" if qual else prog
  return prog


STEP_SYNTAX = re.compile(r"[\\'\"&|;\n]")


def _split_steps(command):
  steps = []
  start = resume = 0
  quote = None
  for match in STEP_SYNTAX.finditer(command):
    i = match.start()
    if i < resume:
      continue
    ch = command[i]
    if ch == "\\" and quote != "'":
      resume = i + 2
    elif ch == quote:
      quote = None
    elif quote is None:
      if ch in ("'", '"'):
        quote = ch
      elif ch in (";", "\n"):
        steps.append(command[start:i])
        start = i + 1
      elif command.startswith(("&&", "||"), i):
        steps.append(command[start:i])
        start = resume = i + 2
  steps.append(command[start:])
  return steps


def _split_pipes(step):
  if "|" not in step:
    return [step]
  parts, buf = [], []
  in_single = False
  in_double = False
  escaped = False
  i, n = 0, len(step)
  while i < n:
    ch = step[i]
    if escaped:
      buf.append(ch)
      escaped = False
      i += 1
      continue
    if not in_single and ch == "\\":
      buf.append(ch)
      escaped = True
      i += 1
      continue
    if not in_double and ch == "'":
      in_single = not in_single
      buf.append(ch)
      i += 1
      continue
    if not in_single and ch == '"':
      in_double = not in_double
      buf.append(ch)
      i += 1
      continue
    if not in_single and not in_double:
      if step.startswith("||", i):
        buf.append("||")
        i += 2
        continue
      if ch == "|":
        parts.append("".join(buf))
        buf = []
        i += 1
        continue
    buf.append(ch)
    i += 1
  parts.append("".join(buf))
  return parts


def _strip_comment(step):
  if "#" not in step:
    return step
  in_single = False
  in_double = False
  escaped = False
  for i, ch in enumerate(step):
    if escaped:
      escaped = False
      continue
    if not in_single and ch == "\\":
      escaped = True
      continue
    if not in_double and ch == "'":
      in_single = not in_single
      continue
    if not in_single and ch == '"':
      in_double = not in_double
      continue
    if not in_single and not in_double and ch == "#":
      if i == 0 or step[i - 1].isspace():
        return step[:i]
  return step


def _step_key(step):
  prefix = None
  for pipe_part in _split_pipes(_strip_comment(step)):
    pipe_part = pipe_part.strip().lstrip("(").rstrip(")").strip()
    if not pipe_part:
      continue
    key = _program_key(_tokens(pipe_part))
    if not key:
      continue
    if key in PREFIX_PROGRAMS:
      prefix = prefix or key
      continue
    return key
  return prefix


@lru_cache(maxsize=1024)
def _bash_group_key(cmd):
  raw = strip_heredocs(cmd)
  command = strip_substitutions(raw.replace("\\\n", " "))
  first_key = prefix = None
  compound = False
  for step in _split_steps(command):
    step = _strip_comment(step).strip().lstrip("(").rstrip(")").strip()
    if not step:
      continue
    key = _step_key(step)
    if not key:
      continue
    if key == "(loop/control)":
      return key
    if key in PREFIX_PROGRAMS:
      prefix = prefix or key
    elif first_key is None:
      first_key = key
    elif key != first_key:
      compound = True
  if compound:
    return "(compound)"
  return first_key or prefix or "bash (empty)"


def group_key(tool, tool_input):
  if tool != "Bash":
    return tool
  cmd = tool_input.get("command") if isinstance(tool_input, dict) else ""
  return _bash_group_key(cmd if isinstance(cmd, str) else "")


def _result_text(content):
  if isinstance(content, str):
    return content[:400]
  if isinstance(content, list):
    return "\n".join(
      str(item.get("text") or "")[:400]
      for item in content
      if isinstance(item, dict) and item.get("type") == "text"
    )
  return ""


def _is_skipped(content):
  text = _result_text(content)
  # Every SKIP_RESULT_RE alternative requires one of these case-sensitive literals.
  if "skip" in text or "__SILENT__" in text or "Unreviewed" in text:
    return SKIP_RESULT_RE.search(text) is not None
  return False


def _scan_file_raw(path):
  uses = {}
  per_message = defaultdict(set)
  results = defaultdict(list)
  skipped_or_errored = set()
  try:
    with open(path, encoding="utf-8", errors="replace") as handle:
      for index, line in enumerate(handle):
        # Result lines can carry large payloads after the type marker.
        if '"tool_result"' not in line and '"tool_use"' not in line:
          continue
        try:
          obj = json.loads(line)
        except json.JSONDecodeError:
          continue
        if not isinstance(obj, dict):
          continue
        message = obj.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("content"), list):
          continue
        ts = obj.get("timestamp")
        # CC 把同一則訊息的每個 content block 各寫一行、共用 message.id；沒有 id 的退回以行為單位
        raw_mid = message.get("id")
        if raw_mid is not None and not isinstance(raw_mid, str):
          continue
        message_id = raw_mid if raw_mid else f"line-{index}"
        for block in message["content"]:
          if not isinstance(block, dict):
            continue
          if block.get("type") == "tool_use":
            tid = block.get("id")
            if isinstance(tid, str) and tid:
              per_message[message_id].add(tid)
              name = block.get("name")
              tool_input = block.get("input") if name == "Bash" else None
              uses.setdefault(tid, (ts, name, tool_input, message_id))
          elif block.get("type") == "tool_result":
            tid = block.get("tool_use_id")
            if isinstance(tid, str) and tid:
              parsed_res = parse_ts(ts)
              if parsed_res is not None:
                results[tid].append(parsed_res)
              if block.get("is_error") or _is_skipped(block.get("content")):
                skipped_or_errored.add(tid)
  except OSError:
    return []
  out = []
  for tool_id, (ts, name, tool_input, message_id) in uses.items():
    if not isinstance(name, str) or not name:
      continue
    if len(per_message[message_id]) != 1 or name in EXCLUDED_TOOLS or tool_id in skipped_or_errored:
      continue
    if name == "Bash" and isinstance(tool_input, dict) and tool_input.get("run_in_background"):
      continue
    start = parse_ts(ts)
    if not start:
      continue
    end = None
    for stamp in results.get(tool_id, ()):
      if stamp >= start and (end is None or stamp < end):
        end = stamp
    if end is None:
      continue
    seconds = (end - start).total_seconds()
    out.append((tool_id, start, min(seconds, CAP_SECONDS), name, tool_input))
  return out


def scan_file(path):
  return [
    (tool_id, start, seconds, group_key(name, tool_input))
    for tool_id, start, seconds, name, tool_input in _scan_file_raw(path)
  ]


def collect(files, bounds):
  start, mid, end = (dt.datetime.combine(day, dt.time.min).astimezone(dt.timezone.utc) for day in bounds)
  windows = {"cur": defaultdict(list), "prev": defaultdict(list)}
  seen = set()
  for path in files:
    for tool_id, began, seconds, name, tool_input in _scan_file_raw(path):
      if tool_id in seen:
        continue
      seen.add(tool_id)
      if mid <= began < end:
        windows["cur"][group_key(name, tool_input)].append(seconds)
      elif start <= began < mid:
        windows["prev"][group_key(name, tool_input)].append(seconds)
  return windows


def p90(values):
  if not values:
    return 0.0
  ordered = sorted(values)
  return ordered[(len(ordered) * 9 + 9) // 10 - 1]


def slowdowns(windows):
  eps = 1e-9
  found = []
  for key, cur in windows["cur"].items():
    if key in NO_IDENTITY or key.endswith("(inline)"):
      continue
    prev = windows["prev"].get(key, [])
    if len(cur) < MIN_CALLS or len(prev) < MIN_CALLS:
      continue
    med_cur, med_prev = statistics.median(cur), statistics.median(prev)
    if med_prev <= 0 or med_cur + eps < med_prev * (1 + MIN_GROWTH) or (med_cur - med_prev) + eps < MIN_DELTA_SECONDS:
      continue
    extra = (med_cur - med_prev) * len(cur)
    if extra + eps < MIN_EXTRA_SECONDS:
      continue
    found.append({"key": key, "extra": extra, "n": len(cur), "med_prev": med_prev, "med_cur": med_cur, "p90": p90(cur)})
  found.sort(key=lambda row: (-row["extra"], row["key"]))
  return found[:TOP_N]


def fmt_seconds(value):
  return f"{value / 60:.1f} 分" if value >= 60 else f"{value:.1f} 秒"


def render(windows, bounds):
  rows = slowdowns(windows)
  if not rows:
    return "__SILENT__"
  start, mid, end = bounds
  last = end - dt.timedelta(days=1)
  lines = [f"## 工具耗時變慢：{mid}～{last}（對照 {start}～{mid - dt.timedelta(days=1)}）", ""]
  lines.append("**變慢最多的前 %d 項**（依「中位數增加 × 本週次數」估計多等的時間排序）" % len(rows))
  lines.append("")
  for row in rows:
    growth = row["med_cur"] / row["med_prev"] - 1
    lines.append(
      f"- `{row['key']}` 中位數 {fmt_seconds(row['med_prev'])} → {fmt_seconds(row['med_cur'])}（+{growth:.0%}），"
      f"本週 {row['n']} 次、p90 {fmt_seconds(row['p90'])}，估計本週多等 {fmt_seconds(row['extra'])}"
    )
  lines += [
    "",
    "要深挖就手動跑第 5 步：量為什麼慢、提最便宜的修法、量前後差異並證明結果不變。",
    "",
    f"<details><summary>本週總耗時前 {TOP_TABLE} 名</summary>",
    "",
    "| 分組 | 次數 | 總計 | 中位數 | p90 | 前週中位數 |",
    "|---|---|---|---|---|---|",
  ]
  ranked = sorted(
    ((key, values) for key, values in windows["cur"].items() if values),
    key=lambda kv: (-sum(kv[1]), kv[0]),
  )[:TOP_TABLE]
  for key, values in ranked:
    prev = windows["prev"].get(key)
    prev_med = fmt_seconds(statistics.median(prev)) if prev else "—"
    lines.append(
      f"| {key} | {len(values)} | {fmt_seconds(sum(values))} | {fmt_seconds(statistics.median(values))} | {fmt_seconds(p90(values))} | {prev_med} |"
    )
  lines += [
    "",
    "</details>",
    "",
    f"（方法：主 session、同一則訊息只有一個工具呼叫才計；排除背景 Bash、失敗／skip 快退、等人回應與 Agent 等委派類工具；單次上限 15 分鐘。"
    f"變慢條件：兩週各 ≥{MIN_CALLS} 次、中位數 +{MIN_GROWTH:.0%} 且 +{MIN_DELTA_SECONDS} 秒以上、估計多等 ≥{MIN_EXTRA_SECONDS} 秒；"
    "即興腳本（inline）、多工具串接（compound）、迴圈與 sleep 只列總表、不參加排名。"
    "權限確認視窗的等待無法分離，會算進耗時。）",
  ]
  return "\n".join(lines)


def main():
  parser = argparse.ArgumentParser()
  parser.add_argument("--report", action="store_true", required=True)
  parser.add_argument("--date", default=None, help="執行日（YYYY-MM-DD，預設今天）；比較的是這天之前的兩個 7 天")
  args = parser.parse_args()
  day = dt.date.fromisoformat(args.date) if args.date else dt.date.today()
  bounds = (day - dt.timedelta(days=2 * WINDOW_DAYS), day - dt.timedelta(days=WINDOW_DAYS), day)
  start = dt.datetime.combine(bounds[0], dt.time.min).astimezone(dt.timezone.utc)
  query = dict(vendors=["cc"], since=start.isoformat(), subagents="exclude")
  try:
    files = sorted(map(Path, list_transcripts(**query)), key=lambda path: (path.parent, path.name))
    if root_override := os.environ.get("TOOL_LATENCY_PROJECTS"):
      files = list(transcripts_under_root(files, Path(root_override).expanduser()))
    report = render(collect(files, bounds), bounds)
    check_transcript_sources(**query)
  except TranscriptSourcesUnavailable as error:
    print(transcript_skip_notice(error.stderr), end="")
    return 0
  except CcsiError as error:
    print(error, file=sys.stderr)
    return error.returncode
  print(report)
  return 0


if __name__ == "__main__":
  sys.exit(main())
