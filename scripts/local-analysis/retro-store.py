#!/usr/bin/env python3
"""Append-only accumulation store for local retrospective packets.

JSONL under the store directory is the only record of truth. Mutation commands
validate the whole batch before appending. Replay of the same id with the same
payload is a no-op; a different payload is a conflict. Content is never hashed.
"""

import argparse
import fcntl
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

sys.dont_write_bytecode = True

# 入口可能在別的 repo cwd。預設庫釘這支檔所在 repo 的物理根，不跟 cwd。
DEFAULT_STORE = str(
  Path(__file__).resolve().parents[2] / "reports/local-analysis/retro-accumulation"
)
RECORDS = "records.jsonl"
VERIFICATIONS = ("pending", "confirmed", "refuted", "uncertain")
ACTIONS = ("approve", "hold", "decline")
PROGRESS = ("planned", "in_progress", "blocked", "implemented")
OUTCOMES = ("opportunity_met", "recurrence", "not_applicable", "unreviewed")
OBSERVATION_STATES = ("observation", "observation_correction")
OBSERVATION_RECORDS = (*OBSERVATION_STATES, "observation_evidence", "observation_run")
# ingest 才寫得出的結果。observe 的人工補單仍只收 OUTCOMES。
RESULTS = ("invalid", "not_loaded", "unchecked")
LOAD_STATES = ("loaded", "not_loaded", "unchecked")
# 這兩種依據下，最後一次載入若早於生效時間，是 session 開場時改動還不存在，不是改動放錯位置。
STALE_LOAD_BASES = ("last_load_is_old_version", "load_time_outside_effective_window")
DESTINATIONS = ("kept", "merged", "reclassified", "rejected")
COVERAGE = ("yes", "no", "unknown")
# action 產生事件；context 是佐證，掛在同一觀察某個事件底下。沒有 role 的證據是舊格式。
EVIDENCE_ROLES = ("action", "context")
# 判定值對照規格：有效、無效、幫倒忙、證據不足。
VERDICTS = ("effective", "ineffective", "harmful", "insufficient")
# 證據不足與沒判定的改動都是空值：未知不寫成 false。
EFFECTIVE_OF = {"effective": True, "ineffective": False, "harmful": False, "insufficient": None}
LEVELS = (1, 2, 3, 4)
SIDE_EFFECTS = ("checked", "unchecked")
CHANGE_KINDS = ("always_on_rule", "skill", "command", "hook", "script")
PROPOSAL_KINDS = ("make_hook", "retract", "modify")
AUDIT_QUERY_WORKERS = 4
PROPOSAL_DECISIONS = ("accepted", "rejected")
TRACKING_FIELDS = {
  "observation": ("condition",),
  "workflow_intent": ("purpose", "non_negotiable_goals", "known_issues", "acceptance_criteria"),
}
TRACKING_RECORDS = {"tracking_proposal", "tracking_decision"}
TRACKING_PROPOSAL_PREFIX = "tracking-proposal:"
TRACKING_REPLIES = {"approve": "核准追蹤", "decline": "拒絕追蹤"}
# 這兩種提議的對象一定是改動；拒絕或接受其中之一就處理掉待決定清單裡的那一項。
CHANGE_PROPOSALS = ("retract", "modify")
# 使用者定的值：同一條規則在改動生效後於 3 個以上不同 session 被違反，才提出「要不要做成 hook」。
MAKE_HOOK_THRESHOLD = 3
# 最多附幾場的原文指針；門檻是 3，所以永遠夠用。
MAKE_HOOK_EVIDENCE = 10
AUDIT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "session-audit.py")
NOTICE = ("<task-notification>", "<system-reminder>", "<cross-session-message", "[main]")


class Invalid(ValueError):
  pass


def require(condition, message):
  if not condition:
    raise Invalid(message)


def die(message):
  print(json.dumps({"ok": False, "error": message}, ensure_ascii=False), file=sys.stderr)
  raise SystemExit(2)


def moment(value, label="timestamp"):
  require(isinstance(value, str) and value.strip(), label + " must be an ISO string")
  try:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
  except ValueError as error:
    raise Invalid(label + " is not ISO: " + value) from error
  require(parsed.tzinfo is not None, label + " requires timezone")
  return parsed


def ident(value, label):
  require(
    isinstance(value, str) and value.strip() and "\n" not in value,
    label + " must be a non-empty id",
  )
  return value


def text(value, label):
  require(isinstance(value, str), label + " must be a string")
  return value


def stable(value):
  return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def same(left, right):
  return stable(left) == stable(right)


def anchor(value, label):
  require(isinstance(value, dict), label + " must be an object")
  keys = {"path", "line", "quote"}
  require(set(value) == keys, label + " fields must be path, line, quote")
  require(isinstance(value["path"], str) and value["path"], label + " path is required")
  require(
    isinstance(value["line"], int) and not isinstance(value["line"], bool) and value["line"] >= 1,
    label + " line must be a positive integer",
  )
  require(isinstance(value["quote"], str) and value["quote"], label + " quote is required")
  return {"path": value["path"], "line": value["line"], "quote": value["quote"]}


def anchors(value, label, packet=None):
  require(isinstance(value, list), label + " must be a list")
  kept = []
  for index, item in enumerate(value):
    point = anchor(item, label + "[" + str(index) + "]")
    if packet is not None:
      accept_source(packet, item, point)
    kept.append(point)
  return kept


def accept_source(_packet, _raw, point):
  # 只認 caller 給的 path:line 真的包含 quote。wrapper 命中不能代替 quote。
  require(file_contains(point), "quote is not on the source line")
  return point


def line_text(path, line):
  require(
    os.path.isfile(path) and not os.path.islink(path), "source is not a regular file: " + path
  )
  path = os.path.realpath(path)
  try:
    handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
  except OSError as error:
    raise Invalid("cannot read source: " + path) from error
  try:
    with os.fdopen(handle, "r", encoding="utf-8", newline="") as stream:
      rows = split_lines(stream.read())
  except UnicodeError as error:
    raise Invalid("source is not utf-8: " + path) from error
  require(1 <= line <= len(rows), "source line is out of range: " + path + ":" + str(line))
  return rows[line - 1]


def file_contains(item):
  return item["quote"] in line_text(item["path"], item["line"])


def jsonl_records(path):
  require(
    os.path.isfile(path) and not os.path.islink(path), "decision source is not a regular file"
  )
  path = os.path.realpath(path)
  try:
    handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
  except OSError as error:
    raise Invalid("cannot read decision source") from error
  try:
    with os.fdopen(handle, "r", encoding="utf-8") as stream:
      raw = split_lines(stream.read())
  except UnicodeError as error:
    raise Invalid("decision source is not utf-8") from error
  rows = []
  for number, line in enumerate(raw, 1):
    if not line.strip():
      continue
    try:
      row = json.loads(line)
    except json.JSONDecodeError as error:
      raise Invalid("decision source line " + str(number) + " is not JSON") from error
    require(isinstance(row, dict), "decision source line " + str(number) + " is not an object")
    rows.append((number, row))
  return rows


def user_texts(message):
  content = message.get("content")
  if isinstance(content, str):
    return [content]
  if not isinstance(content, list):
    return []
  texts = []
  for block in content:
    if isinstance(block, str):
      texts.append(block)
    elif (
      isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
    ):
      texts.append(block["text"])
    elif isinstance(block, dict) and block.get("type") == "tool_result":
      raise Invalid("decision source is a tool_result")
  return texts


def tracking_only_reply(body):
  reply, _, target = body.strip().partition(" ")
  if reply not in TRACKING_REPLIES.values() or not target.startswith(TRACKING_PROPOSAL_PREFIX):
    return False
  kind, _, item = target.removeprefix(TRACKING_PROPOSAL_PREFIX).partition(":")
  key, _, version = item.rpartition(":")
  return (kind in TRACKING_FIELDS and bool(key) and key == key.strip() and "\n" not in key and "\r" not in key
          and re.fullmatch(r"[1-9][0-9]*", version) is not None)


def human_row(path, line, quote):
  require(os.path.splitext(path)[1].lower() == ".jsonl", "decision source must be a jsonl file")
  matched = None
  for number, row in jsonl_records(path):
    if number != line:
      continue
    require(row.get("type") == "user", "decision source type must be user")
    message = row.get("message")
    require(
      isinstance(message, dict) and message.get("role") == "user",
      "decision source role must be user",
    )
    require(
      isinstance(row.get("timestamp"), str) and row.get("timestamp"),
      "decision source needs a timestamp",
    )
    require(isinstance(row.get("uuid"), str) and row.get("uuid"), "decision source needs a uuid")
    texts = user_texts(message)
    require(len(texts) == 1, "decision source must have one user text")
    body = texts[0]
    stripped = body.lstrip()
    require(not stripped.startswith(NOTICE), "decision source is a wrapped notification")
    # A tracking reply does not authorize legacy decisions, even if the caller selects a fragment.
    require(not tracking_only_reply(body), "this reply is reserved for tracking-decide")
    require(quote in body, "decision quote is not in the user text")
    matched = row
  require(matched is not None, "decision source line is out of range")
  return matched


def human_quote(path, line, quote):
  return human_row(path, line, quote)["uuid"]


def verify_anchor(item, *, human=False):
  if human:
    return human_quote(item["path"], item["line"], item["quote"])
  require(file_contains(item), "quote is not on the source line")
  return None


def verify_all(items, *, human=False):
  seen = None
  for item in items:
    found = verify_anchor(item, human=human)
    if human:
      seen = found
  return seen


def split_lines(raw):
  # splitlines 會把 U+2028 當換行，行號會對不到原始檔。
  return raw.split("\n")


def entry(kind, entry_id, body):
  return {"id": entry_id, "type": kind, **body}


_SCAN_JSON = json.JSONDecoder().scan_once


def _drain_store(handle, remaining=()):
  try:
    for item in remaining:
      if isinstance(item, bytes):
        item.decode("utf-8")
    while True:
      chunk = handle.readlines(262144)
      if not chunk:
        break
      if isinstance(chunk[0], bytes):
        for raw_line in chunk:
          raw_line.decode("utf-8")
  except UnicodeError as error:
    raise Invalid("store contains non-utf8 bytes") from error


def iter_entries(handle):
  handle.seek(0)
  scan = _SCAN_JSON
  loads = json.loads
  _type = type
  _str = str
  _len = len
  number = 0
  remaining = ()
  try:
    while True:
      try:
        lines = handle.readlines(262144)
      except UnicodeError as error:
        raise Invalid("store contains non-utf8 bytes") from error
      if not lines:
        break
      is_bytes = isinstance(lines[0], bytes)
      for idx, line in enumerate(lines):
        number += 1
        remaining = lines[idx + 1:] if is_bytes else ()
        if is_bytes:
          try:
            line = line.decode("utf-8")
          except UnicodeError as error:
            raise Invalid("store contains non-utf8 bytes") from error
        if line and line[0] == "{":
          try:
            row, end = scan(line, 0)
          except (StopIteration, json.JSONDecodeError) as error:
            raise Invalid("damaged store line " + _str(number)) from error
          last = _len(line) - 1
          if (end == last and line[end] == "\n") or end == last + 1:
            if _type(row.get("id")) is _str and _type(row.get("type")) is _str:
              yield row
              continue
            raise Invalid("damaged store line " + _str(number))
        if not line or line.isspace():
          continue
        try:
          row = loads(line)
        except json.JSONDecodeError as error:
          raise Invalid("damaged store line " + _str(number)) from error
        if not (
          isinstance(row, dict) and isinstance(row.get("id"), str) and isinstance(row.get("type"), str)
        ):
          raise Invalid("damaged store line " + _str(number))
        yield row
  except (ValueError, RecursionError):
    # The full read used to detect invalid UTF-8 before reporting any damaged row.
    _drain_store(handle, remaining)
    raise


def load_entries(handle, *, kinds=None):
  return [row for row in iter_entries(handle) if kinds is None or row["type"] in kinds]


def by_id(rows):
  found = {}
  for row in rows:
    previous = found.get(row["id"])
    require(previous is None or same(previous, row), "conflicting entry id: " + row["id"])
    found[row["id"]] = row
  return found


def append_rows(handle, rows):
  handle.seek(0, os.SEEK_END)
  if handle.tell() and not raw_endswith_newline(handle):
    handle.write("\n")
  payload = "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows)
  handle.write(payload)
  handle.flush()
  os.fsync(handle.fileno())


def raw_endswith_newline(handle):
  handle.flush()
  fd = handle.fileno()
  size = os.fstat(fd).st_size
  if size == 0:
    return True
  return os.pread(fd, 1, size - 1) == b"\n"


def plan_append(existing, proposed):
  index = by_id(existing)
  fresh = []
  skipped = []
  for row in proposed:
    current = index.get(row["id"])
    if current is None:
      fresh.append(row)
      index[row["id"]] = row
      continue
    if row["type"] == "event" and current["type"] == "event" and not same(current, row):
      fresh.extend(event_supplements(current, row, index))
      skipped.append(row["id"])
      continue
    require(same(current, row), "conflicting entry id: " + row["id"])
    skipped.append(row["id"])
  return fresh, skipped


def point_id(event_id, kind, point):
  # 一點一筆。鍵只有 event、來源種類與 path:line，不帶整包、不 hash。
  return "event-evidence:" + event_id + ":" + kind + ":" + point["path"] + ":" + str(point["line"])


def link_id(event_id, issue):
  return "event-link:" + event_id + ":" + issue


def add_once(index, row, added):
  previous = index.get(row["id"])
  if previous is None:
    added.append(row)
    index[row["id"]] = row
    return
  require(same(previous, row), "conflicting entry id: " + row["id"])


def event_supplements(current, row, index):
  require(current["session"] == row["session"], "event session cannot change: " + current["id"])
  require(current["event_at"] == row["event_at"], "event time cannot change: " + current["id"])
  added = []
  groups = (
    ("anchor", row["anchors"], current["anchors"]),
    ("review", row["review_sources"], current["review_sources"]),
  )
  for kind, points, owned in groups:
    for point in points:
      if any(same(point, old) for old in owned):
        continue
      entry_id = point_id(current["id"], kind, point)
      supplement = entry(
        "event_evidence", entry_id, {"event_id": current["id"], "kind": kind, "source": point}
      )
      previous = index.get(entry_id)
      if previous is not None:
        require(
          previous["source"]["quote"] == point["quote"], "conflicting source quote: " + entry_id
        )
        continue
      add_once(index, supplement, added)
  for issue in row["issue_ids"]:
    if issue in current["issue_ids"]:
      continue
    add_once(
      index,
      entry(
        "event_link", link_id(current["id"], issue), {"event_id": current["id"], "issue_id": issue}
      ),
      added,
    )
  return added


def issue_ids(rows):
  return {row["issue_id"] for row in rows if row["type"] == "issue"}


