#!/usr/bin/env python3
"""Build a retro-store ingest packet from one finished retrospective run.

The packet is a new file. This script never writes the store, never hashes
content, and never promotes a source verdict onto a discovery.
"""

import argparse
import importlib.util
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

sys.dont_write_bytecode = True

SCHEMA_VERSION = 1
SCOPE = "整項候選未逐事件語意核查；原始裁決另存"
# 驗收器只把補好 events[] 的 cross 寫在這裡；reports/ 下是模型原稿，沒有 events[]，ingest 會整批拒收。
VALIDATED_CROSS = "validated/cross-session.json"
PLAN_NAMES = ("plan.json", "input-plan.json")
REVIEW_NAMES = (
  "reports/verify-source.json",
  "reports/verify-current.json",
  "reports/verify-source-addendum.json",
  "reports/verify-current-addendum.json",
)
TITLE_LIMIT = 80


class Reject(ValueError):
  pass


def reject(message):
  raise Reject(message)


def require(condition, message):
  if not condition:
    reject(message)


def load_json(path, label):
  path = os.fspath(path)
  require(os.path.isfile(path) and not os.path.islink(path), "missing " + label + ": " + path)
  try:
    with open(path, encoding="utf-8") as stream:
      value = json.load(stream)
  except (OSError, UnicodeError, json.JSONDecodeError) as error:
    reject(label + " is not readable JSON: " + path)
    raise error
  require(isinstance(value, dict), label + " must be an object: " + path)
  return value


def text_lines(path):
  # splitlines() 會把 U+2028 當成換行，行號就不再是檔案的換行行。
  with open(path, encoding="utf-8") as stream:
    return stream.read().split("\n")


def locate_id(lines, pattern_id):
  token = json.dumps(pattern_id, ensure_ascii=False)
  hits = [number for number, line in enumerate(lines, 1) if re.search(r'"id"\s*:\s*' + re.escape(token), line)]
  require(len(hits) == 1, "pattern id is not a unique cross line: " + pattern_id)
  return hits[0], token


def string_field(record, key):
  value = record.get(key)
  require(isinstance(value, str) and value.strip(), "missing string " + key)
  return value


def list_field(record, key):
  value = record.get(key)
  require(isinstance(value, list), "missing list " + key)
  return value


def pattern_records(cross, *, validated=False):
  patterns = list_field(cross, "patterns")
  if "secondary_patterns" in cross:
    secondary = list_field(cross, "secondary_patterns")
  elif "secondary_findings" in cross:
    secondary = list_field(cross, "secondary_findings")
  else:
    require(validated, "cross has neither secondary_patterns nor secondary_findings")
    # Retained primary-only reports can omit both lists. An unknown field could carry undisposed candidates.
    unhandled = cross.keys() - {
      "session", "unit", "status", "source_document", "coverage", "patterns", "findings", "incidents",
      "low_harm_deferred", "dispositions", "tracking_observations", "tracking_dispositions", "rejected", "limitations",
      "unconfirmed", "tracking_conflicts", "overflow",
    }
    if cross.get("findings", []) != []:
      unhandled.add("findings")
    require(not unhandled, "cross omits both secondary lists and has unrecognized fields: " + ", ".join(sorted(unhandled)))
    secondary = []
  deferred = cross.get("low_harm_deferred", [])
  require(isinstance(deferred, list), "low_harm_deferred must be a list")
  records = (
    [("primary", item) for item in patterns]
    + [("secondary", item) for item in secondary]
    + [("low_harm_deferred", item) for item in deferred]
  )
  seen = set()
  for _role, record in records:
    require(isinstance(record, dict), "pattern must be an object")
    pattern_id = string_field(record, "id")
    require(pattern_id not in seen, "duplicate pattern id: " + pattern_id)
    seen.add(pattern_id)
  return ([(role, record) for role, record in records if not record.get("unconfirmed")],
          [record["id"] for _, record in records if record.get("unconfirmed")])


