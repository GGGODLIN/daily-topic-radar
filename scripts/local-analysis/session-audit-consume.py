#!/usr/bin/env python3
"""session-audit 無門檻全量消費準備器與列級 consumed_at／雙軌就緒狀態管理。

為什麼用列級 consumed_at IS NULL 搭配雙軌就緒檢查（取代固定時間窗與單一自增 ID 水位線）：
- 若每次跑「過去 7 天」，不到 7 天跑兩次會重疊、超過 7 天沒跑會漏窗；重疊視窗會讓已拍板的舊發現再次進場消耗注意力；
- quality 雙軌模式下各對話副軌完審速度不同，列級 consumed_at 讓已雙軌就緒的對話先消費，尚未就緒的對話留在下輪補收而不被高 ID 跳過。
"""

import argparse
import contextlib
import importlib.util
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

CURSOR_FILENAME = "consume-cursor.json"
PENDING_FILENAME = "pending-consume.json"
DEFAULT_MAX_BATCH_BYTES = 60_000
DEFAULT_BG_MODE_FILE = Path.home() / ".magpie-machine" / "home" / ".config" / "magpie" / "bg-mode.json"
SHADOW_STARTED_AT_EPOCH = datetime.fromisoformat(
  os.environ.get("SESSION_AUDIT_SHADOW_STARTED_AT", "2026-11-15T00:00:00+08:00").replace("Z", "+00:00")
).timestamp()
PLACEHOLDER_TARGETS = frozenset({"", "unknown", "none", "n/a", "null", "-", "unspecified"})
DEFAULT_LEDGER = Path(__file__).resolve().parents[2] / "reports" / "local-analysis" / "pending-actions.jsonl"
RECONCILE_SCRIPT = Path(__file__).with_name("ledger-reconcile.py")
EMBEDDED_FINDINGS_RE = re.compile(r"<!--\s*session-audit-ledger-findings:\s*(\[.*?\])\s*-->", re.DOTALL)
REPORT_DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})-session-audit-consume\.md$")
PRETOOLUSE_BLOCK_RE = re.compile(
  r"(?:^|\n)\s*(?:(?:Hook\s+)?PreToolUse:[^\n]*hook error:|<tool_use_error>Blocked:)",
)


def write_json_atomic(target: Path, payload: dict) -> None:
  tmp_path = target.with_name(f".{target.name}.tmp")
  tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
  os.replace(tmp_path, target)


def load_cursor(state_dir: Path) -> dict:
  cursor_path = state_dir / CURSOR_FILENAME
  if not cursor_path.is_file():
    return {
      "last_finding_id": 0,
      "last_rule_tag_id": 0,
      "updated_at": None,
      "history": [],
    }
  return json.loads(cursor_path.read_text(encoding="utf-8"))


def save_cursor(state_dir: Path, finding_id: int, rule_tag_id: int, report_path: str, note: str = "") -> dict:
  cursor = load_cursor(state_dir)
  prev_f = int(cursor.get("last_finding_id") or 0)
  prev_r = int(cursor.get("last_rule_tag_id") or 0)
  now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
  entry = {
    "consumed_at": now_iso,
    "from_finding_id": prev_f,
    "to_finding_id": finding_id,
    "from_rule_tag_id": prev_r,
    "to_rule_tag_id": rule_tag_id,
    "report_path": report_path,
    "note": note,
  }
  history = list(cursor.get("history") or [])
  history.append(entry)
  updated = {
    "last_finding_id": max(prev_f, finding_id),
    "last_rule_tag_id": max(prev_r, rule_tag_id),
    "updated_at": now_iso,
    "consumed_migrated": True,
    "history": history,
  }
  write_json_atomic(state_dir / CURSOR_FILENAME, updated)
  return updated


def load_rule_why_map(state_dir: Path) -> dict:
  wf_path = state_dir / "friction" / "workflow-general.md"
  rule_why = {}
  if not wf_path.is_file():
    return rule_why
  for line in wf_path.read_text(encoding="utf-8", errors="replace").splitlines():
    if line.startswith("- ") and "source_ref=rule:" in line:
      m_id = re.search(r"@([0-9a-f]{16})", line)
      m_why = re.search(r'why="([^"]+)"', line)
      if m_id and m_why:
        rule_why[m_id.group(1)] = m_why.group(1)
  return rule_why


def one_line(text: str, limit: int = 300) -> str:
  clean = (text or "").replace("\n", " ").replace("\r", " ").strip()
  return clean[:limit]


def table_columns(cur: sqlite3.Cursor, table_name: str) -> set:
  rows = cur.execute(f"PRAGMA table_info({table_name})").fetchall()
  return {row[1] for row in rows}


def table_exists(cur: sqlite3.Cursor, table_name: str) -> bool:
  row = cur.execute(
    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
    (table_name,),
  ).fetchone()
  return row is not None


def read_bg_mode(path: str) -> str:
  target = Path(path).expanduser() if path else DEFAULT_BG_MODE_FILE
  try:
    data = json.loads(target.read_text(encoding="utf-8"))
  except (OSError, ValueError):
    return "quality"
  if isinstance(data, dict) and data.get("mode") == "eco":
    return "eco"
  return "quality"


def load_shadow_status_map(cur: sqlite3.Cursor) -> tuple[bool, dict]:
  if not table_exists(cur, "shadow_cursors"):
    return False, {}
  status_map = {}
  for inode, generation, status in cur.execute("SELECT inode, generation, status FROM shadow_cursors").fetchall():
    status_map.setdefault((inode, int(generation)), []).append(status)
  return True, status_map


def is_source_ready(
  inode: str,
  generation: int,
  source_mtime: float,
  has_shadow: bool,
  shadow_map: dict,
  bg_mode: str | None,
) -> bool:
  if not has_shadow:
    return True
  statuses = shadow_map.get((inode, int(generation)), [])
  if "pending" in statuses:
    return False
  if statuses:
    return True
  return not (bg_mode == "quality" and source_mtime >= SHADOW_STARTED_AT_EPOCH)


def ensure_consume_schema(conn: sqlite3.Connection, state_dir: Path) -> None:
  cur = conn.cursor()
  changed = False
  if table_exists(cur, "findings") and "consumed_at" not in table_columns(cur, "findings"):
    conn.execute("ALTER TABLE findings ADD COLUMN consumed_at TEXT DEFAULT NULL")
    changed = True
  if table_exists(cur, "rule_tags") and "consumed_at" not in table_columns(cur, "rule_tags"):
    conn.execute("ALTER TABLE rule_tags ADD COLUMN consumed_at TEXT DEFAULT NULL")
    changed = True

  cursor = load_cursor(state_dir)
  legacy_f = int(cursor.get("last_finding_id") or 0)
  legacy_r = int(cursor.get("last_rule_tag_id") or 0)
  migrated_now = False
  if not cursor.get("consumed_migrated") and (legacy_f > 0 or legacy_r > 0):
    now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    has_shadow, shadow_map = load_shadow_status_map(cur)
    ready_sources = {
      (ino, int(gen))
      for ino, gen, smtime in cur.execute(
        "SELECT inode, generation, mtime FROM sources WHERE status IN ('complete', 'partial')"
      ).fetchall()
      if is_source_ready(ino, int(gen), float(smtime or 0.0), has_shadow, shadow_map, None)
    }
    if legacy_f > 0 and table_exists(cur, "findings"):
      cand_f = cur.execute(
        "SELECT id, inode, generation FROM findings WHERE consumed_at IS NULL AND id <= ?",
        (legacy_f,),
      ).fetchall()
      stamp_f = [fid for fid, ino, gen in cand_f if (ino, int(gen)) in ready_sources]
      for i in range(0, len(stamp_f), 500):
        chunk = stamp_f[i : i + 500]
        marks = ",".join("?" for _ in chunk)
        conn.execute(f"UPDATE findings SET consumed_at = ? WHERE id IN ({marks}) AND consumed_at IS NULL", (now_iso, *chunk))
    if legacy_r > 0 and table_exists(cur, "rule_tags"):
      cand_rt = cur.execute(
        "SELECT id, inode, generation FROM rule_tags WHERE consumed_at IS NULL AND id <= ?",
        (legacy_r,),
      ).fetchall()
      stamp_rt = [rtid for rtid, ino, gen in cand_rt if (ino, int(gen)) in ready_sources]
      for i in range(0, len(stamp_rt), 500):
        chunk = stamp_rt[i : i + 500]
        marks = ",".join("?" for _ in chunk)
        conn.execute(f"UPDATE rule_tags SET consumed_at = ? WHERE id IN ({marks}) AND consumed_at IS NULL", (now_iso, *chunk))
    changed = True
    migrated_now = True

  if changed:
    conn.commit()
  if migrated_now:
    cursor["consumed_migrated"] = True
    write_json_atomic(state_dir / CURSOR_FILENAME, cursor)


