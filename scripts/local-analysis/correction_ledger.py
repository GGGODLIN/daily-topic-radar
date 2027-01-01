#!/usr/bin/env python3
"""Read saved Retro correction candidates; apply independently verified decisions from main."""

import argparse
import fcntl
import importlib.util
import json
import os
import stat
from pathlib import Path

ISSUE_KINDS = {"rule_violation", "new_rule_candidate"}
FAMILIES = {"evidence-level", "plain-language", "self-research-first", "ask-vs-decide",
            "scope-discipline", "process-completeness", "output-delivery", "tooling-routing", "unclassified"}


def retro_module():
  spec = importlib.util.spec_from_file_location("retrospective", Path(__file__).with_name("session-retro.py"))
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


def key(row):
  return (row.get("session"), row.get("quote"))


def ledger_view(lines):
  active, latest, original, revisions, problems = {}, {}, {}, {}, []
  for number, line in enumerate(lines, 1):
    if not line.strip():
      continue
    try:
      row = json.loads(line)
    except ValueError:
      problems.append(number)
      continue
    if not isinstance(row, dict):
      problems.append(number)
      continue
    kind = row.get("kind")
    identity = key(row)
    if not all(isinstance(value, str) and value for value in identity):
      identity = None
    if isinstance(kind, str) and kind in ISSUE_KINDS:
      active[number] = row
      if identity is not None:
        # Do not guess which original line a historical duplicate amends.
        duplicate = identity in latest
        latest[identity] = None if duplicate else number
        original[identity] = None if duplicate else number
    elif kind == "correction":
      base = row.get("supersedes")
      verdict = row.get("verdict")
      replacement = row.get("replacement")
      date, reason = row.get("date"), row.get("reason")
      if (identity is None or type(base) is not int or latest.get(identity) != base
          or not isinstance(date, str) or not date.strip() or revisions[base].get("date") != date
          or not isinstance(reason, str) or not reason.strip()
          or not (verdict == "retracted" and replacement is None or verdict == "verified"
                  and isinstance(replacement, dict) and replacement.get("kind") in ("rule_violation", "new_rule_candidate")
                  and key(replacement) == identity and replacement.get("date") == row["date"])):
        problems.append(number)
        continue
      active.pop(base, None)
      if verdict == "verified":
        active[number] = replacement
      latest[identity] = number
    else:
      continue
    revisions[number] = row
  return active, latest, original, revisions, problems


def read_view(path):
  try:
    with Path(path).open(encoding="utf-8") as book:
      fcntl.flock(book.fileno(), fcntl.LOCK_SH)
      return ledger_view(book)
  except FileNotFoundError:
    return ledger_view(())


def supplement_points(plan):
  if plan.get("window_kind") != "last-success":
    return {}
  return {(row["session"], row["source_line"], row["event_time"]): row["kind"]
          for row in plan.get("coverage", {}).get("supplements", []) if row["kind"] in ("late-visible", "correction")}


def read_batch(retro, path):
  plan, root = retro.plan_context(path)
  reading_window = [plan["window_start"], plan["cutoff"]]
  start, end = map(retro.moment, reading_window)
  supplements = supplement_points(plan)
  receipt = retro.prior_validation(plan, root, "reading", must_pass=False)
  if receipt.get("schema_version") != 1:
    raise ValueError("unknown reading receipt version")
  canonical = retro.canonical_for_plan(retro.load(root / "canonical.json"), plan)
  sessions = {row["session"]: row for row in plan["sessions"]}
  expected = {shard["id"] for row in sessions.values() for shard in row["shards"]}
  if {unit["unit"] for unit in receipt["units"]} != expected:
    raise ValueError("reading unit list differs from plan")
  candidates = []
  for unit in receipt["units"]:
    # A usable report with unread lines proves nothing about what the reader missed.
    if unit["pass"] is not True or unit.get("read_gaps"):
      continue
    if unit.get("reading_item"):
      retro.reading_proof(unit)
    report = unit["report"]
    session = report["session"]
    if sessions[session].get("origin_category") != "human":
      continue
    source = Path(sessions[session]["source"])
    events = canonical[session]
    for finding in report["findings"]:
      if finding.get("unconfirmed"):
        continue
      points = [p for p in finding["evidence"] if p["session"] == session]
      requirements = [p for p in points if p.get("role") == "requirement"]
      actions = []
      for point in (p for p in points if p.get("role") == "action"):
        anchor = retro.finding_action(point, canonical)
        if anchor and any(e["event_key"] == anchor["event_key"] for e in finding.get("action_events", [])):
          actions.append({**point, "timestamp": anchor["event_time"]})
      for point in points:
        if point.get("role") not in ("result", "context") or not point["quote"].splitlines():
          continue
        quote = point["quote"].splitlines()[0].strip()[:50].rstrip()
        line = point["source_line"]
        if not quote or point.get("corrected_from", {}).get("source_line", line) != line:
          continue
        matched = [e for e in events if e["source_line"] == line and e["scope"] == "window"
                   and e["label"] in ("user", "user-queued") and e["human"] and quote in e["text"]]
        if len(matched) != 1:
          continue
        timestamp = matched[0]["event_time"]
        when = retro.moment(timestamp)
        supplement = supplements.get((session, line, timestamp))
        if when > end or (when <= start and supplement is None):
          continue
        candidates.append({"plan": str(path.resolve()), "unit": unit["unit"], "finding": finding["id"],
          "session": source.name, "source": str(source), "line": line, "quote": quote, "timestamp": timestamp,
          "window": reading_window if when > start else None, "requirements": requirements, "actions": actions,
          **({"supplement_kind": supplement, "reading_window": reading_window} if supplement else {})})
  return plan, receipt, candidates


