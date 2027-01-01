#!/usr/bin/env python3
"""CLI fixtures for the two known retrospective cross formats."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("retro-import.py")
CUTOFF = "2026-10-20T04:22:56Z"


def dump(path, value):
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def modern_cross():
  primary = {
    "id": "P1",
    "status": "CONFIRMED",
    "observation": "primary observation",
    "counterevidence": "primary counter",
    "cause_hypothesis": "primary cause",
    "environment_change_candidate": "do not apply",
    "source_finding_ids": ["kept-1"],
    "evidence": [{"session": "session-a", "source_line": 4, "quote": "kept line"}],
  }
  secondary = {
    "id": "S1",
    "observation": "secondary observation",
    "counterevidence": "secondary counter",
    "cause_hypothesis": "secondary cause",
    "environment_change_candidate": "leave it",
    "source_finding_ids": ["merged-1"],
    "evidence": [{"session": "session-b", "source_line": 8, "quote": "merged\nline"}],
  }
  return {
    "status": "complete",
    "patterns": [primary],
    "secondary_patterns": [secondary],
    "dispositions": [
      {"id": "kept-1", "verdict": "kept", "reason": "kept"},
      {"id": "merged-1", "verdict": "merged", "reason": "merged"},
      {"id": "rejected-1", "verdict": "rejected", "reason": "not represented"},
    ],
  }


def legacy_cross():
  return {
    "status": "complete_with_limitations",
    "coverage": {
      "retained_original_finding_ids": 2,
      "source_rejected_original_finding_ids": 1,
      "recommended_source_records": 1,
      "secondary_source_records": 1,
      "unaccounted_original_finding_ids": [],
    },
    "patterns": [
      {
        "id": "P1",
        "title": "legacy primary",
        "status": "resolved",
        "counterevidence": "legacy counter",
        "cause_hypothesis": "legacy cause",
        "environment_change_candidate": "already done",
        "source_records": [{"session": "old", "index": 0}],
      }
    ],
    "secondary_patterns": [
      {
        "id": "S01",
        "session": "old",
        "items": [[0, "-S01-F1", "window", "resolved", "secondary text"]],
        "counterevidence_boundary": "not a shared cause",
      }
    ],
    "rejected": [{"source_finding_ids": ["old-rejected"], "reason": "not a defect"}],
  }


class ImportCLI(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.addCleanup(self.tmp.cleanup)
    self.root = Path(self.tmp.name)

  def cli(self, *args, code=0):
    result = subprocess.run(
      [sys.executable, "-I", str(SCRIPT), *[str(arg) for arg in args]],
      text=True,
      capture_output=True,
    )
    self.assertEqual(result.returncode, code, result.stdout + result.stderr)
    payload = result.stdout if code == 0 else result.stderr
    self.assertNotIn("Traceback", result.stderr)
    return json.loads(payload)

  def run_dir(self, name, cross, plan, reviews=True, cross_at="validated/cross-session.json"):
    root = self.root / name
    dump(root / cross_at, cross)
    dump(root / plan, {"run_id": name, "cutoff": CUTOFF, "window_start": CUTOFF})
    if reviews:
      finding = {
        "id": "F1",
        "pattern_id": "P1",
        "verdict": "CONFIRMED",
        "evidence": [{"session": "session-a", "quote": "exact quote"}],
        "current_evidence": [{"path": "rule.md", "line": 4, "quote": "still open"}],
        "future_field": {"kept": True},
      }
      dump(root / "reports/verify-source.json", {"findings": [finding]})
      dump(
        root / "reports/verify-current.json",
        {"findings": [{**finding, "verdict": "UNCERTAIN"}]},
      )
    return root

  def test_modern_keeps_every_record_pending_and_reports_unrepresented(self):
    run = self.run_dir("modern", modern_cross(), "plan.json")
    out = self.root / "modern-packet.json"
    summary = self.cli("--run", run, "--out", out)
    packet = json.loads(out.read_text(encoding="utf-8"))
    self.assertEqual([item["id"] for item in packet["discoveries"]], ["modern:P1", "modern:S1"])
    self.assertEqual(packet["events"], [])
    self.assertEqual(packet["run"]["status"], "partial")
    self.assertNotIn("completion", packet)
    self.assertFalse((run / "completion.json").exists())
    originals = modern_cross()["patterns"] + modern_cross()["secondary_patterns"]
    for discovery, original in zip(packet["discoveries"], originals, strict=True):
      self.assertEqual(discovery["verification"], "pending")
      self.assertEqual(discovery["raw"], original)
      self.assertIn("counterevidence", discovery["raw"])
    self.assertEqual(summary["dispositions"]["counts"], {"kept": 1, "merged": 1, "rejected": 1})
    self.assertEqual(summary["dispositions"]["unrepresented_ids"], [])
    self.assertEqual(summary["dispositions"]["rejected_ids"], ["rejected-1"])
    self.assertEqual(packet["issues"][0]["title"], "primary observation")
    self.assertEqual(packet["run_metadata"]["raw_dispositions"], modern_cross()["dispositions"])
    review = packet["discoveries"][0]["raw_reviews"]["reviews"][0]
    self.assertEqual(review["finding"]["verdict"], "CONFIRMED")
    self.assertEqual(review["finding"]["evidence"][0]["quote"], "exact quote")
    self.assertEqual(review["finding"]["current_evidence"][0]["quote"], "still open")
    self.assertEqual(review["finding"]["future_field"], {"kept": True})
    self.assertGreaterEqual(review["line"], 1)
    self.assertEqual(packet["discoveries"][0]["verification"], "pending")
    self.assertEqual(packet["event_proposals"][0]["evidence"][0]["quote"], "exact quote")
    self.assertEqual(len(packet["event_proposals"]), 1)

  def test_legacy_top_level_cross_uses_directory_name_without_run_id(self):
    run = self.root / "legacy-run"
    dump(run / "validated" / "cross-session.json", legacy_cross())
    dump(run / "input-plan.json", {"cutoff": CUTOFF, "start": CUTOFF})
    out = self.root / "legacy-packet.json"
    summary = self.cli("--run", run, "--out", out)
    packet = json.loads(out.read_text(encoding="utf-8"))
    self.assertEqual(packet["run"]["id"], "legacy-run")
    self.assertEqual(summary["run_id_source"], "directory name")
    self.assertEqual(packet["discoveries"][0]["raw"]["title"], "legacy primary")
    self.assertEqual(packet["discoveries"][1]["raw"]["items"][0][4], "secondary text")
    self.assertTrue(all(item["verification"] == "pending" for item in packet["discoveries"]))
    self.assertEqual(summary["dispositions"]["record_counts"], {"recommended": 1, "secondary": 1})
    self.assertEqual(summary["dispositions"]["finding_counts"], {"retained": 2, "rejected": 1})
    self.assertEqual(packet["issues"][1]["title"], "secondary text")
    self.assertEqual(packet["run_metadata"]["raw_coverage"]["retained_original_finding_ids"], 2)
    self.assertEqual(
      packet["run_metadata"]["raw_rejected"][0]["source_finding_ids"], ["old-rejected"]
    )
    self.assertIn("review file absent", " ".join(summary["limitations"]))

  def test_issue_map_fixes_title_and_leaves_other_patterns_separate(self):
    run = self.run_dir("mapped", modern_cross(), "plan.json", reviews=False)
    issue_map = self.root / "map.json"
    dump(issue_map, {"P1": {"id": "stable-issue", "title": "fixed title"}})
    out = self.root / "mapped-packet.json"
    self.cli("--run", run, "--out", out, "--issue-map", issue_map)
    packet = json.loads(out.read_text(encoding="utf-8"))
    self.assertEqual(packet["issues"][0], {"id": "stable-issue", "title": "fixed title"})
    self.assertEqual(packet["issues"][1]["id"], "imported:mapped:S1")
    self.assertEqual(packet["discoveries"][0]["issue_id"], "stable-issue")

  def test_matched_issue_id_in_record_binds_without_external_map(self):
    cross = modern_cross()
    cross["patterns"][0]["matched_issue_id"] = "prior-issue-1"
    cross["patterns"][0]["matched_issue_title"] = "prior canonical title"
    run = self.run_dir("inline-mapped", cross, "plan.json", reviews=False)
    out = self.root / "inline-mapped-packet.json"
    self.cli("--run", run, "--out", out)
    packet = json.loads(out.read_text(encoding="utf-8"))
    self.assertEqual(packet["issues"][0], {"id": "prior-issue-1", "title": "prior canonical title"})
    self.assertEqual(packet["discoveries"][0]["issue_id"], "prior-issue-1")

  def test_missing_cross_missing_cutoff_and_existing_output_are_rejected(self):
    bare = self.root / "bare"
    bare.mkdir()
    missing = self.cli("--run", bare, "--out", self.root / "unused.json", code=2)
    self.assertIn("validated/cross-session.json", missing["error"])
    run = self.run_dir("no-cutoff", modern_cross(), "plan.json", reviews=False)
    (run / "plan.json").write_text("{}\n", encoding="utf-8")
    no_cutoff = self.cli("--run", run, "--out", self.root / "no-cutoff.json", code=2)
    self.assertIn("missing cutoff", no_cutoff["error"])
    self.assertFalse((self.root / "no-cutoff.json").exists())
    existing = self.root / "existing.json"
    existing.write_text("{}\n", encoding="utf-8")
    occupied = self.run_dir("occupied", modern_cross(), "plan.json", reviews=False)
    refused = self.cli("--run", occupied, "--out", existing, code=2)
    self.assertIn("overwrite", refused["error"])
    self.assertEqual(existing.read_text(encoding="utf-8"), "{}\n")

  def test_unknown_secondary_key_is_rejected_rather_than_zero(self):
    cross = modern_cross()
    cross["secondary_findings"] = cross.pop("secondary_patterns")
    run = self.run_dir("renamed", cross, "plan.json", reviews=False)
    out = self.root / "renamed.json"
    self.cli("--run", run, "--out", out)
    packet = json.loads(out.read_text(encoding="utf-8"))
    self.assertEqual(len(packet["discoveries"]), 2)
    alien = dict(cross)
    alien.pop("secondary_findings")
    alien["secondary_notes"] = [{"id": "N1"}]
    other = self.run_dir("alien", alien, "plan.json", reviews=False)
    error = self.cli("--run", other, "--out", self.root / "alien.json", code=2)
    self.assertIn("secondary_patterns", error["error"])
    self.assertFalse((self.root / "alien.json").exists())

  def test_partial_status_does_not_write_completion_or_change_the_run(self):
    run = self.run_dir("partial", modern_cross(), "plan.json", reviews=False)
    before = sorted(path.relative_to(run).as_posix() for path in run.rglob("*"))
    out = self.root / "partial.json"
    summary = self.cli("--run", run, "--out", out)
    packet = json.loads(out.read_text(encoding="utf-8"))
    after = sorted(path.relative_to(run).as_posix() for path in run.rglob("*"))
    self.assertEqual(before, after)
    self.assertEqual(packet["run"]["status"], "partial")
    self.assertEqual(summary["events"], 0)
    self.assertNotIn("completion", json.dumps(packet))

  def test_line_separator_stays_on_its_file_line_and_naive_cutoff_is_rejected(self):
    cross = modern_cross()
    cross["patterns"][0]["observation"] = "before after"
    run = self.run_dir("lines", cross, "plan.json", reviews=False)
    target = run / "validated" / "cross-session.json"
    target.write_text(target.read_text(encoding="utf-8").replace("\\u2028", " "), encoding="utf-8")
    out = self.root / "lines.json"
    self.cli("--run", run, "--out", out)
    packet = json.loads(out.read_text(encoding="utf-8"))
    self.assertIn(" ", packet["discoveries"][0]["raw"]["observation"])
    self.assertEqual(packet["discoveries"][0]["source"]["quote"], '"P1"')
    naive = self.run_dir("naive", modern_cross(), "plan.json", reviews=False)
    naive.joinpath("plan.json").write_text(
      json.dumps({"run_id": "naive", "cutoff": "2026-10-20T04:22:56"}) + "\n",
      encoding="utf-8",
    )
    error = self.cli("--run", naive, "--out", self.root / "naive.json", code=2)
    self.assertIn("timezone", error["error"])
    self.assertNotIn("Traceback", json.dumps(error))

  def test_empty_candidate_lists_keep_tracking_observations_unconfirmed(self):
    observation = {
      "issue_id": "tracked-issue",
      "change_id": "change-1",
      "outcome": "opportunity_met",
      "evidence": [{"session": "session-a", "source_line": 3, "quote": "did the thing"}],
      "limitations": "one window only",
    }
    cross = {
      "status": "complete",
      "patterns": [],
      "secondary_patterns": [],
      "dispositions": [],
      "tracking_observations": [observation],
    }
    run = self.run_dir("empty", cross, "plan.json", reviews=False)
    out = self.root / "empty.json"
    summary = self.cli("--run", run, "--out", out)
    packet = json.loads(out.read_text(encoding="utf-8"))
    self.assertEqual(packet["discoveries"], [])
    self.assertEqual(packet["issues"], [])
    self.assertEqual(packet["events"], [])
    self.assertEqual(summary["dispositions"]["total"], 0)
    self.assertEqual(summary["dispositions"]["unrepresented_ids"], [])
    self.assertEqual(packet["run_metadata"]["tracking_observations"], [observation])
    self.assertEqual(packet["observation_proposals"], [observation])
    self.assertNotIn("confirmed", json.dumps(packet["observation_proposals"]))


  # ---- ticket 04: the packet hands cross observations and destinations to the store ----------

  def tracked_cross(self):
    """Empty candidate lists plus three tracked events: kept, reclassified, rejected (rejected not in the output)."""
    def event(key, at, loaded="loaded"):
      return {
        "session": "session-a", "change_id": "change-1", "event_key": key, "event_key_kind": "tool_call_id",
        "observation_key": key + "|change-1", "source_line": 3, "event_time": at, "loaded": loaded,
        "basis": "instructions_attachment", "load_line": None, "load_time": None, "reason": None,
      }

    def observation(outcome, key, at, quote):
      item = event(key, at)
      return {
        "issue_id": "tracked-issue", "change_id": "change-1", "outcome": outcome,
        "evidence": [{"session": "session-a", "source_line": 3, "quote": quote, "role": "action", "event_time": at}],
        "events": [item],
      }

    return {
      "status": "complete",
      "patterns": [],
      "secondary_patterns": [],
      "dispositions": [],
      "tracking_observations": [
        observation("recurrence", "toolu_K", "2026-10-20T03:00:00Z", "kept quote"),
        observation("unreviewed", "toolu_R", "2026-10-20T03:10:00Z", "reclassified quote"),
      ],
      "tracking_dispositions": [
        {"observation_key": "toolu_K|change-1", "disposition": "kept"},
        {"observation_key": "toolu_R|change-1", "disposition": "reclassified", "to_outcome": "unreviewed",
         "reason": "only a listing"},
        {"observation_key": "toolu_X|change-1", "disposition": "rejected", "reason": "hook did not run"},
      ],
    }

  def test_packet_carries_the_cross_destinations_next_to_the_observations(self):
    cross = self.tracked_cross()
    run = self.run_dir("tracked", cross, "plan.json", reviews=False)
    out = self.root / "tracked.json"
    self.cli("--run", run, "--out", out)
    packet = json.loads(out.read_text(encoding="utf-8"))
    self.assertEqual(packet["observation_proposals"], cross["tracking_observations"])
    self.assertEqual(packet["tracking_dispositions"], cross["tracking_dispositions"])
    # A cross report from before ticket 03 has none, and the packet says so with an empty list.
    old = self.run_dir("untracked", modern_cross(), "plan.json")
    old_out = self.root / "untracked.json"
    self.cli("--run", old, "--out", old_out)
    self.assertEqual(json.loads(old_out.read_text(encoding="utf-8"))["tracking_dispositions"], [])

  # ---- real-data fixes: the packet is built from the validated cross report (F2) ------------

  def test_packet_reads_the_validated_cross_report_not_the_model_draft(self):
    validated = self.tracked_cross()
    draft = json.loads(json.dumps(validated))
    for observation in draft["tracking_observations"]:
      del observation["events"]
    draft["tracking_observations"][0]["outcome"] = "not_applicable"
    run = self.run_dir("two-copies", validated, "plan.json", reviews=False)
    dump(run / "reports" / "cross-session.json", draft)
    out = self.root / "two-copies.json"
    self.cli("--run", run, "--out", out)
    packet = json.loads(out.read_text(encoding="utf-8"))
    self.assertEqual(packet["observation_proposals"], validated["tracking_observations"])
    self.assertTrue(all(item["events"] for item in packet["observation_proposals"]))
    self.assertEqual(packet["run"]["source"], str((run / "validated" / "cross-session.json").resolve()))

  def test_missing_validated_cross_report_is_an_error_not_a_fallback_to_the_draft(self):
    run = self.run_dir("draft-only", modern_cross(), "plan.json", reviews=False, cross_at="reports/cross-session.json")
    out = self.root / "draft-only.json"
    error = self.cli("--run", run, "--out", out, code=2)
    self.assertIn("validated/cross-session.json", error["error"])
    self.assertFalse(out.exists())
    # Positive control: the same cross report in the validated place is accepted.
    ok = self.run_dir("validated-only", modern_cross(), "plan.json", reviews=False)
    self.cli("--run", ok, "--out", self.root / "validated-only.json")
    self.assertTrue((self.root / "validated-only.json").exists())

  def test_destinations_that_are_not_a_list_leave_tracking_out_and_say_so(self):
    cross = self.tracked_cross()
    cross["tracking_dispositions"] = {"observation_key": "x"}
    run = self.run_dir("bad-destinations", cross, "plan.json", reviews=False)
    out = self.root / "bad-destinations.json"
    self.cli("--run", run, "--out", out)
    packet = json.loads(out.read_text(encoding="utf-8"))
    self.assertEqual((packet["observation_proposals"], packet["tracking_dispositions"]), ([], []))
    self.assertIn("tracking_dispositions is not a list; 2 tracking observations left out", json.dumps(packet))

  def seeded_store(self):
    """A store with one approved issue and one change effective at 2026-10-20T01:00:00Z, built through the CLI."""
    store = self.root / "store"
    base = self.root / "base-packet.json"
    anchor = self.root / "anchor.txt"
    anchor.write_text("base source line\n", encoding="utf-8")
    dump(base, {
      "schema_version": 1,
      "run": {"id": "base", "source": "fixture", "status": "partial", "cutoff": CUTOFF},
      "issues": [{"id": "tracked-issue", "title": "tracked", "related_to": []}],
    })
    human = self.root / "human.jsonl"
    human.write_text(json.dumps({
      "type": "user", "timestamp": CUTOFF, "uuid": "u-1", "message": {"role": "user", "content": "approve it"},
    }) + "\n", encoding="utf-8")
    self.store("--store", store, "ingest", "--packet", base, "--apply")
    self.store("--store", store, "decide", "--issue", "tracked-issue", "--action", "approve",
               "--source", human, "--line", 1, "--quote", "approve it", "--apply")
    self.store("--store", store, "change", "--issue", "tracked-issue", "--id", "change-1",
               "--effective-at", "2026-10-20T01:00:00Z", "--source", anchor, "--line", 1,
               "--quote", "base source line", "--condition", "kept next time", "--apply")
    return store

  def stored_rows(self, store):
    return [json.loads(line) for line in (store / "records.jsonl").read_text(encoding="utf-8").split("\n") if line]

  def test_imported_packet_ingests_into_observation_records(self):
    store = self.seeded_store()
    run = self.run_dir("e2e", self.tracked_cross(), "plan.json", reviews=False)
    out = self.root / "e2e-packet.json"
    self.cli("--run", run, "--out", out)
    summary = self.store("--store", store, "ingest", "--packet", out, "--apply")
    counts = summary["observations"]
    self.assertEqual({k: counts[k] for k in ("new", "replayed", "supplemented", "corrected")},
                     {"new": 2, "replayed": 0, "supplemented": 0, "corrected": 0})
    self.assertEqual(counts["rejected"], [{"observation_key": "toolu_X|change-1", "reason": "hook did not run"}])
    stored = {row["observation_id"]: row["outcome"] for row in self.stored_rows(store) if row["type"] == "observation"}
    self.assertEqual(stored, {"toolu_K|change-1": "recurrence", "toolu_R|change-1": "unreviewed"})
    again = self.store("--store", store, "ingest", "--packet", out, "--apply")
    self.assertEqual(again["appended"], 0)
    self.assertEqual(again["observations"]["new"], 0)

  def test_roles_pass_through_the_packet_and_context_lands_as_supplementary_evidence(self):
    cross = self.tracked_cross()
    stop = {"session": "session-a", "source_line": 5, "quote": "stop the search", "role": "context",
            "event_key": "toolu_K", "event_time": "2026-10-20T03:00:00Z"}
    cross["tracking_observations"][0]["evidence"].append(stop)
    run = self.run_dir("roles", cross, "plan.json", reviews=False)
    out = self.root / "roles-packet.json"
    self.cli("--run", run, "--out", out)
    packet = json.loads(out.read_text(encoding="utf-8"))
    evidence = packet["observation_proposals"][0]["evidence"]
    self.assertEqual([point["role"] for point in evidence], ["action", "context"])
    self.assertEqual(evidence[1]["event_key"], "toolu_K")
    store = self.seeded_store()
    counts = self.store("--store", store, "ingest", "--packet", out, "--apply")["observations"]
    self.assertEqual({k: counts[k] for k in ("new", "supplemented")}, {"new": 2, "supplemented": 1})
    rows = self.stored_rows(store)
    self.assertEqual({row["observation_id"] for row in rows if row["type"] == "observation"},
                     {"toolu_K|change-1", "toolu_R|change-1"})
    context = [row for row in rows if row["type"] == "observation_evidence"]
    self.assertEqual([(row["observation_id"], row["evidence"]["quote"], row["evidence"]["role"]) for row in context],
                     [("toolu_K|change-1", "stop the search", "context")])

  def test_a_cross_report_without_roles_imports_as_legacy_observations(self):
    cross = self.tracked_cross()
    for point in cross["tracking_observations"][1]["evidence"]:
      del point["role"]
    run = self.run_dir("old-format", cross, "plan.json", reviews=False)
    out = self.root / "old-format-packet.json"
    self.cli("--run", run, "--out", out)
    store = self.seeded_store()
    counts = self.store("--store", store, "ingest", "--packet", out, "--apply")["observations"]
    self.assertEqual({k: counts[k] for k in ("new", "replayed", "supplemented", "corrected")},
                     {"new": 1, "replayed": 0, "supplemented": 0, "corrected": 0})
    self.assertEqual(counts["legacy"], {"new": 1, "replayed": 0, "supplemented": 0})
    observations = [row for row in self.stored_rows(store) if row["type"] == "observation"]
    self.assertEqual({row["observation_id"] for row in observations if "event_time" in row}, {"toolu_K|change-1"})
    self.assertEqual([row["outcome"] for row in observations if "event_time" not in row], ["unreviewed"])

  def test_store_flag_syncs_existing_issue_metadata_and_ignores_unverified_matched_issue_id(self):
    store = self.root / "store-sync"
    seed = self.root / "seed-packet.json"
    dump(seed, {
      "schema_version": 1,
      "run": {"id": "seed", "source": "fixture", "status": "partial", "cutoff": CUTOFF},
      "issues": [
        {"id": "sibling-issue", "title": "sibling"},
        {"id": "existing-issue", "title": "canonical store title", "related_to": ["sibling-issue"]},
      ],
    })
    self.store("--store", store, "ingest", "--packet", seed, "--apply")
    cross = modern_cross()
    # P1 uses inline matched_issue_id with wrong model title; S1 uses unverified matched_issue_id.
    cross["patterns"][0]["matched_issue_id"] = "existing-issue"
    cross["patterns"][0]["matched_issue_title"] = "drifted model title"
    cross["secondary_patterns"][0]["matched_issue_id"] = "hallucinated-issue-99"
    run = self.run_dir("store-checked", cross, "plan.json", reviews=False)
    out = self.root / "store-checked-packet.json"
    summary = self.cli("--run", run, "--out", out, "--store", store)
    packet = json.loads(out.read_text(encoding="utf-8"))
    self.assertEqual(
      packet["issues"][0],
      {"id": "existing-issue", "title": "canonical store title", "related_to": ["sibling-issue"]},
    )
    self.assertEqual(packet["discoveries"][0]["issue_id"], "existing-issue")
    self.assertEqual(packet["discoveries"][1]["issue_id"], "imported:store-checked:S1")
    self.assertIn("unverified matched_issue_id ignored: S1 -> hallucinated-issue-99", summary["limitations"])
    # Ingest into store succeeds with zero conflicting entry id error.
    ingest_res = self.store("--store", store, "ingest", "--packet", out, "--apply")
    self.assertGreaterEqual(ingest_res["appended"], 1)
    # String-only --issue-map also inherits canonical title + related_to from --store.
    map_file = self.root / "str-map.json"
    dump(map_file, {"P1": "existing-issue"})
    out2 = self.root / "str-mapped-packet.json"
    self.cli("--run", run, "--out", out2, "--issue-map", map_file, "--store", store)
    packet2 = json.loads(out2.read_text(encoding="utf-8"))
    self.assertEqual(
      packet2["issues"][0],
      {"id": "existing-issue", "title": "canonical store title", "related_to": ["sibling-issue"]},
    )

  def test_low_harm_deferred_imports_as_pending_discovery_and_replays_idempotently(self):
    cross = modern_cross()
    cross["low_harm_deferred"] = [{
      "id": "L1",
      "downgrade_criterion": "N1",
      "positive_no_harm_evidence": "All 4 attempts blocked by existing safety lock with zero leak.",
      "source_sessions": ["sess-a", "sess-b", "sess-c", "sess-d"],
      "source_finding_ids": ["s03-u01-F1"],
      "observation": "Blocked sensitive-file attempts",
      "impact": "none",
      "evidence": [],
      "counterevidence": "",
    }]
    cross["dispositions"].append({"id": "s03-u01-F1", "verdict": "kept", "reason": "deferred low harm"})
    run = self.run_dir("deferred-run", cross, "plan.json", reviews=False)
    out = self.root / "deferred-packet.json"
    summary = self.cli("--run", run, "--out", out)
    self.assertEqual(summary["dispositions"]["unrepresented_ids"], [])
    packet = json.loads(out.read_text(encoding="utf-8"))
    deferred_disc = [d for d in packet["discoveries"] if d["id"] == "deferred-run:L1"]
    self.assertEqual(len(deferred_disc), 1)
    self.assertEqual(deferred_disc[0]["verification"], "pending")
    self.assertEqual(deferred_disc[0]["raw_reviews"]["role"], "low_harm_deferred")
    self.assertEqual(deferred_disc[0]["raw_reviews"]["downgrade_criterion"], "N1")
    self.assertEqual(deferred_disc[0]["raw"]["source_sessions"], ["sess-a", "sess-b", "sess-c", "sess-d"])
    store = self.root / "deferred-store"
    first = self.store("--store", store, "ingest", "--packet", out, "--apply")
    self.assertGreaterEqual(first["appended"], 1)
    second = self.store("--store", store, "ingest", "--packet", out, "--apply")
    self.assertEqual(second["appended"], 0)

  def store(self, *args):
    result = subprocess.run(
      [sys.executable, "-I", str(Path(__file__).with_name("retro-store.py")), *[str(arg) for arg in args]],
      text=True, capture_output=True,
    )
    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
    return json.loads(result.stdout)


if __name__ == "__main__":
  unittest.main()