def _normalize_premerge_key(item: dict) -> str | None:
  raw_target = " ".join(str(item.get("target") or "").strip().lower().split())
  if raw_target not in PLACEHOLDER_TARGETS:
    return f"t:{raw_target}"
  raw_cat = " ".join(str(item.get("category") or "").strip().lower().split())
  if raw_cat not in PLACEHOLDER_TARGETS:
    return f"c:{raw_cat}"
  return None


def premerge_cross_lane_findings(items: list) -> list:
  if not items:
    return []

  def item_sort_key(it: dict):
    inode = str(it.get("inode") or "")
    gen = int(it.get("generation") or 0)
    key = _normalize_premerge_key(it) or ""
    line = int(it.get("source_line") or 0)
    lane = str(it.get("lane") or "primary")
    fid = int(it.get("id") or 0)
    return (inode, gen, key, line, 0 if lane == "primary" else 1, lane, fid)

  sorted_items = sorted((dict(it) for it in items), key=item_sort_key)

  def collect_raw_ids(cluster: list) -> list:
    ids = set()
    for member in cluster:
      rids = member.get("raw_ids")
      if isinstance(rids, list) and rids:
        ids.update(rids)
      elif "id" in member:
        ids.add(member["id"])
    return sorted(ids)

  merged = []
  n = len(sorted_items)
  idx = 0
  while idx < n:
    curr = sorted_items[idx]
    key = _normalize_premerge_key(curr)
    if key is None:
      curr["raw_ids"] = collect_raw_ids([curr])
      merged.append(curr)
      idx += 1
      continue

    group_id = (str(curr.get("inode") or ""), int(curr.get("generation") or 0), key)
    group_end = idx + 1
    while group_end < n:
      nxt = sorted_items[group_end]
      nxt_gid = (str(nxt.get("inode") or ""), int(nxt.get("generation") or 0), _normalize_premerge_key(nxt))
      if nxt_gid != group_id:
        break
      group_end += 1

    pos = idx
    while pos < group_end:
      anchor = sorted_items[pos]
      anchor_line = int(anchor.get("source_line") or 0)
      anchor_lane = str(anchor.get("lane") or "primary")
      win_end = pos + 1
      has_cross_lane = False
      while win_end < group_end:
        cand = sorted_items[win_end]
        if int(cand.get("source_line") or 0) - anchor_line > 15:
          break
        if str(cand.get("lane") or "primary") != anchor_lane:
          has_cross_lane = True
        win_end += 1

      if not has_cross_lane:
        anchor["raw_ids"] = collect_raw_ids([anchor])
        merged.append(anchor)
        pos += 1
      else:
        cluster = sorted_items[pos:win_end]
        rep = dict(cluster[0])
        rep["raw_ids"] = collect_raw_ids(cluster)
        merged.append(rep)
        pos = win_end

    idx = group_end

  merged.sort(
    key=lambda it: (
      int(it.get("id") or 0),
      str(it.get("inode") or ""),
      int(it.get("generation") or 0),
      int(it.get("source_line") or 0),
      str(it.get("lane") or "primary"),
    )
  )
  return merged


def render_finding_entry(item: dict) -> str:
  return (
    f"## F{item['id']} | target={item['target']} | cls={item['cls']} | src={item['source']}\n"
    f"- observation: {item['observation']}\n"
    f"- check: {item['check_direction']}\n"
    f"- quote: {item['quote']}\n"
  )


def render_batch_markdown(batch_id: str, chunk: list) -> str:
  lines = [
    f"# Session-Audit Findings Batch {batch_id}",
    f"- finding_count: {len(chunk)}",
    f"- id_range: {chunk[0]['id']}..{chunk[-1]['id']}",
    "",
  ]
  for item in chunk:
    lines.append(render_finding_entry(item))
  return "\n".join(lines)


def slice_finding_batches(
  dedup_findings: list,
  batch_size: int,
  max_batch_bytes: int = DEFAULT_MAX_BATCH_BYTES,
) -> list:
  item_cap = max(1, int(batch_size or 280))
  byte_cap = max(1, int(max_batch_bytes or DEFAULT_MAX_BATCH_BYTES))
  sliced = []
  current_chunk = []
  entries_utf8_sum = 0

  def flush_current():
    nonlocal current_chunk, entries_utf8_sum
    if not current_chunk:
      return
    b_id = f"B{len(sliced) + 1:02d}"
    content = render_batch_markdown(b_id, current_chunk)
    utf8_len = len(content.encode("utf-8"))
    sliced.append((b_id, current_chunk, content, utf8_len))
    current_chunk = []
    entries_utf8_sum = 0

  for item in dedup_findings:
    entry_utf8_len = len(render_finding_entry(item).encode("utf-8"))
    if not current_chunk:
      current_chunk = [item]
      entries_utf8_sum = entry_utf8_len
      continue
    next_b_id = f"B{len(sliced) + 1:02d}"
    next_count = len(current_chunk) + 1
    header_prefix = (
      f"# Session-Audit Findings Batch {next_b_id}\n"
      f"- finding_count: {next_count}\n"
      f"- id_range: {current_chunk[0]['id']}..{item['id']}\n"
    )
    candidate_bytes = len(header_prefix.encode("utf-8")) + next_count + entries_utf8_sum + entry_utf8_len
    if len(current_chunk) >= item_cap or candidate_bytes > byte_cap:
      flush_current()
      current_chunk = [item]
      entries_utf8_sum = entry_utf8_len
    else:
      current_chunk.append(item)
      entries_utf8_sum += entry_utf8_len

  flush_current()
  return sliced


def transcript_block_text(block) -> str:
  if isinstance(block, str):
    return block
  if not isinstance(block, dict):
    return ""
  if block.get("type") == "tool_use":
    return json.dumps(block.get("input"), ensure_ascii=False)
  value = block.get("content") if block.get("type") == "tool_result" else block.get("text")
  if isinstance(value, str):
    return value
  if isinstance(value, list):
    parts = [part if isinstance(part, str) else part.get("text") for part in value if isinstance(part, (str, dict))]
    return "\n".join(part for part in parts if isinstance(part, str))
  return ""


def transcript_tool_id(role: str, block) -> str:
  tool_id = None
  if isinstance(block, dict):
    if role == "assistant" and block.get("type") == "tool_use":
      tool_id = block.get("id")
    elif role == "user" and block.get("type") == "tool_result":
      tool_id = block.get("tool_use_id")
  return tool_id if isinstance(tool_id, str) and tool_id else "-"