def intervals(plan, receipt):
  coverage = plan.get("coverage", {})
  if (receipt["pass"] is not True or any(unit["pass"] is not True or unit.get("read_gaps") for unit in receipt["units"])
      or plan["scope"] != "all" or not plan.get("preview_id") or not coverage.get("scope")
      or coverage.get("source_gaps") or plan.get("unknown") or any(row.get("limitations") for row in plan["sessions"])):
    return []
  if plan["window_kind"] == "last-success":
    return coverage["gaps"] + ([coverage["new_range"]] if coverage["new_range"] else [])
  return [[plan["window_start"], plan["cutoff"]]]


def report(args, retro):
  start, end = retro.moment(args.start), retro.moment(args.end)
  if start >= end:
    raise ValueError("report window must not be empty")
  window = [retro.iso(start), retro.iso(end)]
  paths = args.plan + (sorted(Path(args.reports_root).glob("*/plan.json")) if args.reports_root else [])
  active, latest, anchors, _, problems = read_view(args.ledger)
  candidates, ranges, used, unavailable = {}, [], [], []
  for path in dict.fromkeys(Path(p).resolve() for p in paths):
    try:
      plan, _ = retro.plan_context(path)
      overlaps = retro.moment(plan["window_start"]) < end and start < retro.moment(plan["cutoff"])
      # Discover saved late evidence without lending the later batch's coverage to the earlier window.
      if not overlaps and not any(start < retro.moment(stamp) <= end for _, _, stamp in supplement_points(plan)):
        continue
      plan, receipt, rows = read_batch(retro, path)
      passed = sum(unit["pass"] is True for unit in receipt["units"])
      used.append({"plan": str(path), "reading": "passed" if receipt["pass"] else "partial" if passed else "failed",
                   "passed_units": passed})
      if retro.report_sources_match(plan, args.projects_root):
        ranges.extend((retro.moment(a), retro.moment(b)) for a, b in intervals(plan, receipt))
      for row in rows:
        if start < retro.moment(row["timestamp"]) <= end:
          if row["window"] is None:
            row["window"] = window
          candidate = candidates.setdefault(key(row), {**row, "references": []})
          candidate["references"].append(row)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
      unavailable.append(str(path))
  gaps, cursor = [], start
  for left, right in sorted(ranges):
    if right <= cursor or left >= end:
      continue
    if left > cursor:
      gaps.append([retro.iso(cursor), retro.iso(left)])
    cursor = min(end, right)
  if cursor < end:
    gaps.append([retro.iso(cursor), retro.iso(end)])
  for identity, row in candidates.items():
    number = latest.get(identity)
    row["status"] = ("pending" if not number else "recorded" if number in active else "retracted")
    row["ledger_line"] = number
    row["original_ledger_line"] = anchors.get(identity)
    row["effective"] = active.get(number)
  status = "reviewed" if not gaps else "partial" if candidates or ranges or any(r["passed_units"] for r in used) else "pending"
  return {"status": status, "window": window, "gaps": gaps,
          "candidates": list(candidates.values()), "used": used, "unavailable": unavailable,
          "pending_ledger_lines": problems, "writes": 0}