def approved(rows, issue):
  decision = latest(rows, "decision", issue)
  return decision is not None and decision["action"] == "approve"


def latest(rows, kind, issue):
  return next(
    (row for row in reversed(rows) if row["type"] == kind and row.get("issue_id") == issue), None
  )


def open_store(path, create, *, writable=True):
  path = os.path.abspath(os.path.expanduser(path))
  if os.path.lexists(path):
    require(
      not os.path.islink(path) and stat.S_ISDIR(os.lstat(path).st_mode),
      "store must be a real directory",
    )
  elif create:
    os.makedirs(path, mode=0o700, exist_ok=True)
    require(
      not os.path.islink(path) and stat.S_ISDIR(os.lstat(path).st_mode),
      "store must be a real directory",
    )
  else:
    raise Invalid("store does not exist: " + path)
  target = os.path.join(path, RECORDS)
  if os.path.lexists(target):
    info = os.lstat(target)
    require(
      not stat.S_ISLNK(info.st_mode) and stat.S_ISREG(info.st_mode),
      "store file must be a regular file",
    )
    flags = (os.O_RDWR if writable else os.O_RDONLY) | os.O_NOFOLLOW
  else:
    require(create and writable, "store file does not exist")
    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
  handle = os.open(target, flags, 0o600)
  if writable:
    os.chmod(path, 0o700)
    os.fchmod(handle, 0o600)
  return path, handle


@contextmanager
def locked(path, create=False, *, writable=None):
  if writable is None:
    writable = create
  folder, handle = open_store(path, create, writable=writable)
  stream = os.fdopen(handle, "r+" if writable else "r", encoding="utf-8")
  try:
    fcntl.flock(stream.fileno(), fcntl.LOCK_EX if writable else fcntl.LOCK_SH)
    yield folder, stream
    if writable:
      stream.flush()
  finally:
    try:
      fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    finally:
      stream.close()


def review_seats(reviews):
  return {Path(review["path"]).stem for review in reviews
          if review["finding"].get("verdict") in ("CONFIRMED", "REFUTED", "UNCERTAIN")
          and not review["finding"].get("unconfirmed")}


CRITICS = {"verify-source", "verify-current"}


def packet_entries(packet):
  require(isinstance(packet, dict), "packet must be an object")
  require(type(packet.get("schema_version")) is int and packet.get("schema_version") == 1, "unsupported packet schema")
  if "ingest_version" in packet:
    require(type(packet["ingest_version"]) is int and packet["ingest_version"] == 1, "unsupported ingest version")
  run = packet.get("run")
  require(isinstance(run, dict), "run is required")
  run_id = ident(run.get("id"), "run.id")
  require(run.get("status") in ("complete", "partial"), "run.status must be complete or partial")
  moment(run.get("cutoff"), "run.cutoff")
  require(isinstance(run.get("source"), str) and run["source"], "run.source is required")
  issues = packet.get("issues", [])
  discoveries = packet.get("discoveries", [])
  events = packet.get("events", [])
  require(
    isinstance(issues, list) and isinstance(discoveries, list) and isinstance(events, list),
    "issues, discoveries, and events must be lists",
  )
  known = set()
  rows = []
  for item in issues:
    require(isinstance(item, dict), "issue must be an object")
    issue = ident(item.get("id"), "issue.id")
    require(issue not in known, "duplicate issue id in packet: " + issue)
    known.add(issue)
    related = item.get("related_to", [])
    require(isinstance(related, list), "related_to must be a list")
    require("title" in item, "issue.title is required")
    body = {
      "issue_id": issue,
      "title": text(item.get("title", ""), "issue.title"),
      "related_to": [ident(x, "related_to") for x in related],
    }
    rows.append(entry("issue", "issue:" + issue, body))
  for item in discoveries:
    require(isinstance(item, dict), "discovery must be an object")
    discovery = ident(item.get("id"), "discovery.id")
    issue = ident(item.get("issue_id"), "discovery.issue_id")
    require(issue in known, "unknown issue reference: " + issue)
    verification = item.get("verification")
    checks, raw = (value if isinstance(value, dict) else {} for value in (item.get("raw_reviews"), item.get("raw")))
    marked = item.get("unconfirmed") or raw.get("unconfirmed")
    incomplete = checks.get("role") == "primary" and not review_seats(checks.get("reviews", [])).issuperset(CRITICS)
    if marked or incomplete:
      verification = "pending"
    require(verification in VERIFICATIONS, "discovery.verification is invalid")
    source = anchor(item.get("source"), "discovery.source")
    accept_source(packet, item.get("source"), source)
    reviews = anchors(item.get("review_sources"), "discovery.review_sources", packet)
    if verification == "confirmed":
      require(reviews, "confirmed discovery needs review_sources")
    require(isinstance(item.get("scope"), str), "discovery.scope is required")
    body = {
      "issue_id": issue,
      "source": source,
      "verification": verification,
      "review_sources": reviews,
      "scope": item["scope"],
    }
    for key in ("note", "candidate", "counterevidence", "raw", "raw_reviews", "unconfirmed"):
      if key in item:
        body[key] = item[key]
    # Keep this policy stable when a later batch appends the other critic's result.
    if checks.get("role") == "primary":
      body["requires_critic_pair"] = True
    discovery_id = "discovery:" + discovery
    if "ingest_version" in packet and isinstance(body.get("raw_reviews"), dict):
      # A partial run and its later completion share the discovery; newly passed checks attach to it.
      raw_reviews = dict(body["raw_reviews"])
      copied = raw_reviews.pop("reviews", [])
      if verification != "confirmed":
        body["review_sources"] = []
      body["raw_reviews"] = raw_reviews
      for point, review in zip(reviews, copied, strict=True):
        if not review_seats([review]):
          continue
        entry_id = f"discovery-review:{discovery}:{point['path']}:{point['line']}"
        rows.append(entry("discovery_review", entry_id,
                          {"discovery_id": discovery_id, "issue_id": issue, "source": point, "review": review}))
    rows.append(entry("discovery", discovery_id, body))
  for item in events:
    require(isinstance(item, dict), "event must be an object")
    if item.get("unconfirmed"):
      continue
    event = ident(item.get("id"), "event.id")
    require(isinstance(item.get("session"), str) and item["session"], "event.session is required")
    moment(item.get("event_at"), "event.event_at")
    verification = item.get("verification")
    require(verification in ("confirmed", "uncertain", "refuted"), "event.verification is invalid")
    points = anchors(item.get("anchors"), "event.anchors", packet)
    reviews = anchors(item.get("review_sources"), "event.review_sources", packet)
    if verification == "confirmed":
      require(points, "confirmed event needs anchors")
      require(reviews, "confirmed event needs review_sources")
    require(isinstance(item.get("scope"), str), "event.scope is required")
    raw_links = item.get("issue_ids")
    require(isinstance(raw_links, list) and raw_links, "event.issue_ids is required")
    links = [ident(x, "event.issue_ids") for x in raw_links]
    unknown = [x for x in links if x not in known]
    require(not unknown, "unknown issue reference: " + ",".join(unknown))
    body = {
      "session": item["session"],
      "event_at": item["event_at"],
      "anchors": points,
      "verification": verification,
      "review_sources": reviews,
      "scope": item["scope"],
      "issue_ids": links,
    }
    rows.append(entry("event", "event:" + event, body))
  run_body = {
    "run_id": run_id,
    "source": run["source"],
    "status": run["status"],
    "cutoff": run["cutoff"],
  }
  if "run_metadata" in packet:
    metadata = packet["run_metadata"]
    if isinstance(metadata, dict) and "rule_reviews" in metadata:
      require("ingest_version" in packet and "plan" in metadata and run["status"] == "complete",
              "rule reviews require a verified complete run")
    run_body["run_metadata"] = metadata
  entry_id = "run-batch:" + batch_key(run_id, run["status"]) if "ingest_version" in packet else "run:" + run_id
  rows.append(entry("run", entry_id, run_body))
  return rows


def packet_destinations(value):
  require(isinstance(value, list), "tracking_dispositions must be a list")
  found = {}
  for index, item in enumerate(value):
    label = "tracking_dispositions[" + str(index) + "]"
    require(isinstance(item, dict), label + " must be an object")
    if item.get("unconfirmed"):
      continue
    key = ident(item.get("observation_key"), label + ".observation_key")
    require(key not in found, label + " repeats the destination of " + key)
    decision = item.get("disposition")
    require(decision in DESTINATIONS, label + ".disposition is invalid")
    if decision in ("reclassified", "rejected"):
      require(
        isinstance(item.get("reason"), str) and item["reason"].strip(), label + " needs a reason"
      )
    if decision == "reclassified":
      require(item.get("to_outcome") in OUTCOMES, label + ".to_outcome is invalid")
    if decision == "merged":
      require(isinstance(item.get("merged_from"), list), label + ".merged_from must be a list")
    found[key] = item
  return found


def optional_coverage(value, label):
  require(value is None or value in COVERAGE, label + " must be yes, no or unknown")
  return value


def unkeyed_reason(item):
  """Why an unreviewed observation with no evidence cannot become an event observation, else None.

  Evidence is what gives an observation its event key. Only an unreviewed one may lack it; every other
  gap or wrong type is a malformed packet and still rejects the batch.
  """
  if not isinstance(item, dict) or item.get("outcome") != "unreviewed":
    return None
  if item.get("evidence") not in (None, []) or item.get("events") not in (None, []):
    return None
  issue = item.get("issue_id")
  change_id = item.get("change_id")
  if not (isinstance(issue, str) and issue.strip()):
    return None
  if change_id is not None and not (isinstance(change_id, str) and change_id.strip()):
    return None
  return "unreviewed and no evidence, so there is no event to key" + (
    "" if change_id is not None else "; change_id is also missing"
  )


def unkeyed_observations(packet):
  found = []
  for item in packet.get("observation_proposals", []):
    if item.get("unconfirmed"):
      continue
    reason = unkeyed_reason(item)
    if reason is not None:
      found.append({"issue_id": item["issue_id"], "change_id": item.get("change_id"), "reason": reason})
  return found


def proposal_events(item, label, destinations):
  require(isinstance(item, dict), label + " must be an object")
  if item.get("unconfirmed") or unkeyed_reason(item) is not None:
    return []
  issue = ident(item.get("issue_id"), label + ".issue_id")
  change_id = ident(item.get("change_id"), label + ".change_id")
  outcome = item.get("outcome")
  require(outcome in OUTCOMES, label + ".outcome is invalid")
  covered = optional_coverage(item.get("covered"), label + ".covered")
  evidence = item.get("evidence")
  events = item.get("events")
  require(isinstance(evidence, list) and evidence, label + ".evidence must be a non-empty list")
  roles = [point.get("role") if isinstance(point, dict) else None for point in evidence]
  if all(role is None for role in roles):
    return legacy_events(item, label, issue, change_id, outcome)
  for position, role in enumerate(roles):
    require(role in EVIDENCE_ROLES, label + ".evidence[" + str(position) + "].role must be action or context")
  actions = [point for point, role in zip(evidence, roles, strict=False) if role == "action"]
  require(actions, label + ".evidence needs at least one action")
  # events[] 由驗收器逐筆從 action 證據產生；缺少或對不上，代表它沒走過驗收，不當舊格式收。
  require(
    isinstance(events, list) and len(events) == len(actions),
    label + ".events must match the action evidence one to one",
  )
  found = []
  for position, (event, point) in enumerate(zip(events, actions, strict=False)):
    where = label + ".events[" + str(position) + "]"
    require(isinstance(event, dict), where + " must be an object")
    require(event.get("synthetic_evaluation") is not True, where + " is a synthetic evaluation, not a tracking observation")
    key = ident(event.get("observation_key"), where + ".observation_key")
    event_key = ident(event.get("event_key"), where + ".event_key")
    require(
      event.get("change_id") == change_id and key == event_key + "|" + change_id,
      where + " does not match its event key and change",
    )
    loaded = event.get("loaded")
    require(loaded in LOAD_STATES, where + ".loaded is invalid")
    require(isinstance(event.get("basis"), str) and event["basis"], where + ".basis is required")
    reason = event.get("reason")
    require(reason is None or isinstance(reason, str), where + ".reason must be a string")
    if loaded != "loaded":
      require(reason is not None and reason.strip(), where + " needs a reason unless loaded")
    at = event.get("event_time")
    if at is not None:
      moment(at, where + ".event_time")
    if event.get("load_time") is not None:
      moment(event["load_time"], where + ".load_time")
    require(at is not None or loaded != "loaded", where + " is loaded but has no event_time")
    session = point.get("session")
    line = point.get("source_line")
    quote = point.get("quote")
    require(isinstance(session, str) and session.strip(), where + " evidence needs a session")
    require(
      isinstance(line, int) and not isinstance(line, bool) and line >= 1,
      where + " evidence source_line must be a positive integer",
    )
    require(isinstance(quote, str) and quote.strip(), where + " evidence needs a quote")
    coverage = optional_coverage(event.get("covered", covered), where + ".covered")
    destination = destinations.get(key)
    if destination is not None:
      require(
        destination["disposition"] != "rejected",
        where + " is rejected in tracking_dispositions but still cited: " + key,
      )
      if destination["disposition"] == "reclassified":
        require(destination["to_outcome"] == outcome, where + " outcome is not the to_outcome")
    found.append(
      {
        "kind": "action",
        "key": key,
        "label": where,
        "issue_id": issue,
        "change_id": change_id,
        "outcome": outcome,
        "event": event,
        "point": {"session": session, "source_line": line, "quote": quote},
        "covered": coverage if coverage is not None else "unknown",
        "destination": destination,
      }
    )
  by_event = {entry["event"]["event_key"]: entry for entry in found}
  for position, (point, role) in enumerate(zip(evidence, roles, strict=False)):
    if role != "context":
      continue
    where = label + ".evidence[" + str(position) + "]"
    home = by_event.get(point.get("event_key"))
    require(home is not None, where + " is a context and needs the event_key of one of this observation's events")
    session, line, quote = point.get("session"), point.get("source_line"), point.get("quote")
    require(isinstance(session, str) and session.strip(), where + " needs a session")
    require(isinstance(line, int) and not isinstance(line, bool) and line >= 1, where + " source_line must be a positive integer")
    require(isinstance(quote, str) and quote.strip(), where + " needs a quote")
    found.append(
      {
        "kind": "context",
        "key": home["key"],
        "label": where,
        "issue_id": issue,
        "change_id": change_id,
        "point": {"session": session, "source_line": line, "quote": quote, "role": "context"},
      }
    )
  return found