def readable_title(record, limitations):
  title = record.get("title")
  if isinstance(title, str) and title.strip():
    return title.strip()
  observation = record.get("observation")
  if isinstance(observation, str) and observation.strip():
    sentence = observation.strip().split("。", 1)[0].split("\n", 1)[0]
    return sentence[:TITLE_LIMIT]
  items = record.get("items")
  texts = (
    [
      item[-1].strip()
      for item in items
      if isinstance(item, list) and item and isinstance(item[-1], str) and item[-1].strip()
    ]
    if isinstance(items, list)
    else []
  )
  if texts:
    return "；".join(texts)[:TITLE_LIMIT]
  if limitations is not None:
    limitations.append("pattern has no readable title, using its id: " + record["id"])
  return record["id"]


def issue_binding(pattern_id, record, issue_map, store_issues=None, limitations=None):
  explicit = pattern_id in issue_map
  mapped = issue_map.get(pattern_id)
  if mapped is None and isinstance(record.get("matched_issue_id"), str) and record["matched_issue_id"].strip():
    matched_id = record["matched_issue_id"].strip()
    if store_issues is not None and matched_id not in store_issues:
      if limitations is not None:
        limitations.append(f"unverified matched_issue_id ignored: {pattern_id} -> {matched_id}")
    elif store_issues is not None and matched_id in store_issues:
      existing = store_issues[matched_id]
      mapped = {"id": matched_id, "title": existing["title"], "related_to": existing["related_to"]}
    else:
      matched_title = record.get("matched_issue_title")
      mapped = (
        {"id": matched_id, "title": matched_title.strip()}
        if isinstance(matched_title, str) and matched_title.strip()
        else matched_id
      )
  related_to = None
  if isinstance(mapped, str):
    issue_id = mapped.strip()
    require(bool(issue_id), "issue-map id is missing: " + pattern_id)
    if store_issues is not None and issue_id in store_issues:
      title = store_issues[issue_id]["title"]
      related_to = store_issues[issue_id]["related_to"]
    else:
      title = readable_title(record, limitations)
  elif isinstance(mapped, dict):
    require(
      isinstance(mapped.get("id"), str) and mapped["id"].strip(),
      "issue-map id is missing: " + pattern_id,
    )
    issue_id = mapped["id"].strip()
    if explicit and store_issues is not None and issue_id in store_issues:
      canonical = store_issues[issue_id]
      if isinstance(mapped.get("title"), str) and mapped["title"].strip():
        require(
          mapped["title"] == canonical["title"],
          f"issue-map title mismatches store for {issue_id}",
        )
      title = canonical["title"]
      related_to = canonical["related_to"]
    else:
      require(
        isinstance(mapped.get("title"), str),
        "issue-map title is missing: " + pattern_id,
      )
      title = mapped["title"]
      if "related_to" in mapped:
        require(isinstance(mapped["related_to"], list), "issue-map related_to must be a list: " + pattern_id)
        related_to = mapped["related_to"]
  elif mapped is None:
    issue_id = None
    title = readable_title(record, limitations)
  else:
    reject("issue-map value must be an id or {id, title}: " + pattern_id)
  require(isinstance(title, str) and title.strip(), "issue title must be a string: " + pattern_id)
  return issue_id, title, related_to


def review_files(run, retained_paths=None):
  available = []
  limitations = []
  paths = [os.path.join(run, relative) for relative in REVIEW_NAMES] if retained_paths is None else retained_paths
  for path in paths:
    relative = os.path.relpath(path, run)
    if not os.path.lexists(path):
      limitations.append("review file absent: " + relative)
      continue
    if not os.path.isfile(path) or os.path.islink(path):
      limitations.append("review path is not a regular file: " + path)
      continue
    review = load_json(path, relative)
    available.append((relative, os.path.realpath(path), text_lines(path), review))
  return available, limitations


def copied_review(finding, path, line):
  require(isinstance(finding.get("verdict"), str), "critic finding has no verdict")
  return {"finding": dict(finding), "path": path, "line": line}


def review_rows_key(review):
  return "verdicts" if "verdicts" in review else "findings"