def classify_rule_tag_execution(cur: sqlite3.Cursor, rt_rows: list) -> dict:
  required_seg_cols = {"inode", "generation", "line", "byte_offset", "role", "tool_use_id"}
  has_segments = required_seg_cols.issubset(table_columns(cur, "segments"))
  line_events = {}
  event_status = {}
  blocks_at_offset = {}
  statuses = {}

  def read_blocks_at(spath: str, byte_offset: int) -> list:
    cache_key = (spath, byte_offset)
    if cache_key not in blocks_at_offset:
      blocks = []
      try:
        with Path(spath).open("rb") as fh:
          fh.seek(byte_offset)
          obj = json.loads(fh.readline().decode("utf-8", errors="replace"))
        msg = obj.get("message") if isinstance(obj, dict) else None
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list):
          blocks = content
      except (OSError, ValueError):
        pass
      blocks_at_offset[cache_key] = blocks
    return blocks_at_offset[cache_key]

  def status_for_event(inode, gen, spath, tuid):
    key = (inode, gen, spath, tuid)
    if key not in event_status:
      call_lines = set()
      result_lines = set()
      status = "unverified"
      rows = cur.execute(
        """
        SELECT DISTINCT role, line, byte_offset
        FROM segments
        WHERE inode = ? AND generation = ? AND tool_use_id = ? AND role IN ('assistant', 'user')
        """,
        (inode, gen, tuid),
      ).fetchall()
      for role, line, boff in rows:
        for block in read_blocks_at(spath, int(boff)):
          if transcript_tool_id(role, block) != tuid:
            continue
          if role == "assistant":
            call_lines.add(line)
          elif block.get("is_error") is True and PRETOOLUSE_BLOCK_RE.search(transcript_block_text(block)):
            status = "gate_blocked"
          elif block.get("is_error", False) is False and isinstance(block.get("content"), (str, list)):
            result_lines.add(line)
      if status != "gate_blocked" and len(call_lines) == 1 and max(result_lines, default=0) > min(call_lines):
        status = "executed"
      event_status[key] = status
    return event_status[key]

  for rtid, _rpath, _rhead, _rid, quote, _ctime, inode, _scls, gen, sline, spath in rt_rows:
    status = "unverified"
    if PRETOOLUSE_BLOCK_RE.search(quote or ""):
      status = "gate_blocked"
    elif has_segments and sline and spath:
      loc_key = (inode, gen, sline)
      if loc_key not in line_events:
        rows = cur.execute(
          """
          SELECT DISTINCT role, byte_offset, tool_use_id
          FROM segments
          WHERE inode = ? AND generation = ? AND line = ? AND tool_use_id != '-'
          """,
          (inode, gen, sline),
        ).fetchall()
        candidates = {tuid: status_for_event(inode, gen, spath, tuid) for _, _, tuid in rows}
        line_blocks = [
          (transcript_tool_id(role, block), transcript_block_text(block))
          for role, boff in {(role, boff) for role, boff, _ in rows}
          for block in read_blocks_at(spath, int(boff))
        ]
        line_events[loc_key] = candidates, line_blocks
      candidates, line_blocks = line_events[loc_key]
      # 同一行可能有多個工具和文字區塊；不能把另一區塊的回件當成這段引文的證據。
      matching_ids = {tuid for tuid, text in line_blocks if quote and quote in text}
      if len(matching_ids) == 1:
        status = candidates.get(matching_ids.pop(), "unverified")
      elif not matching_ids and len(line_blocks) == 1 and "gate_blocked" in candidates.values():
        # 單一來源區塊仍沿用回件攔截判法，即使引文經遮罩後無法與原文比對。
        status = "gate_blocked"
    statuses[rtid] = status

  return statuses