def legacy_events(item, label, issue, change_id, outcome):
  """Evidence without roles comes from a report written before roles existed.

  Which entries were the mistaken action is unknown, so no event can be keyed and no time is trusted: the
  observation is written without event_time (the store's legacy shape), listed apart and never counted.
  """
  evidence = item["evidence"]
  points = []
  for position, point in enumerate(evidence):
    where = label + ".evidence[" + str(position) + "]"
    require(isinstance(point, dict), where + " must be an object")
    session, line, quote = point.get("session"), point.get("source_line"), point.get("quote")
    require(isinstance(session, str) and session.strip(), where + " needs a session")
    require(isinstance(line, int) and not isinstance(line, bool) and line >= 1, where + " source_line must be a positive integer")
    require(isinstance(quote, str) and quote.strip(), where + " needs a quote")
    points.append({"session": session, "source_line": line, "quote": quote})
  # 舊 cross 的去向以事件鍵為單位；這些鍵在舊格式下不產生觀察，但去向不能因此被當成找不到歸宿。
  carried = [
    event["observation_key"]
    for event in item.get("events") or []
    if isinstance(event, dict) and isinstance(event.get("observation_key"), str)
  ]
  key = "legacy:" + issue + "|" + change_id + "|" + outcome + "|" + points[0]["session"] + ":" + str(points[0]["source_line"])
  return [
    {
      "kind": "legacy",
      "key": key,
      "label": label + ".evidence[" + str(position) + "]",
      "issue_id": issue,
      "change_id": change_id,
      "outcome": outcome,
      "point": point,
      "carries": carried,
    }
    for position, point in enumerate(points)
  ]


def packet_observations(packet):
  """Validate the observation sections alone; the store is not needed to say a packet is malformed."""
  proposals = packet.get("observation_proposals", [])
  require(isinstance(proposals, list), "observation_proposals must be a list")
  entries = packet.get("tracking_dispositions", [])
  destinations = packet_destinations(entries)
  pending = {d.get("observation_key") for d in entries if d.get("unconfirmed")}
  found = []
  for index, item in enumerate(proposals):
    keys = {event.get("observation_key") for event in item.get("events") or [] if isinstance(event, dict)}
    if item.get("unconfirmed") or keys & pending:
      for key in keys:
        destinations.pop(key, None)
      continue
    found.extend(proposal_events(item, "observation_proposals[" + str(index) + "]", destinations))
  landed = {item["key"] for item in found if item["kind"] != "legacy"}
  landed.update(key for item in found for key in item.get("carries", ()))
  for key, destination in destinations.items():
    require(
      destination["disposition"] == "rejected" or key in landed,
      "tracking_dispositions says " + destination["disposition"] + " but no observation carries " + key,
    )
  rejected = [
    {"observation_key": key, "reason": item["reason"]}
    for key, item in destinations.items()
    if item["disposition"] == "rejected"
  ]
  return found, rejected, bool(proposals) or bool(destinations)


def judge(event, outcome, effective_at):
  """What the stored change says about one event. The store's effective_at outranks the packet's claim."""
  at = event.get("event_time")
  if at is not None and moment(at, "event_time") < moment(effective_at, "effective_at"):
    return "invalid", "event at " + at + " is before the change took effect at " + effective_at
  loaded_at = event.get("load_time")
  if (
    event["loaded"] == "not_loaded"
    and event["basis"] in STALE_LOAD_BASES
    and loaded_at is not None
    and moment(loaded_at, "load_time") < moment(effective_at, "effective_at")
  ):
    return "invalid", (
      "session 載入的版本早於生效時間（最後載入 " + loaded_at + "，生效 " + effective_at + "）"
    )
  if event["basis"] == "event_before_effective":
    return "unchecked", "the packet put the event before the change took effect, but the stored effective_at does not"
  if event["loaded"] == "loaded":
    return outcome, event.get("reason")
  return event["loaded"], event["reason"]


def observation_bodies(rows, run_id, proposals):
  changes = {row["id"]: row for row in rows if row["type"] == "change"}
  built = []
  for item in proposals:
    found = changes.get("change:" + item["change_id"])
    require(
      found is not None and found["issue_id"] == item["issue_id"],
      item["label"] + ": observation change is not on this issue",
    )
    if item["kind"] == "context":
      built.append({"key": item["key"], "body": {"run_id": run_id, "evidence": item["point"]}, "kind": "context"})
      continue
    if item["kind"] == "legacy":
      body = {
        "issue_id": item["issue_id"],
        "observation_id": item["key"],
        "change_id": item["change_id"],
        "outcome": item["outcome"],
        "evidence": item["point"],
        "run_id": run_id,
      }
      built.append({"key": item["key"], "body": body, "destination": None, "kind": "legacy"})
      continue
    event = item["event"]
    result, why = judge(event, item["outcome"], found["effective_at"])
    body = {
      "issue_id": item["issue_id"],
      "observation_id": item["key"],
      "change_id": item["change_id"],
      "outcome": result,
      "reported_outcome": item["outcome"],
      "at": event.get("event_time"),
      "event_time": event.get("event_time"),
      "event_key": event["event_key"],
      "session": item["point"]["session"],
      "loaded": event["loaded"],
      "basis": event["basis"],
      "reason": why,
      "evidence": item["point"],
      "run_id": run_id,
    }
    if result == "recurrence":
      body["covered"] = item["covered"]
    destination = item["destination"]
    if destination is not None:
      body["cross_disposition"] = {
        name: value for name, value in destination.items() if name != "observation_key"
      }
    built.append({"key": item["key"], "body": body, "destination": destination, "kind": "action"})
  return built


def observation_core(body):
  # 判斷結果的欄位。載入原因的文字改寫不構成改判。
  return (
    body["issue_id"],
    body["change_id"],
    body["outcome"],
    body.get("event_time"),
    body.get("covered"),
  )


def remember(points, key, point):
  """Quotes already stored for one observation, per cited line, in the order they were written."""
  quotes = points.setdefault(key, {}).setdefault((point["session"], point["source_line"]), [])
  if point["quote"] not in quotes:
    quotes.append(point["quote"])
  return quotes


def observation_history(rows):
  """Per observation id: its base row and corrections in file order, plus every evidence point and run seen."""
  history = {}
  points = {}
  runs = {}
  for row in rows:
    kind = row["type"]
    if kind not in OBSERVATION_RECORDS:
      continue
    key = row["observation_id"]
    if kind in OBSERVATION_STATES:
      history.setdefault(key, []).append(row)
    if isinstance(row.get("evidence"), dict):
      remember(points, key, row["evidence"])
    if isinstance(row.get("run_id"), str):
      runs.setdefault(key, set()).add(row["run_id"])
  return history, points, runs


def current_observations(rows):
  # Replacing an existing value keeps the observation's first position in file order.
  current = {row["observation_id"]: row for row in rows if row["type"] in OBSERVATION_STATES}
  return list(current.values())


def plan_observations(rows, built):
  history, points, runs = observation_history(rows)
  fresh = []
  tally = {
    "new": 0,
    "replayed": 0,
    "supplemented": 0,
    "corrected": 0,
    "legacy": {"new": 0, "replayed": 0, "supplemented": 0},
  }

  def settle(key, body, bucket):
    # 同一事件的證據點：這句引文記過就是重播，沒記過才是補證。引文是證據、不是事件身分，
    # 同一行換引文不構成衝突。
    point = body["evidence"]
    place = (point["session"], point["source_line"])
    known = points.get(key, {}).get(place, [])
    if point["quote"] in known:
      bucket["replayed"] += 1
      return False
    # 同一行的第二句起加序號：id 不能和第一句的補證撞在一起，又要重播時算得出同一個 id。
    suffix = ":" + str(len(known)) if known else ""
    row = entry(
      "observation_evidence",
      "observation-evidence:" + key + ":" + place[0] + ":" + str(place[1]) + suffix,
      {"observation_id": key, "run_id": body["run_id"], "evidence": point},
    )
    fresh.append(row)
    remember(points, key, point)
    bucket["supplemented"] += 1
    return True

  # 佐證掛在事件的觀察上，所以排在所有觀察之後處理，不論它在證據清單的哪個位置。
  ordered = [item for item in built if item["kind"] != "context"] + [
    item for item in built if item["kind"] == "context"
  ]
  for item in ordered:
    key, body = item["key"], item["body"]
    states = history.get(key, [])
    bucket = tally["legacy"] if item["kind"] == "legacy" else tally
    if item["kind"] == "context":
      require(states, "context evidence has no observation to attach to: " + key)
      settle(key, body, tally)
      continue
    if not states:
      row = entry("observation", "observation:" + key, body)
      fresh.append(row)
      history[key] = [row]
      remember(points, key, body["evidence"])
      runs.setdefault(key, set()).add(body["run_id"])
      bucket["new"] += 1
      continue
    same_run = next((state for state in states if state.get("run_id") == body["run_id"]), None)
    if same_run is not None:
      require(
        observation_core(same_run) == observation_core(body),
        "conflicting observation in one run: " + key,
      )
      settle(key, body, bucket)
    elif body["run_id"] in runs.get(key, set()):
      # 這一輪先前只補過證，結果之後可能已被更正；重播它不能把結果改回去。
      settle(key, body, bucket)
    elif observation_core(states[-1]) == observation_core(body):
      # 結果相同又沒補到新證據的一輪不會寫任何列；沒有這筆紀錄，之後別輪更正了結果，
      # 重播這一輪就認不出它已處理過，會把較新的更正改回去。
      if not settle(key, body, bucket):
        fresh.append(
          entry(
            "observation_run",
            "observation-run:" + key + ":" + body["run_id"],
            {"observation_id": key, "run_id": body["run_id"]},
          )
        )
      runs.setdefault(key, set()).add(body["run_id"])
    elif (item["destination"] or {}).get("automatic") is True and body.get("outcome") == "unreviewed":
      # cross-prep marks readings that disagreed inside one run as automatic unreviewed. That run could not judge;
      # it is no evidence against an outcome an earlier run settled, so it is recorded as seen, not as a correction
      # (advisor review 2026-12-21, Codex 12).
      if not settle(key, body, bucket):
        fresh.append(
          entry(
            "observation_run",
            "observation-run:" + key + ":" + body["run_id"],
            {"observation_id": key, "run_id": body["run_id"]},
          )
        )
      runs.setdefault(key, set()).add(body["run_id"])
    else:
      destination = item["destination"] or {}
      reason = destination.get("reason") if destination.get("disposition") == "reclassified" else None
      require(reason, "a changed observation needs a reclassification reason: " + key)
      number = sum(1 for state in states if state["type"] == "observation_correction") + 1
      row = entry(
        "observation_correction",
        "observation-correction:" + key + ":" + str(number),
        {**body, "supersedes": states[-1]["id"], "correction_reason": reason},
      )
      fresh.append(row)
      states.append(row)
      remember(points, key, body["evidence"])
      runs.setdefault(key, set()).add(body["run_id"])
      tally["corrected"] += 1
  return fresh, tally


BATCH_STATES = ("partial", "complete")


def batch_key(run_id, status):
  return status + ":" + run_id


def batch_state(index, run_id, status):
  key = batch_key(run_id, status)
  started = index.get("ingest-start:" + key)
  receipt = index.get("ingest-receipt:" + key)
  run_entry = index.get("run-batch:" + key)
  if not (started or receipt or run_entry):
    if "run:" + run_id in index:
      return {"state": "unknown", "reason": "legacy run has no batch receipt"}
    return {"state": "absent"}
  if not started or started.get("type") != "ingest_start" or not isinstance(started.get("rows"), dict):
    return {"state": "unknown", "reason": "missing or invalid batch start"}
  missing = sorted(row_id for row_id, kind in started["rows"].items() if index.get(row_id, {}).get("type") != kind)
  result = {"event_keys": started.get("event_keys", [])}
  if not receipt or receipt.get("type") != "ingest_receipt" or receipt.get("start_id") != started["id"] or not run_entry:
    return {**result, "state": "unknown", "reason": "batch has no matching final receipt", "missing_ids": missing}
  if missing or run_entry.get("run_id") != run_id or run_entry.get("status") != status:
    return {**result, "state": "unknown", "reason": "batch receipt disagrees with stored rows", "missing_ids": missing}
  return {**result, "state": "applied", "receipt_id": receipt["id"], "cutoff": run_entry["cutoff"],
          "source": run_entry["source"]}


def revise_discoveries(existing, proposed, run):
  """Link what a completion changed to the discoveries its own applied partial batch wrote."""
  index = by_id(existing)
  partial = batch_state(index, run["id"], "partial")
  # The id is only a folder name, which another run can reuse.
  if partial["state"] != "applied" or (partial["source"], partial["cutoff"]) != (run["source"], run["cutoff"]):
    return proposed
  written = index["ingest-start:" + batch_key(run["id"], "partial")]["written_ids"]
  revised = {row["id"]: "discovery-revision:" + row["id"].removeprefix("discovery:") for row in proposed
             if row["type"] == "discovery" and row["id"] in written and not same(index[row["id"]], row)}
  rows = []
  for row in proposed:
    if row["id"] in revised:
      row = {**row, "id": revised[row["id"]], "supersedes": row["id"]}
    elif row["type"] == "discovery_review" and row["discovery_id"] in revised:
      # These checks judged the revised text, so they must not attach to the earlier one.
      home, point = revised[row["discovery_id"]], row["source"]
      row = {**row, "id": f"discovery-review:{home}:{point['path']}:{point['line']}", "discovery_id": home}
    rows.append(row)
  return rows


def current_discoveries(rows):
  replaced = {row["supersedes"] for row in rows if row["type"] == "discovery" and "supersedes" in row}
  # Critic results are appended independently. Recompute eligibility so a later review can complete a partial import.
  seats = {}
  for row in rows:
    if row["type"] == "discovery_review":
      seats.setdefault(row["discovery_id"], set()).update(review_seats([row["review"]]))
  current = []
  for row in rows:
    if row["id"] in replaced:
      continue
    checks = row["raw_reviews"] if isinstance(row.get("raw_reviews"), dict) else {}
    # Older ledgers did not archive both seats. Preserve their historical session counts.
    if (row["type"] == "discovery" and row.get("requires_critic_pair")
        and not (seats.get(row["id"], set()) | review_seats(checks.get("reviews", []))).issuperset(CRITICS)):
      row = {**row, "unconfirmed": True, "verification": "pending"}
    current.append(row)
  return current