def review_anchors(lines, rows_key):
  # The decoded report has no offsets. Walk the original fields to keep each quote on its own file line.
  text = "\n".join(lines)
  decode = json.JSONDecoder().raw_decode
  whitespace = re.compile(r"[ \t\r\n]*")

  def skip_ws(pos):
    return whitespace.match(text, pos).end()

  def fields(pos):
    result = {}
    pos = skip_ws(pos + 1)
    while text[pos] != "}":
      key, end = decode(text, pos)
      start = skip_ws(skip_ws(end) + 1)
      value, end = decode(text, start)
      result[key] = (value, start, end)
      pos = skip_ws(end)
      if text[pos] == ",":
        pos = skip_ws(pos + 1)
    return result

  def keep_anchor(record, index):
    value, start, end = record.get("pattern_id", (None, 0, 0))
    if isinstance(value, str):
      anchors[index] = (text.count("\n", 0, start) + 1, text[start:end])

  anchors = {}
  root = fields(skip_ws(0))
  keep_anchor(root, None)
  findings, start, _ = root.get(rows_key, (None, 0, 0))
  if isinstance(findings, list):
    pos = skip_ws(start + 1)
    for index, finding in enumerate(findings):
      if isinstance(finding, dict):
        keep_anchor(fields(pos), index)
      _, end = decode(text, pos)
      pos = skip_ws(skip_ws(end) + 1)
  return anchors


def usable_review(row):
  return (isinstance(row, dict) and isinstance(row.get("pattern_id"), str) and not row.get("unconfirmed")
          and row.get("verdict") in ("CONFIRMED", "REFUTED", "UNCERTAIN"))


def matching_reviews(review, pattern_id):
  matches = []
  if review.get("pattern_id") == pattern_id:
    matches.append((None, review))
  findings = review.get(review_rows_key(review))
  if isinstance(findings, list):
    matches.extend(
      (index, finding)
      for index, finding in enumerate(findings)
      if isinstance(finding, dict) and finding.get("pattern_id") == pattern_id
    )
  return [(index, row) for index, row in matches if usable_review(row)]


def review_hits(files, pattern_id):
  hits = []
  copied = []
  limitations = []
  for relative, path, lines, review in files:
    matches = matching_reviews(review, pattern_id)
    if not matches:
      continue
    anchors = review_anchors(lines, review_rows_key(review))
    for index, finding in matches:
      if index not in anchors:
        limitations.append("review has no pattern id line: " + relative + " " + pattern_id)
        continue
      line, quote = anchors[index]
      point = {"path": path, "line": line, "quote": quote}
      if point not in hits:
        hits.append(point)
      copied.append(copied_review(finding, path, line))
  return hits, copied, limitations


def dispositions(cross):
  rows = cross.get("dispositions")
  if rows is None:
    return None
  require(isinstance(rows, list), "dispositions must be a list")
  counts = {"kept": 0, "merged": 0, "rejected": 0}
  seen = {}
  for row in rows:
    if not isinstance(row, dict) or row.get("unconfirmed"):
      continue
    item_id = string_field(row, "id" if "id" in row else "source_record_id")
    verdict = string_field(row, "verdict" if "verdict" in row else "disposition")
    if item_id in seen:
      continue
    require(verdict in counts, "unknown disposition verdict: " + verdict)
    seen[item_id] = verdict
    counts[verdict] += 1
  referenced = set()
  for key in ("patterns", "secondary_patterns", "secondary_findings", "low_harm_deferred"):
    for record in cross.get(key) or []:
      if isinstance(record, dict) and not record.get("unconfirmed"):
        for item_id in record.get("source_record_ids", record.get("source_finding_ids")) or []:
          require(isinstance(item_id, str), "source record id must be a string")
          referenced.add(item_id)
  retained = {item_id for item_id, verdict in seen.items() if verdict != "rejected"}
  rejected = sorted(item_id for item_id, verdict in seen.items() if verdict == "rejected")
  return {
    "counts": counts,
    "total": len(seen),
    "unrepresented_ids": sorted(retained - referenced),
    "rejected_ids": rejected,
  }