def cmd_prepare(args: argparse.Namespace) -> int:
  state_dir = Path(args.state).expanduser().resolve()
  out_dir = Path(args.out_dir).expanduser().resolve()
  db_path = state_dir / "state.sqlite"
  if not db_path.is_file():
    print(json.dumps({"ok": False, "reason": "state-sqlite-missing", "path": str(db_path)}))
    return 1

  with contextlib.closing(sqlite3.connect(db_path)) as conn:
    conn.execute("PRAGMA busy_timeout=30000")
    ensure_consume_schema(conn, state_dir)

    cursor = load_cursor(state_dir)
    min_finding_id = args.after_finding_id if args.after_finding_id is not None else int(cursor.get("last_finding_id") or 0)
    min_rule_tag_id = args.after_rule_tag_id if args.after_rule_tag_id is not None else int(cursor.get("last_rule_tag_id") or 0)
    since_mtime = float(args.since_mtime or 0.0)
    since_iso = args.since_iso or ""
    bg_mode = read_bg_mode(args.bg_mode_file)

    cur = conn.cursor()
    has_shadow, shadow_map = load_shadow_status_map(cur)
    f_cols = table_columns(cur, "findings")
    lane_expr = "COALESCE(NULLIF(f.lane, ''), 'primary')" if "lane" in f_cols else "'primary'"
    latest_lane_clause = (
      f"AND COALESCE(NULLIF(latest.lane, ''), 'primary') = {lane_expr}" if "lane" in f_cols else ""
    )
    iref_expr = "COALESCE(NULLIF(f.issue_ref, ''), f.inode || ':' || f.source_line)"
    latest_recurrence_expr = "latest.independent_recurrence" if "independent_recurrence" in f_cols else "0"

    f_params = []
    after_f_clause = ""
    if args.after_finding_id is not None:
      after_f_clause = "AND f.id > ?"
      f_params.append(args.after_finding_id)
    f_params.append(since_mtime)

    # A consumed or out-of-slice update can still determine the issue's current status.
    raw_f_rows = cur.execute(
      f"""
      SELECT f.id, s.path, s.classification, f.source_line, f.target,
             f.observation, f.check_direction, f.quote,
             {iref_expr} AS iref,
             f.inode, f.generation, {lane_expr} AS lane, s.mtime
      FROM findings f
      JOIN sources s ON s.inode = f.inode AND s.generation = f.generation
      WHERE s.included = 1
        AND s.status IN ('complete', 'partial')
        AND f.status = 'unresolved'
        AND f.consumed_at IS NULL
        {after_f_clause}
        AND s.mtime >= ?
        AND NOT (
          SELECT latest.status IS 'resolved' AND {latest_recurrence_expr} IS 0
          FROM findings latest
          WHERE latest.inode = f.inode AND latest.generation = f.generation
            AND COALESCE(NULLIF(latest.issue_ref, ''), latest.inode || ':' || latest.source_line) = {iref_expr}
            {latest_lane_clause}
          ORDER BY latest.id DESC
          LIMIT 1
        )
      ORDER BY f.id ASC
      """,
      tuple(f_params),
    ).fetchall()

    f_rows = [
      row for row in raw_f_rows
      if is_source_ready(row[9], int(row[10]), float(row[12] or 0.0), has_shadow, shadow_map, bg_mode)
    ]

    iref_groups = {}
    dedup_order = []
    max_finding_id = min_finding_id
    for row in f_rows:
      fid, spath, scls, sline, target, obs, direction, quote, iref, inode, gen, lane, _smtime = row
      if fid > max_finding_id:
        max_finding_id = fid
      gkey = (lane, iref)
      if gkey in iref_groups:
        iref_groups[gkey]["raw_ids"].append(fid)
        continue
      short_path = re.sub(r"^/Users/[^/]+/", "~/", spath or "")
      entry = {
        "id": fid,
        "inode": inode,
        "generation": int(gen),
        "lane": lane,
        "source_line": int(sline),
        "source": f"{short_path}:{sline}",
        "cls": scls,
        "target": one_line(target, 120),
        "observation": one_line(obs, 260),
        "check_direction": one_line(direction, 180),
        "quote": one_line(quote, 180),
        "raw_ids": [fid],
      }
      iref_groups[gkey] = entry
      dedup_order.append(entry)

    dedup_findings = premerge_cross_lane_findings(dedup_order)
    for item in dedup_findings:
      for rid in item.get("raw_ids") or [item["id"]]:
        if int(rid) > max_finding_id:
          max_finding_id = int(rid)

    rt_cols = table_columns(cur, "rule_tags")
    rt_line_expr = "rt.source_line" if "source_line" in rt_cols else "0"
    rt_params = []
    after_rt_clause = ""
    if args.after_rule_tag_id is not None:
      after_rt_clause = "AND rt.id > ?"
      rt_params.append(args.after_rule_tag_id)
    rt_params.extend([since_iso, since_iso])

    raw_rt_rows = cur.execute(
      f"""
      SELECT rt.id, rt.rule_path, rt.rule_heading, rt.rule_id, rt.quote,
             rt.conversation_time, s.inode, s.classification,
             rt.generation, {rt_line_expr} AS source_line, s.path, s.mtime
      FROM rule_tags rt
      JOIN sources s ON s.inode = rt.inode AND s.generation = rt.generation
      WHERE s.included = 1
        AND s.status IN ('complete', 'partial')
        AND rt.verdict = 'violated'
        AND rt.consumed_at IS NULL
        {after_rt_clause}
        AND (? = '' OR rt.conversation_time >= ?)
      ORDER BY rt.id ASC
      """,
      tuple(rt_params),
    ).fetchall()
    rt_rows = [
      row[:11] for row in raw_rt_rows
      if is_source_ready(row[6], int(row[8]), float(row[11] or 0.0), has_shadow, shadow_map, bg_mode)
    ]
    rt_statuses = classify_rule_tag_execution(cur, rt_rows)

  prepared_rule_tag_ids = [row[0] for row in rt_rows]
  finding_groups = [
    {"rep_id": int(it["id"]), "raw_ids": [int(x) for x in it.get("raw_ids") or [it["id"]]]}
    for it in dedup_findings
  ]
  pending_payload = {
    "prepared_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "finding_groups": finding_groups,
    "rule_tag_ids": prepared_rule_tag_ids,
  }
  write_json_atomic(state_dir / PENDING_FILENAME, pending_payload)

  rule_why = load_rule_why_map(state_dir)
  max_rule_tag_id = min_rule_tag_id
  rule_groups = {}
  status_totals = dict.fromkeys(("executed", "gate_blocked", "unverified"), 0)
  for rtid, rpath, rhead, rid, quote, _ctime, inode, scls, _gen, _sline, _spath in rt_rows:
    if rtid > max_rule_tag_id:
      max_rule_tag_id = rtid
    status = rt_statuses[rtid]
    status_totals[status] += 1
    why_text = rule_why.get(rid, f"{rpath} > {rhead} (@{rid[:8]})")
    key = why_text if rid in rule_why else rid
    grp = rule_groups.setdefault(key, {
      "rule_path": rpath,
      "rule_heading": rhead,
      "rule_ids": set(),
      "rule_text": why_text,
      "hits": 0,
      "executed_hits": 0,
      "gate_blocked_hits": 0,
      "unverified_hits": 0,
      "inodes": set(),
      "main_inodes": set(),
      "executed_inodes": set(),
      "executed_main_inodes": set(),
      "executed_quotes": [],
      "blocked_quotes": [],
      "unverified_quotes": [],
    })
    grp["rule_ids"].add(rid)
    grp["hits"] += 1
    grp["inodes"].add(inode)
    if scls == "human-main":
      grp["main_inodes"].add(inode)
    grp[f"{status}_hits"] += 1
    q_clean = one_line(quote, 140)
    if status == "gate_blocked":
      quotes, quote_limit = grp["blocked_quotes"], 2
    elif status == "executed":
      grp["executed_inodes"].add(inode)
      if scls == "human-main":
        grp["executed_main_inodes"].add(inode)
      quotes, quote_limit = grp["executed_quotes"], 3
    else:
      quotes, quote_limit = grp["unverified_quotes"], 2
    if q_clean and len(quotes) < quote_limit and q_clean not in quotes:
      quotes.append(q_clean)

  out_dir.mkdir(parents=True, exist_ok=True)
  batch_size = int(args.batch_size or 280)
  max_batch_bytes = int(getattr(args, "max_batch_bytes", None) or DEFAULT_MAX_BATCH_BYTES)
  batches = []
  for b_id, chunk, content, utf8_len in slice_finding_batches(dedup_findings, batch_size, max_batch_bytes):
    b_path = out_dir / f"findings-{b_id}.md"
    b_path.write_text(content, encoding="utf-8")
    batches.append({
      "batch_id": b_id,
      "path": str(b_path),
      "finding_count": len(chunk),
      "first_finding_id": chunk[0]["id"],
      "last_finding_id": chunk[-1]["id"],
      "chars": len(content),
      "bytes": utf8_len,
    })

  sorted_rules = sorted(
    rule_groups.values(),
    key=lambda g: (
      -len(g["executed_main_inodes"]),
      -len(g["executed_inodes"]),
      -g["executed_hits"],
      -len(g["main_inodes"]),
      -len(g["inodes"]),
      -g["hits"],
    ),
  )
  rt_range = f"{min(prepared_rule_tag_ids)}..{max(prepared_rule_tag_ids)}" if prepared_rule_tag_ids else f"{min_rule_tag_id + 1}..{max_rule_tag_id}"
  rules_md_lines = [
    "# Session-Audit Rule Violations Summary",
    f"- total_violation_tags: {len(rt_rows)}",
    f"- executed_violation_tags: {status_totals['executed']}",
    f"- gate_blocked_unexecuted_tags: {status_totals['gate_blocked']}",
    f"- unverified_tags: {status_totals['unverified']}",
    f"- distinct_merged_rules: {len(sorted_rules)}",
    f"- rule_tag_id_range: {rt_range}",
    "- execution_note: executed 有同一工具事件的非錯誤回件，證明工具執行，不代表工具聲稱的外部結果已確認；gate_blocked 表示既有 PreToolUse gate 當場攔下，不是無防護繞過；unverified 表示僅有文字主張或缺乏可對應的執行證據，不得算為實際執行。優先審視 executed > 0 的規則。",
    "",
  ]
  for r_idx, g in enumerate(sorted_rules, 1):
    rids = ",".join(sorted(r[:8] for r in g["rule_ids"]))
    executed, blocked, unverified = g["executed_hits"], g["gate_blocked_hits"], g["unverified_hits"]
    if blocked == g["hits"]:
      exec_status = f"all_blocked_by_pretooluse_gate（全數 {blocked} 筆皆被攔下未執行）"
    elif executed == g["hits"]:
      exec_status = f"executed_only（全數 {executed} 筆皆有執行證據）"
    elif unverified == g["hits"]:
      exec_status = f"unverified_only（全數 {unverified} 筆皆無足夠執行證據）"
    else:
      exec_status = f"mixed（有執行證據 {executed} 筆；已攔下 {blocked} 筆；未驗證 {unverified} 筆）"
    quote_lines = [f"- sample_quote [executed]: {q}" for q in g["executed_quotes"]]
    quote_lines.extend(f"- sample_quote [blocked_by_pretooluse_gate]: {q}" for q in g["blocked_quotes"])
    quote_lines.extend(f"- sample_quote [unverified]: {q}" for q in g["unverified_quotes"])
    rules_md_lines.append(
      f"## R{r_idx:02d} | main_sessions={len(g['main_inodes'])} (executed={len(g['executed_main_inodes'])}) | all_files={len(g['inodes'])} | hits={g['hits']} (executed={executed}, gate_blocked={blocked}, unverified={unverified}) | {g['rule_path']} > {g['rule_heading']} ({rids})\n"
      f"- rule_text: {g['rule_text']}\n"
      f"- execution_status: {exec_status}\n"
      + ("\n".join(quote_lines) + "\n" if quote_lines else "")
    )
  rules_path = out_dir / "rule-violations.md"
  rules_content = "\n".join(rules_md_lines)
  rules_path.write_text(rules_content, encoding="utf-8")

  manifest = {
    "ok": True,
    "state_dir": str(state_dir),
    "out_dir": str(out_dir),
    "cursor_before": {
      "last_finding_id": min_finding_id,
      "last_rule_tag_id": min_rule_tag_id,
    },
    "cursor_candidate": {
      "last_finding_id": max_finding_id,
      "last_rule_tag_id": max_rule_tag_id,
    },
    "raw_finding_rows": len(f_rows),
    "dedup_finding_count": len(dedup_findings),
    "batch_count": len(batches),
    "batches": batches,
    "rule_violation_rows": len(rt_rows),
    "executed_rule_violation_rows": status_totals["executed"],
    "gate_blocked_rule_violation_rows": status_totals["gate_blocked"],
    "unverified_rule_violation_rows": status_totals["unverified"],
    "distinct_merged_rules": len(sorted_rules),
    "rules_summary_path": str(rules_path),
    "rules_summary_chars": len(rules_content),
  }
  manifest_path = out_dir / "manifest.json"
  manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
  print(json.dumps(manifest, ensure_ascii=False))
  return 0