def plan_ingest(existing, proposed, proposals, run_id, status, recoverable):
  fresh, skipped = plan_append(existing, proposed)
  extra, tally = plan_observations(existing, observation_bodies(existing, run_id, proposals))
  fresh += extra
  starts = [row for row in existing if row["type"] == "ingest_start"]
  if not recoverable and not starts:
    return fresh, skipped, tally, [], None
  index = by_id(existing)
  event_keys = sorted({row["id"].removeprefix("event:") for row in proposed if row["type"] == "event"}
                      | {item["event"]["event_key"] for item in proposals if item["kind"] == "action"})
  required = {row["id"]: row["type"] for row in (*proposed, *fresh)}
  required.update(("observation:" + item["key"], "observation") for item in proposals)
  required.update(("change:" + item["change_id"], "change") for item in proposals)
  for start in starts:
    if (start["run_id"] == run_id or required.keys() & set(start["written_ids"])
        or any(key in event_keys for key in start["event_keys"])):
      prior = batch_state(index, start["run_id"], start["status"])
      require(prior["state"] == "applied", "overlapping batch state unknown; look up the original events")
  if not recoverable:
    require(not fresh or not any(start["run_id"] == run_id for start in starts),
            "run already has a recoverable batch; look up the original events")
    return fresh, skipped, tally, [], None
  state = batch_state(index, run_id, status)
  require(state["state"] != "unknown", "batch state unknown; look up the run and its original events before retrying")
  other = "partial" if status == "complete" else "complete"
  other_state = batch_state(index, run_id, other)["state"]
  require(other_state != "unknown", "prior batch state unknown; look up the run before retrying")
  proposed_ids = sorted(row["id"] for row in proposed)
  key = batch_key(run_id, status)
  if state["state"] == "applied":
    started = index["ingest-start:" + key]
    require(not fresh and proposed_ids == started.get("proposed_ids") and event_keys == state["event_keys"],
            "packet disagrees with applied batch; look up the original events")
    return fresh, skipped, tally, [], state
  require(status != "partial" or other_state != "applied", "the completed run is already applied; look up the original events")
  started = entry("ingest_start", "ingest-start:" + key, {"run_id": run_id, "status": status,
                  "proposed_ids": proposed_ids, "event_keys": event_keys, "rows": required,
                  "written_ids": [row["id"] for row in fresh]})
  receipt = entry("ingest_receipt", "ingest-receipt:" + key, {"start_id": started["id"]})
  return fresh, skipped, tally, [started, *fresh, receipt], state


def ingest(store, packet_path, apply):
  packet = json.loads(read_regular(packet_path))
  proposed = packet_entries(packet)
  proposals, rejected, tracked = packet_observations(packet)
  run_id = packet["run"]["id"]
  status = packet["run"]["status"]
  recoverable = "ingest_version" in packet

  def process(existing, handle=None):
    # Only a packet checked against its retained run below may revise what the partial batch stored.
    verified = recoverable and status == "complete" and "plan" in (packet.get("run_metadata") or {})
    # An exact replay of an old discovery must not opt it into the new policy.
    legacy = {row["id"]: row for row in existing if row["type"] == "discovery" and "requires_critic_pair" not in row}
    rows = [legacy[row["id"]] if row.get("requires_critic_pair") and row["id"] in legacy
            and same({**legacy[row["id"]], "requires_critic_pair": True}, row) else row for row in proposed]
    if verified:
      rows = revise_discoveries(existing, rows, packet["run"])
    fresh, skipped, tally, committed, state = plan_ingest(existing, rows, proposals, run_id, status, recoverable)
    if committed and "plan" in packet.get("run_metadata", {}):
      spec = importlib.util.spec_from_file_location("retro_import", Path(__file__).with_name("retro-import.py"))
      importer = importlib.util.module_from_spec(spec)
      spec.loader.exec_module(importer)
      try:
        importer.validate_retained_packet(packet)
      except (OSError, ValueError, KeyError, TypeError) as error:
        raise Invalid(str(error)) from error
    if apply and fresh:
      append_rows(handle, committed or fresh)
    out = {"ok": True, "command": "ingest", "apply": apply, "appended": len(fresh),
           "noop": len(skipped) + tally["replayed"] + tally["legacy"]["replayed"],
           "ids": [row["id"] for row in fresh]}
    if tracked:
      out["observations"] = {**tally, "rejected": rejected, "unkeyed": unkeyed_observations(packet)}
    if recoverable:
      out["events"] = {"new": sum(row["type"] == "event" for row in fresh),
                       "replayed": sum(row_id.startswith("event:") for row_id in skipped),
                       "supplemented": sum(row["type"] in ("event_evidence", "event_link") for row in fresh)}
      out["batch"] = {"run_id": run_id, "status": status,
                      "state": "applied" if apply else state["state"],
                      "receipt_id": "ingest-receipt:" + batch_key(run_id, status) if apply else state.get("receipt_id")}
    return out

  # 驗證先於開檔。全新 dry-run 不建立空 records。
  if not apply and not os.path.lexists(os.path.join(os.path.abspath(os.path.expanduser(store)), RECORDS)):
    return process([])
  with locked(store, create=apply) as (_folder, handle):
    return process(load_entries(handle), handle)


def lookup_ingest(store, run_id, events):
  ident(run_id, "run")
  for key in events:
    ident(key, "event")
  rows = []
  try:
    if os.path.lexists(os.path.join(os.path.expanduser(store), RECORDS)):
      with locked(store) as (_folder, handle):
        rows = load_entries(handle)
    index = by_id(rows)
    batches = {status: batch_state(index, run_id, status) for status in BATCH_STATES}
  except (OSError, ValueError) as error:
    index = {}
    rows = []
    batches = {status: {"state": "unknown", "reason": str(error)} for status in BATCH_STATES}
  unknown = any(batch["state"] == "unknown" for batch in batches.values())
  resolved = []
  for key in events:
    event_id = "event:" + key
    record = index.get(event_id)
    history = [row for row in rows if row["type"] in OBSERVATION_STATES and row.get("event_key") == key]
    resolved.append({"event_key": key, "state": "present" if record or history else "unknown" if unknown else "absent",
                     "record": record, "observation_history": history,
                     "supplements": [row for row in rows if row.get("event_id") == event_id],
                     "batches": [status for status, batch in batches.items()
                                 if batch["state"] == "applied" and key in batch["event_keys"]]})
  return {"ok": True, "command": "lookup", "run_id": run_id, "batches": batches, "events": resolved}


def read_regular(path):
  path = os.path.realpath(path)
  require(os.path.isfile(path) and not os.path.islink(path), "packet is not a regular file")
  try:
    handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
  except OSError as error:
    raise Invalid("cannot read packet") from error
  try:
    with os.fdopen(handle, "r", encoding="utf-8") as stream:
      return stream.read()
  except UnicodeError as error:
    raise Invalid("packet is not utf-8") from error


def decision_entry(issue, action, source, note, *, uuid=None):
  if uuid is None:
    uuid = verify_anchor(source, human=True)
  entry_id = uuid + ":" + issue + ":" + action
  body = {"issue_id": issue, "action": action, "source": source, "event_uuid": uuid}
  if note is not None:
    body["note"] = note
  return entry("decision", entry_id, body)


def is_human_turn(row):
  if row.get("isSidechain") or row.get("isMeta") or row.get("type") != "user":
    return False
  message = row.get("message")
  if not isinstance(message, dict) or message.get("role") != "user":
    return False
  content = message.get("content")
  if isinstance(content, str):
    parts = [content]
  elif isinstance(content, list):
    parts = []
    for block in content:
      if isinstance(block, dict) and block.get("type") == "tool_result":
        return False
      if isinstance(block, str):
        parts.append(block)
      elif isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
        parts.append(block["text"])
  else:
    return False
  joined = "\n".join(parts).lstrip()
  return bool(joined) and not joined.startswith((*NOTICE, "<local-command-stdout>", "<command-name>"))


def assistant_visible_text(row):
  message = row.get("message") if isinstance(row.get("message"), dict) else None
  if row.get("type") != "assistant" and (message is None or message.get("role") != "assistant"):
    return ""
  content = message.get("content") if message is not None else row.get("content")
  if isinstance(content, str):
    return content
  if not isinstance(content, list):
    return ""
  return "\n".join(
    block if isinstance(block, str) else block["text"]
    for block in content
    if isinstance(block, str)
    or (isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str))
  )


def issue_markers(existing):
  issues = {row["issue_id"]: row for row in existing if row["type"] == "issue"}
  derived = {}
  owners = {}
  for iid, irow in issues.items():
    tokens = set()
    for seg in iid.split(":"):
      if len(seg) >= 6 and seg != "imported":
        tokens.add(seg)
    title = (irow.get("title") or "").strip()
    if len(title) >= 4:
      tokens.add(title)
    core = title.split("（", 1)[0].split("(", 1)[0].strip()
    if len(core) >= 6:
      tokens.add(core)
    for row in existing:
      if row["type"] == "discovery" and row.get("issue_id") == iid:
        cand = (row.get("candidate") or "").strip()
        if len(cand) >= 8:
          tokens.add(cand)
    derived[iid] = tokens
    for tok in tokens:
      owners[tok] = owners.get(tok, 0) + 1
  return {
    iid: {iid, *(tok for tok in derived[iid] if owners[tok] == 1)}
    for iid in issues
  }


def presented_issues_in_text(body, markers):
  if not body:
    return set()
  return {iid for iid, toks in markers.items() if any(tok and tok in body for tok in toks)}


def verify_presented_before_decision(source, targets, existing):
  # 短答（如「1, 2 都做」）不含完整 issue_id 時，核對該句之前的 assistant 候選呈現回合確實列過每一個目標問題，
  # 防止把同一句短答順手綁到從未在場呈現的其他問題。
  need = [iid for iid in targets if iid not in source["quote"]]
  if not need:
    return
  markers = issue_markers(existing)
  groups = [[]]
  for number, row in jsonl_records(source["path"]):
    if number >= source["line"]:
      break
    if is_human_turn(row):
      groups.append([])
      continue
    shown = assistant_visible_text(row)
    if shown:
      groups[-1].append(shown)
  recent_text = "\n".join(groups[-1])
  recent_hits = presented_issues_in_text(recent_text, markers)
  if all(iid in recent_hits for iid in need):
    return
  latest_table_text = ""
  for earlier in reversed(groups[:-1]):
    chunk = "\n".join(earlier)
    if len(presented_issues_in_text(chunk, markers)) >= 2:
      latest_table_text = chunk
      break
  combined_hits = presented_issues_in_text((latest_table_text + "\n" + recent_text).strip(), markers)
  for iid in need:
    require(
      iid in combined_hits,
      f"issue {iid} was not presented in assistant messages before line {source['line']}",
    )


def parse_decide_issues(args):
  raw_items = []
  if getattr(args, "issue", None) is not None:
    raw_items.append(ident(args.issue, "issue"))
  for group in getattr(args, "issues", None) or []:
    require(isinstance(group, str) and group.strip(), "issues must be a non-empty id list")
    parts = [part.strip() for part in group.split(",")]
    require(all(parts), "issues contains an empty id")
    for part in parts:
      raw_items.append(ident(part, "issue"))
  require(bool(raw_items), "either --issue or --issues is required")
  seen = set()
  ordered = []
  for item in raw_items:
    require(item not in seen, "duplicate issue in decide: " + item)
    seen.add(item)
    ordered.append(item)
  return ordered


def decide(args):
  source = anchor({"path": args.source, "line": args.line, "quote": args.quote}, "source")
  targets = parse_decide_issues(args)
  uuid = verify_anchor(source, human=True)
  rows = [decision_entry(issue, args.action, source, args.note, uuid=uuid) for issue in targets]
  with locked(args.store, create=args.apply) as (_folder, handle):
    existing = load_entries(handle)
    known = {item["issue_id"] for item in existing if item["type"] == "issue"}
    for issue in targets:
      require(issue in known, "unknown issue reference: " + issue)
    if len(targets) > 1:
      verify_presented_before_decision(source, targets, existing)
    fresh, skipped = plan_append(existing, rows)
    for row in fresh:
      issue = row["issue_id"]
      bound_other = next(
        (
          item["issue_id"]
          for item in existing
          if item["type"] == "decision"
          and item.get("event_uuid") == uuid
          and item.get("issue_id") != issue
        ),
        None,
      )
      if bound_other is not None:
        require(
          issue in source["quote"],
          f"event_uuid {uuid} already bound to {bound_other}; quote must explicitly name {issue}",
        )
    if args.apply and fresh:
      append_rows(handle, fresh)
  payload = {
    "ok": True,
    "command": "decision",
    "apply": args.apply,
    "appended": len(fresh),
    "noop": len(skipped),
    "id": rows[0]["id"],
  }
  if len(rows) > 1:
    payload["ids"] = [row["id"] for row in rows]
  return payload


def require_approved(rows, issue):
  require(
    any(row["type"] == "issue" and row["issue_id"] == issue for row in rows),
    "unknown issue reference: " + issue,
  )
  require(approved(rows, issue), "issue is not approved: " + issue)


def progress_id(rows, issue, body):
  # Caller 沒給 progress id。完整內容相同才視為重播，否則用序號另立。
  matches = [
    row
    for row in rows
    if row["type"] == "progress"
    and row["issue_id"] == issue
    and same(row, entry("progress", row["id"], body))
  ]
  if matches:
    return matches[-1]["id"]
  used = sum(1 for row in rows if row["type"] == "progress" and row["issue_id"] == issue)
  return "progress:" + issue + ":" + str(used + 1)


def progress(args):
  source = anchor({"path": args.source, "line": args.line, "quote": args.quote}, "source")
  verify_anchor(source)
  issue = ident(args.issue, "issue")
  body = {
    "issue_id": issue,
    "state": args.state,
    "note": text(args.note, "note"),
    "source": source,
  }
  if args.next is not None:
    body["next"] = text(args.next, "next")
  with locked(args.store, create=args.apply) as (_folder, handle):
    existing = load_entries(handle)
    require_approved(existing, issue)
    row = entry("progress", progress_id(existing, issue, body), body)
    fresh, skipped = plan_append(existing, [row])
    if args.apply and fresh:
      append_rows(handle, fresh)
  return {
    "ok": True,
    "command": "progress",
    "apply": args.apply,
    "appended": len(fresh),
    "noop": len(skipped),
    "id": row["id"],
  }


def change(args):
  source = anchor({"path": args.source, "line": args.line, "quote": args.quote}, "source")
  verify_anchor(source)
  require(isinstance(args.condition, str) and args.condition.strip(), "condition is required")
  moment(args.effective_at, "effective_at")
  issue = ident(args.issue, "issue")
  change_id = ident(args.id, "change.id")
  row = entry(
    "change",
    "change:" + change_id,
    {
      "issue_id": issue,
      "change_id": change_id,
      "effective_at": args.effective_at,
      "source": source,
      "condition": args.condition,
    },
  )
  with locked(args.store, create=args.apply) as (_folder, handle):
    existing = load_entries(handle)
    require_approved(existing, issue)
    fresh, skipped = plan_append(existing, [row])
    if args.apply and fresh:
      append_rows(handle, fresh)
  return {
    "ok": True,
    "command": "change",
    "apply": args.apply,
    "appended": len(fresh),
    "noop": len(skipped),
    "id": row["id"],
  }