def legacy_dispositions(cross):
  coverage = cross.get("coverage")
  require(isinstance(coverage, dict), "legacy cross is missing coverage counts")
  needed = (
    "retained_original_finding_ids",
    "source_rejected_original_finding_ids",
    "recommended_source_records",
    "secondary_source_records",
    "unaccounted_original_finding_ids",
  )
  for key in needed:
    require(key in coverage, "legacy coverage is missing " + key)
  retained = coverage["retained_original_finding_ids"]
  rejected = coverage["source_rejected_original_finding_ids"]
  recommended = coverage["recommended_source_records"]
  secondary = coverage["secondary_source_records"]
  unaccounted = coverage["unaccounted_original_finding_ids"]
  for label, value in (
    ("retained", retained),
    ("rejected", rejected),
    ("recommended", recommended),
    ("secondary", secondary),
  ):
    require(isinstance(value, int) and not isinstance(value, bool), label + " count is not an int")
  require(isinstance(unaccounted, list), "unaccounted ids must be a list")
  return {
    "record_counts": {"recommended": recommended, "secondary": secondary},
    "finding_counts": {"retained": retained, "rejected": rejected},
    "unaccounted_original_finding_ids": list(unaccounted),
    "basis": (
      "record counts and finding counts are separate coverage totals; "
      "this is not a per-finding reconciliation"
    ),
  }


def select_cross(run):
  path = os.path.join(run, VALIDATED_CROSS)
  require(
    os.path.isfile(path) and not os.path.islink(path),
    "missing validated cross report (" + VALIDATED_CROSS + "); run session-retro validate --stage cross first",
  )
  return path


def select_plan(run):
  found = [
    os.path.join(run, name)
    for name in PLAN_NAMES
    if os.path.isfile(os.path.join(run, name)) and not os.path.islink(os.path.join(run, name))
  ]
  require(len(found) == 1, "plan.json or input-plan.json must exist exactly once")
  supplement = os.path.join(run, "supplement-plan.json")
  return supplement if os.path.lexists(supplement) else found[0]


def retained_material(run, plan_path, cross_path):
  spec = importlib.util.spec_from_file_location("session_retro", Path(__file__).with_name("session-retro.py"))
  retro = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(retro)
  plan, root = retro.plan_context(plan_path)
  plan, plan_path = retro.retained_cross_plan(plan, root, Path(plan_path))
  require(root == Path(run) and retro.retained_cross(plan, root) == Path(cross_path),
          "validated cross is outside this run")
  reviews = retro.retained_critics(plan, root)
  complete = retro.retained_completion(plan, root)
  rule_reviews = []
  if complete:
    reading = retro.prior_validation(plan, root, "reading", retained=True)
    retro.prior_validation(plan, root, "session-merge", retained=True)
    units = {u["unit"]: u for u in reading["units"]}
    for session in plan["sessions"]:
      basis = session.get("rule_basis")
      if not basis or session.get("origin_category") != "human":
        continue
      for shard in session["shards"]:
        unit = units[shard["id"]]
        if not unit["pass"] or unit.get("read_gaps"):
          continue
        review = unit.get("rule_review", {})
        require(all(review.get(k) == v for k, v in basis.items() if k != "reason"),
                "reading rule review does not match the session")
        rule_reviews.append({"session": session["session"], "unit": unit["unit"], **review})
  return list(reviews.values()), "complete" if complete else "partial", str(plan_path), rule_reviews


def run_identity(run, plan, plan_path):
  run_id = plan.get("run_id")
  if not isinstance(run_id, str) or not run_id.strip():
    run_id = os.path.basename(os.path.realpath(run))
  cutoff = plan.get("cutoff")
  require(isinstance(cutoff, str) and cutoff.strip(), "missing cutoff")
  try:
    parsed = datetime.fromisoformat(cutoff.replace("Z", "+00:00"))
  except ValueError:
    reject("cutoff is not ISO: " + cutoff)
  require(parsed.tzinfo is not None, "cutoff requires timezone: " + cutoff)
  return run_id, cutoff, plan_path


def reviewed_tracking(cross, limitations):
  if not isinstance(cross.get("tracking_dispositions") or [], list):
    # Without readable destinations no observation can be accounted for, so none is imported and the packet says so.
    limitations.append(f"tracking_dispositions is not a list; {len(cross.get('tracking_observations') or [])} tracking observations left out")
    return [], []
  pending = {d.get("observation_key") for d in cross.get("tracking_dispositions") or []
             if isinstance(d, dict) and d.get("unconfirmed") and isinstance(d.get("observation_key"), str)}
  observations = [row for row in cross.get("tracking_observations", []) if not row.get("unconfirmed")
                  and not any(e.get("observation_key") in pending for e in row.get("events", []))]
  keys = {event.get("observation_key") for row in observations for event in row.get("events", [])}
  destinations = [row for row in cross.get("tracking_dispositions") or [] if isinstance(row, dict)
                  and not row.get("unconfirmed") and (row.get("disposition") == "rejected" or row.get("observation_key") in keys)]
  return observations, destinations