def original_evidence(retro, candidate, args):
  source = Path(candidate["source"])
  requirements = list(candidate["requirements"])
  if args.requirement_line is not None or args.requirement_quote is not None or args.rule_source:
    if not args.requirement_line or args.requirement_line < 1 or not (args.requirement_quote or "").strip():
      raise ValueError("requirement line and quote must be supplied together")
    requirements = [{"session": source.name, "source_line": args.requirement_line, "quote": args.requirement_quote}]
  wanted = {candidate["line"], *(p["source_line"] for p in candidate["actions"] + requirements)}
  rows, context = {}, []
  last = max(wanted)
  for line, row, error in retro.records(source):
    if line in wanted and not error:
      rows[line] = row
    if args.rule_source:
      context.append((line, row, error))
    if line >= last:
      break
  row = rows.get(candidate["line"], {})
  if retro.local_command_row(row) or not retro.human_input(row) or row.get("sessionId") not in (None, source.stem):
    raise ValueError("not an original human message")
  when = retro.moment(row.get("timestamp"))
  if retro.iso(when) != candidate["timestamp"]:
    raise ValueError("original correction timestamp changed")
  audit = retro.sanitizer()

  def matches(point, labels, before, timestamp):
    number, text = point["source_line"], point["quote"]
    item = rows.get(number)
    if not item or number > before or not text or point.get("corrected_from", {}).get("source_line", number) != number:
      return False
    at = retro.moment(item.get("timestamp"))
    if at > timestamp or point.get("timestamp", retro.iso(at)) != retro.iso(at):
      return False
    if labels == ("user", "user-queued") and (not retro.human_input(item) or retro.local_command_row(item)):
      return False
    if point.get("tool_call_id"):
      return any(call == point["tool_call_id"] and text in json.dumps(audit.redact_obj(block), ensure_ascii=False)
                 for call, block in retro.tool_ids(item)[0] if item.get("type") == "assistant")
    parts, _ = retro.visible_blocks(item, audit, set())
    return any(label in labels and text in value for label, value in parts)

  if not matches({"source_line": candidate["line"], "quote": candidate["quote"]},
                 ("user", "user-queued"), candidate["line"], when):
    raise ValueError("quote no longer matches the original human text")
  checked = {"date": when.astimezone().date().isoformat(), "reason": args.reason}
  if args.verdict != "verified":
    return checked
  for action in candidate["actions"]:
    line = action["source_line"]
    if not matches(action, ("assistant", "assistant-tool_use"), candidate["line"] - 1, when):
      continue
    at = retro.moment(action["timestamp"])
    if args.rule_source:
      # A matching quote in another file or an older superseded load is not that rule at the time of the action.
      requirement, = requirements
      loads = retro.rule_loads(context, line, args.rule_source)
      if not loads:
        continue
      number, stamp, texts = loads[-1]
      if (number == requirement["source_line"] and retro.moment(stamp) <= at
          and any(requirement["quote"] in audit.redact_text(text) for text in texts)):
        return {**checked, "requirement": {**requirement, "rule_source": args.rule_source}, "action": action}
    else:
      for requirement in requirements:
        if matches(requirement, ("user", "user-queued"), line - 1, at):
          return {**checked, "requirement": requirement, "action": action}
  raise ValueError("no original prior requirement and action match")


def next_entry(args, record, view, source_ref):
  active, latest, _, revisions, problems = view
  if problems:
    raise ValueError("ledger has unresolved rows; no write attempted")
  identity = key(record)
  current = latest.get(identity)
  if args.supersedes is None:
    if args.verdict != "verified":
      raise ValueError("a retraction requires the ledger line to supersede")
    return None if identity in latest else record
  base = revisions.get(args.supersedes)
  if not base or key(base) != identity:
    raise ValueError("superseded line must belong to this correction")
  entry = {k: base[k] for k in ("session", "quote", "date")}
  entry.update(kind="correction", supersedes=args.supersedes, verdict=args.verdict, reason=args.reason,
               evidence=source_ref)
  if args.verdict == "verified":
    entry["replacement"] = {**record, "date": entry["date"]}
  if current and revisions[current] == entry:
    return None
  if current != args.supersedes:
    raise ValueError("ledger advanced; read it back before amending")
  if entry.get("replacement") == active.get(current):
    raise ValueError("revision must change the effective result")
  return entry