def observe(args):
  source = anchor({"path": args.source, "line": args.line, "quote": args.quote}, "source")
  verify_anchor(source)
  moment(args.at, "at")
  issue = ident(args.issue, "issue")
  observation = ident(args.id, "observation.id")
  change_id = ident(args.change, "change")
  row = entry(
    "observation",
    "observation:" + observation,
    {
      "issue_id": issue,
      "observation_id": observation,
      "change_id": change_id,
      "outcome": args.outcome,
      "at": args.at,
      "event_time": args.at,
      "source": source,
    },
  )
  with locked(args.store, create=args.apply) as (_folder, handle):
    existing = load_entries(handle)
    found = next(
      (
        item
        for item in existing
        if item["type"] == "change" and item["id"] == "change:" + change_id
      ),
      None,
    )
    require(
      found is not None and found["issue_id"] == issue,
      "observation change is not on this issue",
    )
    require(
      moment(args.at, "at") >= moment(found["effective_at"], "effective_at"),
      "recurrence before the change is rejected"
      if args.outcome == "recurrence"
      else "observation is before the change",
    )
    fresh, skipped = plan_append(existing, [row])
    if args.apply and fresh:
      append_rows(handle, fresh)
  return {
    "ok": True,
    "command": "observe",
    "apply": args.apply,
    "appended": len(fresh),
    "noop": len(skipped),
    "id": row["id"],
  }


def count(value, label):
  require(
    isinstance(value, int) and not isinstance(value, bool) and value >= 0,
    label + " must be a non-negative integer",
  )
  return value


def find_change(rows, change_id):
  found = next(
    (row for row in rows if row["type"] == "change" and row["id"] == "change:" + change_id), None
  )
  require(found is not None, "unknown change reference: " + change_id)
  return found


def numbered_id(rows, kind, change_id, body):
  # 同一改動、同內容視為重播；換內容才用序號另立。判定的「最新」就是檔案裡最後一筆。
  mine = [row for row in rows if row["type"] == kind and row["change_id"] == change_id]
  for row in mine:
    if same({key: row.get(key) for key in body}, body):
      return row["id"]
  return kind + ":" + change_id + ":" + str(len(mine) + 1)


def append_one(args, build_row):
  with locked(args.store, create=args.apply) as (_folder, handle):
    existing = load_entries(handle)
    row = build_row(existing)
    fresh, skipped = plan_append(existing, [row])
    if args.apply and fresh:
      append_rows(handle, fresh)
  return {
    "ok": True,
    "command": args.command,
    "apply": args.apply,
    "appended": len(fresh),
    "noop": len(skipped),
    "id": row["id"],
  }


def verdict(args):
  source = anchor({"path": args.source, "line": args.line, "quote": args.quote}, "source")
  verify_anchor(source)
  change_id = ident(args.change, "change")
  require(args.verdict in VERDICTS, "verdict must be one of " + ", ".join(VERDICTS))
  require(args.level in LEVELS, "level must be 1, 2, 3 or 4")
  require(args.side_effects in SIDE_EFFECTS, "side_effects must be checked or unchecked")
  moment(args.at, "at")
  body = {
    "change_id": change_id,
    "verdict": args.verdict,
    "level": args.level,
    "model": ident(args.model, "model"),
    "route": ident(args.route, "route"),
    "runs": count(args.runs, "runs"),
    "old_recurrences": count(args.old_recurrences, "old_recurrences"),
    "new_recurrences": count(args.new_recurrences, "new_recurrences"),
    "source": source,
    "judged_by": ident(args.by, "judged_by"),
    "side_effects": args.side_effects,
    "at": args.at,
  }

  def build(existing):
    body["issue_id"] = find_change(existing, change_id)["issue_id"]
    return entry("verdict", numbered_id(existing, "verdict", change_id, body), body)

  return append_one(args, build)


def backfill(args):
  source = anchor({"path": args.source, "line": args.line, "quote": args.quote}, "source")
  verify_anchor(source)
  change_id = ident(args.change, "change")
  require(args.kind in CHANGE_KINDS, "kind must be one of " + ", ".join(CHANGE_KINDS))
  body = {"change_id": change_id, "kind": args.kind, "source": source}

  def build(existing):
    body["issue_id"] = find_change(existing, change_id)["issue_id"]
    return entry("backfill", numbered_id(existing, "backfill", change_id, body), body)

  return append_one(args, build)


def proposal_target(args):
  rule_flags = (args.rule_path, args.rule_line, args.rule_quote)
  given = [flag is not None for flag in rule_flags]
  require(all(given) or not any(given), "rule target needs path, line and quote together")
  require(
    (args.change is not None) != all(given), "give exactly one target: a change or a rule anchor"
  )
  if args.change is not None:
    change_id = ident(args.change, "change")
    return {"change_id": change_id}, "change:" + change_id
  point = anchor({"path": args.rule_path, "line": args.rule_line, "quote": args.rule_quote}, "rule")
  # 行號會隨規則檔編輯漂移；比對對象用路徑加原文。
  return {"rule": point}, "rule:" + point["path"] + "|" + point["quote"]


def auto_decision_source(reference, session, stop):
  if reference is None:
    return None
  key, _, decision_id = reference.rpartition(":")
  if not key or not re.fullmatch(r"D[1-9][0-9]*", decision_id):
    return None

  path = Path.home() / ".claude" / "scripts" / "auto-mode" / "records.py"
  try:
    spec = importlib.util.spec_from_file_location("auto_mode_records", path)
    if spec is None or spec.loader is None:
      return None
    records = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(records)
    mode = records.load_mode()
  except (OSError, ImportError, SyntaxError):
    return None
  try:
    pi = mode.load_pi_mode()
  except (OSError, ImportError, SyntaxError, mode.PiModeUnavailable):
    return None
  try:
    if mode.state_key(pi, session) != key or mode.status(pi, key)["enabled"] is not True:
      return None
    dirfd = mode.open_root(pi, False, root=records.RECORDS_DIR)
    if dirfd is None:
      return None
    try:
      # The shared CLI lock can create a lock file. Read the atomic snapshot instead.
      rows = records.read_records(mode, pi, dirfd, f"{key}.json")
    finally:
      os.close(dirfd)
  except (OSError, pi.Blocked, pi.UsageError, records.RecordsUnreadable):
    return None

  if any(row["id"] == decision_id and row["disposition"] == "followed" and row["stop"] == stop
         and row["reply"] != "changed" for row in rows):
    return {"kind": "auto_mode_decision", "key": key, "id": decision_id}
  return None


def proposal(args):
  require(args.kind in PROPOSAL_KINDS, "kind must be one of " + ", ".join(PROPOSAL_KINDS))
  require(
    args.decision in PROPOSAL_DECISIONS, "decision must be one of " + ", ".join(PROPOSAL_DECISIONS)
  )
  target, key = proposal_target(args)
  # make_hook 的待決定清單只查規則錨點的決定；掛在 change 上的 make_hook 決定寫了也不會生效。
  if args.kind == "make_hook":
    require("rule" in target, "make_hook needs a rule anchor (--rule-path --rule-line --rule-quote) as its target")
  else:
    require("change_id" in target, args.kind + " needs a change as its target")
  # Bind the recommendation to this target and outcome, not just to a step number.
  stop = f"retro-step-7-governance:{args.kind}:{args.decision}:{key}"
  auto_source = auto_decision_source(
    args.auto_decision, os.environ.get("CLAUDE_SESSION_ID") or args.auto_session, stop
  )
  body = {"proposal": args.kind, "target": target, "target_key": key, "decision": args.decision}
  if auto_source is not None:
    body["source"] = auto_source
    entry_id = f"proposal-auto-decision:{auto_source['key']}:{auto_source['id']}"
  else:
    require(all(value is not None for value in (args.source, args.line, args.quote)),
            "a verified human quote is required (--source --line --quote)")
    source = anchor({"path": args.source, "line": args.line, "quote": args.quote}, "source")
    # 真人原話沿用 decide 的驗證；決定時間取自那筆 session 紀錄。
    found = human_row(source["path"], source["line"], source["quote"])
    moment(found["timestamp"], "decision source timestamp")
    body.update(source=source, event_uuid=found["uuid"], decided_at=found["timestamp"])
    entry_id = f"proposal-decision:{found['uuid']}:{args.kind}:{key}"

  def build(existing):
    if "change_id" in target:
      body["issue_id"] = find_change(existing, target["change_id"])["issue_id"]
    if auto_source is not None:
      # Records have no timestamp. Anchor to the first ledger write, including on replay.
      previous = next((row for row in existing if row["id"] == entry_id), None)
      body["decided_at"] = previous["decided_at"] if previous else datetime.now(UTC).isoformat()
    return entry("proposal_decision", entry_id, body)

  return append_one(args, build)


def issue_records(rows, issues, kinds):
  records = {}
  for row in rows:
    kind = row["type"]
    if kind in kinds and (issue := row.get("issue_id")) in issues:
      records.setdefault(issue, {}).setdefault(kind, []).append(row)
  return records


def event_ids_by_issue(rows, issues, records):
  events = {}
  for row in rows:
    if row["type"] != "event":
      continue
    owners = row["issue_ids"]
    if isinstance(owners, str):
      owners = [issue for issue in issues if issue in owners]
    for issue in owners:
      if isinstance(issue, str) and issue in issues:
        events.setdefault(issue, {})[row["id"]] = None
  # Links extend each issue's event order after all directly owned events.
  for issue, by_kind in records.items():
    for row in by_kind.get("event_link", ()):
      events.setdefault(issue, {})[row["event_id"]] = None
  return events


def row_issue_sessions(row):
  """(issue_id, session) pairs one record contributes; issue_sessions and issue_index must count the same way."""
  if row["type"] == "discovery":
    raw = row.get("raw")
    if isinstance(raw, dict) and not row.get("unconfirmed") and not raw.get("unconfirmed"):
      for s in raw.get("source_sessions") or []:
        if isinstance(s, str) and s.strip():
          yield row["issue_id"], s.strip()
      for ev in raw.get("evidence") or []:
        s = ev.get("transcript_session", ev.get("session")) if isinstance(ev, dict) else None
        if isinstance(s, str) and s.strip():
          yield row["issue_id"], s.strip()
  elif row["type"] == "event":
    session = row.get("session")
    if isinstance(session, str) and (session := session.strip()):
      for issue in row.get("issue_ids", []):
        yield issue, session


def sessions_by_issue(rows, issues):
  sessions = {}
  for row in rows:
    for issue, session in row_issue_sessions(row):
      if isinstance(issue, str) and issue in issues:
        sessions.setdefault(issue, {})[session] = None
  return sessions


def change_views(rows, now):
  """One view per change: its latest verdict, `effective`, filed items, and whether it needs a re-judge."""
  verdicts = {}
  filed = {}
  for row in rows:
    if row["type"] == "verdict":
      verdicts[row["change_id"]] = row
    elif row["type"] == "backfill":
      item = {"kind": row["kind"], "source": row["source"]}
      filed.setdefault(row["change_id"], {}).setdefault(stable(item), item)
  observations = {}
  if verdicts:
    for obs in now:
      change_id = obs["change_id"]
      if change_id in verdicts:
        observations.setdefault(change_id, []).append(obs)
  views = []
  later_by_change = {}
  for row in rows:
    if row["type"] != "change":
      continue
    change_id = row["change_id"]
    latest_verdict = verdicts.get(change_id)
    if latest_verdict is not None and change_id not in later_by_change:
      cut = moment(latest_verdict["at"], "verdict.at")
      # 只有已載入新版的再犯（outcome 為 recurrence）算判定之後的新證據。basis 為 effective_time 的舊紀錄只憑
      # 事件晚於生效時間就記成已載入，沒有這次事件執行新版的證據；session-retro 現在記成未查，庫裡舊列照同樣讀法
      # 不算再犯（顧問覆盤 2026-12-21，Codex 4：首跑 38 筆再犯有 36 筆只靠這一點）。
      later_by_change[change_id] = sum(
        1
        for obs in observations.get(change_id, ())
        if obs["outcome"] == "recurrence"
        and obs.get("basis") != "effective_time"
        and isinstance(obs.get("event_time"), str)
        and moment(obs["event_time"], "event_time") > cut
      )
    later = later_by_change.get(change_id, 0)
    views.append(
      {
        "id": change_id,
        "issue_id": row["issue_id"],
        "effective_at": row["effective_at"],
        "items": list(filed.get(change_id, {}).values()),
        "verdict": "insufficient" if latest_verdict is None else latest_verdict["verdict"],
        "verdict_id": None if latest_verdict is None else latest_verdict["id"],
        "verdict_at": None if latest_verdict is None else latest_verdict["at"],
        "level": None if latest_verdict is None else latest_verdict["level"],
        "effective": None if latest_verdict is None else EFFECTIVE_OF[latest_verdict["verdict"]],
        "needs_rejudge": later > 0,
        "recurrences_after_verdict": later,
        "side_effects_unchecked": latest_verdict is not None
        and latest_verdict["side_effects"] == "unchecked",
      }
    )
  return views


def latest_proposals(rows):
  found = {}
  for row in rows:
    if row["type"] == "proposal_decision":
      found[(row["proposal"], row["target_key"])] = row
  return found


def open_proposals(view, proposals):
  """Retract/modify proposals still waiting on the user for a bad verdict; [] once one was accepted."""
  cut = moment(view["verdict_at"], "verdict.at")
  waiting = []
  for kind in CHANGE_PROPOSALS:
    row = proposals.get((kind, "change:" + view["id"]))
    # 只有不早於判定的決定算數；判定在拒絕之後才下的，就是拒絕之後的新證據。
    stands = row is not None and moment(row["decided_at"], "decided_at") >= cut
    if stands and row["decision"] == "accepted":
      return []
    if not (stands and row["decision"] == "rejected"):
      waiting.append(kind)
  return waiting


def pending_decisions(proposals, views):
  out = {
    "ineffective": [],
    "harmful": [],
    "needs_rejudge": [],
    "effective": [],
    "side_effects_unchecked": [],
    "level_four_only": 0,
    "make_hook": [],
    "make_hook_unchecked": [],
  }
  for view in views:
    if view["verdict_id"] is None or credential_or_redaction_change(view["id"]):
      continue
    core = {
      "change_id": view["id"],
      "issue_id": view["issue_id"],
      "verdict_id": view["verdict_id"],
      "level": view["level"],
    }
    if view["verdict"] in ("ineffective", "harmful"):
      waiting = open_proposals(view, proposals)
      if waiting:
        out[view["verdict"]].append({**core, "open_proposals": waiting})
    if view["needs_rejudge"]:
      out["needs_rejudge"].append(
        {
          **core,
          "verdict": view["verdict"],
          "recurrences_after_verdict": view["recurrences_after_verdict"],
        }
      )
    if view["verdict"] == "effective":
      out["effective"].append({**core, "side_effects_unchecked": view["side_effects_unchecked"]})
      if view["side_effects_unchecked"]:
        out["side_effects_unchecked"].append(core)
    if view["level"] == 4:
      out["level_four_only"] += 1
  return out


