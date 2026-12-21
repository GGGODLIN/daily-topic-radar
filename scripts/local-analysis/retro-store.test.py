#!/usr/bin/env python3
"""CLI seam tests for the retro accumulation store. Fixtures are independent of expected rows."""

import concurrent.futures
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("retro-store.py")
WHEN = "2026-10-20T01:00:00Z"
LATER = "2026-10-20T02:00:00Z"
BEFORE = "2026-10-19T01:00:00Z"


def dump(path, value):
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


class StoreCLI(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.addCleanup(self.tmp.cleanup)
    self.root = Path(self.tmp.name)
    self.store = self.root / "store"
    self.serial = 0

  def new(self, name):
    self.serial += 1
    path = Path(name)
    return self.root / f"{path.stem}-{self.serial}{path.suffix}"

  def run_cli(self, *args, env=None):
    # 呼叫端再帶 --store 時，用它覆寫 fixture store。
    passed = [str(arg) for arg in args]
    prefix = [] if "--store" in passed else ["--store", str(self.store)]
    return subprocess.run(
      [sys.executable, "-I", str(SCRIPT), *prefix, *passed], text=True, capture_output=True, env=env
    )

  def cli(self, *args, code=0, env=None):
    result = self.run_cli(*args, env=env)
    self.assertEqual(result.returncode, code, result.stdout + result.stderr)
    if code == 0:
      self.assertEqual(result.stderr, "")
      return json.loads(result.stdout)
    self.assertEqual(result.stdout, "")
    self.assertNotIn("Traceback", result.stderr)
    return json.loads(result.stderr)

  def lines(self, text):
    path = self.new("source.txt")
    path.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
    return path

  def pointer(self, text, quote=None):
    path = self.lines(text)
    quote = text if quote is None else quote
    return {"path": str(path), "line": 1, "quote": quote}

  def human(self, text, **extra):
    path = self.new("human.jsonl")
    row = {
      "type": "user",
      "timestamp": WHEN,
      "uuid": extra.pop("uuid", "human-uuid"),
      "message": {"role": "user", "content": text},
      **extra,
    }
    path.write_text(json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
    return path

  def packet(self, **overrides):
    note = self.pointer("original event text")
    review = self.pointer("reviewer confirmed the event")
    body = {
      "schema_version": 1,
      "run": {"id": "run-1", "source": "fixture", "status": "complete", "cutoff": WHEN},
      "issues": [{"id": "issue-1", "title": "Lost handoff", "related_to": []}],
      "discoveries": [
        {
          "id": "disc-1",
          "issue_id": "issue-1",
          "source": note,
          "verification": "pending",
          "review_sources": [],
          "scope": "session-a",
          "candidate": "keep the candidate",
          "counterevidence": "none yet",
        }
      ],
      "events": [
        {
          "id": "episode-1",
          "session": "session-a",
          "event_at": WHEN,
          "anchors": [note],
          "verification": "confirmed",
          "review_sources": [review],
          "scope": "session-a",
          "issue_ids": ["issue-1"],
        }
      ],
    }
    body.update(overrides)
    path = self.new("packet.json")
    dump(path, body)
    return path, body

  def record(self, kind, entry_id, **body):
    return {"id": entry_id, "type": kind, **body}

  def rows(self):
    path = self.store / "records.jsonl"
    if not path.exists():
      return []
    return [
      json.loads(line) for line in path.read_text(encoding="utf-8").split("\n") if line.strip()
    ]

  def test_partial_ingest_keeps_scope_and_writes_no_completion(self):
    path, _body = self.packet(
      run={"id": "run-1", "source": "fixture", "status": "partial", "cutoff": WHEN}
    )
    summary = self.cli("ingest", "--packet", path, "--apply")
    self.assertEqual(summary["appended"], 4)
    self.assertFalse((self.store / "completion.json").exists())
    kinds = [row["type"] for row in self.rows()]
    self.assertEqual(kinds, ["issue", "discovery", "event", "run"])
    discovery = next(row for row in self.rows() if row["type"] == "discovery")
    self.assertEqual(discovery["scope"], "session-a")
    self.assertEqual(discovery["candidate"], "keep the candidate")
    self.assertEqual(discovery["counterevidence"], "none yet")
    self.assertEqual(stat.S_IMODE(self.store.stat().st_mode), 0o700)
    self.assertEqual(stat.S_IMODE((self.store / "records.jsonl").stat().st_mode), 0o600)

  def test_run_metadata_is_stored_as_given(self):
    metadata = {
      "raw_dispositions": [{"id": "skip-1", "why": "excluded"}],
      "raw_rejected": ["rejected-item"],
      "raw_coverage": {"read": 2, "skipped": 1},
      "source_reports": ["/tmp/not-read/report.json"],
      "limitations": ["partial coverage"],
    }
    path, _body = self.packet(run_metadata=metadata)
    self.cli("ingest", "--packet", path, "--apply")
    stored = next(row for row in self.rows() if row["type"] == "run")
    self.assertEqual(stored["run_metadata"], metadata)
    again = self.cli("ingest", "--packet", path, "--apply")
    self.assertEqual(again["noop"], 4)
    self.assertEqual(len([row for row in self.rows() if row["type"] == "run"]), 1)

  def test_replay_same_packet_appends_nothing_and_conflict_rejects(self):
    path, body = self.packet()
    self.cli("ingest", "--packet", path, "--apply")
    again = self.cli("ingest", "--packet", path, "--apply")
    self.assertEqual(again["appended"], 0)
    self.assertEqual(again["noop"], 4)
    self.assertEqual(len(self.rows()), 4)
    body["issues"][0]["title"] = "different title"
    changed = self.new("conflict.json")
    dump(changed, body)
    before = (self.store / "records.jsonl").read_bytes()
    error = self.cli("ingest", "--packet", changed, "--apply", code=2)
    self.assertIn("conflicting", error["error"])
    self.assertEqual((self.store / "records.jsonl").read_bytes(), before)

  def test_bad_quote_rejects_the_whole_batch(self):
    path, body = self.packet()
    body["discoveries"][0]["source"]["quote"] = "missing quote"
    dump(path, body)
    error = self.cli("ingest", "--packet", path, "--apply", code=2)
    self.assertIn("quote", error["error"])
    self.assertFalse((self.store / "records.jsonl").exists())

  def test_pending_discovery_is_not_counted_confirmed(self):
    path, _body = self.packet()
    self.cli("ingest", "--packet", path, "--apply")
    listed = self.cli("list")
    issue = listed["issues"][0]
    self.assertEqual(
      issue["discoveries"], {"pending": 1, "confirmed": 0, "refuted": 0, "uncertain": 0}
    )
    self.assertEqual(issue["events"], ["event:episode-1"])
    self.assertNotIn("records", issue)
    self.assertNotIn("original event text", json.dumps(listed))

  def test_unmapped_candidate_is_kept_and_unknown_issue_is_rejected(self):
    extra = self.pointer("secondary pending clue")
    path, body = self.packet()
    body["discoveries"].append(
      {
        "id": "disc-2",
        "issue_id": "issue-1",
        "source": extra,
        "verification": "pending",
        "review_sources": [],
        "scope": "side",
        "candidate": "do not drop",
      }
    )
    dump(path, body)
    self.cli("ingest", "--packet", path, "--apply")
    self.assertEqual(
      next(row for row in self.rows() if row["id"] == "discovery:disc-2")["candidate"],
      "do not drop",
    )
    body["events"][0]["issue_ids"] = ["missing-issue"]
    body["run"]["id"] = "run-2"
    other = self.new("unknown.json")
    dump(other, body)
    before = len(self.rows())
    error = self.cli("ingest", "--packet", other, "--apply", code=2)
    self.assertIn("unknown issue", error["error"])
    self.assertEqual(len(self.rows()), before)

  def test_same_run_can_add_evidence_without_skipping_the_batch(self):
    path, body = self.packet()
    self.cli("ingest", "--packet", path, "--apply")
    added = self.pointer("added evidence")
    body["discoveries"].append(
      {
        "id": "disc-2",
        "issue_id": "issue-1",
        "source": added,
        "verification": "uncertain",
        "review_sources": [],
        "scope": "later",
        "note": "supplement",
      }
    )
    body["events"] = []
    dump(path, body)
    summary = self.cli("ingest", "--packet", path, "--apply")
    self.assertEqual(summary["appended"], 1)
    self.assertEqual(summary["ids"], ["discovery:disc-2"])
    self.assertEqual(len(self.rows()), 5)

  def test_decision_rejects_tool_user_and_accepts_human_jsonl(self):
    path, _body = self.packet()
    self.cli("ingest", "--packet", path, "--apply")
    fake = self.new("tool.jsonl")
    fake.write_text(
      json.dumps(
        {
          "type": "user",
          "timestamp": WHEN,
          "uuid": "tool-uuid",
          "message": {
            "role": "user",
            "content": [{"type": "tool_result", "content": "approve this issue"}],
          },
        }
      )
      + "\n",
      encoding="utf-8",
    )
    error = self.cli(
      "decide",
      "--issue",
      "issue-1",
      "--action",
      "approve",
      "--source",
      fake,
      "--line",
      1,
      "--quote",
      "approve this issue",
      "--apply",
      code=2,
    )
    self.assertIn("tool_result", error["error"])
    notice = self.human("<task-notification>approve this issue", uuid="notice-uuid")
    error = self.cli(
      "decide",
      "--issue",
      "issue-1",
      "--action",
      "approve",
      "--source",
      notice,
      "--line",
      1,
      "--quote",
      "approve this issue",
      "--apply",
      code=2,
    )
    self.assertIn("notification", error["error"])
    human = self.human("approve this issue")
    dry = self.cli(
      "decide",
      "--issue",
      "issue-1",
      "--action",
      "approve",
      "--source",
      human,
      "--line",
      1,
      "--quote",
      "approve this issue",
    )
    self.assertEqual(dry["appended"], 1)
    self.assertFalse(dry["apply"])
    self.assertEqual(len(self.rows()), 4)
    applied = self.cli(
      "decide",
      "--issue",
      "issue-1",
      "--action",
      "approve",
      "--source",
      human,
      "--line",
      1,
      "--quote",
      "approve this issue",
      "--apply",
    )
    self.assertEqual(applied["id"], "human-uuid:issue-1:approve")
    replay = self.cli(
      "decide",
      "--issue",
      "issue-1",
      "--action",
      "approve",
      "--source",
      human,
      "--line",
      1,
      "--quote",
      "approve this issue",
      "--apply",
    )
    self.assertEqual(replay["noop"], 1)
    self.assertEqual(sum(row["type"] == "decision" for row in self.rows()), 1)

  def test_progress_and_change_require_approval(self):
    path, _body = self.packet()
    self.cli("ingest", "--packet", path, "--apply")
    evidence = self.lines("progress evidence")
    error = self.cli(
      "progress",
      "--issue",
      "issue-1",
      "--state",
      "planned",
      "--note",
      "not yet",
      "--source",
      evidence,
      "--line",
      1,
      "--quote",
      "progress evidence",
      "--apply",
      code=2,
    )
    self.assertIn("not approved", error["error"])
    human = self.human("approve this issue")
    self.cli(
      "decide",
      "--issue",
      "issue-1",
      "--action",
      "approve",
      "--source",
      human,
      "--line",
      1,
      "--quote",
      "approve this issue",
      "--apply",
    )
    self.cli(
      "progress",
      "--issue",
      "issue-1",
      "--state",
      "implemented",
      "--note",
      "landed",
      "--source",
      evidence,
      "--line",
      1,
      "--quote",
      "progress evidence",
      "--apply",
    )
    listed = self.cli("list", "--issue", "issue-1")
    self.assertEqual(listed["issues"][0]["progress"]["state"], "implemented")
    self.assertIsNone(listed["issues"][0]["observations"]["effective"])
    self.assertEqual(listed["issues"][0]["observations"]["evidence"], "insufficient_evidence")
    change = self.lines("observable condition source")
    dry = self.cli(
      "change",
      "--issue",
      "issue-1",
      "--id",
      "fix-1",
      "--effective-at",
      WHEN,
      "--source",
      change,
      "--line",
      1,
      "--quote",
      "observable condition source",
      "--condition",
      "next handoff keeps the id",
    )
    self.assertEqual(dry["appended"], 1)
    self.assertEqual(len([row for row in self.rows() if row["type"] == "change"]), 0)
    self.cli(
      "change",
      "--issue",
      "issue-1",
      "--id",
      "fix-1",
      "--effective-at",
      WHEN,
      "--source",
      change,
      "--line",
      1,
      "--quote",
      "observable condition source",
      "--condition",
      "next handoff keeps the id",
      "--apply",
    )

  def test_observations_count_only_chances_and_reject_prechange_recurrence(self):
    path, _body = self.packet()
    self.cli("ingest", "--packet", path, "--apply")
    human = self.human("approve this issue")
    self.cli(
      "decide",
      "--issue",
      "issue-1",
      "--action",
      "approve",
      "--source",
      human,
      "--line",
      1,
      "--quote",
      "approve this issue",
      "--apply",
    )
    change = self.lines("observable condition source")
    self.cli(
      "change",
      "--issue",
      "issue-1",
      "--id",
      "fix-1",
      "--effective-at",
      WHEN,
      "--source",
      change,
      "--line",
      1,
      "--quote",
      "observable condition source",
      "--condition",
      "next handoff keeps the id",
      "--apply",
    )
    early = self.lines("old recurrence text")
    error = self.cli(
      "observe",
      "--issue",
      "issue-1",
      "--id",
      "obs-early",
      "--change",
      "fix-1",
      "--outcome",
      "recurrence",
      "--at",
      BEFORE,
      "--source",
      early,
      "--line",
      1,
      "--quote",
      "old recurrence text",
      "--apply",
      code=2,
    )
    self.assertIn("before", error["error"])
    met = self.lines("chance succeeded")
    self.cli(
      "observe",
      "--issue",
      "issue-1",
      "--id",
      "obs-met",
      "--change",
      "fix-1",
      "--outcome",
      "opportunity_met",
      "--at",
      LATER,
      "--source",
      met,
      "--line",
      1,
      "--quote",
      "chance succeeded",
      "--apply",
    )
    again = self.lines("chance returned")
    self.cli(
      "observe",
      "--issue",
      "issue-1",
      "--id",
      "obs-back",
      "--change",
      "fix-1",
      "--outcome",
      "recurrence",
      "--at",
      LATER,
      "--source",
      again,
      "--line",
      1,
      "--quote",
      "chance returned",
      "--apply",
    )
    self.cli(
      "observe",
      "--issue",
      "issue-1",
      "--id",
      "obs-met",
      "--change",
      "fix-1",
      "--outcome",
      "opportunity_met",
      "--at",
      LATER,
      "--source",
      met,
      "--line",
      1,
      "--quote",
      "chance succeeded",
      "--apply",
    )
    listed = self.cli("list", "--issue", "issue-1")
    stats = listed["issues"][0]["observations"]
    self.assertEqual(stats["correct"], 1)
    self.assertEqual(stats["recurrence"], 1)
    self.assertEqual(stats["total"], 2)
    self.assertIsNone(stats["effective"])
    self.assertEqual(stats["evidence"], "observed")
    self.assertNotIn("有效", json.dumps(listed, ensure_ascii=False))

  def test_damaged_line_and_symlink_are_rejected(self):
    self.store.mkdir()
    target = self.store / "records.jsonl"
    target.write_text("{not json}\n", encoding="utf-8")
    path, _body = self.packet()
    error = self.cli("ingest", "--packet", path, "--apply", code=2)
    self.assertIn("damaged", error["error"])
    self.assertEqual(target.read_text(encoding="utf-8"), "{not json}\n")
    target.unlink()
    outside = self.root / "elsewhere.jsonl"
    outside.write_text("", encoding="utf-8")
    target.symlink_to(outside)
    error = self.cli("list", code=2)
    self.assertIn("regular file", error["error"])
    self.assertEqual(outside.read_text(encoding="utf-8"), "")
    linked = self.root / "linked-store"
    linked.symlink_to(self.store, target_is_directory=True)
    error = self.cli("--store", linked, "list", code=2)
    self.assertIn("real directory", error["error"])

  def test_wrapper_without_quote_does_not_pass(self):
    document = self.lines("CANONICAL\nreal line")
    path, body = self.packet()
    body["source_document"] = {"path": str(document), "canonical": "CANONICAL"}
    body["discoveries"][0]["source"] = {
      "path": str(self.lines("quoted elsewhere")),
      "line": 1,
      "quote": "not on this line",
    }
    body["events"] = []
    dump(path, body)
    error = self.cli("ingest", "--packet", path, "--apply", code=2)
    self.assertIn("quote", error["error"])
    self.assertFalse((self.store / "records.jsonl").exists())

  def test_discovery_keeps_raw_records_unchanged(self):
    path, body = self.packet()
    raw = {"quote": "original event text", "extra": ["keep", {"n": 1}]}
    raw_reviews = [{"quote": "reviewer confirmed the event", "kept": True}]
    body["discoveries"][0]["raw"] = raw
    body["discoveries"][0]["raw_reviews"] = raw_reviews
    dump(path, body)
    self.cli("ingest", "--packet", path, "--apply")
    stored = next(row for row in self.rows() if row["type"] == "discovery")
    self.assertEqual(stored["raw"], raw)
    self.assertEqual(stored["raw_reviews"], raw_reviews)

  def test_later_hold_blocks_change(self):
    path, _body = self.packet()
    self.cli("ingest", "--packet", path, "--apply")
    first = self.human("approve this issue", uuid="approve-uuid")
    self.cli(
      "decide",
      "--issue",
      "issue-1",
      "--action",
      "approve",
      "--source",
      first,
      "--line",
      1,
      "--quote",
      "approve this issue",
      "--apply",
    )
    second = self.human("hold this issue", uuid="hold-uuid")
    self.cli(
      "decide",
      "--issue",
      "issue-1",
      "--action",
      "hold",
      "--source",
      second,
      "--line",
      1,
      "--quote",
      "hold this issue",
      "--apply",
    )
    change = self.lines("observable condition source")
    error = self.cli(
      "change",
      "--issue",
      "issue-1",
      "--id",
      "fix-1",
      "--effective-at",
      WHEN,
      "--source",
      change,
      "--line",
      1,
      "--quote",
      "observable condition source",
      "--condition",
      "next handoff keeps the id",
      "--apply",
      code=2,
    )
    self.assertIn("not approved", error["error"])
    self.assertEqual(len([row for row in self.rows() if row["type"] == "change"]), 0)

  def test_default_store_ignores_cwd(self):
    other = self.new("elsewhere")
    other.mkdir()
    fake_root = self.new("fake-repo")
    nested = fake_root / "scripts/local-analysis"
    nested.mkdir(parents=True)
    fake_script = nested / "retro-store.py"
    fake_script.write_text(SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")
    probe = self.new("probe-default.py")
    probe.write_text(
      "import importlib.util\n"
      "from pathlib import Path\n"
      f"spec = importlib.util.spec_from_file_location('retro_store', {str(fake_script)!r})\n"
      "module = importlib.util.module_from_spec(spec)\n"
      "spec.loader.exec_module(module)\n"
      "expected = str(Path(module.__file__).resolve().parents[2] / "
      "'reports/local-analysis/retro-accumulation')\n"
      "assert module.DEFAULT_STORE == expected, module.DEFAULT_STORE\n"
      "assert Path(module.DEFAULT_STORE).is_absolute()\n",
      encoding="utf-8",
    )
    result = subprocess.run(
      [sys.executable, "-I", probe], cwd=other, text=True, capture_output=True
    )
    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
    expected = str(fake_root / "reports/local-analysis/retro-accumulation")
    listed = subprocess.run(
      [sys.executable, "-I", fake_script, "list"], cwd=other, text=True, capture_output=True
    )
    payload = json.loads(listed.stdout or listed.stderr)
    if (Path(expected) / "records.jsonl").exists():
      self.assertEqual(listed.returncode, 0, listed.stderr)
      self.assertIn("issues", payload)
    else:
      self.assertEqual(payload["issues"], [])
    self.assertFalse((other / "reports").exists())

  def test_line_separator_stays_inside_its_line(self):
    path = self.lines("alpha beta")
    packet, body = self.packet()
    body["discoveries"][0]["source"] = {"path": str(path), "line": 1, "quote": "alpha beta"}
    body["events"][0]["anchors"] = [body["discoveries"][0]["source"]]
    body["events"][0]["review_sources"] = [{"path": str(path), "line": 1, "quote": "alpha beta"}]
    dump(packet, body)
    summary = self.cli("ingest", "--packet", packet, "--apply")
    self.assertEqual(summary["appended"], 4)
    human = self.new("human.jsonl")
    human.write_text(
      json.dumps(
        {
          "type": "user",
          "timestamp": WHEN,
          "uuid": "line-uuid",
          "message": {"role": "user", "content": "approve this"},
        }
      )
      + "\n",
      encoding="utf-8",
    )
    self.cli(
      "decide",
      "--issue",
      "issue-1",
      "--action",
      "approve",
      "--source",
      human,
      "--line",
      1,
      "--quote",
      "approve this",
      "--apply",
    )
    self.assertEqual(sum(row["type"] == "decision" for row in self.rows()), 1)

  def test_unknown_issue_decision_is_rejected(self):
    path, _body = self.packet()
    self.cli("ingest", "--packet", path, "--apply")
    human = self.human("approve missing")
    before = len(self.rows())
    error = self.cli(
      "decide",
      "--issue",
      "missing",
      "--action",
      "approve",
      "--source",
      human,
      "--line",
      1,
      "--quote",
      "approve missing",
      "--apply",
      code=2,
    )
    self.assertIn("unknown issue", error["error"])
    self.assertEqual(len(self.rows()), before)

  def test_named_list_keeps_next_condition_and_sources(self):
    path, _body = self.packet()
    self.cli("ingest", "--packet", path, "--apply")
    human = self.human("approve this issue")
    self.cli(
      "decide",
      "--issue",
      "issue-1",
      "--action",
      "approve",
      "--source",
      human,
      "--line",
      1,
      "--quote",
      "approve this issue",
      "--apply",
    )
    evidence = self.lines("progress evidence")
    self.cli(
      "progress",
      "--issue",
      "issue-1",
      "--state",
      "planned",
      "--note",
      "landed",
      "--next",
      "watch the next handoff",
      "--source",
      evidence,
      "--line",
      1,
      "--quote",
      "progress evidence",
      "--apply",
    )
    change = self.lines("observable condition source")
    self.cli(
      "change",
      "--issue",
      "issue-1",
      "--id",
      "fix-1",
      "--effective-at",
      WHEN,
      "--source",
      change,
      "--line",
      1,
      "--quote",
      "observable condition source",
      "--condition",
      "next handoff keeps the id",
      "--apply",
    )
    brief = self.cli("list")
    self.assertNotIn("records", brief["issues"][0])
    self.assertIn("source_sessions", brief["issues"][0])
    summary_list = self.cli("list", "--summary", "--decision", "approve", "--with-changes")
    self.assertEqual(len(summary_list["issues"]), 1)
    self.assertEqual(summary_list["counts"]["approved"], 1)
    self.assertEqual(summary_list["counts"]["with_changes"], 1)
    named = self.cli("list", "--issue", "issue-1")
    records = named["issues"][0]["records"]
    self.assertEqual(records["progress_entries"][0]["next"], "watch the next handoff")
    self.assertEqual(records["progress_entries"][0]["source"]["quote"], "progress evidence")
    self.assertEqual(records["change_entries"][0]["condition"], "next handoff keeps the id")
    self.assertEqual(records["decisions"][0]["source"]["quote"], "approve this issue")
    self.assertEqual(records["discoveries"][0]["scope"], "session-a")
    self.assertTrue(records["events"])

  def test_non_chance_observations_stay_insufficient(self):
    path, _body = self.packet()
    self.cli("ingest", "--packet", path, "--apply")
    human = self.human("approve this issue")
    self.cli(
      "decide",
      "--issue",
      "issue-1",
      "--action",
      "approve",
      "--source",
      human,
      "--line",
      1,
      "--quote",
      "approve this issue",
      "--apply",
    )
    change = self.lines("observable condition source")
    self.cli(
      "change",
      "--issue",
      "issue-1",
      "--id",
      "fix-1",
      "--effective-at",
      WHEN,
      "--source",
      change,
      "--line",
      1,
      "--quote",
      "observable condition source",
      "--condition",
      "next handoff keeps the id",
      "--apply",
    )
    note = self.lines("not a chance")
    self.cli(
      "observe",
      "--issue",
      "issue-1",
      "--id",
      "obs-na",
      "--change",
      "fix-1",
      "--outcome",
      "not_applicable",
      "--at",
      LATER,
      "--source",
      note,
      "--line",
      1,
      "--quote",
      "not a chance",
      "--apply",
    )
    stats = self.cli("list", "--issue", "issue-1")["issues"][0]["observations"]
    self.assertEqual(stats["evidence"], "insufficient_evidence")
    self.assertEqual(stats["correct"], 0)
    self.assertEqual(stats["recurrence"], 0)
    self.assertIsNone(stats["effective"])

  def test_missing_store_lists_empty(self):
    missing = self.new("missing-store")
    listed = self.cli("--store", missing, "list")
    self.assertEqual(listed["issues"], [])
    self.assertFalse(missing.exists())

  def test_same_event_adds_only_new_points_and_links(self):
    path, body = self.packet()
    self.cli("ingest", "--packet", path, "--apply")
    original = body["events"][0]["anchors"][0]
    first = self.pointer("added anchor and different quote")
    body["events"][0]["anchors"] = [original, first]
    dump(path, body)
    second = self.cli("ingest", "--packet", path, "--apply")
    self.assertEqual(second["appended"], 1)
    body["issues"].append({"id": "issue-2", "title": "Linked later", "related_to": []})
    body["events"][0]["issue_ids"] = ["issue-1", "issue-2"]
    later = self.pointer("third round anchor")
    body["events"][0]["anchors"] = [original, first, later]
    dump(path, body)
    third = self.cli("ingest", "--packet", path, "--apply")
    self.assertEqual(third["appended"], 3)
    self.assertEqual(sum(row["type"] == "event" for row in self.rows()), 1)
    evidence = [row for row in self.rows() if row["type"] == "event_evidence"]
    self.assertEqual(len(evidence), 2)
    self.assertTrue(all("anchors" not in row and "review_sources" not in row for row in evidence))
    replay = self.cli("ingest", "--packet", path, "--apply")
    self.assertEqual(replay["appended"], 0)
    listed = self.cli("list")
    self.assertEqual(listed["issues"][0]["events"], ["event:episode-1"])
    self.assertEqual(listed["issues"][1]["events"], ["event:episode-1"])
    linked = self.cli("list", "--issue", "issue-2")["issues"][0]["records"]["events"][0]
    self.assertEqual(linked["session"], "session-a")
    self.assertEqual(linked["event_at"], WHEN)
    self.assertEqual(linked["anchors"], [original])
    changed = dict(first)
    changed["quote"] = "different quote"
    body["events"][0]["anchors"] = [original, changed, later]
    dump(path, body)
    error = self.cli("ingest", "--packet", path, "--apply", code=2)
    self.assertIn("conflicting source quote", error["error"])
    self.assertEqual(len([row for row in self.rows() if row["type"] == "event_evidence"]), 2)

  def test_progress_replay_tolerates_missing_next(self):
    path, _body = self.packet()
    self.cli("ingest", "--packet", path, "--apply")
    human = self.human("approve this issue")
    self.cli(
      "decide",
      "--issue",
      "issue-1",
      "--action",
      "approve",
      "--source",
      human,
      "--line",
      1,
      "--quote",
      "approve this issue",
      "--apply",
    )
    evidence = self.lines("progress evidence")
    self.cli(
      "progress",
      "--issue",
      "issue-1",
      "--state",
      "planned",
      "--note",
      "landed",
      "--source",
      evidence,
      "--line",
      1,
      "--quote",
      "progress evidence",
      "--apply",
    )
    target = self.store / "records.jsonl"
    rows = [
      json.loads(line) for line in target.read_text(encoding="utf-8").split("\n") if line.strip()
    ]
    self.assertNotIn("next", rows[-1])
    again = self.cli(
      "progress",
      "--issue",
      "issue-1",
      "--state",
      "planned",
      "--note",
      "landed",
      "--next",
      "watch next",
      "--source",
      evidence,
      "--line",
      1,
      "--quote",
      "progress evidence",
      "--apply",
    )
    self.assertEqual(again["appended"], 1)
    self.assertEqual(again["id"], "progress:issue-1:2")
    self.assertEqual(
      self.cli("list", "--issue", "issue-1")["issues"][0]["progress"]["state"], "planned"
    )

  def test_append_repairs_missing_final_newline_as_text(self):
    path, _body = self.packet()
    self.cli("ingest", "--packet", path, "--apply")
    target = self.store / "records.jsonl"
    target.write_bytes(target.read_bytes().rstrip(b"\n"))
    other, body = self.packet()
    body["run"]["id"] = "run-2"
    body["issues"][0]["id"] = "issue-2"
    body["discoveries"][0]["id"] = "disc-2"
    body["discoveries"][0]["issue_id"] = "issue-2"
    body["events"][0]["id"] = "episode-2"
    body["events"][0]["issue_ids"] = ["issue-2"]
    dump(other, body)
    summary = self.cli("ingest", "--packet", other, "--apply")
    self.assertEqual(summary["appended"], 4)
    text = target.read_text(encoding="utf-8")
    self.assertTrue(text.endswith("\n"))
    self.assertEqual(len([line for line in text.split("\n") if line.strip()]), 8)

  def test_bare_cr_keeps_source_line_numbers(self):
    source = self.new("bare-cr.txt")
    source.write_bytes(b"first line\rsecond line\n")
    path, body = self.packet()
    body["discoveries"][0]["source"] = {
      "path": str(source),
      "line": 1,
      "quote": "first line\rsecond line",
    }
    body["discoveries"][0]["review_sources"] = []
    body["events"][0]["anchors"] = [
      {"path": str(source), "line": 1, "quote": "first line\rsecond line"}
    ]
    body["events"][0]["review_sources"] = [{"path": str(source), "line": 1, "quote": "second line"}]
    dump(path, body)
    summary = self.cli("ingest", "--packet", path, "--apply")
    self.assertEqual(summary["appended"], 4)
    body["run"]["id"] = "run-cr"
    body["discoveries"][0]["id"] = "disc-cr"
    body["events"][0]["id"] = "episode-cr"
    body["events"][0]["anchors"] = [{"path": str(source), "line": 2, "quote": "second line"}]
    body["events"][0]["review_sources"] = [{"path": str(source), "line": 2, "quote": "second line"}]
    other = self.new("bare-cr-packet.json")
    dump(other, body)
    error = self.cli("ingest", "--packet", other, "--apply", code=2)
    self.assertIn("quote", error["error"])

  def test_confirmed_event_without_anchors_is_rejected(self):
    path, body = self.packet()
    body["events"][0]["anchors"] = []
    dump(path, body)
    error = self.cli("ingest", "--packet", path, "--apply", code=2)
    self.assertIn("anchors", error["error"])
    self.assertFalse((self.store / "records.jsonl").exists())

  def test_dry_run_summary_is_not_the_whole_store(self):
    path, _body = self.packet()
    summary = self.cli("ingest", "--packet", path)
    self.assertEqual(set(summary), {"ok", "command", "apply", "appended", "noop", "ids"})
    self.assertFalse((self.store / "records.jsonl").exists())


  # ---- ticket 04: ingest writes tracking observations -------------------------------------

  def ready(self, changes=("fix-1", "fix-2")):
    """Issue approved with changes effective at WHEN, set up only through the CLI."""
    path, _body = self.packet()
    self.cli("ingest", "--packet", path, "--apply")
    self.cli(
      "decide", "--issue", "issue-1", "--action", "approve", "--source", self.human("approve this issue"),
      "--line", 1, "--quote", "approve this issue", "--apply",
    )
    for name in changes:
      source = self.lines("condition for " + name)
      self.cli(
        "change", "--issue", "issue-1", "--id", name, "--effective-at", WHEN, "--source", source,
        "--line", 1, "--quote", "condition for " + name, "--condition", "next time it is kept", "--apply",
      )

  def event(
    self, key, change, at, loaded="loaded", basis="instructions_attachment", reason=None, line=3, load_time=None
  ):
    # Same shape as session-retro event-evidence output; the values are written by hand per case.
    return {
      "session": "session-a", "change_id": change, "event_key": key, "event_key_kind": "tool_call_id",
      "observation_key": key + "|" + change, "source_line": line, "event_time": at, "loaded": loaded,
      "basis": basis, "load_line": None, "load_time": load_time, "reason": reason,
    }

  def tracked(self, change, outcome, *pairs, issue="issue-1", contexts=(), **extra):
    """Each pair is an action and its event; each context is (event it supports, its own line, quote)."""
    return {
      "issue_id": issue, "change_id": change, "outcome": outcome,
      "evidence": [
        {"session": e["session"], "source_line": e["source_line"], "quote": quote, "role": "action",
         "event_time": e["event_time"]}
        for e, quote in pairs
      ] + [
        {"session": e["session"], "source_line": line, "quote": quote, "role": "context",
         "event_key": e["event_key"], "event_time": e["event_time"]}
        for e, line, quote in contexts
      ],
      "events": [e for e, _ in pairs],
      **extra,
    }

  def observation_packet(self, run_id, observations, dispositions):
    path, body = self.packet(run={"id": run_id, "source": "fixture", "status": "partial", "cutoff": LATER})
    body["issues"], body["discoveries"], body["events"] = [], [], []
    body["observation_proposals"] = observations
    body["tracking_dispositions"] = dispositions
    dump(path, body)
    return path, body

  def kept(self, key):
    return {"observation_key": key, "disposition": "kept"}

  def cases(self):
    """Every result the ticket names, as (observations, dispositions) plus the hand-written expectations."""
    at = "2026-10-20T03:00:00Z"
    a1 = self.event("toolu_A", "fix-1", at)
    a2 = self.event("toolu_A", "fix-2", at)
    b1 = self.event("toolu_B", "fix-1", "2026-10-20T03:10:00Z", line=4)
    b2 = self.event("toolu_B", "fix-1", "2026-10-20T03:10:00Z", line=6)
    c = self.event("toolu_C", "fix-1", "2026-10-20T03:20:00Z")
    d = self.event(
      "toolu_D", "fix-1", BEFORE, loaded="not_loaded", basis="event_before_effective",
      reason="event happened before the change took effect",
    )
    # The packet claims loaded, but the stored effective_at is later than the event: the store wins.
    d2 = self.event("toolu_D2", "fix-1", BEFORE)
    e = self.event(
      "toolu_E", "fix-1", "2026-10-20T03:30:00Z", loaded="not_loaded", basis="last_load_is_old_version",
      reason="the last load before the event does not contain the new text",
    )
    f = self.event(
      "toolu_F", "fix-1", "2026-10-20T03:40:00Z", loaded="unchecked", basis="unchecked",
      reason="no instructions attachment before the event",
    )
    g = self.event("toolu_G", "fix-1", "2026-10-20T03:50:00Z")
    observations = [
      self.tracked("fix-1", "recurrence", (a1, "grep again"), covered="no"),
      self.tracked("fix-2", "recurrence", (a2, "grep again"), covered="yes"),
      self.tracked("fix-1", "recurrence", (b1, "ls first"), (b2, "ls second")),
      self.tracked("fix-1", "opportunity_met", (c, "did it right")),
      self.tracked("fix-1", "recurrence", (d, "old event")),
      self.tracked("fix-1", "recurrence", (d2, "old event two")),
      self.tracked("fix-1", "recurrence", (e, "not loaded")),
      self.tracked("fix-1", "recurrence", (f, "cannot tell")),
      self.tracked("fix-1", "unreviewed", (g, "later judged unreviewed")),
    ]
    dispositions = [
      self.kept("toolu_A|fix-1"),
      self.kept("toolu_A|fix-2"),
      {
        "observation_key": "toolu_B|fix-1", "disposition": "merged", "merged_into": "toolu_B|fix-1",
        "merged_from": [{"unit": "u1", "issue_id": "issue-1"}, {"unit": "u2", "issue_id": "issue-1"}],
      },
      self.kept("toolu_C|fix-1"),
      self.kept("toolu_D|fix-1"),
      self.kept("toolu_D2|fix-1"),
      self.kept("toolu_E|fix-1"),
      self.kept("toolu_F|fix-1"),
      {
        "observation_key": "toolu_G|fix-1", "disposition": "reclassified", "to_outcome": "unreviewed",
        "reason": "the model only skimmed it",
      },
      {"observation_key": "toolu_H|fix-1", "disposition": "rejected", "reason": "the hook never ran here"},
    ]
    expected = {
      "toolu_A|fix-1": ("recurrence", "no"),
      "toolu_A|fix-2": ("recurrence", "yes"),
      "toolu_B|fix-1": ("recurrence", "unknown"),
      "toolu_C|fix-1": ("opportunity_met", None),
      "toolu_D|fix-1": ("invalid", None),
      "toolu_D2|fix-1": ("invalid", None),
      "toolu_E|fix-1": ("not_loaded", None),
      "toolu_F|fix-1": ("unchecked", None),
      "toolu_G|fix-1": ("unreviewed", None),
    }
    return observations, dispositions, expected

  def observation_rows(self):
    return {
      row["observation_id"]: row for row in self.rows() if row["type"] == "observation" and "event_time" in row
    }

  def test_ingest_writes_every_tracking_observation_with_its_result(self):
    self.ready()
    observations, dispositions, expected = self.cases()
    path, _body = self.observation_packet("run-obs", observations, dispositions)
    summary = self.cli("ingest", "--packet", path, "--apply")
    rows = self.observation_rows()
    self.assertEqual(set(rows), set(expected))
    for key, (result, covered) in expected.items():
      self.assertEqual(rows[key]["outcome"], result, key)
      self.assertEqual(rows[key].get("covered"), covered, key)
      self.assertEqual(rows[key]["issue_id"], "issue-1")
    # Event time comes from the event, never from the cutoff or the moment of writing.
    self.assertEqual(rows["toolu_A|fix-1"]["event_time"], "2026-10-20T03:00:00Z")
    self.assertEqual(rows["toolu_A|fix-1"]["evidence"], {"session": "session-a", "source_line": 3, "quote": "grep again"})
    self.assertEqual(rows["toolu_G|fix-1"]["reported_outcome"], "unreviewed")
    self.assertEqual(rows["toolu_G|fix-1"]["cross_disposition"]["reason"], "the model only skimmed it")
    # Invalid and not-loaded rows say why; the stored effective_at, not the packet claim, decides invalid.
    self.assertTrue(rows["toolu_D|fix-1"]["reason"].strip())
    self.assertTrue(rows["toolu_D2|fix-1"]["reason"].strip())
    self.assertEqual(rows["toolu_E|fix-1"]["reason"], "the last load before the event does not contain the new text")
    self.assertEqual(rows["toolu_F|fix-1"]["reason"], "no instructions attachment before the event")
    # One action, two changes: two observations.
    self.assertEqual(rows["toolu_A|fix-1"]["event_key"], rows["toolu_A|fix-2"]["event_key"])
    counts = summary["observations"]
    self.assertEqual({k: counts[k] for k in ("new", "replayed", "supplemented", "corrected")},
                     {"new": 9, "replayed": 0, "supplemented": 1, "corrected": 0})
    self.assertEqual(counts["rejected"], [{"observation_key": "toolu_H|fix-1", "reason": "the hook never ran here"}])
    self.assertFalse(any("toolu_H" in row["id"] for row in self.rows()))

  def test_only_loaded_recurrences_after_the_change_are_counted(self):
    self.ready()
    observations, dispositions, _expected = self.cases()
    path, _body = self.observation_packet("run-obs", observations, dispositions)
    self.cli("ingest", "--packet", path, "--apply")
    stats = self.cli("list", "--issue", "issue-1")["issues"][0]["observations"]
    # Recurrences: A1, A2, B. D, D2 (before the change), E (not loaded), F (unchecked) are not among them.
    self.assertEqual(stats["recurrence"], 3)
    self.assertEqual(stats["correct"], 1)
    self.assertEqual(stats["invalid"], 2)
    self.assertEqual(stats["not_loaded"], 1)
    self.assertEqual(stats["unchecked"], 1)
    self.assertEqual(stats["total"], 9)
    self.assertEqual(stats["recurrence_by_coverage"], {"yes": 1, "no": 1, "unknown": 1})
    self.assertEqual(stats["legacy"], 0)
    self.assertIsNone(stats["effective"])

  def test_replaying_the_same_packet_adds_nothing(self):
    self.ready()
    observations, dispositions, _expected = self.cases()
    path, _body = self.observation_packet("run-obs", observations, dispositions)
    first = self.cli("ingest", "--packet", path, "--apply")
    self.assertEqual(first["observations"]["new"], 9)
    before = (self.store / "records.jsonl").read_bytes()
    again = self.cli("ingest", "--packet", path, "--apply")
    self.assertEqual(again["appended"], 0)
    self.assertEqual(again["ids"], [])
    counts = again["observations"]
    self.assertEqual({k: counts[k] for k in ("new", "replayed", "supplemented", "corrected")},
                     {"new": 0, "replayed": 10, "supplemented": 0, "corrected": 0})
    self.assertEqual((self.store / "records.jsonl").read_bytes(), before)

  def test_new_evidence_for_a_known_observation_is_a_supplement(self):
    self.ready()
    observations, dispositions, _expected = self.cases()
    first, _ = self.observation_packet("run-obs", observations, dispositions)
    self.cli("ingest", "--packet", first, "--apply")
    base = self.observation_rows()["toolu_C|fix-1"]
    again = self.event("toolu_C", "fix-1", "2026-10-20T03:20:00Z", line=9)
    second, _ = self.observation_packet(
      "run-two", [self.tracked("fix-1", "opportunity_met", (again, "another look"))], [self.kept("toolu_C|fix-1")]
    )
    summary = self.cli("ingest", "--packet", second, "--apply")
    counts = summary["observations"]
    self.assertEqual({k: counts[k] for k in ("new", "replayed", "supplemented", "corrected")},
                     {"new": 0, "replayed": 0, "supplemented": 1, "corrected": 0})
    supplement = next(row for row in self.rows() if row["id"] in summary["ids"] and row["type"] == "observation_evidence")
    self.assertEqual(summary["appended"], 2)  # the new run row and the supplement
    self.assertEqual(supplement["type"], "observation_evidence")
    self.assertEqual(supplement["observation_id"], "toolu_C|fix-1")
    self.assertEqual(supplement["evidence"]["quote"], "another look")
    self.assertEqual(self.observation_rows()["toolu_C|fix-1"], base)
    # Positive control for the "replayed" bucket: the same second packet again is a plain replay.
    third = self.cli("ingest", "--packet", second, "--apply")
    self.assertEqual(third["observations"]["supplemented"], 0)
    self.assertEqual(third["observations"]["replayed"], 1)

  def test_an_automatic_unreviewed_destination_does_not_overturn_an_earlier_run(self):
    # Advisor review 2026-12-21 (Codex 12): cross-prep marks readings that disagree inside one run as automatic
    # unreviewed. That says this run could not judge; it is no evidence against what an earlier run settled.
    self.ready()
    observations, dispositions, _expected = self.cases()
    first, _ = self.observation_packet("run-obs", observations, dispositions)
    self.cli("ingest", "--packet", first, "--apply")
    original = self.observation_rows()["toolu_A|fix-1"]
    recurrences = self.cli("list", "--issue", "issue-1")["issues"][0]["observations"]["recurrence"]
    event = self.event("toolu_A", "fix-1", "2026-10-20T03:00:00Z")
    doubtful = [self.tracked("fix-1", "unreviewed", (event, "grep again"))]
    automatic = [{"observation_key": "toolu_A|fix-1", "disposition": "reclassified", "to_outcome": "unreviewed",
                  "automatic": True, "reason": "來源判讀衝突，程式不代判，留待核：u1 判 recurrence; u2 判 opportunity_met"}]
    path, _ = self.observation_packet("run-two", doubtful, automatic)
    summary = self.cli("ingest", "--packet", path, "--apply")
    self.assertEqual(summary["observations"]["corrected"], 0)
    self.assertFalse(any(row["type"] == "observation_correction" for row in self.rows()))
    self.assertEqual(self.observation_rows()["toolu_A|fix-1"], original)
    self.assertEqual(self.cli("list", "--issue", "issue-1")["issues"][0]["observations"]["recurrence"], recurrences)
    self.assertEqual(self.cli("ingest", "--packet", path, "--apply")["appended"], 0)

  def test_reclassification_is_an_appended_correction_with_a_reason(self):
    self.ready()
    observations, dispositions, _expected = self.cases()
    first, _ = self.observation_packet("run-obs", observations, dispositions)
    self.cli("ingest", "--packet", first, "--apply")
    original = self.observation_rows()["toolu_A|fix-1"]
    event = self.event("toolu_A", "fix-1", "2026-10-20T03:00:00Z")
    changed = [self.tracked("fix-1", "unreviewed", (event, "grep again"))]
    before = (self.store / "records.jsonl").read_bytes()
    # Without a reclassification reason the changed result is refused and nothing is written.
    silent, _ = self.observation_packet("run-two", changed, [self.kept("toolu_A|fix-1")])
    error = self.cli("ingest", "--packet", silent, "--apply", code=2)
    self.assertIn("reason", error["error"])
    self.assertEqual((self.store / "records.jsonl").read_bytes(), before)
    reasoned = [{
      "observation_key": "toolu_A|fix-1", "disposition": "reclassified", "to_outcome": "unreviewed",
      "reason": "the quote only shows a listing",
    }]
    path, _ = self.observation_packet("run-two", changed, reasoned)
    summary = self.cli("ingest", "--packet", path, "--apply")
    counts = summary["observations"]
    self.assertEqual({k: counts[k] for k in ("new", "replayed", "supplemented", "corrected")},
                     {"new": 0, "replayed": 0, "supplemented": 0, "corrected": 1})
    correction = next(row for row in self.rows() if row["id"] in summary["ids"] and row["type"] == "observation_correction")
    self.assertEqual(correction["type"], "observation_correction")
    self.assertEqual(correction["supersedes"], original["id"])
    self.assertEqual(correction["observation_id"], "toolu_A|fix-1")
    self.assertEqual(correction["outcome"], "unreviewed")
    self.assertEqual(correction["correction_reason"], "the quote only shows a listing")
    # The superseded observation keeps its content; only the latest state changes.
    self.assertEqual(self.observation_rows()["toolu_A|fix-1"], original)
    stats = self.cli("list", "--issue", "issue-1")["issues"][0]["observations"]
    self.assertEqual(stats["recurrence"], 2)
    self.assertEqual(stats["total"], 9)
    again = self.cli("ingest", "--packet", path, "--apply")
    self.assertEqual(again["appended"], 0)
    # Replaying the older run after the correction does not undo it.
    old = self.cli("ingest", "--packet", first, "--apply")
    self.assertEqual(old["observations"]["corrected"], 0)
    self.assertEqual(old["appended"], 0)

  def test_p3_latest_state_matches_cross_output_and_nothing_vanishes(self):
    self.ready()
    observations, dispositions, expected = self.cases()
    first, _ = self.observation_packet("run-obs", observations, dispositions)
    self.cli("ingest", "--packet", first, "--apply")
    event = self.event("toolu_A", "fix-1", "2026-10-20T03:00:00Z")
    second_dispositions = [
      {"observation_key": "toolu_A|fix-1", "disposition": "reclassified", "to_outcome": "unreviewed",
       "reason": "the quote only shows a listing"},
      self.kept("toolu_C|fix-1"),
    ]
    c_again = self.event("toolu_C", "fix-1", "2026-10-20T03:20:00Z")
    second, _ = self.observation_packet(
      "run-two",
      [self.tracked("fix-1", "unreviewed", (event, "grep again")),
       self.tracked("fix-1", "opportunity_met", (c_again, "did it right"))],
      second_dispositions,
    )
    self.cli("ingest", "--packet", second, "--apply")
    # Expected latest state: first run's results, overridden by the second run's cross output.
    final = dict(expected)
    final["toolu_A|fix-1"] = ("unreviewed", None)
    latest = {
      row["observation_id"]: row
      for row in self.cli("list", "--issue", "issue-1")["issues"][0]["records"]["observation_latest"]
    }
    self.assertEqual(set(latest), set(final))
    for key, (result, covered) in final.items():
      self.assertEqual(latest[key]["outcome"], result, key)
    survivors = {
      d["observation_key"] for d in dispositions + second_dispositions if d["disposition"] != "rejected"
    }
    self.assertEqual(set(latest), survivors)
    rejected = {d["observation_key"] for d in dispositions if d["disposition"] == "rejected"}
    self.assertTrue(rejected)
    self.assertFalse(rejected & set(latest))

  def test_legacy_observations_are_listed_apart_and_never_counted(self):
    self.ready()
    # An old observe row: it has a write-time `at` but no event time.
    legacy = {
      "id": "observation:old-1", "type": "observation", "issue_id": "issue-1", "observation_id": "old-1",
      "change_id": "fix-1", "outcome": "recurrence", "at": LATER, "source": self.pointer("old recurrence"),
    }
    with open(self.store / "records.jsonl", "a", encoding="utf-8") as stream:
      stream.write(json.dumps(legacy) + "\n")
    stats = self.cli("list", "--issue", "issue-1")["issues"][0]["observations"]
    self.assertEqual(stats["legacy"], 1)
    self.assertEqual(stats["recurrence"], 0)
    self.assertEqual(stats["total"], 0)
    self.assertEqual(stats["evidence"], "insufficient_evidence")
    summary = self.cli("list", "--summary")
    self.assertEqual(summary["counts"]["legacy_observations"], 1)
    # Positive control: a manual observe with an event time is counted by the same projection.
    manual = self.lines("manual recurrence")
    self.cli(
      "observe", "--issue", "issue-1", "--id", "manual-1", "--change", "fix-1", "--outcome", "recurrence",
      "--at", LATER, "--source", manual, "--line", 1, "--quote", "manual recurrence", "--apply",
    )
    stats = self.cli("list", "--issue", "issue-1")["issues"][0]["observations"]
    self.assertEqual(stats["recurrence"], 1)
    self.assertEqual(stats["legacy"], 1)
    row = next(row for row in self.rows() if row["id"] == "observation:manual-1")
    self.assertEqual(row["event_time"], LATER)
    self.assertEqual(self.cli("list", "--summary")["counts"]["legacy_observations"], 1)

  def test_malformed_observation_section_rejects_the_whole_batch(self):
    self.ready()
    observations, dispositions, _expected = self.cases()
    good = observations[:1]
    before = (self.store / "records.jsonl").read_bytes()

    def drop(name):
      def mutate(item):
        del item[name]
      return mutate

    def shorten(item):
      item["events"] = []

    def retype(item):
      item["outcome"] = 7

    def blank_quote(item):
      item["evidence"][0]["quote"] = ""

    def wrong_key(item):
      item["events"][0]["observation_key"] = "toolu_other|fix-1"

    def bad_coverage(item):
      item["covered"] = "maybe"

    broken = {
      "no events": drop("events"),
      "events do not match evidence": shorten,
      "outcome type": retype,
      "empty quote": blank_quote,
      "key does not match": wrong_key,
      "coverage value": bad_coverage,
    }
    for label, mutate in broken.items():
      second = json.loads(json.dumps(observations[1]))
      mutate(second)
      path, _ = self.observation_packet("run-bad", good + [second], [self.kept("toolu_A|fix-1")])
      error = self.cli("ingest", "--packet", path, "--apply", code=2)
      self.assertIn("observation_proposals[1]", error["error"], label)
      self.assertEqual((self.store / "records.jsonl").read_bytes(), before, label)
    # Positive control: the same two observations without the corruption go in.
    path, _ = self.observation_packet(
      "run-ok", observations[:2], [self.kept("toolu_A|fix-1"), self.kept("toolu_A|fix-2")]
    )
    self.assertEqual(self.cli("ingest", "--packet", path, "--apply")["observations"]["new"], 2)

  # ---- evidence roles (ticket 10 finding F6) ------------------------------------------------

  def too_large(self):
    """Deidentified 11-04 shape: two blown-up searches, each followed by a stop, a narrower retry and a read."""
    s1 = self.event("toolu_S1", "fix-1", "2026-10-20T03:00:00Z", line=2)
    s2 = self.event("toolu_S2", "fix-1", "2026-10-20T03:10:00Z", line=5)
    item = self.tracked(
      "fix-1", "recurrence", (s1, "first blow-up"), (s2, "second blow-up"),
      contexts=[(s1, 3, "TaskStop"), (s1, 4, "narrower search"), (s2, 6, "read the saved output"), (s2, 7, "TaskStop again")],
    )
    # Interleave the way the report writes it: action, its contexts, next action, its contexts.
    ev = item["evidence"]
    item["evidence"] = [ev[0], ev[2], ev[3], ev[1], ev[4], ev[5]]
    return item, [self.kept("toolu_S1|fix-1"), self.kept("toolu_S2|fix-1")]

  def test_only_action_evidence_makes_observations_and_every_context_becomes_a_supplement(self):
    self.ready()
    item, dispositions = self.too_large()
    path, _ = self.observation_packet("run-big", [item], dispositions)
    summary = self.cli("ingest", "--packet", path, "--apply")
    # Six evidence entries, two actions: two observations; the four contexts are supplements of their own event.
    self.assertEqual(set(self.observation_rows()), {"toolu_S1|fix-1", "toolu_S2|fix-1"})
    supplements = sorted(
      (row["observation_id"], row["evidence"]["source_line"], row["evidence"]["quote"], row["evidence"]["role"])
      for row in self.rows() if row["type"] == "observation_evidence"
    )
    self.assertEqual(supplements, [
      ("toolu_S1|fix-1", 3, "TaskStop", "context"), ("toolu_S1|fix-1", 4, "narrower search", "context"),
      ("toolu_S2|fix-1", 6, "read the saved output", "context"), ("toolu_S2|fix-1", 7, "TaskStop again", "context"),
    ])
    counts = summary["observations"]
    self.assertEqual({k: counts[k] for k in ("new", "replayed", "supplemented", "corrected")},
                     {"new": 2, "replayed": 0, "supplemented": 4, "corrected": 0})
    stats = self.cli("list", "--issue", "issue-1")["issues"][0]["observations"]
    self.assertEqual((stats["recurrence"], stats["total"], stats["legacy"]), (2, 2, 0))
    # A context never replaces the action as the observation's own evidence.
    self.assertEqual(self.observation_rows()["toolu_S1|fix-1"]["evidence"],
                     {"session": "session-a", "source_line": 2, "quote": "first blow-up"})
    before = (self.store / "records.jsonl").read_bytes()
    again = self.cli("ingest", "--packet", path, "--apply")
    self.assertEqual(again["appended"], 0)
    self.assertEqual({k: again["observations"][k] for k in ("new", "replayed", "supplemented")},
                     {"new": 0, "replayed": 6, "supplemented": 0})
    self.assertEqual((self.store / "records.jsonl").read_bytes(), before)

  def test_malformed_roles_reject_the_whole_batch(self):
    self.ready()
    observations, _dispositions, _expected = self.cases()
    good = observations[:1]
    before = (self.store / "records.jsonl").read_bytes()

    def drop_event_key(item):
      del item["evidence"][1]["event_key"]

    def foreign_event_key(item):
      item["evidence"][1]["event_key"] = "toolu_Z"

    def one_entry_without_role(item):
      del item["evidence"][1]["role"]

    def unknown_role(item):
      item["evidence"][1]["role"] = "bystander"

    def only_context(item):
      item["evidence"] = [item["evidence"][1]]
      item["events"] = []

    def one_event_too_many(item):
      item["events"].append(item["events"][0])

    base, dispositions = self.too_large()
    broken = {
      "context without event_key": (drop_event_key, "evidence[1]"),
      "context points at another observation's event": (foreign_event_key, "evidence[1]"),
      "some entries have a role and some do not": (one_entry_without_role, "evidence[1].role"),
      "role value": (unknown_role, "evidence[1].role"),
      "recurrence with no action": (only_context, "at least one action"),
      "events do not match the actions": (one_event_too_many, "action evidence one to one"),
    }
    for label, (mutate, reason) in broken.items():
      second = json.loads(json.dumps(base))
      mutate(second)
      path, _ = self.observation_packet("run-bad", good + [second], [self.kept("toolu_A|fix-1")] + dispositions)
      error = self.cli("ingest", "--packet", path, "--apply", code=2)
      self.assertIn("observation_proposals[1]", error["error"], label)
      self.assertIn(reason, error["error"], label)
      self.assertEqual((self.store / "records.jsonl").read_bytes(), before, label)
    # Positive control: the same two observations without the corruption go in, contexts included.
    path, _ = self.observation_packet("run-ok", good + [base], [self.kept("toolu_A|fix-1")] + dispositions)
    counts = self.cli("ingest", "--packet", path, "--apply")["observations"]
    self.assertEqual((counts["new"], counts["supplemented"]), (3, 4))

  def test_evidence_without_roles_is_written_as_legacy_and_never_counted(self):
    self.ready()
    at = "2026-10-20T03:00:00Z"
    roled = self.tracked("fix-1", "recurrence", (self.event("toolu_N", "fix-1", at), "new format"))
    old_events = self.tracked("fix-1", "recurrence", (self.event("toolu_O", "fix-1", at), "old with events"))
    old_events["evidence"].append({"session": "session-a", "source_line": 8, "quote": "second old line"})
    old_bare = {"issue_id": "issue-1", "change_id": "fix-1", "outcome": "opportunity_met", "covered": "yes",
                "evidence": [{"session": "session-b", "source_line": 4, "quote": "pre-event report"}]}
    for item in (old_events, old_bare):
      for point in item["evidence"]:
        point.pop("role", None)
        point.pop("event_time", None)
    old_events["events"] = old_events["events"] * 2  # an old validator wrote one event per evidence entry
    # The cross destinations of the old report name event keys; none of them may reject the batch.
    dispositions = [self.kept("toolu_N|fix-1"), self.kept("toolu_O|fix-1")]
    path, _ = self.observation_packet("run-legacy", [roled, old_events, old_bare], dispositions)
    summary = self.cli("ingest", "--packet", path, "--apply")
    counts = summary["observations"]
    self.assertEqual({k: counts[k] for k in ("new", "replayed", "supplemented", "corrected")},
                     {"new": 1, "replayed": 0, "supplemented": 0, "corrected": 0})
    self.assertEqual(counts["legacy"], {"new": 2, "replayed": 0, "supplemented": 1})
    legacy = [row for row in self.rows() if row["type"] == "observation" and "event_time" not in row]
    self.assertEqual(len(legacy), 2)
    self.assertTrue(all(row["observation_id"].startswith("legacy:") for row in legacy))
    self.assertEqual(sorted((row["outcome"], row["evidence"]["quote"]) for row in legacy),
                     [("opportunity_met", "pre-event report"), ("recurrence", "old with events")])
    # They are listed apart and neither counted nor judged; the roled twin is counted by the same projection.
    stats = self.cli("list", "--issue", "issue-1")["issues"][0]["observations"]
    self.assertEqual((stats["recurrence"], stats["correct"], stats["total"], stats["legacy"]), (1, 0, 1, 2))
    self.assertEqual(self.cli("list", "--summary")["counts"]["legacy_observations"], 2)
    self.assertEqual(self.observation_rows()["toolu_N|fix-1"]["event_time"], at)
    before = (self.store / "records.jsonl").read_bytes()
    again = self.cli("ingest", "--packet", path, "--apply")
    self.assertEqual(again["appended"], 0)
    self.assertEqual(again["observations"]["legacy"], {"new": 0, "replayed": 3, "supplemented": 0})
    self.assertEqual((self.store / "records.jsonl").read_bytes(), before)

  def test_observation_for_an_unknown_change_or_wrong_issue_is_refused(self):
    self.ready(changes=("fix-1",))
    observations, _dispositions, _expected = self.cases()
    before = (self.store / "records.jsonl").read_bytes()
    path, _ = self.observation_packet("run-x", [observations[1]], [self.kept("toolu_A|fix-2")])
    error = self.cli("ingest", "--packet", path, "--apply", code=2)
    self.assertIn("change", error["error"])
    self.assertEqual((self.store / "records.jsonl").read_bytes(), before)
    path, _ = self.observation_packet("run-y", [observations[0]], [self.kept("toolu_A|fix-1")])
    self.assertEqual(self.cli("ingest", "--packet", path, "--apply")["observations"]["new"], 1)

  def test_observation_on_a_change_that_belongs_to_another_issue_is_refused(self):
    self.ready(changes=("fix-1",))
    # A second real issue with its own change; fix-1 stays on issue-1.
    path, body = self.packet()
    body["issues"] = [{**body["issues"][0], "id": "issue-2", "title": "Second issue"}]
    body["discoveries"], body["events"] = [], []
    body["run"] = {**body["run"], "id": "run-issue-2"}
    dump(path, body)
    self.cli("ingest", "--packet", path, "--apply")
    observations, _dispositions, _expected = self.cases()
    before = (self.store / "records.jsonl").read_bytes()
    # A different event key, so the ownership check is the only thing that can refuse this batch.
    wrong = self.tracked("fix-1", "recurrence", (self.event("toolu_W", "fix-1", "2026-10-20T03:05:00Z"), "grep elsewhere"),
                         issue="issue-2", covered="no")
    right = observations[0]
    path, _ = self.observation_packet("run-mixed", [right, wrong], [self.kept("toolu_A|fix-1"), self.kept("toolu_W|fix-1")])
    error = self.cli("ingest", "--packet", path, "--apply", code=2)
    self.assertIn("not on this issue", error["error"])
    self.assertEqual((self.store / "records.jsonl").read_bytes(), before)
    # Positive control: the correctly attributed observation alone is written.
    path, _ = self.observation_packet("run-right", [right], [self.kept("toolu_A|fix-1")])
    self.assertEqual(self.cli("ingest", "--packet", path, "--apply")["observations"]["new"], 1)

  def test_every_cross_destination_must_land_somewhere(self):
    self.ready()
    observations, dispositions, _expected = self.cases()
    before = (self.store / "records.jsonl").read_bytes()
    # A kept destination whose observation is missing would vanish silently.
    path, _ = self.observation_packet("run-v", observations[:1], [self.kept("toolu_A|fix-1"), self.kept("toolu_Z|fix-1")])
    self.assertIn("toolu_Z|fix-1", self.cli("ingest", "--packet", path, "--apply", code=2)["error"])
    # A rejected destination without a reason, or one that is still cited, is refused.
    path, _ = self.observation_packet(
      "run-w", observations[:1], [self.kept("toolu_A|fix-1"), {"observation_key": "toolu_Y|fix-1", "disposition": "rejected"}]
    )
    self.assertIn("reason", self.cli("ingest", "--packet", path, "--apply", code=2)["error"])
    path, _ = self.observation_packet(
      "run-u", observations[:1], [{"observation_key": "toolu_A|fix-1", "disposition": "rejected", "reason": "no"}]
    )
    self.assertIn("toolu_A|fix-1", self.cli("ingest", "--packet", path, "--apply", code=2)["error"])
    self.assertEqual((self.store / "records.jsonl").read_bytes(), before)
    # Positive control: the consistent version of the same packet is accepted.
    path, _ = self.observation_packet("run-t", observations[:1], [self.kept("toolu_A|fix-1")])
    self.assertEqual(self.cli("ingest", "--packet", path, "--apply")["observations"]["new"], 1)

  # ---- real-data fixes (ticket 10 findings F4, F5) -----------------------------------------

  def test_unreviewed_observation_without_evidence_is_listed_not_written_and_does_not_reject_the_batch(self):
    self.ready()
    keyed = self.tracked("fix-1", "recurrence", (self.event("toolu_A", "fix-1", "2026-10-20T03:00:00Z"), "grep again"))
    bare = {"issue_id": "issue-1", "change_id": "fix-1", "outcome": "unreviewed"}
    no_change = {"issue_id": "issue-1", "change_id": None, "outcome": "unreviewed", "evidence": [], "events": []}
    path, _ = self.observation_packet("run-unkeyed", [keyed, bare, no_change], [self.kept("toolu_A|fix-1")])
    summary = self.cli("ingest", "--packet", path, "--apply")
    counts = summary["observations"]
    self.assertEqual({k: counts[k] for k in ("new", "replayed", "supplemented", "corrected")},
                     {"new": 1, "replayed": 0, "supplemented": 0, "corrected": 0})
    self.assertEqual([(u["issue_id"], u["change_id"]) for u in counts["unkeyed"]],
                     [("issue-1", "fix-1"), ("issue-1", None)])
    self.assertTrue(all(isinstance(u["reason"], str) and u["reason"].strip() for u in counts["unkeyed"]))
    self.assertEqual(sorted(self.observation_rows()), ["toolu_A|fix-1"])
    # Replaying lists them again and writes nothing.
    again = self.cli("ingest", "--packet", path, "--apply")
    self.assertEqual(again["appended"], 0)
    self.assertEqual(len(again["observations"]["unkeyed"]), 2)

  def test_only_unreviewed_without_evidence_is_exempt_every_other_gap_still_rejects(self):
    self.ready()
    event = self.event("toolu_A", "fix-1", "2026-10-20T03:00:00Z")
    good = self.tracked("fix-1", "recurrence", (event, "grep again"))
    before = (self.store / "records.jsonl").read_bytes()
    broken = {
      "recurrence without evidence": {"issue_id": "issue-1", "change_id": "fix-1", "outcome": "recurrence"},
      "unreviewed with evidence but no events": {**self.tracked("fix-1", "unreviewed", (event, "x")), "events": []},
      "unreviewed with evidence and no change": {**self.tracked("fix-1", "unreviewed", (event, "x")), "change_id": None},
      "unreviewed with a wrong outcome type": {"issue_id": "issue-1", "change_id": "fix-1", "outcome": 7},
      "unreviewed without an issue": {"change_id": "fix-1", "outcome": "unreviewed"},
    }
    for label, item in broken.items():
      path, _ = self.observation_packet("run-bad", [good, item], [self.kept("toolu_A|fix-1")])
      error = self.cli("ingest", "--packet", path, "--apply", code=2)
      self.assertIn("observation_proposals[1]", error["error"], label)
      self.assertEqual((self.store / "records.jsonl").read_bytes(), before, label)
    # Positive control: the exempt shape alone goes in.
    path, _ = self.observation_packet("run-ok", [good, {"issue_id": "issue-1", "change_id": "fix-1", "outcome": "unreviewed"}],
                                      [self.kept("toolu_A|fix-1")])
    self.assertEqual(len(self.cli("ingest", "--packet", path, "--apply")["observations"]["unkeyed"]), 1)

  def test_same_event_with_a_different_quote_on_the_same_line_is_a_supplement_not_a_conflict(self):
    self.ready()
    at = "2026-10-20T03:00:00Z"
    event = self.event("toolu_A", "fix-1", at, line=3)
    first = self.tracked("fix-1", "recurrence", (event, "first quote"))
    second = self.tracked("fix-1", "recurrence", (event, "second quote"))
    path, _ = self.observation_packet("run-quotes", [first, second], [self.kept("toolu_A|fix-1")])
    counts = self.cli("ingest", "--packet", path, "--apply")["observations"]
    self.assertEqual({k: counts[k] for k in ("new", "replayed", "supplemented", "corrected")},
                     {"new": 1, "replayed": 0, "supplemented": 1, "corrected": 0})
    extra = [row for row in self.rows() if row["type"] == "observation_evidence"]
    self.assertEqual([(row["observation_id"], row["evidence"]["source_line"], row["evidence"]["quote"]) for row in extra],
                     [("toolu_A|fix-1", 3, "second quote")])
    self.assertEqual(self.observation_rows()["toolu_A|fix-1"]["evidence"]["quote"], "first quote")
    # Replay adds nothing; a later run citing the same line with a third quote is one more supplement.
    replay = self.cli("ingest", "--packet", path, "--apply")
    self.assertEqual((replay["appended"], replay["observations"]["replayed"], replay["observations"]["supplemented"]), (0, 2, 0))
    third = self.tracked("fix-1", "recurrence", (event, "third quote"))
    later, _ = self.observation_packet("run-quotes-two", [third], [self.kept("toolu_A|fix-1")])
    counts = self.cli("ingest", "--packet", later, "--apply")["observations"]
    self.assertEqual((counts["supplemented"], counts["replayed"], counts["new"]), (1, 0, 0))
    self.assertEqual(len([row for row in self.rows() if row["type"] == "observation_evidence"]), 2)
    again = self.cli("ingest", "--packet", later, "--apply")
    self.assertEqual((again["appended"], again["observations"]["replayed"]), (0, 1))

  def test_a_different_outcome_for_the_same_event_in_one_run_is_still_a_conflict(self):
    self.ready()
    event = self.event("toolu_A", "fix-1", "2026-10-20T03:00:00Z")
    first = self.tracked("fix-1", "recurrence", (event, "grep again"))
    second = self.tracked("fix-1", "opportunity_met", (event, "other quote"))
    path, _ = self.observation_packet("run-clash", [first, second], [self.kept("toolu_A|fix-1")])
    before = (self.store / "records.jsonl").read_bytes()
    error = self.cli("ingest", "--packet", path, "--apply", code=2)
    self.assertIn("conflicting observation in one run", error["error"])
    self.assertEqual((self.store / "records.jsonl").read_bytes(), before)

  def test_dry_run_reports_observation_buckets_without_writing(self):
    self.ready()
    observations, dispositions, _expected = self.cases()
    path, _ = self.observation_packet("run-obs", observations, dispositions)
    before = (self.store / "records.jsonl").read_bytes()
    summary = self.cli("ingest", "--packet", path)
    self.assertFalse(summary["apply"])
    self.assertEqual(summary["observations"]["new"], 9)
    self.assertEqual((self.store / "records.jsonl").read_bytes(), before)

  def test_replaying_a_supplement_only_run_after_a_correction_keeps_the_correction(self):
    self.ready()
    observations, dispositions, _expected = self.cases()
    first, _ = self.observation_packet("run-obs", observations, dispositions)
    self.cli("ingest", "--packet", first, "--apply")
    more = self.event("toolu_C", "fix-1", "2026-10-20T03:20:00Z", line=9)
    supplement, _ = self.observation_packet(
      "run-two", [self.tracked("fix-1", "opportunity_met", (more, "another look"))], [self.kept("toolu_C|fix-1")]
    )
    self.cli("ingest", "--packet", supplement, "--apply")
    c = self.event("toolu_C", "fix-1", "2026-10-20T03:20:00Z")
    reasoned = [{"observation_key": "toolu_C|fix-1", "disposition": "reclassified", "to_outcome": "unreviewed",
                 "reason": "on a second read it was not a chance"}]
    third, _ = self.observation_packet("run-three", [self.tracked("fix-1", "unreviewed", (c, "did it right"))], reasoned)
    self.assertEqual(self.cli("ingest", "--packet", third, "--apply")["observations"]["corrected"], 1)
    before = (self.store / "records.jsonl").read_bytes()
    again = self.cli("ingest", "--packet", supplement, "--apply")
    self.assertEqual(again["appended"], 0)
    self.assertEqual(again["observations"]["corrected"], 0)
    self.assertEqual(again["observations"]["replayed"], 1)
    self.assertEqual((self.store / "records.jsonl").read_bytes(), before)
    latest = {
      row["observation_id"]: row
      for row in self.cli("list", "--issue", "issue-1")["issues"][0]["records"]["observation_latest"]
    }
    self.assertEqual(latest["toolu_C|fix-1"]["outcome"], "unreviewed")

  def test_replaying_a_run_that_restated_the_result_after_a_later_correction_keeps_the_correction(self):
    self.ready()
    a = self.event("toolu_A", "fix-1", "2026-10-20T03:00:00Z")
    key = "toolu_A|fix-1"
    first, _ = self.observation_packet(
      "run-a", [self.tracked("fix-1", "recurrence", (a, "grep again"), covered="no")], [self.kept(key)]
    )
    self.cli("ingest", "--packet", first, "--apply")
    # Run B states the same result on the same evidence, so it writes no observation row of its own.
    restated = [{"observation_key": key, "disposition": "reclassified", "to_outcome": "recurrence",
                 "reason": "re-read, still a recurrence"}]
    second, _ = self.observation_packet(
      "run-b", [self.tracked("fix-1", "recurrence", (a, "grep again"), covered="no")], restated
    )
    self.cli("ingest", "--packet", second, "--apply")
    changed = [{"observation_key": key, "disposition": "reclassified", "to_outcome": "unreviewed",
                "reason": "on a third read it was not a chance"}]
    third, _ = self.observation_packet(
      "run-c", [self.tracked("fix-1", "unreviewed", (a, "grep again"))], changed
    )
    self.assertEqual(self.cli("ingest", "--packet", third, "--apply")["observations"]["corrected"], 1)
    before = (self.store / "records.jsonl").read_bytes()
    again = self.cli("ingest", "--packet", second, "--apply")
    self.assertEqual(again["observations"]["corrected"], 0)
    self.assertEqual(again["appended"], 0)
    self.assertEqual((self.store / "records.jsonl").read_bytes(), before)
    latest = {
      row["observation_id"]: row
      for row in self.cli("list", "--issue", "issue-1")["issues"][0]["records"]["observation_latest"]
    }
    self.assertEqual((latest[key]["outcome"], latest[key]["run_id"]), ("unreviewed", "run-c"))
    # Positive control: a run that was never ingested still changes the result when it carries a reason.
    fourth, _ = self.observation_packet(
      "run-d", [self.tracked("fix-1", "recurrence", (a, "grep again"), covered="no")],
      [{"observation_key": key, "disposition": "reclassified", "to_outcome": "recurrence",
        "reason": "after all it is a recurrence"}],
    )
    self.assertEqual(self.cli("ingest", "--packet", fourth, "--apply")["observations"]["corrected"], 1)

  def test_session_loaded_before_the_change_is_invalid_not_a_missed_load(self):
    self.ready()
    after = "2026-10-20T03:00:00Z"
    stale = "the last load before the event does not contain the new text"
    window = "load time is not within effective time <= load time <= event time"
    cases = {
      # The session's last load predates the change: the change did not exist when it started.
      "toolu_S1": self.event("toolu_S1", "fix-1", after, "not_loaded", "last_load_is_old_version", stale, load_time=BEFORE),
      "toolu_S2": self.event("toolu_S2", "fix-1", after, "not_loaded", "load_time_outside_effective_window", window, load_time=BEFORE),
      # The change was already in force at the last load, yet the old text was still what got loaded.
      "toolu_S3": self.event("toolu_S3", "fix-1", after, "not_loaded", "last_load_is_old_version", stale, load_time="2026-10-20T02:30:00Z"),
      "toolu_S4": self.event("toolu_S4", "fix-1", after, "not_loaded", "never_loaded", "skill was never invoked before the event"),
      # The basis alone does not decide: the same basis with a load at or after the change is a missed load.
      "toolu_S5": self.event("toolu_S5", "fix-1", after, "not_loaded", "load_time_outside_effective_window", window, load_time="2026-10-20T04:00:00Z"),
      # Positive control: a load after the change that has the new text is a real recurrence.
      "toolu_S6": self.event("toolu_S6", "fix-1", after, "loaded", "instructions_attachment", None, load_time="2026-10-20T02:30:00Z"),
    }
    observations = [self.tracked("fix-1", "recurrence", (e, "again")) for e in cases.values()]
    path, _ = self.observation_packet("run-session", observations, [self.kept(e["observation_key"]) for e in cases.values()])
    self.cli("ingest", "--packet", path, "--apply")
    rows = self.observation_rows()
    expected = {
      "toolu_S1|fix-1": "invalid", "toolu_S2|fix-1": "invalid", "toolu_S3|fix-1": "not_loaded",
      "toolu_S4|fix-1": "not_loaded", "toolu_S5|fix-1": "not_loaded", "toolu_S6|fix-1": "recurrence",
    }
    self.assertEqual({key: rows[key]["outcome"] for key in expected}, expected)
    for key in ("toolu_S1|fix-1", "toolu_S2|fix-1"):
      self.assertIn("session 載入的版本早於生效時間", rows[key]["reason"])
    for key in ("toolu_S3|fix-1", "toolu_S4|fix-1", "toolu_S5|fix-1"):
      self.assertNotIn("session 載入的版本早於生效時間", rows[key]["reason"])
    stats = self.cli("list", "--issue", "issue-1")["issues"][0]["observations"]
    self.assertEqual((stats["recurrence"], stats["invalid"], stats["not_loaded"]), (1, 2, 3))

  def test_a_load_time_that_is_not_a_time_rejects_the_batch(self):
    self.ready()
    bad = self.event("toolu_S7", "fix-1", "2026-10-20T03:00:00Z", "not_loaded", "last_load_is_old_version", "old", load_time="yesterday")
    path, _ = self.observation_packet("run-bad-load", [self.tracked("fix-1", "recurrence", (bad, "again"))], [])
    error = self.cli("ingest", "--packet", path, "--apply", code=2)
    self.assertIn("load_time", error["error"])
    self.assertEqual([row for row in self.rows() if row["type"] == "observation"], [])


  # ---- real-data fix F8: tracking-context from the store ----------------------------------

  def put(self, relative, text):
    path = self.root / "home" / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text + "\n", encoding="utf-8")
    return {"path": str(path), "line": 1, "quote": text}

  def change_at(self, change_id, relative, text, effective=WHEN):
    point = self.put(relative, text)
    self.cli(
      "change", "--issue", "issue-1", "--id", change_id, "--effective-at", effective, "--source", point["path"],
      "--line", 1, "--quote", text, "--condition", "kept next time for " + change_id, "--apply",
    )
    return point

  def contexts(self, *args):
    return {item["id"]: item for item in self.cli("tracking-context", *args)["changes"]}

  def test_a_change_without_a_backfill_has_no_kind_so_its_load_check_stays_unchecked(self):
    # 使用者 2026-11-06 選定：舊改動在第一次判定時補登類型，不依檔案位置猜；猜錯會把未確認的事件算成再犯。
    self.ready(changes=())
    paths = {
      "c-rule": "rules/common/search.md",
      "c-command": "commands/self-closeout.md",
      "c-skill": "skills/demo-skill/SKILL.md",
      "c-hook": "hooks/gate.py",
      "c-script": "scripts/run.sh",
    }
    for change_id, relative in paths.items():
      self.change_at(change_id, relative, "new text of " + change_id)
    found = self.contexts()
    self.assertEqual(set(found), set(paths))
    for change_id in paths:
      item = found[change_id]
      self.assertEqual((item.get("kind"), item.get("kind_source"), item.get("name")), (None, None, None), change_id)
      self.assertEqual(item["effective_time"], WHEN, change_id)
      self.assertEqual(item["new_text"], "new text of " + change_id, change_id)
      self.assertEqual(item["issue_id"], "issue-1", change_id)

  def test_the_latest_backfill_decides_the_kind_and_says_so(self):
    self.ready(changes=())
    self.change_at("c-docs", "docs/notes.md", "docs text")
    self.change_at("c-two", "rules/common/two.md", "two text")
    self.change_at("c-skillbf", "docs/bf.md", "bf text")
    self.change_at("c-plain", "rules/common/plain.md", "plain text")
    self.backfill("c-docs", "script")
    self.backfill("c-two", "hook")
    self.backfill("c-two", "always_on_rule")
    self.backfill("c-skillbf", "skill", self.put("skills/bf-skill/SKILL.md", "skill section"))
    found = self.contexts()
    self.assertEqual((found["c-docs"]["kind"], found["c-docs"]["kind_source"]), ("script", "backfill"))
    # The store's always_on_rule is session-retro's rule; the latest filing wins over an earlier one and over the path.
    self.assertEqual((found["c-two"]["kind"], found["c-two"]["kind_source"]), ("rule", "backfill"))
    self.assertEqual((found["c-skillbf"]["kind"], found["c-skillbf"]["name"]), ("skill", "bf-skill"))
    # Control: the same rules/ path without a backfill has no kind at all.
    self.assertEqual((found["c-plain"].get("kind"), found["c-plain"]["kind_source"]), (None, None))

  def test_tracking_context_leaves_out_credential_and_redaction_changes(self):
    # Retro does not handle credential or redaction findings, yet 19 of the first run's 38 recurrences came from
    # session-audit redaction changes in the readers' background (advisor review 2026-12-21, Codex 14). The match
    # reads change ids only: titles and conditions caught a pipefail fix and two blind-packet fixes by accident.
    self.ready(changes=())
    for change_id in ("session-audit-otp-window", "chg:2026-11-21:session-audit-non-literal-assignment",
                      "secret-output-rule", "chg-20261111-pipestatus-masking", "chg:2026-11-28:token-burn-lab-blind-packet-preflight"):
      self.change_at(change_id, f"rules/common/{len(change_id)}.md", "text of " + change_id)
    result = self.cli("tracking-context")
    self.assertEqual({item["id"] for item in result["changes"]},
                     {"chg-20261111-pipestatus-masking", "chg:2026-11-28:token-burn-lab-blind-packet-preflight"})
    self.assertEqual(sorted(result["excluded_credential_changes"]),
                     sorted(["session-audit-otp-window", "chg:2026-11-21:session-audit-non-literal-assignment", "secret-output-rule"]))
    issue = next(item for item in result["issues"] if item["id"] == "issue-1")
    self.assertNotIn("secret-output-rule", issue["change_ids"])

  def test_tracking_context_carries_issue_background_and_filters_by_issue(self):
    self.ready(changes=())
    self.change_at("c-rule", "rules/common/search.md", "rule text")
    everything = self.cli("tracking-context")
    issue = next(item for item in everything["issues"] if item["id"] == "issue-1")
    self.assertEqual((issue["title"], issue["source_sessions"], issue["change_ids"]), ("Lost handoff", ["session-a"], ["c-rule"]))
    self.assertEqual(issue["decision"], "approve")
    self.assertEqual(set(self.contexts("--issue", "issue-1")), {"c-rule"})
    self.cli("tracking-context", "--issue", "no-such-issue", code=2)
    # An empty or missing store gives empty lists, not an error.
    empty = self.cli("--store", self.root / "nowhere", "tracking-context")
    self.assertEqual((empty["issues"], empty["changes"]), ([], []))

  def test_issue_index_lists_every_issue_and_sessions_added_after_the_decision(self):
    path, _body = self.packet()
    self.cli("ingest", "--packet", path, "--apply")
    self.cli(
      "decide", "--issue", "issue-1", "--action", "hold", "--source", self.human("hold issue-1"),
      "--line", 1, "--quote", "hold issue-1", "--apply",
    )
    note = self.pointer("later event text")
    review = self.pointer("reviewer confirmed the later event")
    later, _ = self.packet(
      run={"id": "run-2", "source": "fixture", "status": "complete", "cutoff": WHEN},
      issues=[{"id": "issue-1", "title": "Lost handoff", "related_to": []},
              {"id": "issue-2", "title": "Single-session issue", "related_to": []},
              {"id": "issue-3", "title": "Sessionless bundle; several roots", "related_to": []}],
      discoveries=[{"id": "disc-2", "issue_id": "issue-2", "source": note, "verification": "pending",
                    "review_sources": [], "scope": "session-c", "candidate": "c", "counterevidence": "none"},
                   {"id": "disc-3", "issue_id": "issue-3", "source": note, "verification": "pending",
                    "review_sources": [], "scope": "none", "candidate": "c", "counterevidence": "none"}],
      events=[
        {"id": "episode-2", "session": "session-b", "event_at": WHEN, "anchors": [note], "verification": "confirmed",
         "review_sources": [review], "scope": "session-b", "issue_ids": ["issue-1"]},
        {"id": "episode-3", "session": "session-c", "event_at": WHEN, "anchors": [note], "verification": "confirmed",
         "review_sources": [review], "scope": "session-c", "issue_ids": ["issue-2"]},
      ],
    )
    self.cli("ingest", "--packet", later, "--apply")
    before = (self.store / "records.jsonl").read_bytes()
    out = self.root / "run"
    result = self.cli("issue-index", "--out-dir", out)
    self.assertEqual(result["issues"], 3)
    self.assertEqual((self.store / "records.jsonl").read_bytes(), before)
    lines = [json.loads(line) for line in (out / "issue-index.jsonl").read_text(encoding="utf-8").splitlines()]
    self.assertEqual(
      lines,
      [{"id": "issue-1", "title": "Lost handoff", "decision": "hold", "sessions": 2, "sessions_since_decision": 1},
       {"id": "issue-2", "title": "Single-session issue", "decision": None, "sessions": 1}],
    )
    machine = json.loads((out / "issue-sessions.json").read_text(encoding="utf-8"))
    by_id = {item["id"]: item for item in machine["issues"]}
    # 0 場的雜項題留在機器用檔，不給模型配對（多半是多根因串接的舊標題，掛上去會混根因）。
    self.assertEqual(by_id["issue-3"]["source_sessions"], [])
    self.assertEqual(by_id["issue-1"]["source_sessions"], ["session-a", "session-b"])
    self.assertEqual(by_id["issue-1"]["sessions_since_decision"], ["session-b"])
    # tracking-context 照舊只給閱讀席小清單：未拍板、無改動、未滿 4 場的 issue-2 不在裡面，但索引有。
    context_ids = {item["id"] for item in self.cli("tracking-context")["issues"]}
    self.assertEqual(context_ids, {"issue-1"})

  def test_tracking_context_is_read_only(self):
    self.ready(changes=())
    self.change_at("c-rule", "rules/common/search.md", "rule text")
    before = (self.store / "records.jsonl").read_bytes()
    self.cli("tracking-context")
    self.assertEqual((self.store / "records.jsonl").read_bytes(), before)

  def test_a_change_from_tracking_context_is_understood_by_session_retro(self):
    self.ready(changes=())
    new_text = "搜尋大目錄時必須排除 node_modules"
    self.change_at("c-rule", "rules/common/search.md", new_text, effective="2026-10-20T00:30:00Z")
    self.backfill("c-rule", "always_on_rule", self.put("rules/common/search.md", new_text))
    change = self.contexts()["c-rule"]
    # session-retro now checks that the loaded instruction file is the change's own source, not only its text.
    session = self.root / "sess-ctx.jsonl"
    rows = [
      {"type": "attachment", "timestamp": "2026-10-20T00:50:00Z", "attachment": {
        "type": "instructions", "files": [{"path": change["source"]["path"], "type": "User", "content": new_text}]}},
      {"type": "assistant", "timestamp": "2026-10-20T01:05:00Z", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": "toolu_ctx", "name": "Bash", "input": {"command": "ls"}}]}},
    ]
    session.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")
    result = subprocess.run(
      [sys.executable, "-I", str(Path(__file__).with_name("session-retro.py")), "event-evidence",
       "--session-file", str(session), "--source-line", "2", "--change", json.dumps(change, ensure_ascii=False)],
      text=True, capture_output=True,
    )
    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
    judged = json.loads(result.stdout)
    self.assertEqual((judged["event_key"], judged["loaded"], judged["basis"]), ("toolu_ctx", "loaded", "instructions_attachment"))


  def test_a_backfilled_anchor_replaces_the_original_text_and_source_for_the_load_check(self):
    self.ready(changes=())
    self.change_at("c-fill", "docs/evidence.md", "Evidence that the change was implemented", effective="2026-10-20T00:30:00Z")
    rule_text = "搜尋大目錄時必須排除 node_modules"
    anchor = self.put("rules/common/search.md", rule_text)
    self.backfill("c-fill", "always_on_rule", anchor)
    change = self.contexts()["c-fill"]
    self.assertEqual((change["new_text"], change["source"]), (rule_text, {**anchor}))
    # session-retro now checks that the loaded instruction file is the change's own source, not only its text.
    session = self.root / "sess-fill.jsonl"
    rows = [
      {"type": "attachment", "timestamp": "2026-10-20T00:50:00Z", "attachment": {
        "type": "instructions", "files": [{"path": change["source"]["path"], "type": "User", "content": rule_text}]}},
      {"type": "assistant", "timestamp": "2026-10-20T01:05:00Z", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": "toolu_fill", "name": "Bash", "input": {"command": "ls"}}]}},
    ]
    session.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n", encoding="utf-8")
    result = subprocess.run(
      [sys.executable, "-I", str(Path(__file__).with_name("session-retro.py")), "event-evidence",
       "--session-file", str(session), "--source-line", "2", "--change", json.dumps(change, ensure_ascii=False)],
      text=True, capture_output=True,
    )
    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
    judged = json.loads(result.stdout)
    self.assertEqual((judged["loaded"], judged["basis"]), ("loaded", "instructions_attachment"))
    # The latest filing wins over an earlier one, and a change never filed keeps its own source.
    newer = self.put("rules/common/newer.md", "a newer paragraph")
    self.backfill("c-fill", "always_on_rule", newer)
    self.change_at("c-plain", "rules/common/plain.md", "plain text")
    found = self.contexts()
    self.assertEqual((found["c-fill"]["new_text"], found["c-fill"]["source"]), ("a newer paragraph", {**newer}))
    self.assertEqual(found["c-plain"]["new_text"], "plain text")

  # ---- ticket 05: verdicts, backfill, proposal decisions, pending list -------------------

  def judge(self, change, verdict="effective", level=2, at="2026-10-21T00:00:00Z", side="checked",
            apply=True, code=0, evidence=None, over=None):
    point = evidence or self.pointer("evidence for " + change + " " + verdict + " " + at)
    flags = {
      "--change": change, "--verdict": verdict, "--level": level, "--model": "model-x",
      "--route": "relay-main", "--runs": 5, "--old-recurrences": 4, "--new-recurrences": 1,
      "--source": point["path"], "--line": point["line"], "--quote": point["quote"],
      "--by": "main", "--side-effects": side, "--at": at,
    }
    flags.update(over or {})
    args = ["verdict"]
    for name, value in flags.items():
      if value is not None:
        args += [name, value]
    if apply:
      args.append("--apply")
    return self.cli(*args, code=code)

  def backfill(self, change, kind, point=None, apply=True, code=0):
    point = point or self.pointer("section for " + change + " " + kind)
    args = ["backfill", "--change", change, "--kind", kind, "--source", point["path"],
            "--line", point["line"], "--quote", point["quote"]]
    if apply:
      args.append("--apply")
    return self.cli(*args, code=code)

  def propose(self, kind, decision, change=None, text="no to that", at="2026-10-21T06:00:00Z",
              uuid=None, source=None, rule=None, apply=True, code=0):
    uuid = uuid or "human-" + str(self.serial + 1)
    path = source or self.human(text, uuid=uuid, timestamp=at)
    args = ["proposal", "--kind", kind, "--decision", decision, "--source", path, "--line", 1,
            "--quote", text]
    if change is not None:
      args += ["--change", change]
    if rule is not None:
      args += ["--rule-path", rule["path"], "--rule-line", rule["line"], "--rule-quote", rule["quote"]]
    if apply:
      args.append("--apply")
    return self.cli(*args, code=code)

  def change_view(self, change, issue="issue-1"):
    views = self.cli("list", "--issue", issue)["issues"][0]["changes"]
    return next(view for view in views if view["id"] == change)

  def pending(self):
    return self.cli("list", "--summary")["pending_decisions"]

  def pending_ids(self, name):
    return [item["change_id"] for item in self.pending()[name]]

  def test_verdict_is_appended_bound_to_one_change_with_every_field(self):
    self.ready()
    point = self.pointer("replay output shows the miss")
    dry = self.judge("fix-1", "ineffective", level=2, apply=False, evidence=point)
    self.assertEqual((dry["appended"], dry["apply"]), (1, False))
    self.assertEqual([row for row in self.rows() if row["type"] == "verdict"], [])
    done = self.judge("fix-1", "ineffective", level=2, evidence=point)
    self.assertEqual(done["appended"], 1)
    rows = [row for row in self.rows() if row["type"] == "verdict"]
    self.assertEqual(len(rows), 1)
    row = rows[0]
    self.assertEqual(row["id"], done["id"])
    expected = {
      "issue_id": "issue-1", "change_id": "fix-1", "verdict": "ineffective", "level": 2,
      "model": "model-x", "route": "relay-main", "runs": 5, "old_recurrences": 4,
      "new_recurrences": 1, "source": point, "judged_by": "main", "side_effects": "checked",
      "at": "2026-10-21T00:00:00Z",
    }
    for key, value in expected.items():
      self.assertEqual(row[key], value, key)
    # Replaying the same verdict adds nothing.
    again = self.judge("fix-1", "ineffective", level=2, evidence=point)
    self.assertEqual((again["appended"], again["noop"]), (0, 1))
    # Each refusal changes exactly one argument of the accepted call above.
    before = (self.store / "records.jsonl").read_bytes()
    refusals = [
      ("unknown change", {"change": "nope"}, None),
      ("verdict must", {"verdict": "great"}, None),
      ("level must", {"level": 5}, None),
      ("level must", {"level": 0}, None),
      ("runs must", {}, {"--runs": -1}),
      ("side_effects must", {"side": "maybe"}, None),
      ("model must", {}, {"--model": " "}),
      ("judged_by must", {}, {"--by": ""}),
      ("not ISO", {}, {"--at": "yesterday"}),
      ("quote is not on the source line", {}, {"--quote": "not on that line"}),
    ]
    for reason, kwargs, over in refusals:
      call = {"change": "fix-1", "verdict": "ineffective", "level": 2, "evidence": point}
      call.update(kwargs)
      error = self.judge(call.pop("change"), call.pop("verdict"), code=2, over=over, **call)
      self.assertIn(reason, error["error"])
    self.assertEqual((self.store / "records.jsonl").read_bytes(), before)

  def test_latest_verdict_wins_and_unjudged_change_shows_insufficient(self):
    self.ready()
    self.judge("fix-1", "ineffective", at="2026-10-21T00:00:00Z")
    self.assertEqual(self.change_view("fix-1")["verdict"], "ineffective")
    self.judge("fix-1", "effective", level=3, at="2026-10-22T00:00:00Z")
    view = self.change_view("fix-1")
    self.assertEqual((view["verdict"], view["level"], view["effective"]), ("effective", 3, True))
    self.assertEqual(len([row for row in self.rows() if row["type"] == "verdict"]), 2)
    bare = self.change_view("fix-2")
    self.assertEqual((bare["verdict"], bare["verdict_id"], bare["level"], bare["effective"]),
                     ("insufficient", None, None, None))

  def test_effective_follows_the_mapping_and_is_never_merged_per_issue(self):
    self.ready(changes=("c-eff", "c-no", "c-harm", "c-weak", "c-none"))
    self.judge("c-eff", "effective")
    self.judge("c-no", "ineffective")
    self.judge("c-harm", "harmful")
    self.judge("c-weak", "insufficient")
    listed = self.cli("list", "--issue", "issue-1")["issues"][0]
    got = {view["id"]: view["effective"] for view in listed["changes"]}
    self.assertEqual(got, {"c-eff": True, "c-no": False, "c-harm": False, "c-weak": None, "c-none": None})
    self.assertIs(got["c-eff"], True)
    self.assertIs(got["c-no"], False)
    # The issue carries several changes with different values, so it has no single value.
    self.assertIsNone(listed["observations"]["effective"])

  def test_backfill_adds_kind_and_anchor_without_touching_the_change_row(self):
    self.ready()
    before = next(row for row in self.rows() if row["id"] == "change:fix-1")
    rule = self.pointer("rule section text")
    script = self.pointer("script section text")
    first = self.backfill("fix-1", "always_on_rule", rule)
    self.assertEqual(first["appended"], 1)
    self.backfill("fix-1", "script", script)
    after = next(row for row in self.rows() if row["id"] == "change:fix-1")
    self.assertEqual(after, before)
    self.assertEqual(len([row for row in self.rows() if row["id"] == "change:fix-1"]), 1)
    items = self.change_view("fix-1")["items"]
    self.assertEqual(
      items, [{"kind": "always_on_rule", "source": rule}, {"kind": "script", "source": script}]
    )
    self.assertEqual(self.change_view("fix-2")["items"], [])
    # Replay is a no-op; refusals leave the store alone.
    self.assertEqual(self.backfill("fix-1", "script", script)["appended"], 0)
    size = (self.store / "records.jsonl").read_bytes()
    self.backfill("nope", "script", script, code=2)
    self.backfill("fix-1", "poem", script, code=2)
    self.backfill("fix-1", "script", {"path": script["path"], "line": 1, "quote": "not there"}, code=2)
    self.assertEqual((self.store / "records.jsonl").read_bytes(), size)

  def test_backfill_and_proposal_without_apply_write_nothing(self):
    self.ready()
    before = (self.store / "records.jsonl").read_bytes()
    dry = self.backfill("fix-1", "script", apply=False)
    self.assertEqual((dry["apply"], dry["appended"]), (False, 1))
    self.assertEqual((self.store / "records.jsonl").read_bytes(), before)
    dry = self.propose("retract", "rejected", change="fix-1", apply=False)
    self.assertEqual((dry["apply"], dry["appended"]), (False, 1))
    self.assertEqual((self.store / "records.jsonl").read_bytes(), before)
    # Positive control: the same calls with --apply write one row each.
    self.assertEqual(self.backfill("fix-1", "script")["apply"], True)
    self.assertEqual(self.propose("retract", "rejected", change="fix-1")["apply"], True)
    kinds = [row["type"] for row in self.rows()]
    self.assertEqual((kinds.count("backfill"), kinds.count("proposal_decision")), (1, 1))

  def test_proposal_decision_needs_a_real_human_quote_and_keeps_its_fields(self):
    self.ready()
    at = "2026-10-21T06:30:00Z"
    done = self.propose("retract", "rejected", change="fix-1", text="do not retract it", at=at, uuid="h-1")
    row = next(row for row in self.rows() if row["type"] == "proposal_decision")
    self.assertEqual(row["id"], done["id"])
    self.assertEqual(row["proposal"], "retract")
    self.assertEqual(row["decision"], "rejected")
    self.assertEqual(row["target"], {"change_id": "fix-1"})
    self.assertEqual(row["decided_at"], at)
    self.assertEqual(row["event_uuid"], "h-1")
    self.assertEqual(row["source"]["quote"], "do not retract it")
    # A rule anchor is a legal target for make_hook, and the same call shape accepts it.
    rule = self.pointer("search rule section")
    hooked = self.propose("make_hook", "accepted", rule=rule, text="yes make it a hook", uuid="h-2")
    stored = next(row for row in self.rows() if row["id"] == hooked["id"])
    self.assertEqual(stored["target"], {"rule": rule})
    # Tool output and wrapped notifications are not a human decision, as for decide.
    tool = self.new("tool.jsonl")
    tool.write_text(json.dumps({
      "type": "user", "timestamp": WHEN, "uuid": "t-1",
      "message": {"role": "user", "content": [{"type": "tool_result", "content": "no to that"}]},
    }) + "\n", encoding="utf-8")
    error = self.propose("retract", "rejected", change="fix-1", source=tool, code=2)
    self.assertIn("tool_result", error["error"])
    notice = self.human("<task-notification>no to that", uuid="n-1")
    error = self.propose("retract", "rejected", change="fix-1", source=notice, code=2)
    self.assertIn("notification", error["error"])
    before = (self.store / "records.jsonl").read_bytes()
    self.propose("retract", "rejected", change="nope", code=2)
    self.propose("burn", "rejected", change="fix-1", code=2)
    self.propose("retract", "maybe", change="fix-1", code=2)
    self.propose("retract", "rejected", code=2)
    self.propose("retract", "rejected", rule=rule, code=2)
    self.assertEqual((self.store / "records.jsonl").read_bytes(), before)

  def auto_mode_fixture(self, *, enabled=True, terminal=False):
    home = self.root / "auto-home"
    config = home / ".claude"
    modules = ("scripts/auto-mode/records.py", "scripts/auto-mode/mode.py",
               "scripts/pi-subtask/mode.py", "hooks/skill-verify-once-gate.py")
    for name in modules:
      target = config / name
      target.parent.mkdir(parents=True, exist_ok=True)
      shutil.copyfile(Path.home() / ".claude" / name, target)
    env = {**os.environ, "HOME": str(home), "CLAUDE_CONFIG_DIR": str(config)}
    for name in ("HC_TERMINAL_ID", "CLAUDE_SESSION_ID", "AUTO_MODE_PI_MODULE"):
      env.pop(name, None)
    key = "session-3bdbeb7c-a77b-4454-ae7f-3070338b1cbc"
    env["CLAUDE_SESSION_ID"] = key.removeprefix("session-")
    if terminal:
      env["HC_TERMINAL_ID"] = "fixture/retro"
      key = "terminal-fixture%2Fretro"
    root = config / "logs" / "auto-mode"
    for directory in (root / "modes", root / "records"):
      directory.mkdir(mode=0o700, parents=True)
    mode = root / "modes" / f"{key}.json"
    dump(mode, {"enabled": enabled, "applied_events": []})
    mode.chmod(0o600)
    return env, key, mode, root / "records" / f"{key}.json"

  def auto_decision(self, decision_id="D1", **overrides):
    return {
      "id": decision_id, "task": "retro fixture", "stop": "retro-step-7-governance:modify:accepted:change:fix-1",
      "recommendation": "改寫", "adopted": "改寫", "reason": "現行寫法漏掉條件", "undo": None,
      "disposition": "followed", "reply": "unreviewed", "changed_value": None, **overrides,
    }

  def auto_proposal_rows(self):
    return self.cli("list", "--issue", "issue-1")["issues"][0]["records"]["proposal_decisions"]

  def test_auto_governance_keeps_provenance_and_replay_without_changing_records(self):
    self.ready()
    self.propose("retract", "rejected", change="fix-1", uuid="governance-human-control")
    env, key, mode, records = self.auto_mode_fixture()
    session = env.pop("CLAUDE_SESSION_ID")
    dump(records, [self.auto_decision()])
    records.chmod(0o600)
    def auto_snapshot():
      return mode.read_bytes(), {path.name: path.read_bytes() for path in records.parent.iterdir()}

    auto_before = auto_snapshot()
    args = ("proposal", "--kind", "modify", "--decision", "accepted", "--change", "fix-1",
            "--auto-decision", f"{key}:D1", "--auto-session", session)
    before = self.auto_proposal_rows()
    dry = self.cli(*args, env=env)
    self.assertEqual((dry["apply"], dry["appended"]), (False, 1))
    self.assertEqual(self.auto_proposal_rows(), before)
    applied = self.cli(*args, "--apply", env=env)
    after = self.auto_proposal_rows()
    self.assertNotEqual(after, before)
    row = after[-1]
    self.assertEqual((row["id"], row["proposal"], row["decision"], row["target"]),
                     (applied["id"], "modify", "accepted", {"change_id": "fix-1"}))
    self.assertEqual(row["source"], {"kind": "auto_mode_decision", "key": key, "id": "D1"})
    self.assertEqual((before[0]["event_uuid"], row.get("event_uuid")), ("governance-human-control", None))
    replay = self.cli(*args, "--apply", env=env)
    self.assertEqual((replay["appended"], replay["noop"]), (0, 1))
    self.assertEqual(self.auto_proposal_rows(), after)
    self.assertEqual(auto_snapshot(), auto_before)
    # The real record writer changes the same snapshot, unlike ledger dry-run and apply.
    writer = Path(env["HOME"]) / ".claude/scripts/auto-mode/records.py"
    wrote = subprocess.run(
      [sys.executable, "-I", str(writer), "append", "--session", session, "--task", "fixture control",
       "--stop", "separate stop", "--recommendation", "keep", "--adopted", "keep",
       "--reason", "fixture control", "--disposition", "followed"],
      env=env, capture_output=True, text=True, check=True,
    )
    self.assertEqual(json.loads(wrote.stdout)["id"], "D2")
    self.assertNotEqual(auto_snapshot(), auto_before)

  def test_auto_governance_rejects_missing_downweighted_and_wrong_stops(self):
    self.ready()
    self.propose("retract", "accepted", change="fix-2")
    env, key, _mode, records = self.auto_mode_fixture()
    dump(records, [self.auto_decision(), self.auto_decision("D2", disposition="downweighted",
                                                           reply="changed", changed_value="改寫"),
                   self.auto_decision("D3", stop="retro-step-5:main-item:fix-1"),
                   self.auto_decision("D4", stop="retro-step-7-governance:modify:rejected:change:fix-1"),
                   self.auto_decision("D5", stop="retro-step-7-governance:modify:accepted:change:fix-2")])
    records.chmod(0o600)
    args = ("proposal", "--kind", "modify", "--decision", "accepted", "--change", "fix-1", "--apply")
    before = self.auto_proposal_rows()
    for decision_id in ("D99", "D2", "D3", "D4", "D5"):
      with self.subTest(decision_id=decision_id):
        error = self.cli(*args, "--auto-decision", f"{key}:{decision_id}", env=env, code=2)
        self.assertIn("verified human quote is required", error["error"])
        self.assertEqual(self.auto_proposal_rows(), before)
    self.cli(*args, "--auto-decision", f"{key}:D1", env=env)
    self.assertNotEqual(self.auto_proposal_rows(), before)

  def test_auto_governance_requires_a_human_quote_after_a_changed_reply(self):
    self.ready()
    self.propose("retract", "accepted", change="fix-2")
    env, key, _mode, records = self.auto_mode_fixture()
    dump(records, [self.auto_decision(reply="changed", changed_value="保留原文"),
                   self.auto_decision("D2", reply="kept")])
    records.chmod(0o600)
    ledger = self.store / "records.jsonl"
    before = ledger.read_bytes()
    args = ("proposal", "--kind", "modify", "--decision", "accepted", "--change", "fix-1", "--apply")
    changed = (*args, "--auto-decision", f"{key}:D1")
    error = self.cli(*changed, env=env, code=2)
    self.assertIn("verified human quote is required", error["error"])
    self.assertEqual(ledger.read_bytes(), before)

    kept = self.cli(*args, "--auto-decision", f"{key}:D2", env=env)
    self.assertNotEqual(ledger.read_bytes(), before)
    row = next(row for row in self.auto_proposal_rows() if row["id"] == kept["id"])
    self.assertEqual(row["source"], {"kind": "auto_mode_decision", "key": key, "id": "D2"})

    human = self.human("yes, revise it after all", uuid="changed-human-control")
    applied = self.cli(*changed, "--source", human, "--line", 1, "--quote", "yes, revise it after all", env=env)
    row = next(row for row in self.auto_proposal_rows() if row["id"] == applied["id"])
    self.assertEqual(row["event_uuid"], "changed-human-control")
    self.assertEqual(row["source"], {"path": str(human), "line": 1, "quote": "yes, revise it after all"})

  def test_auto_governance_bad_reference_or_unreadable_record_needs_a_verified_human_quote(self):
    self.ready()
    self.propose("retract", "accepted", change="fix-2")
    env, key, _mode, records = self.auto_mode_fixture()
    valid = json.dumps([self.auto_decision()])
    args = ("proposal", "--kind", "modify", "--decision", "accepted", "--change", "fix-1", "--apply")
    for name, ref, raw, permissions in (
      ("malformed ID", f"{key}:D01", valid, 0o600),
      ("unreadable JSON", f"{key}:D1", "{", 0o600),
      ("unsafe permissions", f"{key}:D1", valid, 0o644),
    ):
      with self.subTest(name=name):
        records.write_text(raw, encoding="utf-8")
        records.chmod(permissions)
        before = self.auto_proposal_rows()
        flags = (*args, "--auto-decision", ref)
        error = self.cli(*flags, env=env, code=2)
        self.assertIn("verified human quote is required", error["error"])
        human = self.human("yes, revise it", uuid=name)
        error = self.cli(*flags, "--source", human, "--line", 1, "--quote", "made-up quote", env=env, code=2)
        self.assertIn("quote is not in the user text", error["error"])
        self.assertEqual(self.auto_proposal_rows(), before)
        self.cli(*flags, "--source", human, "--line", 1, "--quote", "yes, revise it", env=env)
        after = self.auto_proposal_rows()
        self.assertNotEqual(after, before)
        row = after[-1]
        self.assertEqual(row["event_uuid"], name)
        self.assertEqual(row["source"], {"path": str(human), "line": 1, "quote": "yes, revise it"})

  def test_auto_mode_on_does_not_change_step_five_decide(self):
    self.ready()
    env, key, _mode, records = self.auto_mode_fixture()
    dump(records, [self.auto_decision()])
    records.chmod(0o600)
    args = ("decide", "--issue", "issue-1", "--action", "decline", "--apply")
    before = self.cli("list", "--issue", "issue-1")["issues"][0]["decision"]
    result = self.run_cli(*args, "--auto-decision", f"{key}:D1", env=env)
    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
    self.assertIn("--source, --line, --quote", result.stderr)
    self.assertEqual(self.cli("list", "--issue", "issue-1")["issues"][0]["decision"], before)
    human = self.human("decline the issue", uuid="real-decline")
    done = self.cli(*args, "--source", human, "--line", 1, "--quote", "decline the issue", env=env)
    after = self.cli("list", "--issue", "issue-1")["issues"][0]["decision"]
    self.assertNotEqual(after, before)
    self.assertEqual(after, {"action": "decline", "id": done["id"]})

  def test_auto_governance_off_keeps_human_behavior_and_rejects_valid_record(self):
    self.ready()
    env, key, mode, records = self.auto_mode_fixture(enabled=False)
    dump(records, [self.auto_decision()])
    records.chmod(0o600)
    human = self.human("no, do not retract", uuid="off-human")
    human_flags = ("--source", human, "--line", 1, "--quote", "no, do not retract")
    base = ("proposal", "--kind", "retract", "--decision", "rejected", "--change", "fix-1", *human_flags)
    self.cli(*base, "--apply", env=env)
    before = self.auto_proposal_rows()
    self.assertEqual((before[0]["event_uuid"], before[0]["source"]["quote"]), ("off-human", "no, do not retract"))
    args = ("proposal", "--kind", "modify", "--decision", "accepted", "--change", "fix-1", "--apply",
            "--auto-decision", f"{key}:D1")
    error = self.cli(*args, env=env, code=2)
    self.assertIn("verified human quote is required", error["error"])
    self.assertEqual(self.auto_proposal_rows(), before)
    dump(mode, {"enabled": True, "applied_events": []})
    self.cli(*args, env=env)
    self.assertNotEqual(self.auto_proposal_rows(), before)

  def test_auto_governance_accepts_a_rule_target_only_in_the_matching_terminal(self):
    self.ready()
    self.propose("retract", "accepted", change="fix-2")
    env, key, _mode, records = self.auto_mode_fixture(terminal=True)
    rule = self.pointer("standalone rule paragraph")
    stop = f"retro-step-7-governance:make_hook:rejected:rule:{rule['path']}|standalone rule paragraph"
    dump(records, [self.auto_decision(stop=stop)])
    records.chmod(0o600)
    args = ("proposal", "--kind", "make_hook", "--decision", "rejected", "--rule-path", rule["path"],
            "--rule-line", 1, "--rule-quote", rule["quote"], "--auto-decision", f"{key}:D1", "--apply")
    before = self.rows()
    error = self.cli(*args, env={**env, "HC_TERMINAL_ID": "other"}, code=2)
    self.assertIn("verified human quote is required", error["error"])
    self.assertEqual(self.rows(), before)
    done = self.cli(*args, env=env)
    self.assertNotEqual(self.rows(), before)
    row = next(row for row in self.rows() if row["id"] == done["id"])
    self.assertEqual((row["decision"], row["target"], row["source"]),
                     ("rejected", {"rule": rule}, {"kind": "auto_mode_decision", "key": key, "id": "D1"}))

  def test_make_hook_takes_a_rule_anchor_only_because_a_change_target_would_never_take_effect(self):
    self.ready()
    before = (self.store / "records.jsonl").read_bytes()
    error = self.propose("make_hook", "rejected", change="fix-1", text="no hook for that", uuid="h-9", code=2)
    self.assertIn("rule anchor", error["error"])
    self.assertEqual((self.store / "records.jsonl").read_bytes(), before)
    # Positive control: the same decision on a rule anchor is stored.
    rule = self.pointer("search rule section")
    done = self.propose("make_hook", "rejected", rule=rule, text="no hook for that", uuid="h-9")
    self.assertEqual(done["appended"], 1)

  def test_rejecting_a_proposal_leaves_the_issue_approval_and_later_work_alone(self):
    self.ready()
    self.propose("retract", "rejected", change="fix-1", text="no retract please")
    listed = self.cli("list", "--issue", "issue-1")["issues"][0]
    self.assertEqual(listed["decision"]["action"], "approve")
    evidence = self.lines("progress after rejection")
    note = self.cli(
      "progress", "--issue", "issue-1", "--state", "in_progress", "--note", "still going",
      "--source", evidence, "--line", 1, "--quote", "progress after rejection", "--apply",
    )
    self.assertEqual(note["appended"], 1)
    source = self.lines("another condition")
    changed = self.cli(
      "change", "--issue", "issue-1", "--id", "fix-3", "--effective-at", LATER, "--source", source,
      "--line", 1, "--quote", "another condition", "--condition", "kept", "--apply",
    )
    self.assertEqual(changed["appended"], 1)
    # Positive control: a real decline on the issue does flip approval and blocks the same calls.
    self.cli(
      "decide", "--issue", "issue-1", "--action", "decline", "--source",
      self.human("decline the issue", uuid="decline-uuid"), "--line", 1, "--quote", "decline the issue", "--apply",
    )
    self.assertEqual(self.cli("list", "--issue", "issue-1")["issues"][0]["decision"]["action"], "decline")
    error = self.cli(
      "progress", "--issue", "issue-1", "--state", "blocked", "--note", "x", "--source", evidence,
      "--line", 1, "--quote", "progress after rejection", "--apply", code=2,
    )
    self.assertIn("not approved", error["error"])

  def test_a_recurrence_resting_only_on_the_effective_time_does_not_ask_for_a_rejudge(self):
    # Advisor review 2026-12-21 (Codex 4): hook and script events after the effective time were stored as loaded with
    # basis effective_time, and 36 of the first run's 38 recurrences rested on that alone. session-retro now records
    # them as unchecked; records already in the store are read the same way here instead of being rewritten.
    self.ready(changes=("c-hook", "c-rule"))
    self.judge("c-hook", "effective", level=2, at="2026-10-21T00:00:00Z")
    self.judge("c-rule", "effective", level=2, at="2026-10-21T00:00:00Z")
    later = "2026-10-21T08:00:00Z"
    observations = [
      self.tracked("c-hook", "recurrence", (self.event("toolu_H", "c-hook", later, basis="effective_time"), "ran the hook path")),
      self.tracked("c-rule", "recurrence", (self.event("toolu_R", "c-rule", later), "broke the rule again")),
    ]
    path, _ = self.observation_packet("run-obs", observations, [self.kept("toolu_H|c-hook"), self.kept("toolu_R|c-rule")])
    self.cli("ingest", "--packet", path, "--apply")
    self.assertFalse(self.change_view("c-hook")["needs_rejudge"])
    self.assertTrue(self.change_view("c-rule")["needs_rejudge"])

  def test_pending_list_names_ineffective_harmful_and_rejudge(self):
    self.ready(changes=("c-no", "c-harm", "c-eff", "c-again"))
    self.judge("c-no", "ineffective", level=3)
    self.judge("c-harm", "harmful", level=2)
    self.judge("c-eff", "effective", level=2)
    self.judge("c-again", "effective", level=2, at="2026-10-21T00:00:00Z")
    # A loaded recurrence after the verdict, and a counter-example before it.
    for name, change, outcome, at in (
      ("late", "c-again", "recurrence", "2026-10-21T08:00:00Z"),
      ("early", "c-eff", "recurrence", "2026-10-20T08:00:00Z"),
      ("met", "c-harm", "opportunity_met", "2026-10-21T08:00:00Z"),
    ):
      point = self.lines("obs " + name)
      self.cli("observe", "--issue", "issue-1", "--id", name, "--change", change, "--outcome", outcome,
               "--at", at, "--source", point, "--line", 1, "--quote", "obs " + name, "--apply")
    pending = self.pending()
    self.assertEqual(self.pending_ids("ineffective"), ["c-no"])
    self.assertEqual(self.pending_ids("harmful"), ["c-harm"])
    self.assertEqual(self.pending_ids("needs_rejudge"), ["c-again"])
    self.assertTrue(self.change_view("c-again")["needs_rejudge"])
    self.assertFalse(self.change_view("c-eff")["needs_rejudge"])
    self.assertFalse(self.change_view("c-harm")["needs_rejudge"])
    # The verdict value is unchanged by the re-judge flag.
    self.assertEqual(self.change_view("c-again")["effective"], True)
    self.assertEqual(pending["ineffective"][0]["level"], 3)
    self.assertEqual(pending["ineffective"][0]["open_proposals"], ["retract", "modify"])

  def test_summary_lists_effective_changes_with_level_side_effects_and_level_four_count(self):
    self.ready(changes=("c-a", "c-b", "c-c", "c-d", "c-e"))
    self.judge("c-a", "effective", level=3, side="checked")
    self.judge("c-b", "effective", level=1, side="unchecked")
    self.judge("c-c", "insufficient", level=4)
    self.judge("c-d", "ineffective", level=4)
    # Went to layer 4 first, then a later verdict from layer 2: no longer layer-4 only.
    self.judge("c-e", "ineffective", level=4, at="2026-10-21T00:00:00Z")
    self.judge("c-e", "ineffective", level=2, at="2026-10-22T00:00:00Z")
    pending = self.pending()
    effective = {item["change_id"]: item for item in pending["effective"]}
    self.assertEqual(set(effective), {"c-a", "c-b"})
    self.assertEqual((effective["c-a"]["level"], effective["c-a"]["side_effects_unchecked"]), (3, False))
    self.assertEqual((effective["c-b"]["level"], effective["c-b"]["side_effects_unchecked"]), (1, True))
    self.assertEqual(self.pending_ids("side_effects_unchecked"), ["c-b"])
    self.assertEqual(pending["level_four_only"], 2)
    self.assertTrue(self.change_view("c-b")["side_effects_unchecked"])
    self.assertFalse(self.change_view("c-a")["side_effects_unchecked"])
    # The existing summary counts are still there.
    self.assertEqual(self.cli("list", "--summary")["counts"]["with_changes"], 1)

  def test_rejected_retract_and_modify_leave_the_list_until_newer_evidence(self):
    self.ready(changes=("c-both", "c-half", "c-yes", "c-open"))
    for change in ("c-both", "c-half", "c-yes", "c-open"):
      self.judge(change, "harmful", at="2026-10-21T00:00:00Z")
    self.assertEqual(sorted(self.pending_ids("harmful")), ["c-both", "c-half", "c-open", "c-yes"])
    # Rejections after the verdict.
    self.propose("retract", "rejected", change="c-both", text="keep it a", at="2026-10-21T06:00:00Z", uuid="r1")
    self.propose("modify", "rejected", change="c-both", text="keep it b", at="2026-10-21T06:01:00Z", uuid="r2")
    self.propose("retract", "rejected", change="c-half", text="keep it c", at="2026-10-21T06:02:00Z", uuid="r3")
    self.propose("retract", "accepted", change="c-yes", text="retract it", at="2026-10-21T06:03:00Z", uuid="r4")
    harmful = {item["change_id"]: item for item in self.pending()["harmful"]}
    # Positive control: the same list still shows the changes nobody refused.
    self.assertEqual(set(harmful), {"c-half", "c-open"})
    self.assertEqual(harmful["c-half"]["open_proposals"], ["modify"])
    self.assertEqual(harmful["c-open"]["open_proposals"], ["retract", "modify"])
    # New evidence after the rejection brings it back; a verdict that is no longer bad does not.
    self.judge("c-both", "harmful", at="2026-10-22T00:00:00Z")
    self.assertIn("c-both", self.pending_ids("harmful"))
    self.judge("c-half", "effective", at="2026-10-22T00:00:00Z")
    self.assertNotIn("c-half", self.pending_ids("harmful"))

  def test_empty_store_summary_has_an_empty_pending_list(self):
    out = self.cli("list", "--summary")
    self.assertEqual(out["pending_decisions"]["level_four_only"], 0)
    for name in ("ineffective", "harmful", "needs_rejudge", "effective", "side_effects_unchecked"):
      self.assertEqual(out["pending_decisions"][name], [])

  def test_batch_decide_records_presented_multi_issues_atomically(self):
    path, _body = self.packet(
      issues=[
        {"id": "imported:run-1:P1", "title": "Lost handoff in workflow", "related_to": []},
        {"id": "imported:run-1:P2", "title": "Broken file link format", "related_to": []},
      ],
      discoveries=[],
      events=[],
    )
    self.cli("ingest", "--packet", path, "--apply")
    session = self.new("batch-session.jsonl")
    session.write_text(
      "\n".join(
        json.dumps(row, ensure_ascii=False)
        for row in [
          {
            "type": "assistant",
            "timestamp": BEFORE,
            "message": {
              "role": "assistant",
              "content": [
                {
                  "type": "text",
                  "text": "候選清單：\n1. Lost handoff in workflow（imported:run-1:P1）\n2. Broken file link format",
                }
              ],
            },
          },
          {
            "type": "user",
            "timestamp": WHEN,
            "uuid": "batch-human-1",
            "message": {"role": "user", "content": "1, 2 都做"},
          },
        ]
      )
      + "\n",
      encoding="utf-8",
    )
    dry = self.cli(
      "decide",
      "--issues",
      "imported:run-1:P1,imported:run-1:P2",
      "--action",
      "approve",
      "--source",
      session,
      "--line",
      2,
      "--quote",
      "1, 2 都做",
    )
    self.assertEqual(dry["appended"], 2)
    self.assertFalse(dry["apply"])
    self.assertEqual(sum(row["type"] == "decision" for row in self.rows()), 0)

    applied = self.cli(
      "decide",
      "--issues",
      "imported:run-1:P1,imported:run-1:P2",
      "--action",
      "approve",
      "--source",
      session,
      "--line",
      2,
      "--quote",
      "1, 2 都做",
      "--apply",
    )
    self.assertEqual(applied["appended"], 2)
    self.assertEqual(
      applied["ids"],
      [
        "batch-human-1:imported:run-1:P1:approve",
        "batch-human-1:imported:run-1:P2:approve",
      ],
    )
    replay = self.cli(
      "decide",
      "--issues",
      "imported:run-1:P1",
      "--issues",
      "imported:run-1:P2",
      "--action",
      "approve",
      "--source",
      session,
      "--line",
      2,
      "--quote",
      "1, 2 都做",
      "--apply",
    )
    self.assertEqual(replay["appended"], 0)
    self.assertEqual(replay["noop"], 2)
    for iid in ("imported:run-1:P1", "imported:run-1:P2"):
      listed = self.cli("list", "--issue", iid)["issues"][0]
      self.assertEqual(listed["decision"]["action"], "approve")

  def test_batch_decide_rejects_unpresented_issue_atomically(self):
    path, _body = self.packet(
      issues=[
        {"id": "imported:run-1:P1", "title": "Lost handoff in workflow", "related_to": []},
        {"id": "imported:run-1:P2", "title": "Broken file link format", "related_to": []},
        {"id": "imported:run-0:P1", "title": "Unpresented older issue", "related_to": []},
      ],
      discoveries=[],
      events=[],
    )
    self.cli("ingest", "--packet", path, "--apply")
    session = self.new("unpresented-session.jsonl")
    session.write_text(
      "\n".join(
        json.dumps(row, ensure_ascii=False)
        for row in [
          {
            "type": "user",
            "timestamp": BEFORE,
            "uuid": "earlier-human",
            "message": {"role": "user", "content": "查舊紀錄"},
          },
          {
            "type": "assistant",
            "timestamp": BEFORE,
            "message": {"role": "assistant", "content": "單獨提到 Unpresented older issue 的舊查詢"},
          },
          {
            "type": "user",
            "timestamp": BEFORE,
            "uuid": "next-human",
            "message": {"role": "user", "content": "看本輪候選"},
          },
          {
            "type": "assistant",
            "timestamp": BEFORE,
            "message": {
              "role": "assistant",
              "content": "P1：Lost handoff in workflow\nP2：Broken file link format",
            },
          },
          {
            "type": "user",
            "timestamp": WHEN,
            "uuid": "batch-human-2",
            "message": {"role": "user", "content": "P1, P2 都做"},
          },
        ]
      )
      + "\n",
      encoding="utf-8",
    )
    error = self.cli(
      "decide",
      "--issues",
      "imported:run-1:P1,imported:run-0:P1",
      "--action",
      "approve",
      "--source",
      session,
      "--line",
      5,
      "--quote",
      "P1, P2 都做",
      "--apply",
      code=2,
    )
    self.assertIn("not presented", error["error"])
    self.assertIn("imported:run-0:P1", error["error"])
    self.assertEqual(sum(row["type"] == "decision" for row in self.rows()), 0)

  def test_separate_decide_calls_still_enforce_bound_other(self):
    path, _body = self.packet(
      issues=[
        {"id": "imported:run-1:P1", "title": "Lost handoff in workflow", "related_to": []},
        {"id": "imported:run-1:P2", "title": "Broken file link format", "related_to": []},
      ],
      discoveries=[],
      events=[],
    )
    self.cli("ingest", "--packet", path, "--apply")
    session = self.new("separate-session.jsonl")
    session.write_text(
      "\n".join(
        json.dumps(row, ensure_ascii=False)
        for row in [
          {
            "type": "assistant",
            "timestamp": BEFORE,
            "message": {
              "role": "assistant",
              "content": "1. imported:run-1:P1 Lost handoff in workflow\n2. imported:run-1:P2 Broken file link format",
            },
          },
          {
            "type": "user",
            "timestamp": WHEN,
            "uuid": "sep-human-1",
            "message": {"role": "user", "content": "全照建議"},
          },
        ]
      )
      + "\n",
      encoding="utf-8",
    )
    first = self.cli(
      "decide",
      "--issue",
      "imported:run-1:P1",
      "--action",
      "approve",
      "--source",
      session,
      "--line",
      2,
      "--quote",
      "全照建議",
      "--apply",
    )
    self.assertEqual(first["appended"], 1)
    second = self.cli(
      "decide",
      "--issue",
      "imported:run-1:P2",
      "--action",
      "approve",
      "--source",
      session,
      "--line",
      2,
      "--quote",
      "全照建議",
      "--apply",
      code=2,
    )
    self.assertIn("already bound to imported:run-1:P1", second["error"])
    piggyback = self.cli(
      "decide",
      "--issues",
      "imported:run-1:P1,imported:run-1:P2",
      "--action",
      "approve",
      "--source",
      session,
      "--line",
      2,
      "--quote",
      "全照建議",
      "--apply",
      code=2,
    )
    self.assertIn("already bound to imported:run-1:P1", piggyback["error"])
    self.assertEqual(sum(row["type"] == "decision" for row in self.rows()), 1)

  # ---- 邊界防爆、並發初始化與突變盲點回歸 ---------------------------------------------------

  def load_store_module(self):
    spec = importlib.util.spec_from_file_location("retro_store_mod", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

  def test_utf8_eof_append_and_invalid_utf8_in_store_or_packet_fail_cleanly(self):
    # S-BUG-1: raw_endswith_newline must not seek inside multibyte UTF-8 on TextIOWrapper.
    mod = self.load_store_module()
    cjk_file = self.new("cjk-tail.jsonl")
    cjk_file.write_text("中文結尾無換行", encoding="utf-8")
    with open(cjk_file, "r+", encoding="utf-8") as handle:
      handle.seek(0, os.SEEK_END)
      self.assertFalse(mod.raw_endswith_newline(handle))
      mod.append_rows(handle, [{"id": "issue:1", "type": "issue", "issue_id": "1", "title": "繁中"}])
    lines = cjk_file.read_text(encoding="utf-8").split("\n")
    self.assertEqual(lines[0], "中文結尾無換行")
    self.assertEqual(json.loads(lines[1])["title"], "繁中")

    # S-BUG-2: invalid UTF-8 in records.jsonl or packet.json must exit 2 with JSON error (no Traceback).
    bad_store = self.root / "bad-utf8-store"
    bad_store.mkdir()
    (bad_store / "records.jsonl").write_bytes(b'\xff\xfe{"id":"x","type":"issue"}\n')
    res_store = subprocess.run(
      [sys.executable, "-I", str(SCRIPT), "--store", str(bad_store), "list"],
      text=True, capture_output=True,
    )
    self.assertEqual(res_store.returncode, 2, res_store.stderr)
    self.assertNotIn("Traceback", res_store.stderr)
    self.assertIn("non-utf8", json.loads(res_store.stderr)["error"])

    bad_pkt = self.new("bad-utf8.json")
    bad_pkt.write_bytes(b"\xff\xfe{}")
    res_pkt = subprocess.run(
      [sys.executable, "-I", str(SCRIPT), "--store", str(self.root / "s-bad-pkt"), "ingest", "--packet", str(bad_pkt)],
      text=True, capture_output=True,
    )
    self.assertEqual(res_pkt.returncode, 2, res_pkt.stderr)
    self.assertNotIn("Traceback", res_pkt.stderr)
    self.assertIn("utf-8", json.loads(res_pkt.stderr)["error"])

  def test_packet_type_bounds_fresh_dry_run_conflict_and_concurrent_init(self):
    # S-BUG-3: non-list related_to / event.issue_ids, bool schema_version, and line=0 anchor (kills M-S01).
    bad_packets = [
      {
        "schema_version": True,
        "run": {"id": "r1", "source": "f", "status": "complete", "cutoff": WHEN},
        "issues": [], "discoveries": [], "events": [],
      },
      {
        "schema_version": 1,
        "run": {"id": "r1", "source": "f", "status": "complete", "cutoff": WHEN},
        "issues": [{"id": "i1", "title": "t", "related_to": 123}],
        "discoveries": [], "events": [],
      },
      {
        "schema_version": 1,
        "run": {"id": "r1", "source": "f", "status": "complete", "cutoff": WHEN},
        "issues": [{"id": "i1", "title": "t", "related_to": []}],
        "discoveries": [],
        "events": [{"id": "e1", "session": "s1", "event_at": WHEN, "verification": "uncertain",
                    "anchors": [], "review_sources": [], "scope": "s1", "issue_ids": None}],
      },
      {
        "schema_version": 1,
        "run": {"id": "r1", "source": "f", "status": "complete", "cutoff": WHEN},
        "issues": [{"id": "i1", "title": "t", "related_to": []}],
        "discoveries": [{"id": "d1", "issue_id": "i1", "source": {"path": str(self.lines("x")), "line": 0, "quote": "x"},
                         "verification": "pending", "review_sources": [], "scope": "s1"}],
        "events": [],
      },
    ]
    for idx, body in enumerate(bad_packets):
      with self.subTest(case=idx):
        p = self.new(f"bad-pkt-{idx}.json")
        dump(p, body)
        res = subprocess.run(
          [sys.executable, "-I", str(SCRIPT), "--store", str(self.root / f"bad-s-{idx}"), "ingest", "--packet", str(p)],
          text=True, capture_output=True,
        )
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertNotIn("Traceback", res.stderr)
        if idx == 3:
          self.assertIn("positive integer", json.loads(res.stderr)["error"])

    # S-BUG-4: fresh store dry-run ingest must catch conflicting duplicate discovery id inside one packet.
    note = self.lines("first line\nsecond line")
    dup_pkt = self.new("dup-disc.json")
    dump(dup_pkt, {
      "schema_version": 1,
      "run": {"id": "r-dup", "source": "f", "status": "complete", "cutoff": WHEN},
      "issues": [{"id": "i1", "title": "t", "related_to": []}],
      "discoveries": [
        {"id": "d1", "issue_id": "i1", "source": {"path": str(note), "line": 1, "quote": "first line"},
         "verification": "pending", "review_sources": [], "scope": "s1"},
        {"id": "d1", "issue_id": "i1", "source": {"path": str(note), "line": 2, "quote": "second line"},
         "verification": "pending", "review_sources": [], "scope": "s1"},
      ],
      "events": [],
    })
    err = self.cli("--store", self.root / "fresh-dup-store", "ingest", "--packet", dup_pkt, code=2)
    self.assertIn("conflicting entry id", err["error"])

    # S-BUG-5: concurrent first-time initialization of a brand-new store directory succeeds cleanly.
    conc_store = self.root / "concurrent-store"
    pkts = []
    for k in range(4):
      p = self.new(f"conc-{k}.json")
      dump(p, {
        "schema_version": 1,
        "run": {"id": f"r-conc-{k}", "source": "f", "status": "complete", "cutoff": WHEN},
        "issues": [{"id": f"i-conc-{k}", "title": f"title {k}", "related_to": []}],
        "discoveries": [], "events": [],
      })
      pkts.append(p)

    def run_one(pkt_path):
      return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--store", str(conc_store), "ingest", "--packet", str(pkt_path), "--apply"],
        text=True, capture_output=True,
      )

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
      results = list(pool.map(run_one, pkts))
    for res in results:
      self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
    listed = self.cli("--store", conc_store, "list")
    self.assertEqual(len(listed["issues"]), 4)

  def test_event_supplement_immutability_and_exact_timestamp_boundaries(self):
    # Kills M-S02 (session immutable) and M-S03 (event_at immutable).
    note = self.lines("anchor line")
    rev = self.lines("review line")
    base_pkt = self.new("ev-base.json")
    dump(base_pkt, {
      "schema_version": 1,
      "run": {"id": "r-ev-1", "source": "f", "status": "complete", "cutoff": WHEN},
      "issues": [{"id": "i1", "title": "t", "related_to": []}],
      "discoveries": [],
      "events": [{
        "id": "ep-1", "session": "s1", "event_at": WHEN,
        "anchors": [{"path": str(note), "line": 1, "quote": "anchor line"}],
        "verification": "confirmed",
        "review_sources": [{"path": str(rev), "line": 1, "quote": "review line"}],
        "scope": "s1", "issue_ids": ["i1"],
      }],
    })
    self.cli("ingest", "--packet", base_pkt, "--apply")

    for field, val, msg in (("session", "s2", "event session cannot change"), ("event_at", LATER, "event time cannot change")):
      with self.subTest(field=field):
        mut_pkt = self.new(f"ev-mut-{field}.json")
        body = json.loads(base_pkt.read_text(encoding="utf-8"))
        body["run"]["id"] = "r-ev-" + field
        body["events"][0][field] = val
        dump(mut_pkt, body)
        err = self.cli("ingest", "--packet", mut_pkt, "--apply", code=2)
        self.assertIn(msg, err["error"])

    # Kills M-S04 (event_time == effective_at is valid, not invalid), M-S05 (event_before_effective mismatch -> unchecked),
    # M-S06 (observe at == effective_at allowed), M-S07 (recurrence at == verdict.at does NOT set needs_rejudge),
    # and M-S08 (proposal decided_at == verdict.at counts).
    self.cli("decide", "--issue", "i1", "--action", "approve", "--source", self.human("approve i1", uuid="u-ev"),
             "--line", 1, "--quote", "approve i1", "--apply")
    cond = self.lines("cond line")
    self.cli("change", "--issue", "i1", "--id", "c-eq", "--effective-at", WHEN,
             "--source", cond, "--line", 1, "--quote", "cond line", "--condition", "kept", "--apply")

    # M-S06: observe at == effective_at must succeed.
    obs_src = self.lines("same second obs")
    done_obs = self.cli("observe", "--issue", "i1", "--id", "obs-eq", "--change", "c-eq",
                        "--outcome", "opportunity_met", "--at", WHEN,
                        "--source", obs_src, "--line", 1, "--quote", "same second obs", "--apply")
    self.assertEqual(done_obs["appended"], 1)

    # M-S04 & M-S05 via packet observation_proposals ingest:
    obs_pkt = self.new("obs-bounds.json")
    dump(obs_pkt, {
      "schema_version": 1,
      "run": {"id": "r-obs-bounds", "source": "f", "status": "complete", "cutoff": LATER},
      "issues": [], "discoveries": [], "events": [],
      "observation_proposals": [
        {
          "issue_id": "i1", "change_id": "c-eq", "outcome": "recurrence", "covered": "yes",
          "evidence": [{"session": "s1", "source_line": 1, "quote": "q-eq", "role": "action"}],
          "events": [{
            "observation_key": "k-eq|c-eq", "event_key": "k-eq", "change_id": "c-eq",
            "event_time": WHEN, "loaded": "loaded", "basis": "effective_time",
          }],
        },
        {
          "issue_id": "i1", "change_id": "c-eq", "outcome": "recurrence", "covered": "no",
          "evidence": [{"session": "s1", "source_line": 2, "quote": "q-mismatch", "role": "action"}],
          "events": [{
            "observation_key": "k-mis|c-eq", "event_key": "k-mis", "change_id": "c-eq",
            "event_time": LATER, "loaded": "not_loaded", "basis": "event_before_effective",
            "reason": "packet claimed before effective",
          }],
        },
      ],
    })
    self.cli("ingest", "--packet", obs_pkt, "--apply")
    latest_obs = {r["observation_id"]: r for r in self.cli("list", "--issue", "i1")["issues"][0]["records"]["observation_latest"]}
    self.assertEqual(latest_obs["k-eq|c-eq"]["outcome"], "recurrence")
    self.assertEqual(latest_obs["k-mis|c-eq"]["outcome"], "unchecked")

    # M-S07: verdict at LATER, recurrence at LATER (exact equality) -> needs_rejudge must be False.
    v_src = self.lines("verdict src")
    self.cli("verdict", "--change", "c-eq", "--verdict", "harmful", "--level", 2, "--model", "m", "--route", "r",
             "--runs", 10, "--old-recurrences", 6, "--new-recurrences", 2, "--source", v_src, "--line", 1,
             "--quote", "verdict src", "--by", "main", "--side-effects", "checked", "--at", LATER, "--apply")
    rec_same = self.lines("same second recurrence")
    self.cli("observe", "--issue", "i1", "--id", "obs-same-v", "--change", "c-eq",
             "--outcome", "recurrence", "--at", LATER,
             "--source", rec_same, "--line", 1, "--quote", "same second recurrence", "--apply")
    view = self.cli("list", "--issue", "i1")["issues"][0]["changes"][0]
    self.assertFalse(view["needs_rejudge"])

    # M-S08: proposal decided_at == verdict.at (LATER) stands and removes retract from open_proposals.
    human_same = self.human("reject retract at same sec", timestamp=LATER, uuid="u-same-sec")
    self.cli("proposal", "--kind", "retract", "--decision", "rejected", "--change", "c-eq",
             "--source", human_same, "--line", 1, "--quote", "reject retract at same sec", "--apply")
    harmful_item = next(x for x in self.cli("list", "--summary")["pending_decisions"]["harmful"] if x["change_id"] == "c-eq")
    self.assertEqual(harmful_item["open_proposals"], ["modify"])

  def test_kind_from_path_edges_and_make_hook_pending_boundaries(self):
    mod = self.load_store_module()
    # S-BUG-6: empty path, bare skills/SKILL.md, commands/.md, and nearest-dir priority.
    self.assertEqual(mod.kind_from_path(""), (None, None))
    self.assertEqual(mod.kind_from_path("."), (None, None))
    self.assertEqual(mod.kind_from_path("skills/SKILL.md"), (None, None))
    self.assertEqual(mod.kind_from_path("/a/commands/.md"), (None, None))
    self.assertEqual(mod.kind_from_path("/a/skills/demo/SKILL.md"), ("skill", "demo"))
    self.assertEqual(mod.kind_from_path("/a/skills/demo/scripts/run.sh"), ("script", None))

    rule_path = "/fake/rules/common/x.md"
    rule_quote = "always exclude huge dirs"
    rows = [
      {"id": "change:c1", "type": "change", "change_id": "c1", "issue_id": "i1", "effective_at": WHEN},
      {"id": "backfill:c1:1", "type": "backfill", "change_id": "c1", "issue_id": "i1",
       "kind": "always_on_rule", "source": {"path": rule_path, "line": 1, "quote": rule_quote}},
    ]
    # M-S09: missing audit_state degrades cleanly to audit-state-not-given.
    no_audit = mod.make_hook_pending(rows, None, None)
    self.assertEqual(no_audit["make_hook"], [])
    self.assertEqual(no_audit["make_hook_unchecked"], [{"reason": "audit-state-not-given"}])

    # S-BUG-7: malformed audit_query dict degrades cleanly instead of KeyError.
    orig_aq = mod.audit_query
    self.addCleanup(setattr, mod, "audit_query", orig_aq)
    mod.audit_query = lambda *a, **kw: {"found": True, "status": "ok"}
    malformed = mod.make_hook_pending(rows, "/fake/state", None)
    self.assertEqual(malformed["make_hook"], [])
    self.assertEqual(malformed["make_hook_unchecked"][0]["reason"], "malformed-audit-result")

    # M-S11: violating_sessions == 3 (exact threshold) triggers make_hook proposal.
    seen_since = []

    def fake_audit(_state, _repo, _item, since, _store=None):
      seen_since.append(since)
      return {
        "found": True, "status": "ok", "violating_sessions": 3, "coverage": {"sessions": 10},
        "violations": [
          {"session_id": f"s{i}", "event_time": f"2026-10-21T0{i}:00:00Z"} for i in range(1, 4)
        ],
      }

    mod.audit_query = fake_audit
    hit = mod.make_hook_pending(rows, "/fake/state", None)
    self.assertEqual(len(hit["make_hook"]), 1)
    self.assertEqual(hit["make_hook"][0]["violating_sessions"], 3)
    self.assertEqual(seen_since[-1], WHEN)

    # M-S10: prior rejection resets since to decided_at (> effective_at).
    rows_with_refusal = rows + [{
      "id": "proposal-decision:u1:make_hook:rule", "type": "proposal_decision",
      "proposal": "make_hook", "target_key": "rule:" + rule_path + "|" + rule_quote,
      "decision": "rejected", "decided_at": LATER,
    }]
    mod.make_hook_pending(rows_with_refusal, "/fake/state", None)
    self.assertEqual(seen_since[-1], LATER)

  def test_same_invariants_and_utf8_priority_and_newlines(self):
    from collections import OrderedDict
    import io

    mod = self.load_store_module()
    # same() preserves json.dumps semantics on int/str keys, OrderedDict, int/bool, int/float, and key order.
    self.assertTrue(mod.same({1: "a"}, {"1": "a"}))
    self.assertTrue(mod.same(OrderedDict(a=1), {"a": 1}))
    self.assertFalse(mod.same({"x": 1}, {"x": True}))
    self.assertFalse(mod.same({"x": 1}, {"x": 1.0}))
    self.assertTrue(mod.same({"a": 1, "b": 2}, {"b": 2, "a": 1}))

    # Invalid UTF-8 later in store (>300 KiB past line 1) still wins over damaged JSON on line 1.
    filler = (json.dumps({"id": "issue:x", "type": "issue", "issue_id": "x", "title": "t" * 200, "related_to": []}) + "\n").encode()
    payload = b"{bad\n" + filler * 1500 + b"\xff\n"
    store_dir = self.root / "utf8-priority"
    store_dir.mkdir()
    (store_dir / "records.jsonl").write_bytes(payload)
    res = self.run_cli("--store", str(store_dir), "list", "--summary")
    self.assertEqual(res.returncode, 2)
    self.assertIn("store contains non-utf8 bytes", res.stdout + res.stderr)

    # Also holds on a raw binary BytesIO stream where \xff is in the same chunk.
    with self.assertRaisesRegex(mod.Invalid, "store contains non-utf8 bytes"):
      mod.load_entries(io.BytesIO(b"{bad\n\xff\n"))

    # Line numbers preserve CRLF, standalone CR, and U+2028 inside JSON strings.
    nl_dir = self.root / "newlines-store"
    nl_dir.mkdir()
    ok1 = json.dumps({"id": "issue:1", "type": "issue", "title": "a b"})
    ok2 = json.dumps({"id": "issue:2", "type": "issue", "title": "c"})
    (nl_dir / "records.jsonl").write_bytes((ok1 + "\r\n" + ok2 + "\r{bad\n").encode("utf-8"))
    res_nl = self.run_cli("--store", str(nl_dir), "list", "--summary")
    self.assertEqual(res_nl.returncode, 2)
    self.assertIn("damaged store line 3", res_nl.stdout + res_nl.stderr)


if __name__ == "__main__":
  unittest.main()