def verify(args, retro):
  _, _, rows = read_batch(retro, Path(args.plan))
  matches = [row for row in rows if (row["finding"], row["line"], row["quote"]) == (args.finding, args.line, args.quote)]
  if len(matches) != 1:
    raise ValueError("no unique saved candidate with that exact human citation")
  candidate = matches[0]
  if not args.reason.strip():
    raise ValueError("main must record the reason for its independent assessment")
  checked = original_evidence(retro, candidate, args)
  if args.verdict == "rejected":
    return {"status": "rejected", "reason": args.reason, "writes": 0, "candidate": candidate}
  if args.kind == "rule_violation" and args.verdict == "verified" and not args.rule.strip():
    raise ValueError("rule name required")
  record = {"date": checked["date"], "kind": args.kind, "rule": args.rule, "rule_family": args.rule_family,
            "quote": args.quote, "session": candidate["session"]}
  source_ref = {k: candidate[k] for k in ("plan", "unit", "finding", "source", "line", "timestamp")}
  result = {"candidate": candidate, "verified": checked}
  if not args.apply:
    entry = next_entry(args, record, read_view(args.ledger), source_ref)
    return {**result, "status": "ready" if entry else "duplicate", "writes": 0}
  flags = os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
  fd = os.open(args.ledger, flags | (os.O_CREAT if args.supersedes is None else 0), 0o600)
  with os.fdopen(fd, "a+", encoding="utf-8", newline="") as book:
    info = os.fstat(book.fileno())
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
      raise ValueError("correction ledger must be an ordinary file")
    fcntl.flock(book.fileno(), fcntl.LOCK_EX)
    book.seek(0)
    previous = book.read()
    entry = next_entry(args, record, ledger_view(previous.split("\n")), source_ref)
    if entry is not None:
      prefix = "\n" if previous and not previous.endswith("\n") else ""
      try:
        book.write(prefix + json.dumps(entry, ensure_ascii=False) + "\n")
        book.flush()
        os.fsync(book.fileno())
      except OSError:
        return {**result, "status": "write-unknown", "writes": None}
  return {**result, "status": "written" if entry else "duplicate", "writes": int(entry is not None)}


if __name__ == "__main__":
  parser = argparse.ArgumentParser(description=__doc__)
  sub = parser.add_subparsers(dest="operation", required=True)
  read = sub.add_parser("report", help="read-only daily/weekly window; no raw transcript reads or model calls")
  read.add_argument("--start", required=True)
  read.add_argument("--end", required=True)
  read.add_argument("--plan", action="append", default=[])
  read.add_argument("--reports-root")
  read.add_argument("--projects-root", help="limit coverage to one projects root instead of all indexed sources")
  main_only = sub.add_parser("verify", help="main's manual check of the original conversation; never run from a report")
  main_only.add_argument("--plan", required=True)
  main_only.add_argument("--finding", required=True)
  main_only.add_argument("--line", type=int, required=True)
  main_only.add_argument("--quote", required=True)
  main_only.add_argument("--verdict", choices=("verified", "rejected", "retracted"), required=True)
  main_only.add_argument("--reason", required=True, help="independent assessment: original requirement, applicability, exceptions and actual behavior")
  main_only.add_argument("--kind", choices=sorted(ISSUE_KINDS), default="rule_violation")
  main_only.add_argument("--requirement-line", type=int, help="the independently checked earlier user or rule-load line in the original session")
  main_only.add_argument("--requirement-quote", help="verbatim text of the earlier requirement")
  main_only.add_argument("--rule-source", help="exact rule file path from the original instructions attachment, or output-styles/<name>.md for a loaded output style; not the current file")
  main_only.add_argument("--rule", default="")
  main_only.add_argument("--rule-family", choices=sorted(FAMILIES), default="unclassified")
  main_only.add_argument("--supersedes", type=int, help="latest ledger line for this correction, from report")
  main_only.add_argument("--apply", action="store_true", help="append only after main has independently verified the evidence")
  for cmd in (read, main_only):
    cmd.add_argument("--ledger", required=True)
  args = parser.parse_args()
  func = report if args.operation == "report" else verify
  try:
    result = func(args, retro_module())
    code = 2 if result["status"] == "write-unknown" else 0
  except (ValueError, OSError, KeyError, TypeError, AttributeError) as error:
    result, code = {"status": "blocked", "reason": str(error), "writes": 0}, 2
  print(json.dumps(result, ensure_ascii=False))
  raise SystemExit(code)