def rule_anchor_list(rows):
  """Paragraph anchors of always-on-rule changes: the filed items (backfill) of kind always_on_rule."""
  changes = {row["change_id"]: row for row in rows if row["type"] == "change"}
  found = {}
  for row in rows:
    if row["type"] != "backfill" or row["kind"] != "always_on_rule" or row["change_id"] not in changes:
      continue
    change = changes[row["change_id"]]
    item = {
      "change_id": change["change_id"],
      "issue_id": change["issue_id"],
      "effective_at": change["effective_at"],
      "path": row["source"]["path"],
      "quote": row["source"]["quote"],
    }
    found.setdefault(stable(item), item)
  return list(found.values())


def rule_anchors(store, include_observations=False):
  target = os.path.join(os.path.abspath(os.path.expanduser(store)), RECORDS)
  rows = []
  if os.path.lexists(target):
    with locked(store) as (_folder, handle):
      rows = load_entries(handle, kinds=None if include_observations else {"change", "backfill"})
  anchors = rule_anchor_list(rows)
  out = {"ok": True, "command": "rule-anchors", "anchors": anchors}
  if include_observations:
    changes = {anchor["change_id"] for anchor in anchors}
    history, _points, _runs = observation_history(rows)
    out["observations"] = [states for states in history.values() if states[-1]["change_id"] in changes]
    index = by_id(rows)
    out["incomplete_batches"] = [row["run_id"] for row in rows if row["type"] == "ingest_start"
                                 and batch_state(index, row["run_id"], row["status"])["state"] != "applied"]
    out["rule_reviews"] = [review for row in rows if row["type"] == "run" and row["status"] == "complete"
                           and row["id"] == "run-batch:" + batch_key(row["run_id"], "complete")
                           and batch_state(index, row["run_id"], "complete")["state"] == "applied"
                           for review in (row.get("run_metadata") or {}).get("rule_reviews", [])]
  return out


def audit_query(audit_state, rules_repo, anchor_item, since, store):
  command = [
    sys.executable, "-I", AUDIT, "rule-violations", "--state", audit_state,
    "--rule-path", anchor_item["path"], "--rule-quote", anchor_item["quote"], "--since", since,
    "--retro-store", store,
  ]
  if rules_repo:
    command += ["--rules-repo", rules_repo]
  try:
    done = subprocess.run(command, capture_output=True, text=True, timeout=300, check=False)
    result = json.loads(done.stdout) if done.returncode == 0 else None
  except (OSError, subprocess.TimeoutExpired, ValueError):
    result = None
  return result if isinstance(result, dict) else None


def make_hook_pending(rows, audit_state, rules_repo, *, proposals=None, store=DEFAULT_STORE):
  """Rules with a change anchor that were broken in >= 3 distinct sessions since the change (or the last refusal).

  Only proposes. A rule the audit could not resolve or has not analyzed is listed as unchecked, never as zero.
  """
  anchors = rule_anchor_list(rows)
  if not anchors:
    return {"make_hook": [], "make_hook_unchecked": []}
  if not audit_state:
    return {"make_hook": [], "make_hook_unchecked": [{"reason": "audit-state-not-given"}]}
  if proposals is None:
    proposals = latest_proposals(rows)
  latest = {}
  for item in anchors:
    key = (item["path"], item["quote"])
    if key not in latest or moment(item["effective_at"], "effective_at") >= moment(
      latest[key]["effective_at"], "effective_at"
    ):
      latest[key] = item
  queries = []
  for (path, quote), item in latest.items():
    since = item["effective_at"]
    decision = proposals.get(("make_hook", "rule:" + path + "|" + quote))
    if decision is not None:
      if decision["decision"] == "accepted":
        continue
      # 拒絕只重置這一個提議的起點：之後又累積到門檻才再提。
      if moment(decision["decided_at"], "decided_at") > moment(since, "since"):
        since = decision["decided_at"]
    queries.append((path, quote, item, since))
  # 每條規則各開一個只讀子程序；逐條等待曾讓摘要跑 12 分鐘。
  with ThreadPoolExecutor(max_workers=AUDIT_QUERY_WORKERS) as pool:
    results = list(pool.map(lambda query: audit_query(audit_state, rules_repo, query[2], query[3], store), queries))
  proposed = []
  unchecked = []
  for (path, quote, item, since), result in zip(queries, results, strict=True):
    rule = {"path": path, "quote": quote}
    if result is None:
      unchecked.append({"rule": rule, "change_id": item["change_id"], "reason": "query-failed"})
    elif not result.get("found"):
      unchecked.append({"rule": rule, "change_id": item["change_id"], "reason": result.get("reason", "rule-not-found")})
    elif result.get("status") == "needs_review":
      unchecked.append({"rule": rule, "change_id": item["change_id"], "reason": "needs_review",
                        **{key: result[key] for key in ("retro_evidence", "legacy_pending") if key in result}})
    elif result.get("status") == "not_analyzed":
      unchecked.append({"rule": rule, "change_id": item["change_id"], "reason": "not-analyzed"})
    elif (
      type(result.get("violating_sessions")) is not int
      or not isinstance(result.get("violations"), list)
      or "coverage" not in result
      or not all(isinstance(v, dict) and isinstance(v.get("session_id"), str) and isinstance(v.get("event_time"), str)
                 for v in result["violations"])
    ):
      unchecked.append({"rule": rule, "change_id": item["change_id"], "reason": "malformed-audit-result"})
    elif result["violating_sessions"] >= MAKE_HOOK_THRESHOLD:
      newest = {}
      for entry in result["violations"]:
        newest[entry["session_id"]] = entry
      evidence = sorted(newest.values(), key=lambda entry: entry["event_time"])[-MAKE_HOOK_EVIDENCE:]
      proposed.append(
        {
          "proposal": "make_hook",
          "rule": rule,
          "change_id": item["change_id"],
          "issue_id": item["issue_id"],
          "since": since,
          "violating_sessions": result["violating_sessions"],
          "evidence": evidence,
          "coverage": result["coverage"],
          **({"retro_evidence": result["retro_evidence"]} if "retro_evidence" in result else {}),
        }
      )
  return {"make_hook": proposed, "make_hook_unchecked": unchecked}


def project_issue(issue_row, records, events, sessions, mine, changes):
  issue = issue_row["issue_id"]
  bucket = {name: 0 for name in VERIFICATIONS}
  for row in records.get("discovery", ()):
    bucket[row["verification"]] += 1
  decision = records.get("decision", (None,))[-1]
  progress_row = records.get("progress", (None,))[-1]
  # 沒有事件時間的舊觀察，時間多半是寫入時間；另列、不算次數。
  observations = [row for row in mine if "event_time" in row]
  legacy = len(mine) - len(observations)
  correct = sum(1 for row in observations if row["outcome"] == "opportunity_met")
  recurring = [row for row in observations if row["outcome"] == "recurrence"]
  recurrence = len(recurring)
  # 不適用與未讀不是機會。沒有 correct/recurrence 仍是證據不足，不把未知寫成無效。
  evidence = "observed" if correct or recurrence else "insufficient_evidence"
  return {
    "id": issue,
    "title": issue_row["title"],
    "related_to": issue_row.get("related_to", []),
    "source_sessions": sessions,
    "discoveries": bucket,
    "events": events,
    "decision": None if decision is None else {"action": decision["action"], "id": decision["id"]},
    "progress": None
    if progress_row is None
    else {"state": progress_row["state"], "id": progress_row["id"]},
    "changes": changes,
    "observations": {
      "correct": correct,
      "recurrence": recurrence,
      "total": len(observations),
      "invalid": sum(1 for row in observations if row["outcome"] == "invalid"),
      "not_loaded": sum(1 for row in observations if row["outcome"] == "not_loaded"),
      "unchecked": sum(1 for row in observations if row["outcome"] == "unchecked"),
      "recurrence_by_coverage": {
        name: sum(1 for row in recurring if row.get("covered") == name) for name in COVERAGE
      },
      "legacy": legacy,
      "evidence": evidence,
      # 一個問題可有好幾個改動、各自有判定；問題層級不合併成單一值，值在每個改動上。
      "effective": None,
    },
  }


LIST_KINDS = {
  "issue", "discovery", "event", "event_link", "decision", "progress", "change", "verdict", "backfill",
  *OBSERVATION_STATES,
}

DETAIL_FIELDS = {
  "discoveries": "discovery",
  "event_links": "event_link",
  "decisions": "decision",
  "progress_entries": "progress",
  "change_entries": "change",
  "verdict_entries": "verdict",
  "backfill_entries": "backfill",
  "proposal_decisions": "proposal_decision",
  "observation_entries": "observation",
  "observation_corrections": "observation_correction",
  "discovery_reviews": "discovery_review",
}


def detail(rows, records, event_ids, current):
  out = {field: records.get(kind, []) for field, kind in DETAIL_FIELDS.items()}
  out["events"] = [row for row in rows if row["type"] == "event" and row["id"] in event_ids]
  out["event_evidence"] = [
    row for row in rows if row["type"] == "event_evidence" and row["event_id"] in event_ids
  ]
  out["observation_latest"] = current
  return out


def retro_progress(reports_root, index):
  root = Path(reports_root).expanduser().resolve()
  runs, pending, scopes, unchecked = [], [], {}, []
  result = {"runs": runs, "pending_imports": pending, "coverage": [], "needs_review": unchecked}
  if not root.is_dir():
    return result
  spec = importlib.util.spec_from_file_location("session_retro", Path(__file__).with_name("session-retro.py"))
  retro = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(retro)
  history = retro.coverage_history(root)
  for record in history.values():
    scopes.setdefault(stable(record["scope"]), (record["scope"], []))[1].append(record)
  for run in sorted(path for path in root.iterdir() if path.is_dir() and not path.is_symlink()):
    plan_path = next((run / name for name in ("supplement-plan.json", "plan.json", "input-plan.json")
                      if os.path.lexists(run / name)), None)
    if plan_path is None:
      continue
    try:
      require(not plan_path.is_symlink(), "retained plan is a symlink")
      plan, _ = retro.plan_context(plan_path)
      status = "complete" if retro.retained_completion(plan, run) else "partial"
      coverage_scope = plan.get("coverage", {}).get("scope")
      if isinstance(coverage_scope, dict):
        scopes.setdefault(stable(coverage_scope), (coverage_scope, []))
      reading = {"status": "missing", "validated_units": []}
      if (run / "validation-reading.json").exists():
        try:
          validation = retro.prior_validation(plan, run, "reading", must_pass=False, retained=True)
          reading = {"status": "passed" if validation["pass"] else "partial",
                     "validated_units": [unit["unit"] for unit in validation["units"] if unit["pass"] is True]}
        except (OSError, ValueError, KeyError, TypeError) as error:
          reading["status"] = "unknown"
          reading["reason"] = str(error)
      batch = batch_state(index, run.name, status)
      summary = {"run_id": run.name, "status": status, "cutoff": plan["cutoff"], "plan": str(plan_path),
                 "reading": reading, "completion": status, "ingest": batch["state"]}
      runs.append(summary)
      other = "partial" if status == "complete" else "complete"
      other_batch = batch_state(index, run.name, other)
      require(other_batch["state"] != "unknown", other + " batch: " + other_batch.get("reason", "unknown"))
      require(status == "complete" or other_batch["state"] != "applied", "completed batch has no matching completion")
      if batch["state"] == "applied":
        require(batch["source"] == str(run / "validated/cross-session.json") and batch["cutoff"] == plan["cutoff"],
                "batch receipt identifies different run material")
      elif batch["state"] == "unknown":
        raise Invalid(batch["reason"])
      elif status == "complete" or (run / "validated/cross-session.json").exists():
        bound_plan, _ = retro.retained_cross_plan(plan, run, plan_path)
        cross = retro.retained_cross(bound_plan, run)
        item = {"run_id": run.name, "status": status, "cutoff": plan["cutoff"], "source": str(cross)}
        if status == "complete":
          seats = retro.retained_critics(plan, run).keys()
          require(CRITICS & seats, "completed run lacks a retained critic report")
          missing = sorted(CRITICS - seats)
          if missing:
            item["missing_critics"] = missing
            unchecked.append({"run_id": run.name, "reason": "missing critic: " + ", ".join(missing)})
        pending.append(item)
    except (OSError, ValueError, KeyError, TypeError) as error:
      unchecked.append({"run_id": run.name, "reason": str(error)})
      if runs and runs[-1]["run_id"] == run.name:
        runs[-1]["ingest"] = "unknown"
  pending.sort(key=lambda row: (row["status"] != "complete", moment(row["cutoff"]), row["run_id"]))
  for scope, records in scopes.values():
    end = max((row["end"] for row in records), default=None)
    try:
      coverage = retro.coverage_ranges(records, end)
    except ValueError as error:
      coverage = {**retro.coverage_ranges([], end), "reason": str(error)}
    result["coverage"].append({"scope": scope, **coverage})
  return result


def indexed_evaluation_sessions(audit_state):
  spec = importlib.util.spec_from_file_location("session_audit_rule_index", AUDIT)
  audit = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(audit)
  connection = None
  try:
    connection = audit.read_connection(argparse.Namespace(state=audit_state))
    return audit.synthetic_sessions(connection)
  except (OSError, SystemExit, audit.sqlite3.Error):
    return set()
  finally:
    if connection is not None:
      connection.close()