def sanitize_source_key(raw_key: str, fallback_idx: int, date_str: str) -> str:
  prefix = "session-audit-consume:"
  suffix = (raw_key or "").strip().lower().removeprefix(prefix)
  suffix = re.sub(r"[^a-z0-9:._-]+", "-", suffix)[:128 - len(prefix)].rstrip("-._:")
  if not suffix:
    suffix = f"{date_str}-{fallback_idx}"
  return prefix + suffix


def extract_findings_from_report(report_path: str) -> list:
  if not report_path:
    return []
  p = Path(report_path).expanduser()
  if not p.is_file():
    raise ValueError(f"report file not found: {report_path}")
  text = p.read_text(encoding="utf-8", errors="replace")
  m = EMBEDDED_FINDINGS_RE.search(text)
  if not m:
    raise ValueError(f"missing embedded session-audit-ledger-findings marker in {report_path}")
  data = json.loads(m.group(1))
  if not isinstance(data, list):
    raise ValueError("embedded session-audit-ledger-findings must be a JSON array")
  return data


def ingest_findings_to_ledger(raw_items: list, ledger_path: Path, date_str: str) -> int:
  if not raw_items:
    return 0
  ledger_path.parent.mkdir(parents=True, exist_ok=True)
  if not ledger_path.exists():
    ledger_path.write_text("", encoding="utf-8")

  existing_by_title = {}
  existing_by_source_key = {}
  for line in ledger_path.read_text(encoding="utf-8").splitlines():
    line = line.strip()
    if not line:
      continue
    row = json.loads(line)
    title = row.get("title")
    skey = row.get("source_key")
    if title:
      existing_by_title[title] = row
    if skey:
      existing_by_source_key[skey] = row

  payload = []
  seen_keys = set()
  for idx, item in enumerate(raw_items, 1):
    if not isinstance(item, dict):
      continue
    title = (item.get("title") or "").strip()
    if not title:
      continue
    skey = sanitize_source_key(item.get("source_key") or "", idx, date_str)
    if skey in seen_keys:
      continue
    seen_keys.add(skey)
    note = (item.get("note") or "").strip()
    match_title = item.get("match")
    if not match_title:
      if skey in existing_by_source_key:
        match_title = existing_by_source_key[skey].get("title")
      elif title in existing_by_title:
        match_title = title
    payload.append({
      "title": title,
      "match": match_title,
      "channel": "session-audit-consume",
      "source_key": skey,
      "note": note,
    })

  if not payload:
    return 0

  with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".json", delete=False) as tf:
    json.dump(payload, tf, ensure_ascii=False, indent=2)
    tmp_json = tf.name
  try:
    proc = subprocess.run(
      [
        sys.executable,
        str(RECONCILE_SCRIPT),
        "--date",
        date_str,
        "--ledger",
        str(ledger_path),
        "--findings",
        tmp_json,
        "--apply",
        "--no-health",
      ],
      text=True,
      capture_output=True,
      check=False,
    )
    if proc.returncode != 0:
      sys.stderr.write(proc.stderr or proc.stdout or "ledger-reconcile failed\n")
      raise RuntimeError(f"ledger-reconcile exited with {proc.returncode}")
  finally:
    with contextlib.suppress(FileNotFoundError):
      os.unlink(tmp_json)
  return len(payload)


def stamp_consumed_rows(state_dir: Path, finding_id: int, rule_tag_id: int, now_iso: str) -> None:
  db_path = state_dir / "state.sqlite"
  pending_path = state_dir / PENDING_FILENAME
  if not db_path.is_file() or not pending_path.is_file():
    return
  with contextlib.closing(sqlite3.connect(db_path)) as conn:
    conn.execute("PRAGMA busy_timeout=30000")
    ensure_consume_schema(conn, state_dir)
    cur = conn.cursor()

    pending = json.loads(pending_path.read_text(encoding="utf-8"))
    groups = pending.get("finding_groups") or []
    stamp_groups = [g for g in groups if int(g["rep_id"]) <= finding_id]
    rem_groups = [g for g in groups if int(g["rep_id"]) > finding_id]
    f_stamp = sorted({int(rid) for g in stamp_groups for rid in (g.get("raw_ids") or [g["rep_id"]])})

    r_all = [int(i) for i in pending.get("rule_tag_ids") or []]
    r_stamp = [i for i in r_all if i <= rule_tag_id]
    if table_exists(cur, "findings"):
      for i in range(0, len(f_stamp), 500):
        chunk = f_stamp[i : i + 500]
        marks = ",".join("?" for _ in chunk)
        conn.execute(f"UPDATE findings SET consumed_at = ? WHERE id IN ({marks}) AND consumed_at IS NULL", (now_iso, *chunk))
    if table_exists(cur, "rule_tags"):
      for i in range(0, len(r_stamp), 500):
        chunk = r_stamp[i : i + 500]
        marks = ",".join("?" for _ in chunk)
        conn.execute(f"UPDATE rule_tags SET consumed_at = ? WHERE id IN ({marks}) AND consumed_at IS NULL", (now_iso, *chunk))
    r_rem = [i for i in r_all if i > rule_tag_id]
    conn.commit()

  if rem_groups or r_rem:
    write_json_atomic(pending_path, {"prepared_at": pending.get("prepared_at"), "finding_groups": rem_groups, "rule_tag_ids": r_rem})
  else:
    pending_path.unlink(missing_ok=True)