def build_packet(run, issue_map, store_issues=None):
  run = os.path.realpath(run)
  require(os.path.isdir(run) and not os.path.islink(run), "run is not a directory: " + run)
  cross_path = select_cross(run)
  plan_path = select_plan(run)
  cross = load_json(cross_path, "cross")
  plan = load_json(plan_path, "plan")
  managed = plan.get("schema_version") == 1 and isinstance(plan.get("sessions"), list)
  retained_paths, status = None, "partial"
  if managed:
    retained_paths, status, bound_path, rule_reviews = retained_material(run, plan_path, cross_path)
    if bound_path != plan_path:
      plan_path = bound_path
      plan = load_json(plan_path, "plan bound to validated cross")
  run_id, cutoff, plan_path = run_identity(run, plan, plan_path)
  lines = text_lines(cross_path)
  issues = []
  discoveries = []
  seen_issues = {}
  reviews_available, limitations = review_files(run, retained_paths)
  if not managed:
    limitations.append("legacy review provenance is unknown; archived quotes are candidates only")
  records, held_back = pattern_records(cross, validated=managed)
  if held_back:
    limitations.append("unconfirmed items left out: " + ", ".join(held_back))
  for role, record in records:
    pattern_id = record["id"]
    line, quote = locate_id(lines, pattern_id)
    mapped_id, title, related_to = issue_binding(
      pattern_id, record, issue_map, store_issues=store_issues, limitations=limitations
    )
    issue_id = mapped_id if mapped_id is not None else "imported:" + run_id + ":" + pattern_id
    issue_entry = {"id": issue_id, "title": title}
    if related_to:
      issue_entry["related_to"] = related_to
    previous = seen_issues.get(issue_id)
    if previous is None:
      seen_issues[issue_id] = issue_entry
      issues.append(issue_entry)
    else:
      require(previous["title"] == title, "same issue id has different titles: " + issue_id)
      require(
        previous.get("related_to", []) == (related_to or []),
        "same issue id has different related_to: " + issue_id,
      )
    reviews, copied_reviews, review_limits = review_hits(reviews_available, pattern_id)
    limitations.extend(review_limits)
    raw_reviews = {"role": role, "record_status": record.get("status"), "reviews": copied_reviews}
    if role == "low_harm_deferred":
      raw_reviews["downgrade_criterion"] = record.get("downgrade_criterion")
      raw_reviews["positive_no_harm_evidence"] = record.get("positive_no_harm_evidence")
    discoveries.append(
      {
        "id": run_id + ":" + pattern_id,
        "issue_id": issue_id,
        "source": {"path": os.path.realpath(cross_path), "line": line, "quote": quote},
        "verification": "pending",
        "review_sources": reviews,
        "scope": SCOPE,
        "raw": record,
        "raw_reviews": raw_reviews,
      }
    )
  report = {
    "run_id": run_id,
    "run_id_source": "plan.run_id"
    if isinstance(plan.get("run_id"), str) and plan.get("run_id").strip()
    else "directory name",
    "source": os.path.realpath(cross_path),
    "plan": os.path.realpath(plan_path),
    "cutoff": cutoff,
    "cross_status": cross.get("status"),
    "discoveries": len(discoveries),
    "issues": len(issues),
    "events": 0,
    "limitations": limitations,
  }
  # 去向跟觀察一起進 packet，ingest 才能核對每個去向都有落點；舊 cross 沒有這欄就是空表。
  tracking, destinations = reviewed_tracking(cross, limitations)
  if isinstance(cross.get("dispositions"), list):
    report["dispositions"] = dispositions(cross)
  elif "retained_original_finding_ids" in (cross.get("coverage") or {}):
    report["dispositions"] = legacy_dispositions(cross)
  elif cross.get("patterns") == [] and (
    cross.get("secondary_patterns") == [] or cross.get("secondary_findings") == []
  ):
    report["dispositions"] = {
      "counts": {},
      "total": 0,
      "unrepresented_ids": [],
      "basis": "declared empty candidate lists; no finding account was present",
    }
  else:
    reject("cross has no disposition account")
  packet = {
    "schema_version": SCHEMA_VERSION,
    "run": {
      "id": run_id,
      "source": os.path.realpath(cross_path),
      "status": status,
      "cutoff": cutoff,
    },
    "issues": issues,
    "discoveries": discoveries,
    "events": [],
    "event_proposals": event_proposals(reviews_available, run_id, cross),
    "run_metadata": {
      "plan": os.path.realpath(plan_path),
      "cross_status": cross.get("status"),
      "window": plan.get("window") or [plan.get("window_start") or plan.get("start"), cutoff],
      "raw_dispositions": cross.get("dispositions"),
      "raw_rejected": cross.get("rejected"),
      "raw_coverage": cross.get("coverage"),
      "tracking_observations": tracking,
    },
    "observation_proposals": tracking,
    "tracking_dispositions": destinations,
    "import_report": report,
  }
  if managed:
    packet["ingest_version"] = 1
    if rule_reviews:
      packet["run_metadata"]["rule_reviews"] = rule_reviews
  return packet