def list_issues(
  store, issue, summary=False, decision_filter=None, with_changes=False, audit_state=None, rules_repo=None,
  reports_root=None
):
  target = os.path.join(os.path.abspath(os.path.expanduser(store)), RECORDS)
  if not os.path.lexists(os.path.abspath(os.path.expanduser(store))) or not os.path.lexists(target):
    require(issue is None, "unknown issue reference: " + str(issue))
    out = {"ok": True, "command": "list", "issues": []}
    if summary:
      out["counts"] = {
        "total_issues": 0,
        "approved": 0,
        "hold": 0,
        "decline": 0,
        "undecided": 0,
        "with_changes": 0,
        "legacy_observations": 0,
      }
      out["pending_decisions"] = pending_decisions({}, [])
    if reports_root is not None:
      out["retro_progress"] = retro_progress(reports_root, {})
    return out
  kinds = LIST_KINDS | {"discovery_review"}
  if issue is not None:
    kinds = kinds | {"event_evidence", "proposal_decision", "discovery_review"}
  elif summary:
    kinds = kinds | {"proposal_decision"}
  index = {}
  with locked(store) as (_folder, handle):
    rows = []
    for row in iter_entries(handle):
      if row["type"] in kinds:
        rows.append(row)
      if reports_root is not None:
        index[row["id"]] = row if row["type"] in ("run", "ingest_start", "ingest_receipt") else {"type": row["type"]}
  rows = current_discoveries(rows)
  selected = [
    row for row in rows if row["type"] == "issue" and (issue is None or row["issue_id"] == issue)
  ]
  require(issue is None or selected, "unknown issue reference: " + str(issue))
  current_rows = current_observations(rows)
  rule_changes = {item["change_id"] for item in rule_anchor_list(rows)} if audit_state and current_rows else set()
  indexed = indexed_evaluation_sessions(audit_state) if rule_changes else set()
  now = [row for row in current_rows if row["change_id"] not in rule_changes
         or (row.get("session") or row.get("evidence", {}).get("session")) not in indexed]
  views = change_views(rows, now)
  owners = {row["issue_id"] for row in selected}
  record_kinds = (
    DETAIL_FIELDS.values() if issue is not None else ("discovery", "event_link", "decision", "progress")
  )
  records = issue_records(rows, owners, record_kinds)
  events = event_ids_by_issue(rows, owners, records) if owners else {}
  sessions = sessions_by_issue(rows, owners) if owners else {}
  observations, changes = {}, {}
  for row in now:
    if owners and row["issue_id"] in owners:
      observations.setdefault(row["issue_id"], []).append(row)
  for view in views:
    if view["issue_id"] in owners:
      changes.setdefault(view["issue_id"], []).append(view)
  all_projected = []
  issue_detail = None
  for row in selected:
    owner = row["issue_id"]
    direct = records.get(owner, {})
    event_ids = events.get(owner, {})
    current = observations.get(owner, [])
    projected = project_issue(
      row, direct, list(event_ids), list(sessions.get(owner, ())), current, changes.get(owner, [])
    )
    if issue is not None:
      if issue_detail is None:
        issue_detail = detail(rows, direct, event_ids, [row for row in current_rows if row["issue_id"] == owner])
      projected["records"] = issue_detail
    all_projected.append(projected)
  issues = all_projected
  if decision_filter is not None:
    if decision_filter == "undecided":
      issues = [item for item in issues if item["decision"] is None]
    else:
      issues = [
        item for item in issues if (item["decision"] or {}).get("action") == decision_filter
      ]
  if with_changes:
    issues = [item for item in issues if item["changes"]]
  if summary and issue is None:
    issues = [
      item
      for item in issues
      if item["decision"] is not None
      or item["changes"]
      or len(item.get("source_sessions", [])) >= 4
    ]
  out = {"ok": True, "command": "list", "issues": issues}
  if summary:
    out["counts"] = {
      "total_issues": len(all_projected),
      "returned_issues": len(issues),
      "approved": sum(
        1 for item in all_projected if (item["decision"] or {}).get("action") == "approve"
      ),
      "hold": sum(1 for item in all_projected if (item["decision"] or {}).get("action") == "hold"),
      "decline": sum(
        1 for item in all_projected if (item["decision"] or {}).get("action") == "decline"
      ),
      "undecided": sum(1 for item in all_projected if item["decision"] is None),
      "with_changes": sum(1 for item in all_projected if item["changes"]),
      "legacy_observations": sum(item["observations"]["legacy"] for item in all_projected),
    }
    # 待決定清單看全庫的改動，不受 --issue 或 --decision 篩選影響。
    proposals = latest_proposals(rows)
    out["pending_decisions"] = pending_decisions(proposals, views)
    out["pending_decisions"].update(make_hook_pending(rows, audit_state, rules_repo, proposals=proposals, store=store))
    corrections = [row for row in rows if row["type"] == "observation_correction"]
    if corrections:
      out["observation_corrections"] = {"format": 1, "status_for_unsupported_consumers": "needs_review",
                                         "affected_observations": sorted({row["observation_id"] for row in corrections})}
  if reports_root is not None:
    out["retro_progress"] = retro_progress(reports_root, index)
  return out


def kind_from_path(path):
  """(kind, name) the file's location implies, in session-retro's vocabulary; (None, None) when it says nothing."""
  parts = Path(path).parts
  if not parts:
    return None, None
  base, folders = parts[-1], parts[:-1]
  if base == "SKILL.md" and "skills" in folders and folders[-1] != "skills":
    return "skill", folders[-1]
  # 最近的目錄優先：skills/x/scripts/run.sh 是 script，不是 skill。
  for folder in reversed(folders):
    if folder == "rules" and base.endswith(".md"):
      return "rule", None
    if folder == "commands" and base.endswith(".md"):
      stem = base[: -len(".md")]
      return ("command", stem) if stem else (None, None)
    if folder == "hooks":
      return "hook", None
    if folder == "scripts":
      return "script", None
  return None, None


def tracking_change(row, filed):
  """What session-retro validate reads for one change: kind, effective_time, new_text, name."""
  out = {
    "id": row["change_id"],
    "issue_id": row["issue_id"],
    "effective_time": row["effective_at"],
    "new_text": row["source"]["quote"],
    "condition": row["condition"],
    "source": row["source"],
    "kind_source": None,
  }
  kind, name = None, None
  if filed is not None:
    # 補登的類型比路徑準；store 的 always_on_rule 在 session-retro 叫 rule。
    kind = "rule" if filed["kind"] == "always_on_rule" else filed["kind"]
    out["kind_source"] = "backfill"
    # 載入檢查比的是補登指到的段落，不是當初記下的改動原文；原文不在規則檔裡就會誤判成沒載入。
    out["new_text"] = filed["source"]["quote"]
    out["source"] = filed["source"]
    for source in (filed["source"], row["source"]):
      path_kind, path_name = kind_from_path(source["path"])
      if path_kind == kind:
        name = path_name
        break
  # 沒補登就不給類型，讓載入判斷回未查：使用者 2026-11-06 選定只認第一次判定時的補登，不依檔案位置猜。
  if kind is not None:
    out["kind"] = kind
  if name is not None:
    out["name"] = name
  return out


def tracking_catalog(rows):
  proposals, decisions, latest_by_key = {}, {}, {}
  for row in rows:
    if row["type"] == "tracking_proposal":
      proposals[row["id"]] = row
      latest_by_key[row["kind"], row["key"]] = row
    elif row["type"] == "tracking_decision":
      decisions[row["proposal_id"]] = row
  return proposals, decisions, latest_by_key


def active_tracking(proposals, decisions):
  active = {}
  for proposal in proposals.values():
    decision = decisions.get(proposal["id"])
    if decision and decision["action"] == "approve":
      active[proposal["kind"], proposal["key"]] = {
        "key": proposal["key"], "version": proposal["version"], **proposal["after"],
        "proposal_id": proposal["id"], "proposal_source": proposal["source"],
        "decision_source": decision["source"], "event_uuid": decision["event_uuid"],
        "decided_at": decision["decided_at"],
      }
  return active


def tracking_projection(active):
  return {
    "approved_observations": [row for (kind, _key), row in sorted(active.items()) if kind == "observation"],
    "workflow_intents": [row for (kind, _key), row in sorted(active.items()) if kind == "workflow_intent"],
  }


def tracking_list(store):
  rows = []
  if os.path.lexists(os.path.join(os.path.abspath(os.path.expanduser(store)), RECORDS)):
    with locked(store) as (_folder, handle):
      rows = load_entries(handle, kinds=TRACKING_RECORDS)
  proposals, decisions, latest_by_key = tracking_catalog(rows)
  history = []
  for row in proposals.values():
    decision = decisions.get(row["id"])
    status = "pending" if latest_by_key[row["kind"], row["key"]]["id"] == row["id"] else "superseded"
    if decision is not None:
      status = "approved" if decision["action"] == "approve" else "declined"
    pending = tracking_prompt(row) if status == "pending" else {}
    history.append({**row, "status": status, "decision": decision, **pending})
  return {"ok": True, "command": "tracking-list", "proposals": history,
          **tracking_projection(active_tracking(proposals, decisions))}


def tracking_prompt(row):
  return {"presentation": "追蹤提案 " + stable(row),
          "replies": {action: prefix + " " + row["id"] for action, prefix in TRACKING_REPLIES.items()}}


def tracking_propose(args):
  packet = json.loads(read_regular(args.packet))
  require(isinstance(packet, dict) and set(packet) == {"kind", "key", "version", "definition", "source"},
          "tracking packet fields must be kind, key, version, definition, source")
  kind, key, version, after = (packet[name] for name in ("kind", "key", "version", "definition"))
  require(isinstance(kind, str) and kind in TRACKING_FIELDS, "unknown tracking kind")
  key = ident(key, "tracking key")
  require(key == key.strip() and "\r" not in key, "tracking key must not have surrounding whitespace or carriage returns")
  require(type(version) is int and version > 0, "tracking version must be a positive integer")
  fields = TRACKING_FIELDS[kind]
  require(isinstance(after, dict) and set(after) == set(fields),
          "tracking definition fields must be " + ", ".join(fields))
  require(isinstance(after[fields[0]], str) and after[fields[0]].strip(), fields[0] + " must be non-empty text")
  for field in fields[1:]:
    values = after[field]
    require(isinstance(values, list) and (values or field == "known_issues")
            and all(isinstance(value, str) and value.strip() for value in values), field + " needs text entries")
  source = anchor(packet["source"], "proposal source")
  source["path"] = os.path.abspath(os.path.expanduser(source["path"]))
  proposal_id = f"{TRACKING_PROPOSAL_PREFIX}{kind}:{key}:{version}"
  body = {"kind": kind, "key": key, "version": version, "source": source, "after": after}

  def stage(rows):
    proposals, decisions, latest_by_key = tracking_catalog(rows)
    old = proposals.get(proposal_id)
    if old is not None:
      require(same(body, {field: old[field] for field in body}), "conflicting entry id: " + proposal_id)
      return old, False
    latest = latest_by_key.get((kind, key))
    require(version == (latest["version"] + 1 if latest else 1), "tracking version must be the next proposal version")
    verify_anchor(source)
    current = active_tracking(proposals, decisions).get((kind, key))
    require(kind != "observation" or current is None, "observation is already approved")
    before = None if current is None else {field: current[field] for field in fields}
    row = entry("tracking_proposal", proposal_id, {**body, "before": before,
                "base_version": current["version"] if current else None,
                "proposed_at": datetime.now(UTC).isoformat()})
    return row, True

  store_file = os.path.join(os.path.abspath(os.path.expanduser(args.store)), RECORDS)
  if not args.apply and not os.path.lexists(store_file):
    row, fresh = stage([])
  else:
    # Validate before creating even an empty ledger. Existing ledgers are checked again under lock.
    if not os.path.lexists(store_file):
      stage([])
    with locked(args.store, create=args.apply) as (_folder, handle):
      row, fresh = stage(load_entries(handle, kinds=TRACKING_RECORDS))
      if args.apply and fresh:
        append_rows(handle, [row])
  return {"ok": True, "command": "tracking-propose", "apply": args.apply, "appended": int(fresh),
          "noop": int(not fresh), "preview": row, **tracking_prompt(row)}


def tracking_main(row):
  if any(row.get(key) for key in ("isSidechain", "isMeta", "agentId", "isSynthetic", "synthetic", "isEvaluation", "isTest")):
    return False
  origin = row.get("origin")
  return (row.get("sessionKind") not in ("synthetic", "evaluation", "eval", "worker", "terminal-worker", "terminal_worker")
          and row.get("turnOrigin") != "sdk" and row.get("entrypoint") not in ("sdk-cli", "sdk-ts", "sdk-py")
          and not (isinstance(origin, dict) and origin.get("kind") in
                   ("worker", "terminal-worker", "terminal_worker", "agent", "forwarded", "dispatch", "subagent", "sdk")))


def tracking_human(row):
  if not tracking_main(row) or not is_human_turn(row):
    return False
  origin = row.get("origin")
  if origin is not None and (not isinstance(origin, dict) or origin.get("kind") != "human"):
    return False
  prompt_source = row.get("promptSource")
  return prompt_source == "typed" or (prompt_source is None and origin is not None)


def verify_tracking_reply(source, proposal, action):
  prompt = tracking_prompt(proposal)
  expected = prompt["replies"][action]
  require(source["quote"] == expected, "decision quote must name exactly this action and proposal version")
  require(Path(source["path"]).suffix.lower() == ".jsonl", "decision source must be a jsonl file")
  rows = jsonl_records(source["path"])
  answer = next((row for number, row in rows if number == source["line"]), None)
  require(answer is not None and tracking_human(answer), "decision source is not a verified human turn")
  require(user_texts(answer["message"]) == [expected], "decision requires the entire exact human reply")
  session = ident(answer.get("sessionId"), "decision sessionId")
  uuid = ident(answer.get("uuid"), "decision event uuid")
  answered_at = moment(answer.get("timestamp"), "decision timestamp")
  proposed_at = moment(proposal["proposed_at"], "proposal timestamp")
  # A caller holding an earlier line must not erase a later explicit choice on the same version.
  for number, row in rows:
    if number > source["line"] and row.get("sessionId") == session and tracking_human(row):
      reply = user_texts(row["message"])
      require(not any(reply == [choice] for choice in prompt["replies"].values()),
              "a newer explicit tracking reply exists")
  for number, row in reversed(rows):
    if number >= source["line"] or row.get("sessionId") != session:
      continue
    if tracking_human(row):
      break
    message = row.get("message")
    if (tracking_main(row) and row.get("type") == "assistant" and isinstance(message, dict)
        and message.get("role") == "assistant" and prompt["presentation"] in split_lines(assistant_visible_text(row))):
      shown_at = moment(row.get("timestamp"), "tracking presentation timestamp")
      require(proposed_at <= shown_at <= answered_at, "tracking reply or presentation predates its prompt")
      return {"source": source, "event_uuid": uuid, "decided_at": answer["timestamp"],
              "presentation": {"path": source["path"], "line": number}}
  raise Invalid("the exact tracking preview must be presented in this session before the reply")


def tracking_decide(args):
  source = anchor({"path": args.source, "line": args.line, "quote": args.quote}, "decision source")
  source["path"] = os.path.abspath(os.path.expanduser(source["path"]))
  with locked(args.store, writable=args.apply) as (_folder, handle):
    proposals, decisions, latest_by_key = tracking_catalog(load_entries(handle, kinds=TRACKING_RECORDS))
    proposal = proposals.get(args.proposal)
    require(proposal is not None, "unknown tracking proposal")
    previous = decisions.get(args.proposal)
    if previous is not None:
      require(previous["action"] == args.action and same(previous["source"], source), "tracking proposal already decided")
      row, fresh = previous, False
    else:
      target = proposal["kind"], proposal["key"]
      require(latest_by_key[target]["id"] == args.proposal, "tracking proposal was superseded")
      current = active_tracking(proposals, decisions).get(target)
      require(proposal["base_version"] == (current["version"] if current else None), "tracking baseline changed")
      evidence = verify_tracking_reply(source, proposal, args.action)
      if args.action == "approve":
        verify_anchor(proposal["source"])
      row = entry("tracking_decision", "tracking-decision:" + args.proposal,
                  {"proposal_id": args.proposal, "action": args.action, **evidence})
      fresh = True
      if args.apply:
        append_rows(handle, [row])
  return {"ok": True, "command": "tracking-decide", "apply": args.apply, "appended": int(fresh),
          "noop": int(not fresh), "id": row["id"]}