def cmd_commit(args: argparse.Namespace) -> int:
  state_dir = Path(args.state).expanduser().resolve()
  report_path = args.report or ""
  date_str = args.date or ""
  if not date_str and report_path:
    m_date = REPORT_DATE_RE.search(report_path)
    if m_date:
      date_str = m_date.group(1)
  if not date_str:
    date_str = datetime.now(UTC).strftime("%Y-%m-%d")

  try:
    if args.findings_file:
      raw_items = json.loads(Path(args.findings_file).expanduser().read_text(encoding="utf-8"))
      if not isinstance(raw_items, list):
        raise ValueError("--findings-file must contain a JSON array")
    else:
      raw_items = extract_findings_from_report(report_path)
    ledger_path = Path(args.ledger).expanduser().resolve() if args.ledger else DEFAULT_LEDGER
    ingested_count = ingest_findings_to_ledger(raw_items, ledger_path, date_str)
  except Exception as exc:
    print(json.dumps({"ok": False, "reason": "ledger-ingest-failed", "error": str(exc)}, ensure_ascii=False))
    return 1

  now_iso = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
  stamp_consumed_rows(state_dir, int(args.finding_id), int(args.rule_tag_id), now_iso)
  updated = save_cursor(
    state_dir=state_dir,
    finding_id=int(args.finding_id),
    rule_tag_id=int(args.rule_tag_id),
    report_path=report_path,
    note=args.note or "",
  )
  print(json.dumps({"ok": True, "ingested_findings": ingested_count, "cursor": updated}, ensure_ascii=False))
  return 0


def handoff_sources(cur):
  session_col = "session_id" if "session_id" in table_columns(cur, "sources") else "NULL AS session_id"
  sources = {row["inode"]: dict(row) for row in cur.execute(
    f"SELECT inode, path, classification, included, status, generation, mtime, {session_col} FROM sources")}
  rows = []
  for table in ("findings", "rule_tags"):
    if not table_exists(cur, table):
      continue
    for row in cur.execute(f"SELECT * FROM {table} ORDER BY id"):
      if table == "rule_tags" and row["verdict"] != "violated":
        continue
      rows.append({**dict(row), "table": table, "origin": sources.get(row["inode"], {})})
  return rows


def handoff_line_events(raw, session, line, retro):
  stamp = retro.iso(retro.moment(raw.get("timestamp")))
  blocks, _ = retro.visible_blocks(raw)
  record = retro.stable_id(raw.get("uuid")) or retro.stable_id(raw.get("recordUuid"))
  message = retro.stable_id(retro.row_message(raw).get("id"))
  events = []
  for index, (label, text) in enumerate(blocks):
    identity = ["record", record, index] if record else ["message", message, index] if message else ["unkeyed", index]
    events.append({"session": session, "source_line": line, "event_time": stamp, "label": label,
                   "text": text, "source_identity": identity, "scope": "window"})
  return events


def handoff_line_keys(actions, retro):
  keys = set()
  for action in actions:
    if action["label"] == "user-tool_result":
      call = json.loads(action["text"]).get("tool_use_id")
      if call:
        keys.add(f"{action['session']}:tool:{call}")
    elif action["label"] in ("assistant", "assistant-tool_use"):
      point = {"session": action["session"], "source_line": action["source_line"], "quote": action["text"]}
      event = retro.finding_action(point, {action["session"]: [action]})
      if event:
        keys.add(event["event_key"])
  return keys


def handoff_event(row, source_root, retro, cached, locations):
  origin = row["origin"]
  path = Path(origin.get("path") or ".").expanduser().resolve()
  session = origin.get("session_id")
  line = row.get("source_line")
  if (not session or not path.is_relative_to(source_root) or not path.is_file()
      or origin.get("generation") != row["generation"] or not line or not row.get("quote")):
    return None
  if path not in cached:
    cached[path] = {n: value for n, value, _ in retro.raw_session_rows(path)}
  raw = cached[path].get(line)
  if not raw or raw.get("sessionId", session) != session:
    return None
  try:
    actions = handoff_line_events(raw, session, line, retro)
    locations.setdefault((str(path), line), set()).update(handoff_line_keys(actions, retro))
    point = {"session": session, "source_line": line, "quote": row["quote"]}
    match = retro.finding_action(point, {session: actions})
    if match is None:
      # A result quote can identify the action only when its call ID resolves in this source.
      results = [json.loads(event["text"]).get("tool_use_id") for event in actions
                 if event["label"] == "user-tool_result" and retro.strict_match(event, retro.quote_variants(row["quote"]))]
      if len(results) != 1 or not results[0]:
        return None
      calls = [(n, value) for n, value in cached[path].items() if value
               and any(key == results[0] for key, _ in retro.tool_ids(value)[0])]
      if len(calls) != 1:
        return None
      call_line, call = calls[0]
      call_events = handoff_line_events(call, session, call_line, retro)
      locations.setdefault((str(path), call_line), set()).update(handoff_line_keys(call_events, retro))
      match = {"event_key": f"{session}:tool:{results[0]}", "session": session,
               "source_line": call_line, "event_time": retro.iso(retro.moment(call.get("timestamp")))}
    return {**match, "path": str(path)}
  except (ValueError, TypeError, KeyError):
    return None


def handoff_batches(store, store_module):
  with store_module.locked(str(store), writable=False) as (_, handle):
    records = store_module.load_entries(handle)
  index = store_module.by_id(records)
  keys = {(row["run_id"], row["status"]) for row in records if row["type"] in ("ingest_start", "run")}
  batches = {store_module.batch_key(run, status): store_module.batch_state(index, run, status)
             for run, status in sorted(keys)}
  return records, batches


def handoff_retro_event(event, records, batches, anchored):
  key = event["event_key"]
  matches = []
  matched_keys = set()
  ambiguous = False
  for row in records:
    if row["type"] not in ("event", "observation", "observation_correction"):
      continue
    stored_key = row["id"].removeprefix("event:") if row["type"] == "event" else row.get("event_key")
    points = anchored.get(row["id"], set())
    if stored_key == key or key in points:
      matches.append(row)
      matched_keys.add(stored_key)
      ambiguous |= bool(points and (key not in points or stored_key != key and len(points) > 1))
  lookup_keys = matched_keys | {key}
  relevant = {name: batch for name, batch in batches.items() if lookup_keys.intersection(batch.get("event_keys", []))}
  applied_keys = {stored_key for batch in relevant.values() if batch["state"] == "applied" for stored_key in batch["event_keys"]}
  evidence = {"event_key": key, "record_ids": [row["id"] for row in matches], "batches": relevant}
  def agrees(row):
    try:
      return (row.get("session") == event["session"] and
              datetime.fromisoformat(row.get("event_at", row.get("event_time"))) == datetime.fromisoformat(event["event_time"]))
    except (TypeError, ValueError):
      return False

  if (ambiguous or sum(row["type"] == "event" for row in matches) > 1
      or any(batch["state"] == "unknown" for batch in relevant.values())
      or any(batch["state"] == "unknown" and not batch.get("event_keys") for batch in batches.values())
      or not all(agrees(row) for row in matches)
      or not matched_keys.issubset(applied_keys) or not matches and relevant):
    return {**evidence, "state": "unknown"}
  return {**evidence, "state": "applied" if matches else "absent"}