def event_proposals(reviews, run_id, cross):
  # A review remains visible on a pending discovery. Only a pair of usable verdicts supports event proposals.
  seats = {}
  for _, path, _, report in reviews:
    seat = Path(path).stem
    for row in report.get(review_rows_key(report), []):
      if usable_review(row):
        seats.setdefault(row.get("pattern_id"), set()).add(seat)
  eligible = {row["id"] for row in cross["patterns"] if not row.get("unconfirmed")
              and {"verify-source", "verify-current"} <= seats.get(row["id"], set())}
  proposals = []
  for relative, path, lines, review in reviews:
    if relative.endswith("-addendum.json"):
      continue
    rows_key = review_rows_key(review)
    findings = review.get(rows_key)
    require(isinstance(findings, list), relative + " " + rows_key + " must be a list")
    anchors = review_anchors(lines, rows_key)
    for index, finding in enumerate(findings):
      require(isinstance(finding, dict), "critic finding must be an object")
      if not usable_review(finding) or finding["verdict"] != "CONFIRMED" or finding["pattern_id"] not in eligible:
        continue
      pattern_id = finding.get("pattern_id")
      require(isinstance(pattern_id, str) and pattern_id, "confirmed finding needs pattern_id")
      evidence = finding.get("evidence")
      require(isinstance(evidence, list), "confirmed finding needs evidence")
      require(index in anchors, "confirmed finding has no review line: " + pattern_id)
      line, quote = anchors[index]
      proposals.append(
        {
          "run_id": run_id,
          "pattern_id": pattern_id,
          "review": {"path": os.path.realpath(path), "line": line, "quote": quote},
          "evidence": evidence,
        }
      )
  return proposals