def decision_source_time(decision):
  if decision is None:
    return None
  point = decision.get("source")
  if not point:
    return None
  try:
    row = human_row(point["path"], point["line"], point["quote"])
    require(row["uuid"] == decision["event_uuid"], "decision source identity changed")
    moment(row["timestamp"], "decision time")
    return row["timestamp"]
  except (Invalid, OSError, KeyError, TypeError):
    return None


# Retro leaves credential and redaction findings to their own safety path. The match reads change ids only: the
# first run's titles and conditions also caught a pipefail fix and two blind-packet fixes (advisor review 2026-12-21,
# Codex 14). Every session-audit change in the store is a redaction rule, so that prefix counts too.
RETRO_EXCLUDED_CHANGE = re.compile(
  r"redact|secret|credential|token-leak|遮敏|憑證|金鑰|key-redaction|api-key|password|inline-key|(?<![a-z])otp(?![a-z])|session-audit-",
  re.I)


def credential_or_redaction_change(change_id):
  return isinstance(change_id, str) and bool(RETRO_EXCLUDED_CHANGE.search(change_id))


def tracking_context(store, issue):
  """Read only the approved tracking snapshot and existing issue/change context for a retro run."""
  folder = os.path.abspath(os.path.expanduser(store))
  if not os.path.lexists(folder) or not os.path.lexists(os.path.join(folder, RECORDS)):
    require(issue is None, "unknown issue reference: " + str(issue))
    return {"ok": True, "command": "tracking-context", "issues": [], "changes": [], "excluded_credential_changes": [],
            **tracking_projection({})}
  with locked(store) as (_folder, handle):
    rows = load_entries(handle, kinds={"issue", "discovery", "discovery_review", "event", "decision", "progress", "change", "backfill",
                                      *TRACKING_RECORDS})
  rows = current_discoveries(rows)
  proposals, decisions, _ = tracking_catalog(rows)
  tracking = tracking_projection(active_tracking(proposals, decisions))
  require(
    issue is None or any(row["type"] == "issue" and row["issue_id"] == issue for row in rows),
    "unknown issue reference: " + str(issue),
  )
  filed = {}
  for row in rows:
    if row["type"] == "backfill":
      filed[row["change_id"]] = row
  scoped = [row for row in rows if row["type"] == "change" and (issue is None or row["issue_id"] == issue)]
  excluded = sorted(row["change_id"] for row in scoped if credential_or_redaction_change(row["change_id"]))
  changes = [tracking_change(row, filed.get(row["change_id"])) for row in scoped if row["change_id"] not in excluded]
  change_ids = {}
  for item in changes:
    change_ids.setdefault(item["issue_id"], []).append(item["id"])
  selected = [row for row in rows if row["type"] == "issue" and (issue is None or row["issue_id"] == issue)]
  owners = {row["issue_id"] for row in selected}
  sessions = sessions_by_issue(rows, owners) if owners else {}
  records = issue_records(rows, owners, ("decision", "progress"))
  issues = []
  for row in selected:
    owner = row["issue_id"]
    mine = change_ids.get(owner, [])
    source_sessions = list(sessions.get(owner, ()))
    direct = records.get(owner, {})
    decision = direct.get("decision", (None,))[-1]
    progress_row = direct.get("progress", (None,))[-1]
    # 與 list --summary 同一個門檻：已決定、有改動或跨 4 場以上的問題才是 cross 要比對的背景。
    if issue is None and decision is None and not mine and len(source_sessions) < 4:
      continue
    issues.append(
      {
        "id": owner,
        "title": row["title"],
        "source_sessions": source_sessions,
        "decision": None if decision is None else decision["action"],
        "decided_at": decision_source_time(decision),
        "progress": None if progress_row is None else progress_row["state"],
        "change_ids": mine,
      }
    )
  return {"ok": True, "command": "tracking-context", "issues": issues, "changes": changes,
          "excluded_credential_changes": excluded, **tracking}


ISSUE_INDEX = "issue-index.jsonl"
ISSUE_SESSIONS = "issue-sessions.json"


def issue_index(store, out_dir):
  """Read-only: every issue, for the cross stage to link new events back to it whatever its decision.

  tracking-context keeps the reading seats' list small, so issues that are undecided, unchanged and under
  4 sessions are left out of it; without this index the next run cannot see them and files a repeat as a
  new issue. issue-index.jsonl is the model-facing list (counts only, to keep each cross seat's read small);
  issue-sessions.json carries the session sets session-retro needs to count thresholds.
  """
  folder = os.path.abspath(os.path.expanduser(store))
  rows = []
  if os.path.lexists(folder) and os.path.lexists(os.path.join(folder, RECORDS)):
    with locked(store) as (_folder, handle):
      rows = load_entries(handle, kinds={"issue", "decision", "discovery", "discovery_review", "event"})
  # Count only what the latest versions cite, but walk the earlier ones too: a decision made between the two
  # imports must not turn the sessions it already covered into new ones.
  current = {pair for row in current_discoveries(rows) for pair in row_issue_sessions(row)}
  titles, sessions, since, decided = {}, {}, {}, {}
  for row in rows:
    if row["type"] == "issue":
      titles[row["issue_id"]] = row["title"]
    elif row["type"] == "decision":
      # Only sessions first seen after the latest decision count toward re-raising a held issue.
      decided[row["issue_id"]] = row["action"]
      since[row["issue_id"]] = []
    for issue, session in row_issue_sessions(row):
      if (issue, session) not in current:
        continue
      bucket = sessions.setdefault(issue, {})
      if session not in bucket:
        bucket[session] = None
        if issue in decided:
          since[issue].append(session)
  out = Path(out_dir).expanduser()
  out.mkdir(parents=True, exist_ok=True)
  model_lines, machine = [], []
  for issue in sorted(titles):
    decision = decided.get(issue)
    line = {"id": issue, "title": titles[issue], "decision": decision, "sessions": len(sessions.get(issue, []))}
    if decision is not None:
      line["sessions_since_decision"] = len(since.get(issue, []))
    # 0 場的題多半是早期把多個根因用「；」串成一題的雜項標題，給模型配對會把新事件掛到混根因的題上。
    if line["sessions"]:
      model_lines.append(json.dumps(line, ensure_ascii=False))
    machine.append({"id": issue, "title": titles[issue], "decision": decision,
                    "source_sessions": list(sessions.get(issue, ())), "sessions_since_decision": since.get(issue, [])})
  index_path, sessions_path = out / ISSUE_INDEX, out / ISSUE_SESSIONS
  index_path.write_text("".join(line + "\n" for line in model_lines), encoding="utf-8")
  sessions_path.write_text(json.dumps({"issues": machine}, ensure_ascii=False) + "\n", encoding="utf-8")
  return {"ok": True, "command": "issue-index", "issues": len(machine),
          "index": str(index_path), "sessions": str(sessions_path)}


def emit(payload):
  print(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def build():
  parser = argparse.ArgumentParser(prog="retro-store")
  parser.add_argument("--store", default=DEFAULT_STORE)
  commands = parser.add_subparsers(dest="command", required=True)

  ingest_cmd = commands.add_parser("ingest")
  ingest_cmd.add_argument("--packet", required=True)
  ingest_cmd.add_argument("--apply", action="store_true")

  lookup = commands.add_parser("lookup", help="read a batch receipt and original event keys")
  lookup.add_argument("--run", required=True)
  lookup.add_argument("--event", action="append", default=[])

  listed = commands.add_parser("list")
  listed.add_argument("--issue")
  listed.add_argument("--summary", action="store_true")
  listed.add_argument("--reports-root", help="retained run directory for --summary; required with an isolated store")
  listed.add_argument("--decision", choices=[*ACTIONS, "undecided"])
  listed.add_argument("--with-changes", action="store_true")
  # 要不要做成 hook 的提議要查 session-audit 的狀態庫；不給就不查，清單會標明沒查。
  listed.add_argument("--audit-state")
  listed.add_argument("--rules-repo")

  anchors_cmd = commands.add_parser("rule-anchors")
  anchors_cmd.add_argument("--observations", action="store_true", help="include observation histories for anchored rules")

  context_cmd = commands.add_parser("tracking-context")
  context_cmd.add_argument("--issue")
  commands.add_parser("tracking-list", help="show proposed differences and their decisions without changing selection")

  tracking_proposed = commands.add_parser("tracking-propose", help="preview or persist one inactive tracking version")
  tracking_proposed.add_argument("--packet", required=True,
                                help="JSON with kind, key, version, definition and source (path, line, quote)")
  tracking_proposed.add_argument("--apply", action="store_true")

  tracking_decided = commands.add_parser("tracking-decide", help="record the exact human reply to one persisted preview")
  tracking_decided.add_argument("--proposal", required=True)
  tracking_decided.add_argument("--action", required=True, choices=TRACKING_REPLIES)
  tracking_decided.add_argument("--source", required=True, help="trusted original session JSONL containing preview and reply")
  tracking_decided.add_argument("--line", required=True, type=int)
  tracking_decided.add_argument("--quote", required=True)
  tracking_decided.add_argument("--apply", action="store_true")

  index_cmd = commands.add_parser("issue-index")
  index_cmd.add_argument("--out-dir", required=True)

  decision = commands.add_parser("decide")
  decision.add_argument("--issue")
  decision.add_argument("--issues", action="append", default=[])
  decision.add_argument("--action", required=True, choices=ACTIONS)
  decision.add_argument("--source", required=True)
  decision.add_argument("--line", required=True, type=int)
  decision.add_argument("--quote", required=True)
  decision.add_argument("--note")
  decision.add_argument("--apply", action="store_true")

  progressed = commands.add_parser("progress")
  progressed.add_argument("--issue", required=True)
  progressed.add_argument("--state", required=True, choices=PROGRESS)
  progressed.add_argument("--note", required=True)
  progressed.add_argument("--next")
  progressed.add_argument("--source", required=True)
  progressed.add_argument("--line", required=True, type=int)
  progressed.add_argument("--quote", required=True)
  progressed.add_argument("--apply", action="store_true")

  changed = commands.add_parser("change")
  changed.add_argument("--issue", required=True)
  changed.add_argument("--id", required=True)
  changed.add_argument("--effective-at", required=True)
  changed.add_argument("--source", required=True)
  changed.add_argument("--line", required=True, type=int)
  changed.add_argument("--quote", required=True)
  changed.add_argument("--condition", required=True)
  changed.add_argument("--apply", action="store_true")

  observed = commands.add_parser("observe")
  observed.add_argument("--issue", required=True)
  observed.add_argument("--id", required=True)
  observed.add_argument("--change", required=True)
  observed.add_argument("--outcome", required=True, choices=OUTCOMES)
  observed.add_argument("--at", required=True)
  observed.add_argument("--source", required=True)
  observed.add_argument("--line", required=True, type=int)
  observed.add_argument("--quote", required=True)
  observed.add_argument("--apply", action="store_true")

  judged = commands.add_parser("verdict")
  judged.add_argument("--change", required=True)
  judged.add_argument("--verdict", required=True)
  judged.add_argument("--level", required=True, type=int)
  judged.add_argument("--model", required=True)
  judged.add_argument("--route", required=True)
  judged.add_argument("--runs", required=True, type=int)
  judged.add_argument("--old-recurrences", required=True, type=int)
  judged.add_argument("--new-recurrences", required=True, type=int)
  judged.add_argument("--source", required=True)
  judged.add_argument("--line", required=True, type=int)
  judged.add_argument("--quote", required=True)
  judged.add_argument("--by", required=True)
  judged.add_argument("--side-effects", required=True)
  judged.add_argument("--at", required=True)
  judged.add_argument("--apply", action="store_true")

  filed = commands.add_parser("backfill")
  filed.add_argument("--change", required=True)
  filed.add_argument("--kind", required=True)
  filed.add_argument("--source", required=True)
  filed.add_argument("--line", required=True, type=int)
  filed.add_argument("--quote", required=True)
  filed.add_argument("--apply", action="store_true")

  proposed = commands.add_parser("proposal")
  proposed.add_argument("--kind", required=True)
  proposed.add_argument("--decision", required=True)
  proposed.add_argument("--change")
  proposed.add_argument("--rule-path")
  proposed.add_argument("--rule-line", type=int)
  proposed.add_argument("--rule-quote")
  proposed.add_argument("--source")
  proposed.add_argument("--line", type=int)
  proposed.add_argument("--quote")
  proposed.add_argument("--auto-decision", metavar="KEY:D_ID", help="auto mode decision record reference")
  proposed.add_argument("--auto-session", metavar="UUID", help="session ID if no terminal or session ID is set")
  proposed.add_argument("--apply", action="store_true")
  return parser


def main(argv):
  parser = build()
  try:
    args = parser.parse_args(argv)
    if args.command == "ingest":
      payload = ingest(args.store, args.packet, args.apply)
    elif args.command == "lookup":
      payload = lookup_ingest(args.store, args.run, args.event)
    elif args.command == "list":
      reports_root = args.reports_root
      require(reports_root is None or args.summary, "--reports-root requires --summary")
      if reports_root is None and args.store == DEFAULT_STORE and (args.summary or argv == ["list"]):
        reports_root = str(Path(DEFAULT_STORE).with_name("retro-workflow"))
      payload = list_issues(
        args.store,
        args.issue,
        summary=args.summary,
        decision_filter=args.decision,
        with_changes=args.with_changes,
        audit_state=args.audit_state,
        rules_repo=args.rules_repo,
        reports_root=reports_root,
      )
    elif args.command == "rule-anchors":
      payload = rule_anchors(args.store, args.observations)
    elif args.command == "tracking-context":
      payload = tracking_context(args.store, args.issue)
    elif args.command == "tracking-list":
      payload = tracking_list(args.store)
    elif args.command == "tracking-propose":
      payload = tracking_propose(args)
    elif args.command == "tracking-decide":
      payload = tracking_decide(args)
    elif args.command == "issue-index":
      payload = issue_index(args.store, args.out_dir)
    elif args.command == "decide":
      payload = decide(args)
    elif args.command == "progress":
      payload = progress(args)
    elif args.command == "change":
      payload = change(args)
    elif args.command == "verdict":
      payload = verdict(args)
    elif args.command == "backfill":
      payload = backfill(args)
    elif args.command == "proposal":
      payload = proposal(args)
    else:
      payload = observe(args)
  except Invalid as error:
    die(str(error))
  except json.JSONDecodeError:
    die("packet is not JSON")
  except OSError as error:
    die(error.strerror or "store io failed")
  emit(payload)


if __name__ == "__main__":
  main(sys.argv[1:])