def handoff_store_anchors(records, rows, source_root, retro, cached):
  by_path, by_session = {}, {}
  for row in rows:
    origin = row["origin"]
    if origin.get("path") and origin.get("session_id"):
      by_path[str(Path(origin["path"]).expanduser().resolve())] = origin
      by_session.setdefault(origin["session_id"], {})[origin["path"]] = origin
  anchors = {}
  for row in records:
    if row["type"] == "event":
      anchors[row["id"]] = list(row.get("anchors", []))
    elif row["type"] == "event_evidence" and row.get("kind") == "anchor":
      anchors.setdefault(row["event_id"], []).append(row["source"])
    elif row["type"] in ("observation", "observation_correction") and row.get("event_key"):
      sources = by_session.get(row.get("session"), {})
      point = row.get("evidence", {})
      if len(sources) == 1 and point.get("session") == row.get("session"):
        anchors[row["id"]] = [{"path": next(iter(sources)), "line": point.get("source_line"), "quote": point.get("quote")}]
  result = {}
  for record_id, points in anchors.items():
    for point in points:
      origin = by_path.get(str(Path(point["path"]).expanduser().resolve()))
      if origin:
        event = handoff_event({"origin": origin, "generation": origin["generation"], "source_line": point["line"],
                               "quote": point["quote"]}, source_root, retro, cached, {})
        if event:
          result.setdefault(record_id, set()).add(event["event_key"])
  return result


def handoff_coverage(root, retro):
  by_scope = {}
  invalid = []
  for path in sorted(root.glob("*/completion.json")):
    try:
      if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("completion must be part of the supplied copy")
      proof = retro.read_coverage_completion(path)
      scope = json.dumps(proof["scope"], sort_keys=True)
      by_scope.setdefault(scope, []).append(proof)
    except (OSError, ValueError, TypeError, KeyError):
      invalid.append(str(path))
  coverage = [{"scope": json.loads(scope), **retro.coverage_ranges(proofs, max(p["end"] for p in proofs))}
              for scope, proofs in by_scope.items()]
  return {"coverage": coverage, "invalid_completions": invalid}


def handoff_ledger_index(ledger, reports, source_events):
  # A source_key identifies a proposal. One proposal may cite multiple distinct actions,
  # but a pointer to a line with multiple actions cannot establish which one it means.
  def references(note):
    found, ambiguous = set(), set()
    for (path, line), candidates in source_events.items():
      if re.search(r"(?<![\w./~-])(?:file://)?" + re.escape(path) + ":" + str(line) + r"(?!\w)", note or ""):
        found.update(candidates)
        if len(candidates) > 1:
          ambiguous.update(candidates)
    return found, ambiguous

  return ([(row, *references(row.get("note"))) for row in ledger],
          [(item, *references(item.get("note"))) for item in reports])


def handoff_ledger_event(event, linked, reports):
  key = event["event_key"]
  matches = [row for row, events, _ in linked if key in events]
  intended = [item for item, events, _ in reports if key in events]
  ambiguous = any(key in uncertain for _, _, uncertain in (*linked, *reports))
  if len(matches) > 1 or len(intended) > 1 or ambiguous:
    return {"state": "unknown", "reason": "ambiguous old ledger provenance"}
  if intended:
    item = intended[0]
    candidates = [(row, events) for row, events, _ in linked if row.get("source_key") == item.get("source_key")
                  or row["title"] in (item["title"], item.get("match"))]
    if len(candidates) > 1 or (matches and [row for row, _ in candidates] != matches):
      return {"state": "unknown", "reason": "report and ledger disagree"}
    if candidates:
      candidate, events = candidates[0]
      if candidate.get("source_key") != item.get("source_key") or events and key not in events:
        return {"state": "unknown", "reason": "report intent conflicts with ledger source"}
      matches = [candidate]
  if matches:
    return {"state": "written", **{name: matches[0].get(name) for name in ("title", "source_key", "status")}}
  if not intended and any(not events and ((row.get("source_key") or "").startswith("session-audit-consume:")
                                         or row["title"].startswith("session-audit-consume")) for row, events, _ in linked):
    return {"state": "unknown", "reason": "old ledger has proposals without original event pointers"}
  return {"state": "absent", "reason": "no matching ledger proposal in supplied copy"}


def classify_handoff(row, event, ledger, retro, shadow_pending, group_problem, latest, legacy_watermark):
  if not event or group_problem:
    return "unknown", "hold", group_problem or "original action identity unavailable"
  if row.get("consumed_at") is not None:
    if shadow_pending:
      return "unknown", "hold", "original consumption marker cannot settle a pending or missing shadow review"
    if ledger.get("state") == "unknown" and ledger.get("reason") in ("report and ledger disagree", "report intent conflicts with ledger source"):
      return "unknown", "hold", "original consumption marker conflicts with old ledger evidence"
    try:
      stamp = datetime.fromisoformat(row["consumed_at"].replace("Z", "+00:00"))
      if stamp.tzinfo is None:
        raise ValueError("timezone missing")
    except (ValueError, AttributeError):
      return "unknown", "hold", "invalid original consumed_at"
    return "consumed", "retain", "original row has consumed_at"
  if retro["state"] == "unknown" or ledger["state"] == "unknown":
    return "unknown", "hold", "write result or original ledger provenance is unknown"
  if shadow_pending:
    return "shadow_unreviewed", "transfer_unreviewed", "old shadow review is pending or required reply is missing"
  origin = row["origin"]
  if not origin.get("included") or origin.get("status") not in ("complete", "partial"):
    return "unknown", "hold", "old primary source is not eligible"
  if row["table"] == "findings":
    if row["status"] == "resolved" or latest.get("status") == "resolved" and not latest.get("independent_recurrence"):
      return "eligible", "retain_resolved", "old finding history is resolved"
    if row["status"] != "unresolved":
      return "unknown", "hold", "old finding status is uncertain"
  if ledger["state"] == "written":
    return "eligible", "supplement_progress", "existing old ledger proposal; do not write again"
  if legacy_watermark:
    return "unknown", "hold", "legacy cursor has no migrated per-row consumption proof"
  if retro["state"] == "applied":
    return "eligible", "retain_retro_event", "existing applied Retro event; retain old source and do not count again"
  return "eligible", "transfer", "old row eligible and no matching write in supplied copies"