def validate_retained_packet(packet):
  """Check the archived material again when a packet is applied after export."""
  metadata = packet["run_metadata"]
  plan_path = metadata["plan"]
  plan = load_json(plan_path, "plan")
  run = os.path.dirname(os.path.realpath(plan_path))
  source = select_cross(run)
  identity = packet["run"]
  run_id, cutoff, _ = run_identity(run, plan, plan_path)
  require((identity["id"], identity["cutoff"], identity["source"]) == (run_id, cutoff, source),
          "packet does not identify its retained run")
  paths, status, bound_path, rule_reviews = retained_material(run, plan_path, source)
  require(metadata.get("rule_reviews", []) == (rule_reviews if identity["status"] == "complete" else []),
          "packet rule reviews differ from the verified reading receipts")
  require(plan_path == bound_path, "packet plan does not match the verified cross report")
  complete = identity["status"] == "complete"
  require(not complete or status == "complete", "packet completion is not verified")
  cross = load_json(source, "validated cross")
  records, _ = pattern_records(cross, validated=True)
  require(len(records) == len(packet["discoveries"]), "packet discoveries differ from the verified cross report")
  reviews, _ = review_files(run, paths)
  for (role, record), discovery in zip(records, packet["discoveries"], strict=True):
    require(discovery["id"] == run_id + ":" + record["id"] and discovery.get("raw") == record
            and discovery["verification"] == "pending", "packet discovery differs from the verified cross record")
    points, copies, _ = review_hits(reviews, record["id"])
    archived = discovery.get("raw_reviews", {})
    require(archived.get("role") == role and all(point in points for point in discovery["review_sources"])
            and all(review in copies for review in archived.get("reviews", [])), "packet has an unverified critic result")
    if complete:
      require(discovery["review_sources"] == points and archived.get("reviews") == copies,
              "completed packet omits verified critic results")
  observations, destinations = reviewed_tracking(cross, [])
  require(packet.get("observation_proposals") == observations == metadata.get("tracking_observations")
          and packet.get("tracking_dispositions") == destinations
          and all(metadata.get("raw_" + name) == cross.get(name) for name in ("dispositions", "rejected", "coverage")),
          "packet observations or dispositions differ from the verified cross report")
  proposals = event_proposals(reviews, run_id, cross)
  supplied = packet.get("event_proposals", [])
  require(not packet["events"] and (supplied == proposals if complete else all(item in proposals for item in supplied)),
          "packet event proposals differ from verified evidence")


def load_issue_map(path):
  if path is None:
    return {}
  value = load_json(path, "issue-map")
  for key, item in value.items():
    require(isinstance(key, str) and key.strip(), "issue-map key must be a pattern id")
    require(isinstance(item, (str, dict)), "issue-map value is invalid: " + key)
  return value


def load_store_issues(store_arg):
  if store_arg is None:
    return None
  require(not os.path.islink(store_arg), "store path cannot be a symlink: " + store_arg)
  records_path = os.path.join(store_arg, "records.jsonl") if os.path.isdir(store_arg) else store_arg
  if not os.path.lexists(records_path):
    require(os.path.isdir(store_arg), "missing store records: " + records_path)
    return {}
  require(os.path.isfile(records_path) and not os.path.islink(records_path), "invalid store records: " + records_path)
  issues = {}
  for number, line in enumerate(text_lines(records_path), 1):
    if not line.strip():
      continue
    try:
      row = json.loads(line)
    except json.JSONDecodeError as error:
      reject("damaged store line " + str(number))
      raise error
    if not isinstance(row, dict) or row.get("type") != "issue":
      continue
    issue_id = row.get("issue_id")
    title = row.get("title")
    related_to = row.get("related_to") or []
    require(isinstance(issue_id, str) and issue_id.strip() and isinstance(title, str), "damaged store issue at line " + str(number))
    issues[issue_id] = {"id": issue_id, "title": title, "related_to": list(related_to)}
  return issues


def write_packet(packet, out):
  require(not os.path.lexists(out), "refusing to overwrite: " + out)
  parent = os.path.dirname(os.path.realpath(out))
  require(os.path.isdir(parent), "output directory does not exist: " + parent)
  temporary = out + ".tmp"
  require(not os.path.lexists(temporary), "refusing to overwrite temporary output: " + temporary)
  with open(temporary, "w", encoding="utf-8") as stream:
    json.dump(packet, stream, ensure_ascii=False, indent=2)
    stream.write("\n")
  os.replace(temporary, out)


def main(argv):
  parser = argparse.ArgumentParser(description="Build a retro-store ingest packet")
  parser.add_argument("--run", required=True)
  parser.add_argument("--out", required=True)
  parser.add_argument("--issue-map")
  parser.add_argument("--store", help="Optional retro-store directory or records.jsonl to verify matched_issue_id and sync canonical issue fields")
  args = parser.parse_args(argv)
  try:
    packet = build_packet(args.run, load_issue_map(args.issue_map), store_issues=load_store_issues(args.store))
    write_packet(packet, args.out)
  except (OSError, ValueError, KeyError, TypeError) as error:
    print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False), file=sys.stderr)
    return 2
  report = packet["import_report"]
  print(json.dumps({"ok": True, "out": os.path.realpath(args.out), **report}, ensure_ascii=False))
  return 0


if __name__ == "__main__":
  sys.exit(main(sys.argv[1:]))