def cmd_preview_handoff(args):
  sys.dont_write_bytecode = True

  def load_neighbor(filename):
    # These CLI files have hyphenated names. Keep their loading local to preview.
    spec = importlib.util.spec_from_file_location(Path(filename).stem, Path(__file__).with_name(filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

  try:
    state = Path(args.state).expanduser().resolve()
    source_root = Path(args.source_root).expanduser().resolve()
    runs = Path(args.retro_runs).expanduser().resolve()
    if not source_root.is_dir() or not runs.is_dir():
      raise ValueError("source root and Retro runs directory must exist")
    db = state / "state.sqlite"
    if not db.is_file() or any(p.exists() and p.stat().st_size for p in (state / "state.sqlite-wal", state / "state.sqlite-journal")):
      raise ValueError("provide a checkpointed legacy database copy without in-flight journals")
    mode = json.loads(Path(args.bg_mode_file).read_text())["mode"]
    if mode not in ("eco", "quality"):
      raise ValueError("legacy background mode must be eco or quality")
    cursor = load_cursor(state)
    pending_path = state / PENDING_FILENAME
    pending = json.loads(pending_path.read_text()) if pending_path.is_file() else {}
    with contextlib.closing(sqlite3.connect(db.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
      conn.row_factory = sqlite3.Row
      conn.execute("BEGIN")
      rows = handoff_sources(conn.cursor())
      has_shadow, shadow = load_shadow_status_map(conn.cursor())
    ledger = load_neighbor("ledger-reconcile.py").load_ledger(args.ledger)
    reports = [item for path in args.report for item in extract_findings_from_report(path)]
    if any(not isinstance(item, dict) or not all(isinstance(item.get(name), str) and item[name].strip()
               for name in ("title", "source_key")) or not isinstance(item.get("note"), str) for item in reports):
      raise ValueError("legacy report proposal lacks title, source_key or note field")
    retro = load_neighbor("session-retro.py")
    store = load_neighbor("retro-store.py")
    records, batches = handoff_batches(Path(args.store), store)
    progress = {"batches": batches, **handoff_coverage(runs, retro)}
    events = {}
    by_location = {}
    cached = {}
    by_row = {(row["table"], row["id"]): row for row in rows}
    latest = {}
    groups = {}
    group_problems = {}
    boundary_errors = ["invalid Retro completion: " + path for path in progress["invalid_completions"]]
    for name, batch in batches.items():
      if batch["state"] == "unknown":
        boundary_errors.append("unverified Retro batch: " + name)
    for row in rows:
      ref = (row["inode"], row["generation"], row.get("lane") or "primary", row.get("issue_ref") or row.get("source_line"))
      if row["table"] == "findings":
        latest[ref] = row
      event = handoff_event(row, source_root, retro, cached, by_location)
      events[(row["table"], row["id"])] = event
    for group in pending.get("finding_groups", []):
      ids = group.get("raw_ids") or [group["rep_id"]]
      members = [by_row.get(("findings", fid)) for fid in ids]
      if group["rep_id"] not in ids or any(member is None for member in members):
        boundary_errors.append("pending finding group refers to missing original rows")
      marks = {bool(member.get("consumed_at")) for member in members if member is not None}
      overlaps = {other for fid in ids for other in groups.get(fid, [])}
      if overlaps or len(marks) > 1 or any(member is None for member in members):
        for fid in set(ids) | overlaps:
          group_problems[fid] = "pending finding group has inconsistent original row evidence"
      for fid in ids:
        groups[fid] = ids
    for tag in pending.get("rule_tag_ids", []):
      if ("rule_tags", tag) not in by_row:
        boundary_errors.append("pending rule tag refers to missing original row")
    linked_ledger, linked_reports = handoff_ledger_index(ledger, reports, by_location)
    anchored = handoff_store_anchors(records, rows, source_root, retro, cached)
    result = []
    for row in rows:
      table, fid = row["table"], row["id"]
      origin = row["origin"]
      event = events[(table, fid)]
      statuses = shadow.get((row["inode"], row["generation"]), [])
      shadow_pending = not is_source_ready(row["inode"], row["generation"], origin.get("mtime") or 0, has_shadow, shadow, mode)
      ref = (row["inode"], row["generation"], row.get("lane") or "primary", row.get("issue_ref") or row.get("source_line"))
      ledger_evidence = handoff_ledger_event(event, linked_ledger, linked_reports) if event else {"state": "unknown"}
      retro_evidence = handoff_retro_event(event, records, batches, anchored) if event else {"state": "unknown"}
      watermark_key = "last_finding_id" if table == "findings" else "last_rule_tag_id"
      legacy_watermark = not cursor.get("consumed_migrated") and fid <= int(cursor.get(watermark_key) or 0)
      classification, destination, reason = classify_handoff(row, event, ledger_evidence, retro_evidence, shadow_pending,
        group_problems.get(fid) if table == "findings" else None, latest.get(ref, {}), legacy_watermark)
      result.append({"table": table, "id": fid, "classification": classification, "destination": destination, "reason": reason,
        "source": {"path": origin.get("path"), "session": origin.get("session_id"), "inode": row["inode"],
                   "generation": row["generation"], "line": row.get("source_line"), "lane": row.get("lane") or "primary",
                   "issue_ref": row.get("issue_ref"), "status": row.get("status", row.get("verdict"))},
        "event_key": event["event_key"] if event else None, "event": event,
        "consumed_at": row.get("consumed_at"), "old_source_status": origin.get("status"), "shadow_statuses": statuses,
        "prepared_raw_ids": groups.get(fid, [fid]) if table == "findings" else [fid],
        "ledger": ledger_evidence, "retro": retro_evidence})
    consumed_findings = {}
    for row in result:
      if row["table"] == "findings" and row["classification"] == "consumed":
        consumed_findings.setdefault(row["event_key"], []).append(row)
    for row in result:
      if row["table"] == "findings" and row["destination"] == "transfer":
        prior = [{"table": original["table"], "id": original["id"]}
                 for original in consumed_findings.get(row["event_key"], ())
                 if original["source"]["lane"] != row["source"]["lane"]]
        if prior:
          row.update(destination="retain_restatement", consumed_event_rows=prior,
                     reason="another lane consumed this original action; retain the additional source")
    tables = ("findings", "rule_tags")
    boundary = {table: [row["id"] for row in result if row["table"] == table] for table in tables}
    consumed = {table: [row["id"] for row in result if row["table"] == table and row["consumed_at"] is not None] for table in tables}
    event_groups = {}
    for row in result:
      if row["event_key"]:
        event_groups.setdefault(row["event_key"], []).append({name: row[name] for name in ("table", "id", "destination")})
    print(json.dumps({"ok": True, "preview_only": True, "handoff_blocked": bool(boundary_errors) or any(row["classification"] == "unknown" for row in result),
      "boundary_errors": boundary_errors, "boundary": boundary, "rows": result, "event_groups": event_groups,
      "old_progress": {"cursor": cursor, "consumed": consumed, "pending": pending, "mode": mode}, "retro_progress": progress}, ensure_ascii=False))
    return 0
  except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, SystemExit) as exc:
    print(json.dumps({"ok": False, "preview_only": True, "handoff_blocked": True, "reason": str(exc)}, ensure_ascii=False))
    return 1


def main() -> int:
  parser = argparse.ArgumentParser(prog="session-audit-consume")
  sub = parser.add_subparsers(dest="cmd", required=True)

  p_prep = sub.add_parser("prepare")
  p_prep.add_argument("--state", required=True)
  p_prep.add_argument("--out-dir", required=True)
  p_prep.add_argument("--batch-size", type=int, default=280)
  p_prep.add_argument("--max-batch-bytes", type=int, default=DEFAULT_MAX_BATCH_BYTES)
  p_prep.add_argument("--since-mtime", type=float, default=0.0)
  p_prep.add_argument("--since-iso", default="")
  p_prep.add_argument("--after-finding-id", type=int, default=None)
  p_prep.add_argument("--after-rule-tag-id", type=int, default=None)
  p_prep.add_argument("--bg-mode-file", default=str(DEFAULT_BG_MODE_FILE))

  p_commit = sub.add_parser("commit-cursor")
  p_commit.add_argument("--state", required=True)
  p_commit.add_argument("--finding-id", type=int, required=True)
  p_commit.add_argument("--rule-tag-id", type=int, required=True)
  p_commit.add_argument("--report", default="")
  p_commit.add_argument("--date", default="")
  p_commit.add_argument("--findings-file", default="")
  p_commit.add_argument("--ledger", default="")
  p_commit.add_argument("--note", default="")

  preview = sub.add_parser("preview-handoff", help="reconcile a fixed legacy copy without writing progress")
  preview.add_argument("--state", required=True)
  preview.add_argument("--source-root", required=True)
  preview.add_argument("--ledger", required=True)
  preview.add_argument("--store", required=True)
  preview.add_argument("--retro-runs", required=True)
  preview.add_argument("--bg-mode-file", required=True)
  preview.add_argument("--report", action="append", default=[])

  args = parser.parse_args()
  if args.cmd == "prepare":
    return cmd_prepare(args)
  if args.cmd == "commit-cursor":
    return cmd_commit(args)
  if args.cmd == "preview-handoff":
    return cmd_preview_handoff(args)
  return 1


if __name__ == "__main__":
  sys.exit(main())
