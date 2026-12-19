#!/usr/bin/env python3
"""Acceptance tests at the local retrospective CLI seam; fixtures never call agents."""

import copy
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from ccsi_test_fixture import UNAVAILABLE, ccsi_calls, ccsi_env, expected_calls

SCRIPT = Path(__file__).with_name("session-retro.py")
NOW = "2026-10-20T12:00:00+08:00"
RECENT = "2026-10-20T01:00:00Z"
OLD = "2026-10-18T01:00:00Z"


def user(text="human request", timestamp=RECENT, **fields):
  return {"type": "user", "timestamp": timestamp, "promptSource": "typed",
          "origin": {"kind": "human"}, "message": {"role": "user", "content": text}, **fields}


def assistant(text="answer", timestamp=RECENT, **fields):
  return {"type": "assistant", "timestamp": timestamp,
          "message": {"role": "assistant", "content": text}, **fields}


def dump(path, value):
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")


class RetroCLI(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.addCleanup(self.tmp.cleanup)
    self.root = Path(self.tmp.name).resolve()
    self.projects = self.root / "projects"
    self.projects.mkdir()
    self.reports = self.root / "reports"
    self.reports.mkdir()
    self.serial = 0

  def new(self, name):
    self.serial += 1
    return self.root / f"{name}-{self.serial}"

  def cli(self, *args, code=0, home=None):
    env = ccsi_env(self.root, root=self.projects) if args[0] == "inventory" else dict(os.environ)
    if home is not None:
      env["HOME"] = str(home)
    result = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), *map(str, args)],
                            text=True, capture_output=True, env=env)
    self.assertEqual(result.returncode, code, result.stdout + result.stderr)
    return json.loads(result.stdout)

  def source(self, name, records, project="work"):
    path = self.projects / project / f"{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps({"sessionId": name, **row}, ensure_ascii=False)
                              for row in records) + "\n", encoding="utf-8")
    return path

  def inventory(self):
    out = self.new("inventory")
    result = self.cli("inventory", "--projects-root", self.projects,
                      "--reports-root", self.reports, "--out", out, "--now", NOW)
    self.assertEqual(Path(result["inventory_path"]), out / "inventory.json")
    return out / "inventory.json", json.loads((out / "inventory.json").read_text())

  def prepare(self, records=None, **options):
    if records is not None:
      self.source("human", records)
    inventory, _ = self.inventory()
    out = self.new("run")
    args = ["prepare", "--inventory", inventory, "--out", out, "--window", "day"]
    for key, value in options.items():
      args += ["--" + key.replace("_", "-"), value]
    summary = self.cli(*args)
    self.assertTrue(summary["confirmation_required"])
    plan = json.loads(Path(summary["plan_path"]).read_text())
    self.assertEqual(plan["schema_version"], 1)
    return out / "plan.json", plan

  def stage(self, plan, name, code=0, critic_parts=None):
    args = ["stage-args", "--plan", plan, "--stage", name]
    if critic_parts is not None:
      args += ["--critic-parts", critic_parts]
    return self.cli(*args, code=code)

  def validate(self, plan, stage, transcripts, code=0, critic_parts=None):
    args = ["validate", "--plan", plan, "--stage", stage]
    for path in transcripts:
      args += ["--transcript-dir", path]
    if critic_parts is not None:
      args += ["--critic-parts", critic_parts]
    return self.cli(*args, code=code)

  def retro(self):
    spec = importlib.util.spec_from_file_location("session_retro_fixture", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

  def composition_agent(self, name, reads, report_path, report, write=True):
    folder = self.root / name
    folder.mkdir(parents=True, exist_ok=True)
    rows = []
    for index, path in enumerate(reads):
      tool_id = f"read-{name}-{index}"
      content = path.read_text(encoding="utf-8")
      rows.append(assistant([{"type": "tool_use", "id": tool_id, "name": "Read",
                             "input": {"file_path": str(path)}}]))
      rows.append(user([{"type": "tool_result", "tool_use_id": tool_id,
                         "content": "\n".join(f"{line}\t{text}" for line, text in enumerate(content.split("\n"), 1))}]))
    dump(report_path, report)
    if write:
      rows.append(assistant([{"type": "tool_use", "id": f"write-{name}", "name": "Write",
                             "input": {"file_path": str(report_path), "content": json.dumps(report)}}]))
      rows.append(user([{"type": "tool_result", "tool_use_id": f"write-{name}", "content": "created"}]))
    (folder / "agent-fixture.jsonl").write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in rows), encoding="utf-8")
    return folder

  def composition_fixture(self, analyst_reads=True, with_pattern=False, issue_index=False, index_read=True):
    retro = self.retro()
    run = self.root / "composition-run"
    (run / "reports").mkdir(parents=True)
    (run / "validated").mkdir()
    index_reads = []
    if issue_index:
      index_path = run / "issue-index.jsonl"
      index_path.write_text(json.dumps({"id": "I1", "title": "t", "decision": None, "sessions": 1, "sessions_since_decision": 1}) + "\n", encoding="utf-8")
      synthesis_index = run / "issue-index-synthesis.jsonl"
      synthesis_index.write_text(index_path.read_text(encoding="utf-8"), encoding="utf-8")
      index_reads = [index_path] if index_read else []
      synthesis_index_reads = [synthesis_index] if index_read else []
    else:
      synthesis_index_reads = []
    plan = {"schema_version": 1, "run_id": run.name, "scope": "all", "sessions": [],
            "models": {}, "concurrency": 1, "focus": "test", "depth": "full",
            "window_start": RECENT, "cutoff": NOW, "references": [], "effort": "high"}
    dump(run / "plan.json", plan)
    dump(run / "canonical.json", {"human": [{"source_line": 1, "event_time": RECENT, "scope": "window", "text": "evidence"}]})
    binding = {"plan": plan}
    for stage in ("reading", "session-merge"):
      dump(run / f"validation-{stage}.json", {"schema_version": 1, "run_id": run.name,
        "stage": stage, "pass": True, "binding": binding, "units": [],
        "counts": {"expected": 0, "passed": 0, "failed": 0}, "reusable_units": []})
    source_path = run / "reports" / "source.json"
    source = {"unit": "source", "session": "cross-session", "status": "complete",
              "findings": [], "patterns": [], "secondary_patterns": [], "dispositions": []}
    if with_pattern:
      source["patterns"] = [{"id": "P1", "source_finding_ids": [], "evidence": [], "counterevidence": "bounded"}]
    dump(source_path, source)
    partition_path = run / "cross-partition.json"
    dump(partition_path, {"plan": str(run / "plan.json"), "source_count": 1,
                          "items": [{"unit": "cross-b01", "input_reports": [str(source_path)], "records": 0}]})
    tracking_path = run / "tracking-context.json"
    dump(tracking_path, {})
    analyst_path = run / "reports" / "cross-b01.json"
    analyst_report = {"unit": "cross-b01", "session": "cross-session", "status": "complete",
                      "patterns": [], "secondary_patterns": [], "dispositions": []}
    if with_pattern:
      analyst_report["patterns"] = [{"id": "cross-b01-P1", "source_finding_ids": [], "evidence": [], "counterevidence": "bounded"}]
    analyst_dir = self.composition_agent("analyst-writer", [partition_path, tracking_path, source_path] + index_reads if analyst_reads else [], analyst_path, analyst_report)
    if not analyst_reads:
      reader_dir = self.composition_agent("analyst-reader", [partition_path, tracking_path, source_path], analyst_path, analyst_report, write=False)
    else:
      reader_dir = None
    synthesis_path = run / "cross-synthesis-packet.json"
    dump(synthesis_path, {"session": "cross-session", "purpose": "no final approval", "batches": [{
      "unit": "cross-b01", "patterns": analyst_report["patterns"], "dispositions": [], "limitations": []}]})
    partial_path = run / "reports" / "cross-session.json"
    partial = {"unit": "cross-session", "session": "cross-session", "status": "partial",
               "patterns": [], "secondary_patterns": [], "dispositions": [],
               "tracking_observations": [], "tracking_dispositions": []}
    final_dir = self.composition_agent("final-writer", [synthesis_path, tracking_path] + synthesis_index_reads, partial_path, partial)
    remaining_path = run / "cross-final-remaining.json"
    dump(remaining_path, {"existing_patterns": [], "existing_secondary_patterns": [],
      "pending_candidates": [], "pending_prior_rejections": [], "all_source_ids": []})
    decision_artifacts = []
    for index in range(1, 7):
      unit = f"cross-decide-{index:02d}"
      input_path = run / f"{unit}-input.json"
      report_path = run / "reports" / f"{unit}.json"
      dump(input_path, {"unit": unit, "existing_patterns": [], "existing_secondary_patterns": [], "candidates": []})
      decision_report = {"unit": unit, "status": "complete", "decisions": [], "new_groups": [], "limitations": []}
      directory = self.composition_agent(f"{unit}-writer", [input_path], report_path, decision_report)
      decision_artifacts.append({"unit": unit, "input_path": str(input_path), "report_path": str(report_path),
                                 "transcript_dirs": [str(directory)]})
    taxonomy_input_path = run / "cross-taxonomy-input.json"
    dump(taxonomy_input_path, {"existing_patterns": [], "existing_secondary_patterns": [], "groups": []})
    taxonomy_path = run / "reports" / "cross-taxonomy.json"
    taxonomy_report = {"unit": "cross-taxonomy", "status": "complete", "mapping": [], "definitions": [], "limitations": []}
    taxonomy_dir = self.composition_agent("taxonomy-writer", [taxonomy_input_path], taxonomy_path, taxonomy_report)
    transfer_path = run / "cross-tracking-transfer.json"
    dump(transfer_path, {"tracking_observations": [], "tracking_dispositions": []})
    manifest = {"schema_version": 1, "kind": "cross-composition", "run_id": run.name, "run_path": str(run),
      "plan_path": str(run / "plan.json"), "source_partition": str(partition_path), "tracking_context": str(tracking_path),
      "partial_report": str(partial_path), "output_report": "reports/cross-composed.json",
      "analyst_artifacts": [{"unit": "cross-b01", "input_reports": [str(source_path)],
        "input_packets": [str(partition_path), str(tracking_path)], "report_path": str(analyst_path),
        "transcript_dirs": [str(analyst_dir)] + ([str(reader_dir)] if reader_dir else [])}],
      "semantic_artifacts": {"synthesis_packet": str(synthesis_path), "remaining": str(remaining_path),
        "taxonomy_input": str(taxonomy_input_path), "taxonomy_artifact": {"unit": "cross-taxonomy", "report_path": str(taxonomy_path), "transcript_dirs": [str(taxonomy_dir)]},
        "decision_artifacts": decision_artifacts, "tracking_transfer": str(transfer_path)},
      "final_artifact": {"unit": "cross-session", "report_path": str(partial_path), "transcript_dirs": [str(final_dir)]}}
    manifest_path = run / "composition-manifest.json"
    dump(manifest_path, manifest)
    return retro, run, manifest_path, plan

  def report(self, item, findings=None, **extra):
    return {"session": item.get("session", "cross-session"), "unit": item["unit"], "status": "complete",
            "source_document": item.get("source_document"),
            "findings": [] if findings is None else findings, **extra}

  def transcript(self, item, report, omit=(), prefix="", reads=None, write=True, alias=None):
    folder = self.new("transcripts")
    folder.mkdir()
    rows = []
    packet = json.loads(Path(item["packet_path"]).read_text()) if "packet_path" in item else {}
    pages = packet.get("pages", []) + packet.get("request_index_pages", [])
    paths = [Path(page["path"] if isinstance(page, dict) else page) for page in pages]
    if reads is not None:
      paths = [Path(path) for path in reads]
    for n, path in enumerate(paths):
      if str(path) in {str(x) for x in omit}:
        continue
      content = path.read_text()
      # Read ranges can overlap; validation must union actual returned lines, including Unicode separators.
      lines = content.split("\n")
      halfway = max(1, len(lines) // 2)
      for part, (start, chunk) in enumerate([(1, lines[:halfway]), (halfway + 1, lines[halfway:])]):
        tid = f"read-{n}-{part}"
        rows.append(assistant([{"type": "tool_use", "id": tid, "name": "Read",
                                "input": {"file_path": str(path), "offset": start, "limit": len(chunk)}}]))
        text = prefix + "\n".join(f"{start + j}\t{line}" for j, line in enumerate(chunk))
        rows.append(user([{"type": "tool_result", "tool_use_id": tid, "content": text}]))
    report_path = Path(alias) if alias else Path(item["report_path"])
    dump(report_path, report)
    if write:
      rows.append(assistant([{"type": "tool_use", "id": "write", "name": "Write",
                              "input": {"file_path": str(report_path), "content": json.dumps(report)}}]))
      rows.append(user([{"type": "tool_result", "tool_use_id": "write", "content": "File created successfully"}]))
    (folder / "agent-fixture.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows))
    return folder

  def read_pass(self, path, findings=None):
    items = self.stage(path, "reading")["items"]
    dirs = [self.transcript(item, self.report(item, findings)) for item in items]
    self.validate(path, "reading", dirs)
    return items, dirs

  def test_inventory_classifies_whole_sessions_activity_and_aliases(self):
    self.source("typed", [user()])
    self.source("queued", [{"type": "attachment", "timestamp": RECENT,
                            "attachment": {"type": "queued_command", "prompt": "queued human"}}])
    self.source("slash", [user("<command-name>/help</command-name>", promptSource=None)])
    self.source("resumed", [user("sdk setup", promptSource="sdk"), user("human resume")])
    self.source("worker", [user("terminal work", promptSource="sdk", origin={"kind": "terminal-worker"}), user()])
    self.source("sdk", [user(promptSource="sdk"),
                        {"type": "attachment", "timestamp": RECENT,
                         "attachment": {"type": "queued_command", "prompt": "<task-notification>\nhook notice"}}])
    self.source("unknown", [user(promptSource=None, origin={})])
    self.source("eval", [user(isSynthetic=True)])
    self.source("forward", [user("[main] forwarded", cwd=str(self.root / "worker-cwd"))])
    self.source("child", [user(isSidechain=True)])
    self.source("metadata-new", [user(timestamp=OLD), {"type": "file-history-snapshot", "timestamp": RECENT}])
    self.source("future", [user(timestamp="2026-10-20T04:00:01Z")])
    self.source("boundary", [user(timestamp="2026-10-19T12:00:00+08:00")])
    self.source("nested", [user()], project="work/deeper")
    (self.projects / "alias").symlink_to(self.projects / "work", target_is_directory=True)
    inv_path, data = self.inventory()
    self.assertEqual(data["options"]["day"]["sessions_count"], 5)
    self.assertEqual(data["options"]["day"]["forwarded_sessions_count"], 1)
    self.assertEqual(data["options"]["day"]["forwarded_sessions"], ["forward"])
    included = {r["session"] for r in data["sessions"] if r["classification"] == "human"}
    self.assertIn("resumed", included)
    self.assertNotIn("sdk", included)
    self.assertEqual(next(r for r in data["sessions"] if r["session"] == "slash")["slash_only"], True)
    self.assertIn("unknown", {r["session"] for r in data["unknown"]})
    self.assertIn("worker", {r["session"] for r in data["excluded"]})
    self.assertIn("sdk", {r["session"] for r in data["excluded"]})
    self.assertEqual(next(r for r in data["excluded"] if r["session"] == "forward")["project"],
                     str((self.root / "worker-cwd").resolve()))
    self.assertNotIn("nested", {r["session"] for r in data["sessions"]})
    self.assertEqual(data["options"]["day"]["cutoff"], "2026-10-20T04:00:00Z")
    fwd_run = self.new("fwd-run")
    self.cli("prepare", "--inventory", inv_path, "--out", fwd_run, "--window", "day")
    fwd_plan = json.loads((fwd_run / "plan.json").read_text())
    fwd_sess = next(s for s in fwd_plan["sessions"] if s["session"] == "forward")
    self.assertIn("[main] forwarded", Path(fwd_sess["human_context"]).read_text())
    no_fwd_run = self.new("no-fwd-run")
    self.cli("prepare", "--inventory", inv_path, "--out", no_fwd_run, "--window", "day", "--exclude-forwarded")
    no_fwd_plan = json.loads((no_fwd_run / "plan.json").read_text())
    self.assertNotIn("forward", {s["session"] for s in no_fwd_plan["sessions"]})

  def test_inventory_estimates_omit_thinking_and_api_request_blobs_and_include_window_counts(self):
    self.source("bloated", [
      user("older human", timestamp=OLD),
      assistant([{"type": "api-request-blob", "text": "B" * 1000000}, {"type": "text", "text": "older answer"}], timestamp=OLD),
      user("recent human", timestamp=RECENT),
      assistant([{"type": "thinking", "thinking": "T" * 1000000}, {"type": "text", "text": "recent answer"}], timestamp=RECENT),
    ])
    _, data = self.inventory()
    day = data["options"]["day"]
    self.assertEqual(day["estimated_pages"], 1)
    self.assertEqual(day["estimated_reader_units"], 1)
    self.assertEqual(day["window_estimated_pages"], 1)
    self.assertEqual(day["window_estimated_reader_units"], 1)
    self.assertEqual(day["default_estimated_pages"], 1)
    self.assertEqual(day["default_window_estimated_pages"], 1)
    self.assertEqual(day["long_sessions"], [])

  def test_queued_block_content_is_classified_and_rendered_as_text(self):
    self.source("queued-blocks", [{"type": "attachment", "timestamp": RECENT,
      "attachment": {"type": "queued_command", "prompt": [{"type": "text", "text": "queued block request"}]}}])
    path, plan = self.prepare()
    self.assertEqual(plan["session_count"], 1)
    document = Path(plan["sessions"][0]["document"]).read_text()
    self.assertIn("queued block request", document)
    self.assertNotIn("{'type': 'text'", document)

  def test_invalid_utf8_line_is_reported_without_losing_other_records(self):
    source = self.source("human", [user("valid before corruption")])
    with source.open("ab") as handle:
      handle.write(b'{"type":"user","text":"\xf0broken"}\n')
      handle.write((json.dumps(assistant("valid after corruption")) + "\n").encode())
    _, data = self.inventory()
    row = next(row for row in data["sessions"] if row["session"] == "human")
    self.assertEqual(row["limitations"], [{"line": 2, "reason": "invalid-utf8"}])
    snapshot = Path(row["snapshot"]).read_text()
    self.assertIn("valid before corruption", snapshot)
    self.assertIn("valid after corruption", snapshot)
    self.assertEqual(len(snapshot.split("\n")), 4)
    self.assertEqual(data["options"]["day"]["sessions_count"], 1)

  def test_last_success_only_accepts_valid_global_completions(self):
    self.source("human", [user()])
    base = {"schema_version": 1, "run_id": "good", "scope": "all", "status": "complete",
            "validation_pass": True, "window_start": OLD, "cutoff": "2026-10-19T00:00:00Z"}
    dump(self.reports / "good/completion.json", base)
    for name, fields in [("project", {"scope": {"projects": ["/work"]}}),
                         ("failed", {"validation_pass": False}), ("partial", {"status": "partial"}),
                         ("schema", {"schema_version": 2})]:
      dump(self.reports / name / "completion.json", {**base, "cutoff": RECENT, **fields})
    _, data = self.inventory()
    self.assertEqual(data["last_success"], "2026-10-19T00:00:00Z")
    (self.reports / "good/completion.json").unlink()
    _, data = self.inventory()
    self.assertIsNone(data["last_success"])
    self.assertIsNone(data["options"]["last-success"])

  def test_prepare_uses_snapshot_redacts_before_paging_and_lists_unknown(self):
    source = self.source("human", [user("before snapshot"), assistant("x" * 239990 + " ghp_" + "a" * 30)])
    self.source("unknown", [user(promptSource=None, origin={})])
    self.source("old-unknown", [user(promptSource=None, origin={}, timestamp=OLD)])
    self.source("empty-meta", [{"type": "mode", "timestamp": RECENT}, {"type": "system", "timestamp": RECENT}])
    self.source("local-cmd", [
      {"type": "user", "isMeta": True, "timestamp": RECENT, "message": {"role": "user", "content": "<local-command-caveat>local</local-command-caveat>"}},
      {"type": "user", "timestamp": RECENT, "message": {"role": "user", "content": "<command-name>/effort</command-name>"}},
      {"type": "user", "timestamp": RECENT, "message": {"role": "user", "content": "<local-command-stdout>Cancelled</local-command-stdout>"}},
    ])
    inventory, data = self.inventory()
    self.assertEqual(data["default_model"], "group/gemini-pro:medium")
    self.assertIn("empty-meta", {r["session"] for r in data["excluded"]})
    self.assertIn("local-cmd", {r["session"] for r in data["excluded"]})
    self.assertNotIn("empty-meta", {r["session"] for r in data["unknown"]})
    self.assertNotIn("local-cmd", {r["session"] for r in data["unknown"]})
    source.write_text(json.dumps(user("LIVE_CHANGED")))
    out = self.new("run")
    home = self.root / "home"
    (home / ".claude/config").mkdir(parents=True)
    (home / ".claude/config/gpt-models.env").write_text("GPT_SOL=gpt-9.9-sol\nGPT_TERRA=gpt-9.9-terra\n")
    result = self.cli("prepare", "--inventory", inventory, "--out", out, "--window", "day", home=home)
    plan = json.loads(Path(result["plan_path"]).read_text())
    session = plan["sessions"][0]
    document = Path(session["document"]).read_text()
    self.assertIn("before snapshot", document)
    self.assertNotIn("LIVE_CHANGED", document)
    self.assertNotIn("ghp_" + "a" * 30, document)
    self.assertIn("[REDACTED]", document)
    self.assertEqual([u["session"] for u in plan["unknown"]], ["unknown"])
    self.assertNotIn("activity", plan["unknown"][0])
    self.assertNotIn("snapshot", plan["unknown"][0])
    self.assertTrue(plan["limits"]["thinking_omitted"])
    self.assertEqual(plan["page_count"], 2)
    self.assertEqual(plan["models"]["read"], result["models"]["read"])
    # Without --synthesis-model the cross-synthesis seat stays on the merge model.
    self.assertEqual(plan["models"], {"read": "group/gemini-pro:medium", "merge": "group/gemini-pro:medium", "verify": "codex/gpt-9.9-sol:xhigh[1m]",
                                      "repair": "group/gpt-sol:high", "synthesis": "group/gemini-pro:medium"})
    self.assertEqual(plan["efforts"], {"read": "medium", "merge": "medium", "verify": "xhigh"})
    self.assertEqual(plan["concurrency"], 2)
    self.assertIn("[line=1 timestamp=2026-10-20T01:00:00Z window user]", document)
    for page in session["shards"][0]["pages"]:
      self.assertTrue(Path(page["path"]).read_text().endswith("END_PAGE " + page["id"] + "\n"))
    self.assertEqual((Path(data["sessions"][0]["snapshot"]).parent.stat().st_mode & 0o777), 0o700)
    self.cli("prepare", "--inventory", inventory, "--out", out, "--window", "day", code=2)

  def test_prepare_window_models_scope_and_invalid_arguments(self):
    self.source("human", [user("old necessary context", timestamp=OLD), assistant("old response", timestamp=OLD), user("recent")])
    inventory, _ = self.inventory()
    out = self.new("run")
    self.cli("prepare", "--inventory", inventory, "--out", out, "--window", "custom", "--start", OLD,
             "--project", self.projects / "work", "--depth", "window", "--read-model", "read-sol",
             "--merge-model", "merge-sol", "--verify-model", "verify-sol", "--synthesis-model", "synth-astra",
             "--effort", "max", "--concurrency", "8")
    plan = json.loads((out / "plan.json").read_text())
    self.assertNotEqual(plan["scope"], "all")
    self.assertEqual(plan["models"], {"read": "read-sol", "merge": "merge-sol", "verify": "verify-sol",
                                      "repair": "group/gpt-sol:high", "synthesis": "synth-astra"})
    self.assertEqual(plan["concurrency"], 8)
    self.assertTrue(plan["limits"]["narrow_coverage"])
    self.cli("prepare", "--inventory", inventory, "--out", self.new("bad"), "--window", "day", "--concurrency", "17", code=2)
    self.cli("prepare", "--inventory", inventory, "--out", self.new("bad"), "--window", "last-success", code=2)

  def test_default_window_keeps_older_context_on_demand_but_out_of_evidence(self):
    path, plan = self.prepare([user("rule: never touch migrations", timestamp=OLD), assistant("ok", timestamp=OLD),
                               user("continue", timestamp=OLD), assistant("edited migrations"), user("you broke the rule")])
    self.assertEqual(plan["depth"], "window")
    session = plan["sessions"][0]
    document = Path(session["document"]).read_text()
    context = Path(session["context_document"]).read_text()
    self.assertNotIn("never touch migrations", document)
    self.assertIn("[line=3 timestamp=2026-10-18T01:00:00Z older user]\ncontinue", document)
    self.assertIn("[line=1 timestamp=2026-10-18T01:00:00Z older user]\nrule: never touch migrations", context)
    self.assertNotIn("continue", context)
    packet = json.loads(Path(session["shards"][0]["packet"]).read_text())
    self.assertEqual(packet["context_document"], session["context_document"])
    item = self.stage(path, "reading")["items"][0]
    self.assertEqual(item["context_document"], session["context_document"])
    canonical = json.loads((path.parent / "canonical.json").read_text())
    self.assertEqual([e["source_line"] for e in canonical[session["session"]]], [3, 4, 5])

  def test_full_depth_has_no_context_document(self):
    path, plan = self.prepare([user("old rule", timestamp=OLD), assistant("recent")], depth="full")
    session = plan["sessions"][0]
    self.assertNotIn("context_document", session)
    self.assertIn("old rule", Path(session["document"]).read_text())
    self.assertFalse((Path(session["document"]).parent / "context.txt").exists())
    self.assertNotIn("context_document", self.stage(path, "reading")["items"][0])

  def test_reading_requires_every_page_and_index_from_report_writer(self):
    path, plan = self.prepare([user(), assistant("a" * 30000)])
    item = self.stage(path, "reading")["items"][0]
    packet = json.loads(Path(item["packet_path"]).read_text())
    missing = packet["pages"][-1]["path"]
    first = self.transcript(item, self.report(item), omit=[missing])
    result = self.validate(path, "reading", [first], code=2)
    self.assertFalse(result["pass"])
    self.stage(path, "session-merge", code=2)
    # A different agent reading the missing page cannot repair the report writer's coverage.
    unrelated = self.transcript(item, self.report(item), write=False, reads=[Path(missing)])
    self.validate(path, "reading", [first, unrelated], code=2)
    no_index = self.transcript(item, self.report(item), omit=packet["request_index_pages"])
    self.validate(path, "reading", [no_index], code=2)
    good = self.transcript(item, self.report(item))
    self.validate(path, "reading", [good])
    self.assertEqual(self.stage(path, "reading")["items"], [])

  def test_reading_retry_reports_whether_the_assigned_report_exists_now(self):
    path, _ = self.prepare([user()])
    item = self.stage(path, "reading")["items"][0]
    report_path = Path(item["report_path"])
    transcript = self.transcript(item, self.report(item, status="partial"))
    self.validate(path, "reading", [transcript], code=2)

    for exists in (True, False):
      with self.subTest(report_exists=exists):
        if not exists:
          report_path.unlink()
        retry = self.stage(path, "reading")
        self.assertEqual(retry["items"][0]["report_path"], str(report_path))
        failure = retry["failures"][0]
        self.assertEqual(failure["unit"], item["unit"])
        self.assertIs(failure.get("report_exists"), exists)

  def test_read_receipts_unicode_history_and_quote_normalization(self):
    text = 'Unicode 合法  Output too large history "quoted"'
    path, plan = self.prepare([user(text)])
    item = self.stage(path, "reading")["items"][0]
    evidence = {"session": "human", "source_line": 1, "quote": '\\"quoted\\"'}
    report = self.report(item, [{"id": item["unit"] + ":f1", "evidence": [evidence]}])
    folder = self.transcript(item, report)
    self.validate(path, "reading", [folder])
    normalized = json.loads((path.parent / "validated" / (item["unit"] + ".json")).read_text())
    self.assertEqual(normalized["findings"][0]["evidence"][0]["event_time"], RECENT)
    self.assertEqual(normalized["findings"][0]["evidence"][0]["scope"], "window")
    self.assertNotIn("event_time", json.loads(Path(item["report_path"]).read_text())["findings"][0]["evidence"][0])

  def test_nested_canonical_json_quotes_remain_exact_and_line_bound(self):
    text = '精確 "原句"\n下一行'
    block = {"type": "tool_use", "id": "nested", "name": "Bash",
             "input": {"nested": [{"text": text}], "separate": ["不可", "拼接"]}}
    path, _ = self.prepare([user(), assistant([block])])
    item = self.stage(path, "reading")["items"][0]
    for quote, line, valid in [(text, 2, True), (json.dumps(text, ensure_ascii=False)[1:-1], 2, True),
                               (text, 1, True), ('精確 "錯字"\n下一行', 2, False), ("不可拼接", 2, False)]:
      with self.subTest(quote=quote, line=line):
        report = self.report(item, [{"id": item["unit"] + "-F1", "evidence": [
          {"session": "human", "source_line": line, "quote": quote}]}])
        folder = self.transcript(item, report)
        self.validate(path, "reading", [folder], code=0 if valid else 2)
        if valid:
          normalized = json.loads((path.parent / "validated" / (item["unit"] + ".json")).read_text())
          evidence = normalized["findings"][0]["evidence"][0]
          self.assertEqual(evidence["event_time"], RECENT)
          # A miscopied line is rebound only in the validated copy, and the copy says what it changed.
          self.assertEqual(evidence["source_line"], 2)
          self.assertEqual("correction" in evidence, line != 2)
          self.assertEqual(json.loads(Path(item["report_path"]).read_text())["findings"][0]["evidence"][0]["source_line"], line)

  def test_quote_misses_are_auto_corrected_only_when_unambiguous_and_all_listed(self):
    repeated = "repeat phrase that is long enough"
    path, _ = self.prepare([user(repeated), assistant("filler a"), assistant("filler b"), assistant("filler c"),
                            assistant("filler d"), assistant("ok"), user(repeated), assistant("**bold claim** about the plan")],
                           repair_model="devin-plugin/swe-2:high")
    plan = json.loads(path.read_text())
    self.assertEqual(plan["models"]["repair"], "devin-plugin/swe-2:high")
    item = self.stage(path, "reading")["items"][0]
    unit = item["unit"]
    formatting = {"session": "human", "source_line": 8, "quote": "bold claim about the plan"}
    ambiguous = {"session": "human", "source_line": 4, "quote": repeated}
    short_far = {"session": "human", "source_line": 2, "quote": "ok"}
    report = self.report(item, [{"id": unit + "-F1", "evidence": [formatting, ambiguous, short_far]}])
    self.validate(path, "reading", [self.transcript(item, report)], code=2)
    failed = json.loads((path.parent / "validation-reading.json").read_text())["units"][0]
    self.assertEqual(len(failed["errors"]), 2)
    self.assertEqual([(f["source_line"], f["record_id"]) for f in failed["quote_failures"]], [(4, unit + "-F1"), (2, unit + "-F1")])
    self.assertTrue(all(f["document"] == item["source_document"] and f["offset"] >= 1 and f["limit"] >= 1
                        for f in failed["quote_failures"]))
    repair = self.stage(path, "reading")["failures"][0]
    self.assertEqual(len(repair["quote_failures"]), 2)

    report = self.report(item, [{"id": unit + "-F1", "evidence": [formatting]}])
    result = self.validate(path, "reading", [self.transcript(item, report)])
    self.assertEqual(result["counts"]["auto_corrected"], 1)
    evidence = json.loads((path.parent / "validated" / (unit + ".json")).read_text())["findings"][0]["evidence"][0]
    self.assertEqual(evidence["quote"], "bold claim** about the plan")
    self.assertEqual(evidence["correction"], "format-same-line")
    self.assertEqual(evidence["corrected_from"], {"source_line": 8, "quote": "bold claim about the plan"})

  def test_json_inside_tool_text_decodes_without_joining_or_rewriting(self):
    encoded = json.dumps({"messages": "先按照你的建議處理", "pieces": ["不能", "拼接"]}, ensure_ascii=True)
    block = {"type": "tool_result", "tool_use_id": "nested", "content": [{"type": "text", "text": encoded}]}
    path, _ = self.prepare([user(), user([block])])
    item = self.stage(path, "reading")["items"][0]
    for quote, valid in [("先按照你的建議處理", True), ("不能拼接", False), ("先按照你的建議修理", False)]:
      report = self.report(item, [{"id": item["unit"] + "-F1", "evidence": [
        {"session": "human", "source_line": 2, "quote": quote}]}])
      folder = self.transcript(item, report)
      self.validate(path, "reading", [folder], code=0 if valid else 2)

  def bash_transcript(self, item, report, change="", success=True, reads=None):
    folder = self.transcript(item, report, write=False, reads=reads)
    packet = json.loads(Path(item["packet_path"]).read_text())
    count = len(packet["pages"])
    base = {**report, "findings": [], "read_pages": []}
    body = ("import json\nfrom pathlib import Path\n"
      f"root=Path({str(Path(item['report_path']).parent.parent)!r})\ns={item['session']!r}\n"
      "def ev(n,q): return {'session':s,'source_line':n,'quote':q}\n"
      f"r={base!r}\n"
      f"r['read_pages']=[f'{item['unit']}-p{{i:02}}' for i in range(1,{count + 1})]\n"
      f"r['findings'].append({{'id': {item['unit'] + '-F1'!r}, 'evidence': [ev(1,'human request')]}})\n"
      f"p=root/{'reports/' + item['unit'] + '.json'!r}\n"
      "with p.open('x') as f: json.dump(r,f,ensure_ascii=False,indent=2); f.write('\\n')\n")
    body = change(body) if callable(change) else body + change
    rows = [assistant([{"type": "tool_use", "id": "bash", "name": "Bash", "input": {
      "command": "python3 -I - <<'PY'\n" + body + "PY"}}])]
    if success:
      rows.append(user([{"type": "tool_result", "tool_use_id": "bash", "content": "created", "is_error": False}]))
    agent = folder / "agent-fixture.jsonl"
    with agent.open("a") as handle:
      handle.write("\n" + "\n".join(json.dumps(row) for row in rows))
    return folder

  def test_bash_report_literal_assembly_binds_original_read_coverage(self):
    path, _ = self.prepare([user()])
    item = self.stage(path, "reading")["items"][0]
    report = self.report(item, [{"id": item["unit"] + "-F1", "evidence": [
      {"session": "human", "source_line": 1, "quote": "human request"}]}], read_pages=[item["unit"] + "-p01"])
    folder = self.bash_transcript(item, report)
    self.validate(path, "reading", [folder])

  def test_bash_report_rejects_missing_result_mismatch_target_and_unknown_forms(self):
    path, _ = self.prepare([user()])
    item = self.stage(path, "reading")["items"][0]
    report = self.report(item, [{"id": item["unit"] + "-F1", "evidence": [
      {"session": "human", "source_line": 1, "quote": "human request"}]}], read_pages=[item["unit"] + "-p01"])
    variants = [dict(success=False), dict(change=lambda b: b.replace("human request", "different")),
      dict(change=lambda b: b.replace("p=root/", "p=root/'wrong'/")),
      dict(change=lambda b: b.replace("r=", "evil()\nr=", 1)),
      dict(change=lambda b: b.replace("r=", "other=unknown\nr=", 1)),
      dict(change="r.clear()\n"), dict(change="evil()\n"), dict(change="for x in unknown: pass\n"), dict(reads=[]),
      dict(change=lambda b: b.replace("json.dump(r,f", "json.dump({},f")),
      dict(change=lambda b: b.replace("r['read_pages']=", "alias=r\nr['read_pages']=").replace("p=root/", "r=alias\np=root/")),
      dict(change=lambda b: b.replace("r['read_pages']=", "r=[]\nr[0]=1\nr['read_pages']="))]
    for options in variants:
      with self.subTest(options=options):
        folder = self.bash_transcript(item, report, **options)
        self.validate(path, "reading", [folder], code=2)

  def test_later_exact_edit_preserves_original_writer_coverage(self):
    path, _ = self.prepare([user("correct quote"), assistant("other")])
    item = self.stage(path, "reading")["items"][0]
    report = self.report(item, [{"id": item["unit"] + "-F1", "evidence": [
      {"session": "human", "source_line": 2, "quote": "correct quote"}]}])
    original = self.transcript(item, report)
    repair = self.transcript(item, report, write=False, reads=[])
    agent = repair / "agent-fixture.jsonl"
    rows = [assistant([{"type": "tool_use", "id": "edit", "name": "Edit", "input": {
      "file_path": item["report_path"], "old_string": '"source_line": 2', "new_string": '"source_line": 1'}}]),
      user([{"type": "tool_result", "tool_use_id": "edit", "content": "edited"}])]
    agent.write_text("\n".join(json.dumps(row) for row in rows))
    Path(item["report_path"]).write_text(json.dumps(report).replace('"source_line": 2', '"source_line": 1'))
    self.validate(path, "reading", [original, repair])
    validation = json.loads((path.parent / "validation-reading.json").read_text())
    self.assertEqual(validation["units"][0]["agent"], str(original / "agent-fixture.jsonl"))
    rows[0]["message"]["content"][0]["input"]["old_string"] = "not present"
    agent.write_text("\n".join(json.dumps(row) for row in rows))
    self.validate(path, "reading", [original, repair], code=2)

  def test_bad_json_quote_timestamp_null_partial_and_absent_write_fail(self):
    path, _ = self.prepare([user("literal evidence")])
    item = self.stage(path, "reading")["items"][0]
    base = {"id": item["unit"] + ":f", "evidence": [{"session": "human", "source_line": 1, "quote": "literal evidence"}]}
    bad_quote = json.loads(json.dumps(base))
    bad_quote["evidence"][0]["quote"] = "literal fabricated evidence"
    bad_time = json.loads(json.dumps(base))
    bad_time["evidence"][0]["event_time"] = OLD
    for report in [None, self.report(item, status="partial"), self.report(item, findings=[] , status="failed"),
                   self.report(item, [bad_quote]), self.report(item, [bad_time]),
                   {"session": item["session"], "unit": item["unit"], "status": "complete"}]:
      with self.subTest(report=report):
        folder = self.transcript(item, report)
        self.validate(path, "reading", [folder], code=2)
    folder = self.transcript(item, self.report(item))
    Path(item["report_path"]).write_text("{broken")
    self.validate(path, "reading", [folder], code=2)
    folder = self.transcript(item, self.report(item), write=False)
    self.validate(path, "reading", [folder], code=2)
    folder = self.transcript(item, self.report(item))
    agent = folder / "agent-fixture.jsonl"
    rows = [json.loads(x) for x in agent.read_text().split("\n")]
    rows[1]["message"]["content"][0]["is_error"] = True
    agent.write_text("\n".join(json.dumps(x) for x in rows))
    self.validate(path, "reading", [folder], code=2)

  def test_report_write_typo_reuses_real_output_and_binding_rejects_model_change(self):
    path, _ = self.prepare([user()])
    item = self.stage(path, "reading")["items"][0]
    alias = path.parent / "reports" / "mistyped.json"
    folder = self.transcript(item, self.report(item), alias=alias)
    self.validate(path, "reading", [folder])
    self.assertEqual(self.stage(path, "reading")["items"], [])
    plan = json.loads(path.read_text())
    plan["models"]["read"] = "changed-model"
    dump(path, plan)
    self.stage(path, "cross", code=2)
    self.assertEqual(len(self.stage(path, "reading")["items"]), 1)

  def test_merge_cross_dispositions_and_two_critics_required_before_finish(self):
    path, plan = self.prepare([user("source finding"), assistant("x" * 850000)])
    items = self.stage(path, "reading")["items"]
    self.assertEqual(len(items), 2)
    dirs = []
    ids = []
    for item in items:
      ids.append(item["unit"] + ":f")
      finding = {"id": ids[-1], "evidence": [{"session": "human", "source_line": 1, "quote": "source finding"}],
                 "counterevidence": "bounded counterevidence"}
      dirs.append(self.transcript(item, self.report(item, [finding], tracking_observations=[
        {"issue_id": "iss-1", "change_id": "chg-1", "outcome": "unreviewed"}])))
    self.validate(path, "reading", dirs)
    merge = self.stage(path, "session-merge")["items"][0]
    evidence = [{"session": "human", "source_line": 1, "quote": "source finding"}]
    report = self.report(merge, patterns=[{"id": merge["unit"] + "-P1", "source_finding_ids": ids, "evidence": evidence}])
    folder = self.transcript(merge, report, reads=[])
    self.validate(path, "session-merge", [folder], code=2)
    report["dispositions"] = [{"source_finding_id": key, "disposition": "merged", "reason": "same cause"} for key in ids]
    # Dropping tracking_observations or counterevidence must fail validation.
    folder = self.transcript(merge, report, reads=[])
    self.validate(path, "session-merge", [folder], code=2)
    report["tracking_observations"] = [{"issue_id": "iss-1", "change_id": "chg-1", "outcome": "unreviewed"}]
    folder = self.transcript(merge, report, reads=[])
    self.validate(path, "session-merge", [folder], code=2)
    report["patterns"][0]["counterevidence"] = "bounded counterevidence"
    folder = self.transcript(merge, report, reads=[])
    self.validate(path, "session-merge", [folder])
    cross = self.stage(path, "cross")["items"][0]
    sid = report["patterns"][0]["id"]
    cross_report = self.report(cross, patterns=[{"id": "P1", "source_finding_ids": [sid], "evidence": evidence,
      "counterevidence": "bounded counterevidence"}],
      tracking_observations=[{"issue_id": "iss-1", "change_id": "chg-1", "outcome": "unreviewed"}], dispositions=[])
    folder = self.transcript(cross, cross_report, reads=[])
    self.validate(path, "cross", [folder], code=2)
    cross_report["dispositions"] = [{"source_record_id": sid, "disposition": "kept", "reason": "relevant"}]
    folder = self.transcript(cross, cross_report, reads=[])
    self.validate(path, "cross", [folder])
    critics = self.stage(path, "verify")["items"]
    self.assertEqual(len(critics), 2)
    dirs = [self.transcript(critics[0], self.report(critics[0], verdicts=[
      {"pattern_id": "P1", "verdict": "CONFIRMED", "evidence": [{"path": str(path), "quote": "scope"}]}]), reads=[])]
    self.validate(path, "verify", dirs, code=2)
    self.cli("finish", "--plan", path, code=2)
    for critic in critics:
      dirs.append(self.transcript(critic, self.report(critic, verdicts=[
        {"pattern_id": "P1", "verdict": "UNCERTAIN", "evidence": [{"path": str(path), "quote": "scope"}]}]), reads=critic["input_reports"]))
    self.validate(path, "verify", dirs, code=2)
    dirs = []
    for critic in critics:
      verdict = {"pattern_id": "P1", "verdict": "UNCERTAIN", "evidence": evidence}
      dirs.append(self.transcript(critic, self.report(critic, verdicts=[verdict]),
        reads=critic["input_reports"] + critic["source_documents"]))
    self.validate(path, "verify", dirs)
    self.cli("finish", "--plan", path, code=2)
    (path.parent / "final.md").write_text("Verified local report")
    self.cli("finish", "--plan", path)
    completion = json.loads((path.parent / "completion.json").read_text())
    self.assertTrue(completion["validation_pass"])
    self.assertEqual(completion["cutoff"], "2026-10-20T04:00:00Z")

  def test_zero_findings_is_valid_and_missing_inputs_are_not_zero(self):
    path, _ = self.prepare([user()])
    self.read_pass(path)
    self.validate(path, "session-merge", [])
    cross = self.stage(path, "cross")["items"][0]
    empty = self.report(cross, patterns=[], secondary_patterns=[], dispositions=[])
    folder = self.transcript(cross, empty, reads=[])
    selected = cross["input_reports"][0]
    self.validate(path, "cross", [folder])
    self.assertEqual(self.stage(path, "cross")["items"], [])
    Path(selected).unlink()
    self.stage(path, "verify", code=2)

  def test_project_filter_uses_session_cwd_and_stage_specific_effort(self):
    self.source("human", [user(cwd=str(self.root / "actual-project"))])
    inventory, data = self.inventory()
    self.assertIn(str(self.root / "actual-project"), data["options"]["day"]["projects"])
    result = self.cli("prepare", "--inventory", inventory, "--out", self.new("model-run"), "--window", "day",
      "--project", self.root / "actual-project", "--read-effort", "medium", "--merge-effort", "high", "--verify-effort", "max")
    reading = self.stage(Path(result["plan_path"]), "reading")
    self.assertEqual(reading["effort"], "medium")

  def test_project_last_success_uses_matching_scope(self):
    self.source("human", [user()])
    scope = {"projects": [str((self.projects / "work").resolve())], "excluded_sessions": []}
    dump(self.reports / "project/completion.json", {"schema_version": 1, "run_id": "project", "scope": scope,
      "status": "complete", "validation_pass": True, "window_start": OLD, "cutoff": "2026-10-19T00:00:00Z"})
    inventory, _ = self.inventory()
    summary = self.cli("prepare", "--inventory", inventory, "--out", self.new("project-run"),
      "--window", "last-success", "--project", self.projects / "work")
    self.assertEqual(summary["window"]["window_start"], "2026-10-19T00:00:00Z")

  def test_source_parse_gap_blocks_completion_even_with_stage_receipts(self):
    source = self.source("human", [user(), {"type": "assistant", "message": {"content": "missing timestamp"}}])
    with source.open("a") as handle:
      handle.write("{broken\n")
    path, plan = self.prepare()
    self.assertTrue(plan["sessions"][0]["limitations"])
    self.read_pass(path)
    self.validate(path, "session-merge", [])
    cross = self.stage(path, "cross")["items"][0]
    folder = self.transcript(cross, self.report(cross, patterns=[], dispositions=[]), reads=[])
    self.validate(path, "cross", [folder])
    critics = self.stage(path, "verify")["items"]
    dirs = [self.transcript(c, self.report(c, findings=[]), reads=c["input_reports"]) for c in critics]
    self.validate(path, "verify", dirs)
    (path.parent / "final.md").write_text("Report of the readable excerpt only")
    self.cli("finish", "--plan", path, code=2)
    self.assertFalse((path.parent / "completion.json").exists())

  def test_critic_requires_real_source_reads(self):
    path, _ = self.prepare([user("evidence")])
    self.read_pass(path)
    self.validate(path, "session-merge", [])
    cross = self.stage(path, "cross")["items"][0]
    cross_report = self.report(cross, patterns=[{"id": "P1", "source_finding_ids": ["s01-u01-F1"],
      "evidence": [{"session": "human", "source_line": 1, "quote": "evidence"}]}], dispositions=[])
    # Build the preceding valid candidate through the public CLI before probing the critic seam.
    item = {"session": "human", "unit": "s01-u01", "report_path": str(path.parent / "reports/s01-u01.json"),
      "packet_path": str(path.parent / "s01/u01/packet.json")}
    finding = {"id": "s01-u01-F1", "evidence": [{"session": "human", "source_line": 1, "quote": "evidence"}]}
    folder = self.transcript(item, self.report(item, [finding]))
    self.validate(path, "reading", [folder])
    self.validate(path, "session-merge", [])
    cross = self.stage(path, "cross")["items"][0]
    cross_report["dispositions"] = [{"id": "s01-u01-F1", "verdict": "kept", "reason": "supported"}]
    folder = self.transcript(cross, cross_report, reads=[])
    self.validate(path, "cross", [folder])
    critics = self.stage(path, "verify")["items"]
    directories = []
    for critic in critics:
      report = self.report(critic, findings=[{"id": critic["unit"] + "-F1", "pattern_id": "P1", "verdict": "CONFIRMED",
        "evidence": [{"session": "human", "source_line": 1, "quote": "evidence"}], "current_evidence": []}])
      directories.append(self.transcript(critic, report, reads=[]))
    result = self.validate(path, "verify", directories, code=2)
    self.assertEqual(result["counts"]["failed"], 2)

  def test_usage_message_ids_dedup_and_unknown_is_explicit(self):
    folder = self.new("usage")
    folder.mkdir()
    row = assistant([{"type": "tool_use", "id": "tool1", "name": "Read", "input": {}}])
    row["message"].update({"id": "msg1", "usage": {"input_tokens": 10, "output_tokens": 3,
      "cache_read_input_tokens": 7, "cache_creation_input_tokens": 2}})
    final = json.loads(json.dumps(row))
    final["message"]["usage"]["output_tokens"] = 8
    unknown = assistant("no usage")
    unknown["message"]["id"] = "msg2"
    (folder / "agent-one.jsonl").write_text("\n".join(json.dumps(x) for x in [row, final, unknown]))
    result = self.cli("usage", "--transcript-dir", folder, "--transcript-dir", folder)
    self.assertEqual(result["totals"], {"input": 10, "output": 8, "cache_read": 7, "cache_creation": 2})
    self.assertEqual(result["tool_uses"], 1)
    self.assertEqual(result["unknown_messages"], 1)
    self.assertFalse(result["billing"])

  def test_cross_script_embeds_preset_and_issue_index_into_tracked_templates(self):
    # 分批與合成提示改由 ~/.claude/workflows 固定範本產生；手寫並沿用上一輪檔案曾讓跨輪掛回規則沒進到實際提示。
    run = self.root / "run-cross"
    run.mkdir()
    index = run / "issue-index.jsonl"
    index.write_text("".join(json.dumps({"id": f"I{n}", "title": "t", "decision": None, "sessions": 1, "sessions_since_decision": 1}) + "\n" for n in range(3)), encoding="utf-8")
    for name in ("tc.json", "p.json", "s01.json", "pkt.json"):
      (run / name).write_text("{}\n", encoding="utf-8")
    batches = run / "batches-preset.json"
    batches.write_text(json.dumps({
      "plan_path": str(run / "plan.json"), "partition_path": str(run / "p.json"),
      "tracking_context_path": str(run / "tc.json"), "tracking_context_lines": 10,
      "model": "m", "effort": "high", "concurrency": 2,
      "items": [{"unit": "cross-b01", "report_path": str(run / "b01.json"), "input_reports": [str(run / "s01.json")],
                 "file_reads": [{"path": str(run / "s01.json"), "lines": 5}], "expected_source_ids": ["s01-F1"]}],
    }), encoding="utf-8")
    out = self.cli("cross-script", "--kind", "batches", "--preset", batches, "--issue-index", index, "--out-dir", run)
    script = Path(out["workflow_script_path"])
    self.assertEqual(script, run.resolve() / "workflow-cross-batches.js")
    synthesis = run / "synthesis-preset.json"
    synthesis.write_text(json.dumps({
      "plan_path": str(run / "plan.json"), "synthesis_packet_path": str(run / "pkt.json"), "synthesis_packet_lines": 4,
      "pkt_reads": ["Read(pkt)"], "tracking_context_path": str(run / "tc.json"), "tracking_context_lines": 10,
      "tc_reads": ["Read(tc)"], "report_path": str(run / "cross-session.json"), "model": "m", "effort": "high", "source_records": 1,
    }), encoding="utf-8")
    syn = Path(self.cli("cross-script", "--kind", "synthesis", "--preset", synthesis, "--issue-index", index, "--out-dir", run)["workflow_script_path"])
    runner = """
import { readFile } from 'node:fs/promises'
const prompts = []
for (const path of process.argv.slice(1)) {
  const src = (await readFile(path, 'utf8')).replace(/^export const meta =/m, 'const meta =')
  const fn = new Function('args', 'agent', 'parallel', 'log', `return (async () => {\\n${src}\\n})()`)
  const res = await fn({ confirmed: true }, async (p, opts) => {
    prompts.push(p)
    return { session: 'cross-session', unit: opts.label === 'cross-session' ? 'cross-session' : opts.label, status: opts.label === 'cross-session' ? 'partial' : 'complete', report_path: p.match(/只能寫入 (\\S+?)（/)[1], limitations: [] }
  }, async fns => Promise.all(fns.map(f => f())), () => {})
  prompts.push(JSON.stringify({ ok: res.ok }))
}
console.log(JSON.stringify(prompts))
"""
    done = subprocess.run(["node", "--input-type=module", "-e", runner, str(script), str(syn)], text=True, capture_output=True)
    self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
    batch_prompt, batch_ok, syn_prompt, syn_ok = json.loads(done.stdout)
    self.assertEqual(json.loads(batch_ok), {"ok": True})
    self.assertEqual(json.loads(syn_ok), {"ok": True})
    self.assertIn(str(index), batch_prompt)
    self.assertIn("共 3 行", batch_prompt)
    self.assertIn("分批席已掛回之舊題的索引（共 0 行", syn_prompt)
    for prompt in (batch_prompt, syn_prompt):
      self.assertIn("任何狀態", prompt)
      self.assertNotIn("未拍板（decision 為 null）舊問題", prompt)
      self.assertEqual(prompt.count("只能寫入"), 1, "write boundary must appear exactly once")
    self.assertIn("sessions_since_decision 達 >= 2", syn_prompt)
    missing = self.cli("cross-script", "--kind", "batches", "--preset", batches, "--issue-index", run / "nope.jsonl", "--out-dir", run, code=2)
    self.assertFalse(missing["pass"])

  def test_stage_args_writes_embedded_workflow_script_requiring_caller_confirmation(self):
    path, _ = self.prepare([user("source finding"), assistant("x" * 850000)])
    out = self.stage(path, "reading")
    script = Path(out["workflow_script_path"])
    self.assertEqual(script, path.parent.resolve() / "workflow-reading.js")
    self.assertTrue(script.is_file())
    runner = """
import { readFile } from 'node:fs/promises'
const src = (await readFile(process.argv[1], 'utf8')).replace(/^export const meta =/m, 'const meta =')
const fn = new Function('args', 'agent', 'parallel', 'log', `return (async () => {\\n${src}\\n})()`)
const unconfirmed = await fn({}, async () => null, async fns => Promise.all(fns.map(f => f())), () => {})
const calls = []
const confirmed = await fn({ confirmed: true }, async (p, opts) => {
  calls.push(opts.label)
  return { session: 'human', unit: opts.label, status: 'complete', report_path: JSON.parse(p.split('工作單=')[1].split('。輸出只能是')[0]).report_path, limitations: [] }
}, async fns => Promise.all(fns.map(f => f())), () => {})
console.log(JSON.stringify({ unconfirmed, confirmed_ok: confirmed.ok, calls }))
"""
    run = subprocess.run(["node", "--input-type=module", "-e", runner, str(script)], text=True, capture_output=True)
    self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
    parsed = json.loads(run.stdout)
    self.assertEqual(parsed["unconfirmed"]["reason"], "confirmation-required")
    self.assertTrue(parsed["confirmed_ok"])
    self.assertEqual(parsed["calls"], ["s01-u01", "s01-u02"])
    gate_path = Path.home() / ".claude/hooks/workflow-routing-gate.py"
    if gate_path.is_file():
      gate = subprocess.run([sys.executable, "-I", "-B", str(gate_path)],
                            input=json.dumps({"tool_name": "Workflow", "tool_input": {"scriptPath": str(script), "args": {"confirmed": True}}}),
                            text=True, capture_output=True)
      self.assertEqual(gate.returncode, 0, gate.stdout + gate.stderr)
      self.assertEqual(gate.stdout.strip(), "")
    else:
      # Offline isolated HOME without host hook: verify the same routing invariant directly on emitted script.
      emitted = script.read_text(encoding="utf-8")
      agent_calls = re.findall(r"\bagent\s*\(([^;]+)\)", emitted)
      self.assertTrue(agent_calls)
      for call_body in agent_calls:
        self.assertIn("model:", call_body)
        self.assertIn("agentType:", call_body)
    first_dir = self.transcript(out["items"][0], self.report(out["items"][0]))
    self.validate(path, "reading", [first_dir], code=2)
    refreshed = self.stage(path, "reading")
    rerun = subprocess.run(["node", "--input-type=module", "-e", runner, refreshed["workflow_script_path"]], text=True, capture_output=True)
    self.assertEqual(json.loads(rerun.stdout)["calls"], ["s01-u02"])

  def test_prepare_redacts_cjk_password_labels_in_plain_and_nested_tool_text(self):
    rows = [
      user("整理連假後工作現況"),
      assistant([
        {"type": "text", "text": "• 初始密碼：leakiampass99\n• 密碼長度：12_SAFE_LEN\n• 忘記密碼：SAFE_RESET_NOTE"},
        {"type": "tool_result", "tool_use_id": "t1", "content": '{"body":"• 初始密碼：`leaknested88`\\n• 帳號：SAFE_ACCOUNT","初始密碼":"leakkey77","key":"leakbareproviderkey9876543210","nested":{"key":"SAFE_SHORT_KEY"}}'},
      ]),
    ]
    _, plan = self.prepare(rows)
    doc = Path(plan["sessions"][0]["document"]).read_text(encoding="utf-8")
    for secret in ("leakiampass99", "leaknested88", "leakkey77", "leakbareproviderkey9876543210"):
      self.assertNotIn(secret, doc)
    for safe in ("12_SAFE_LEN", "SAFE_RESET_NOTE", "SAFE_ACCOUNT", "SAFE_SHORT_KEY"):
      self.assertIn(safe, doc)


  def test_validate_adds_event_time_and_load_judgement_to_tracking_observations(self):
    # Times, keys and verdicts below are written out by hand from the fixture, not read back from the CLI.
    instructions = {"type": "attachment", "timestamp": "2026-10-20T00:50:00Z", "attachment": {
      "type": "instructions", "files": [{"path": "/fixture/RULES.md", "type": "User", "content": "搜尋大目錄時必須排除 node_modules"}]}}
    action = assistant([{"type": "tool_use", "id": "toolu_fixture_X", "name": "Bash", "input": {"command": "ls"}}],
                       timestamp="2026-10-20T01:05:00Z")
    path, plan = self.prepare([instructions, user(), action])
    run = path.parent
    dump(run / "tracking-context.json", {"changes": [
      {"id": "chg-rule", "kind": "rule", "effective_time": "2026-10-20T00:30:00Z", "new_text": "搜尋大目錄時必須排除 node_modules"},
      {"id": "chg-hook", "kind": "hook", "effective_time": "2026-10-20T01:10:00Z"}]})
    evidence = [{"session": "human", "source_line": 3, "quote": "ls", "role": "action", "event_time": "2000-01-01T00:00:00Z"}]
    observations = [{"issue_id": "iss-1", "change_id": change, "outcome": "recurrence", "evidence": evidence}
                    for change in ("chg-rule", "chg-hook", "chg-unknown")]
    stray = {"issue_id": "iss-2", "change_id": "chg-rule", "outcome": "recurrence",
             "evidence": [{"session": "human", "source_line": 999, "quote": "ls", "role": "action", "event_time": "2000-01-01T00:00:00Z"}]}
    observations.append(stray)
    items = self.stage(path, "reading")["items"]
    dirs = [self.transcript(item, self.report(item, tracking_observations=observations)) for item in items]
    self.validate(path, "reading", dirs)
    validated = json.loads((run / "validated" / (items[0]["unit"] + ".json")).read_text())
    by_change = {obs["change_id"]: obs["events"][0] for obs in validated["tracking_observations"][:3]}
    for event in by_change.values():
      self.assertEqual(event["event_key"], "toolu_fixture_X")
      self.assertEqual(event["event_time"], "2026-10-20T01:05:00Z")
    self.assertEqual(by_change["chg-rule"]["loaded"], "loaded")
    self.assertEqual(by_change["chg-rule"]["observation_key"], "toolu_fixture_X|chg-rule")
    self.assertEqual(by_change["chg-hook"]["loaded"], "not_loaded")
    self.assertEqual(by_change["chg-hook"]["basis"], "event_before_effective")
    self.assertEqual(by_change["chg-unknown"]["loaded"], "unchecked")
    self.assertTrue(by_change["chg-unknown"]["reason"])
    # The model-written event_time never survives into the validated copy.
    for obs in validated["tracking_observations"][:3]:
      self.assertEqual(obs["evidence"][0]["event_time"], "2026-10-20T01:05:00Z")
    # Even when the raw time cannot be found, the model's value is dropped instead of kept.
    unresolved = validated["tracking_observations"][3]
    self.assertNotIn("event_time", unresolved["evidence"][0])
    self.assertEqual(unresolved["events"][0]["loaded"], "unchecked")


  def cross_case(self, with_findings=False):
    """Reading validated for three small sessions; returns what a cross writer would see."""
    for name, records in CROSS_SESSIONS.items():
      self.source(name, records())
    path, _ = self.prepare()
    items = {item["session"]: item for item in self.stage(path, "reading")["items"]}
    dirs = []
    for name, observations in CROSS_READINGS.items():
      findings = []
      if with_findings:
        findings = [{"id": items[name]["unit"] + "-F1", "evidence": [{"session": name, "source_line": 2, "quote": "ls"}],
                     "counterevidence": "bounded"}]
      dirs.append(self.transcript(items[name], self.report(items[name], findings,
        tracking_observations=observations)))
    self.validate(path, "reading", dirs)
    self.validate(path, "session-merge", [])
    return path, self.stage(path, "cross")["items"][0], {name: item["unit"] for name, item in items.items()}

  def cross_report(self, cross, units, mutate=None):
    report = self.report(cross, patterns=[], secondary_patterns=[], dispositions=[],
                         tracking_observations=copy.deepcopy(CROSS_OUTPUT_OBSERVATIONS),
                         tracking_dispositions=cross_destinations(units))
    if mutate:
      mutate(report)
    return report

  def cross_errors(self, path, cross, report, code=2):
    result = self.validate(path, "cross", [self.transcript(cross, report, reads=[])], code=code)
    return " | ".join(error for unit in result["units"] for error in unit["errors"])

  def normal_verify_parts_fixture(self, part_count=2):
    path, cross, units = self.cross_case(with_findings=True)
    source_records = []
    for input_report in cross["input_reports"]:
      source_records.extend(json.loads(Path(input_report).read_text())["findings"])
    patterns = [{"id": f"P{index}", "source_record_ids": [record["id"] for record in source_records],
                 "evidence": [{"session": "alpha", "source_line": 2, "quote": "ls"}],
                 "counterevidence": "bounded"}
                for index in range(1, part_count + 1)]
    report = self.cross_report(cross, units)
    report["patterns"] = patterns
    report["dispositions"] = [{"source_record_id": record["id"], "disposition": "kept", "reason": "relevant"}
                               for record in source_records]
    self.validate(path, "cross", [self.transcript(cross, report, reads=[])])
    run = path.parent
    full_cross = json.loads((run / "validated" / "cross-session.json").read_text())
    patterns = full_cross["patterns"]
    index = [{"id": pattern["id"], "observation": pattern.get("observation"), "sessions": len(pattern.get("source_sessions", [])),
              "matched_issue_id": pattern.get("matched_issue_id"), "current_check_paths": pattern.get("current_check_paths", [])}
             for pattern in full_cross["patterns"]]
    parts = []
    for index_number, pattern in enumerate(patterns, 1):
      slice_path = run / f"verify-current-slice-{index_number}.json"
      index_path = run / f"verify-current-index-{index_number}.json"
      dump(slice_path, {"patterns": [pattern]})
      dump(index_path, index)
      parts.append({"unit": f"verify-current-p{index_number}", "report_path": str(run / "reports" / f"verify-current-p{index_number}.json"),
                    "pattern_ids": [pattern["id"]], "slice_path": str(slice_path), "index_path": str(index_path)})
    manifest_path = run / "verify-current-parts.json"
    dump(manifest_path, {"schema_version": 1, "kind": "verify-current-parts", "run_id": run.name,
                         "unit": "verify-current", "parts": parts})
    return path, manifest_path, patterns

  def verify_source(self, path):
    items = self.stage(path, "verify")["items"]
    item = next(item for item in items if item["unit"] == "verify-source")
    cross = json.loads((path.parent / "validated" / "cross-session.json").read_text())
    findings = [{"id": f"verify-source-{pattern['id']}", "pattern_id": pattern["id"], "verdict": "UNCERTAIN",
                 "evidence": [{"session": "alpha", "source_line": 2, "quote": "ls"}]}
                for pattern in cross["patterns"]]
    report = self.report(item, findings=findings)
    return item, report, self.transcript(item, report, reads=item["input_reports"] + item["source_documents"])

  def current_part_transcript(self, path, manifest, pattern_id, reads_source=True):
    data = json.loads(Path(manifest).read_text())
    part = next(part for part in data["parts"] if pattern_id in part["pattern_ids"])
    item = {"session": "cross-session", "unit": part["unit"], "report_path": part["report_path"],
            "input_reports": [str(path.parent / "validated" / "cross-session.json")],
            "slice_path": part["slice_path"], "index_path": part["index_path"]}
    report = self.report(item, findings=[{"id": item["unit"] + "-F1", "pattern_id": pattern_id,
      "verdict": "UNCERTAIN", "evidence": [{"session": "alpha", "source_line": 2, "quote": "ls"}]}])
    plan = json.loads(path.read_text())
    reads = [Path(part["slice_path"]), Path(part["index_path"])]
    if reads_source:
      reads += [Path(session["document"]) for session in plan["sessions"]]
    return self.transcript(item, report, reads=reads)

  def verify_parts_with_real_outputs(self, part_count=2, failed_pattern=None):
    path, manifest, patterns = self.normal_verify_parts_fixture(part_count=part_count)
    source_item, source_report, source_dir = self.verify_source(path)
    part_dirs = []
    for pattern in patterns:
      part_dirs.append(self.current_part_transcript(path, manifest, pattern["id"],
        reads_source=pattern["id"] != failed_pattern))
    data = json.loads(manifest.read_text())
    for part, directory in zip(data["parts"], part_dirs):
      part["transcript_dirs"] = [str(directory)]
    dump(manifest, data)
    return path, manifest, patterns, source_dir, part_dirs

  def test_verify_current_parts_stage_args_reads_manifest_before_outputs_exist(self):
    path, manifest, patterns = self.normal_verify_parts_fixture(part_count=1)
    source_item, source_report, source_dir = self.verify_source(path)
    staged = self.stage(path, "verify", critic_parts=manifest)
    current = [item for item in staged["items"] if item["unit"] == "verify-current-p1"]
    self.assertEqual(len(current), 1)
    self.assertEqual(current[0]["pattern_ids"], [patterns[0]["id"]])
    self.assertEqual(current[0]["slice_path"], str(path.parent / "verify-current-slice-1.json"))
    self.assertEqual(current[0]["index_path"], str(path.parent / "verify-current-index-1.json"))
    self.assertEqual(current[0]["input_reports"], [str(path.parent / "validated" / "cross-session.json")])
    self.assertEqual(current[0]["source_documents"], [session["document"] for session in json.loads(path.read_text())["sessions"]])
    self.assertFalse(Path(current[0]["report_path"]).exists())

  def test_verify_current_parts_validates_normal_cross_and_finish(self):
    path, manifest, patterns, source_dir, part_dirs = self.verify_parts_with_real_outputs(part_count=1)
    self.validate(path, "verify", [source_dir], critic_parts=manifest)
    result = self.validate(path, "verify", [], critic_parts=manifest)
    self.assertTrue(result["pass"])
    self.assertEqual(json.loads((path.parent / "validation-verify.json").read_text())["units"][0]["unit"], "verify-source")
    (path.parent / "final.md").write_text("normal cross final", encoding="utf-8")
    self.assertEqual(self.cli("finish", "--plan", path)["status"], "complete")

  def test_verify_current_parts_reuses_only_successful_parts_and_keeps_failed_part(self):
    path, manifest, patterns, source_dir, part_dirs = self.verify_parts_with_real_outputs(part_count=2, failed_pattern="P2")
    first = self.validate(path, "verify", [source_dir], critic_parts=manifest, code=2)
    self.assertFalse(first["pass"])
    staged = self.stage(path, "verify", critic_parts=manifest)
    self.assertIn("verify-current-p1", staged["reused_units"])
    self.assertIn("verify-current-p2", {failure["unit"] for failure in staged["failures"]})
    self.assertIn("verify-current-p2", {item["unit"] for item in staged["items"]})
    self.assertNotIn("verify-source", {item["unit"] for item in staged["items"]})
    self.assertIn("verify-source", staged["reused_units"])
    repaired = self.current_part_transcript(path, manifest, "P2")
    result = self.validate(path, "verify", [repaired], critic_parts=manifest)
    self.assertTrue(result["pass"])
    self.assertEqual(self.stage(path, "verify", critic_parts=manifest)["items"], [])

  def test_verify_current_parts_accepts_read_edit_repair_with_own_source_reads(self):
    path, manifest, _patterns, source_dir, _part_dirs = self.verify_parts_with_real_outputs(failed_pattern="P2")
    self.validate(path, "verify", [source_dir], critic_parts=manifest, code=2)
    part = json.loads(manifest.read_text())["parts"][1]
    report_path = Path(part["report_path"])
    before = report_path.read_text()
    repaired = self.current_part_transcript(path, manifest, "P2")
    rows = [json.loads(line) for line in (repaired / "agent-fixture.jsonl").read_text().splitlines()]
    rows = [row for row in rows if not any(block.get("id") == "write" or block.get("tool_use_id") == "write"
      for block in row.get("message", {}).get("content", []) if isinstance(block, dict))]
    report = json.loads(before)
    report["limitations"] = ["source evidence checked"]
    after = json.dumps(report)
    rows += [assistant([{"type": "tool_use", "id": "read-report", "name": "Read", "input": {"file_path": str(report_path)}}]),
      user([{"type": "tool_result", "tool_use_id": "read-report", "content": "1\t" + before}]),
      assistant([{"type": "tool_use", "id": "edit-report", "name": "Edit", "input": {
        "file_path": str(report_path), "old_string": before, "new_string": after}}]),
      user([{"type": "tool_result", "tool_use_id": "edit-report", "content": "updated"}])]
    report_path.write_text(after)
    (repaired / "agent-fixture.jsonl").write_text("\n".join(json.dumps(row) for row in rows))
    result = self.validate(path, "verify", [repaired], critic_parts=manifest)
    self.assertTrue(result["pass"])
    self.assertEqual(self.stage(path, "verify", critic_parts=manifest)["items"], [])
    # A report read and edit alone cannot borrow the original writer's source reads.
    rows = rows[-4:]
    (repaired / "agent-fixture.jsonl").write_text("\n".join(json.dumps(row) for row in rows))
    result = self.validate(path, "verify", [repaired], critic_parts=manifest, code=2)
    self.assertFalse(result["pass"])

  def test_verify_current_parts_rejects_bad_slice_or_assignment_before_dispatch(self):
    path, manifest, _patterns = self.normal_verify_parts_fixture(part_count=1)
    original = json.loads(manifest.read_text())
    for field, value in (("pattern_ids", ["P1", "P1"]), ("pattern_ids", []),
                         ("report_path", str(self.root / "outside.json")),
                         ("index_path", None)):
      changed = copy.deepcopy(original)
      changed["parts"][0][field] = value
      dump(manifest, changed)
      self.stage(path, "verify", critic_parts=manifest, code=2)
    dump(manifest, original)
    slice_path = Path(original["parts"][0]["slice_path"])
    changed = json.loads(slice_path.read_text())
    changed["patterns"][0]["counterevidence"] = "lost evidence"
    dump(slice_path, changed)
    result = self.stage(path, "verify", critic_parts=manifest, code=2)
    self.assertIn("slice differs", result["error"])

  def test_verify_current_parts_changed_report_is_not_reused(self):
    path, manifest, _patterns, source_dir, _part_dirs = self.verify_parts_with_real_outputs(part_count=2)
    self.validate(path, "verify", [source_dir], critic_parts=manifest)
    parts = json.loads(manifest.read_text())["parts"]
    report_path = Path(parts[0]["report_path"])
    changed = json.loads(report_path.read_text())
    changed["limitations"] = ["changed after validation"]
    dump(report_path, changed)
    staged = self.stage(path, "verify", critic_parts=manifest)
    self.assertNotIn("verify-current-p1", staged["reused_units"])
    self.assertIn("verify-current-p2", staged["reused_units"])
    self.assertIn("verify-source", staged["reused_units"])
    self.assertEqual([item["unit"] for item in staged["items"]], ["verify-current-p1"])

  def test_verify_current_parts_allows_one_part_and_rejects_manifest_drift(self):
    path, manifest, patterns = self.normal_verify_parts_fixture(part_count=1)
    source_item, source_report, source_dir = self.verify_source(path)
    context = self.retro().verify_parts_context(manifest, path.parent, require_outputs=False)
    self.assertEqual(len(context["parts"]), 1)
    changed = json.loads(manifest.read_text())
    changed["parts"][0]["pattern_ids"] = ["unknown"]
    dump(manifest, changed)
    self.cli("stage-args", "--plan", path, "--stage", "verify", "--critic-parts", manifest, code=2)


  def test_cross_gives_every_input_observation_exactly_one_destination(self):
    path, cross, units = self.cross_case()
    inputs = fixture_inputs(units)
    report = self.cross_report(cross, units)
    # Reachability witnesses: the fixture must exercise all four destinations, or P1/P2 below prove little.
    self.assertEqual({d["disposition"] for d in report["tracking_dispositions"]},
                     {"kept", "merged", "reclassified", "rejected"})
    self.assertEqual(len(inputs), 8)
    self.assertTrue(oracle_p1(inputs, report["tracking_dispositions"]))
    self.assertTrue(oracle_p2(inputs, report))
    self.cross_errors(path, cross, report, code=0)
    validated = json.loads((path.parent / "validated" / "cross-session.json").read_text())
    self.assertTrue(oracle_p1(inputs, validated["tracking_dispositions"]))
    self.assertTrue(oracle_p2(inputs, validated))

  def test_events_written_by_the_model_on_an_observation_without_evidence_never_survive(self):
    fake = {"observation_key": "toolu_B2|chg-search", "event_key": "toolu_B2", "change_id": "chg-search",
            "event_time": "1900-01-01T00:00:00Z", "loaded": "loaded"}
    path, cross, units = self.cross_case()

    def forge(report):
      forged = report["tracking_observations"][3]
      self.assertEqual(forged["outcome"], "unreviewed")
      del forged["evidence"]
      forged["events"] = [fake]

    # The forged event would be the only thing carrying toolu_B2 into the output; with events re-derived it is absent.
    errors = self.cross_errors(path, cross, self.cross_report(cross, units, forge), code=2)
    self.assertIn("toolu_B2", errors)
    self.assertFalse((path.parent / "validated" / "cross-session.json").exists())
    # Control: the same observation with its evidence in place passes, so the failure above is the forged events.
    self.cross_errors(path, cross, self.cross_report(cross, units), code=0)

  def test_validated_reading_has_no_model_written_events_on_an_unreviewed_observation(self):
    path, _ = self.prepare([user(), call("toolu_F", RECENT)])
    item = self.stage(path, "reading")["items"][0]
    fake = {"observation_key": "toolu_F|chg-1", "event_key": "toolu_F", "change_id": "chg-1",
            "event_time": "1900-01-01T00:00:00Z", "loaded": "loaded"}
    observation = {"issue_id": "iss-1", "change_id": "chg-1", "outcome": "unreviewed", "events": [fake]}
    self.validate(path, "reading", [self.transcript(item, self.report(item, tracking_observations=[observation]))])
    saved = json.loads((path.parent / "validated" / f"{item['unit']}.json").read_text())
    self.assertEqual(saved["tracking_observations"][0]["events"], [])
    self.assertFalse("1900-01-01" in json.dumps(saved))

  def test_cross_rejects_an_input_observation_without_a_destination_and_names_it(self):
    path, cross, units = self.cross_case()
    inputs = fixture_inputs(units)
    for key in inputs:
      def drop(report, key=key):
        report["tracking_dispositions"] = [d for d in report["tracking_dispositions"] if d["observation_key"] != key]
      event_key, change_id = key.split("|")
      with self.subTest(key=key):
        # Calibration: the test's own P1 must fail on the mutated report, or this case proves nothing.
        mutated = self.cross_report(cross, units, drop)
        self.assertFalse(oracle_p1(inputs, mutated["tracking_dispositions"]))
        errors = self.cross_errors(path, cross, mutated)
        self.assertTrue(event_key in errors and change_id in errors, errors)

  def test_cross_rejects_reclassified_or_rejected_without_a_reason(self):
    path, cross, units = self.cross_case()
    inputs = fixture_inputs(units)
    for key, disposition in (("toolu_B2|chg-search", "reclassified"), ("toolu_B3|chg-hook", "rejected")):
      for blank in (None, "", "   "):
        def strip(report, key=key, blank=blank):
          entry = next(d for d in report["tracking_dispositions"] if d["observation_key"] == key)
          if blank is None:
            entry.pop("reason")
          else:
            entry["reason"] = blank
        with self.subTest(key=key, reason=blank):
          mutated = self.cross_report(cross, units, strip)
          self.assertEqual(next(d for d in mutated["tracking_dispositions"] if d["observation_key"] == key)["disposition"], disposition)
          self.assertFalse(oracle_p2(inputs, mutated))
          errors = self.cross_errors(path, cross, mutated)
          self.assertTrue(key.split("|")[0] in errors and "reason" in errors, errors)

  def test_cross_only_merges_the_same_event_and_never_across_events(self):
    path, cross, units = self.cross_case()
    cases = {
      "different event, same rule": ("toolu_B1|chg-search", "toolu_B2|chg-search"),
      "same event, different change": ("toolu_A1|chg-hook", "toolu_A1|chg-search"),
    }
    for label, (key, into) in cases.items():
      def wrong_target(report, key=key, into=into):
        entry = next(d for d in report["tracking_dispositions"] if d["observation_key"] == key)
        entry.update({"disposition": "merged", "merged_into": into})
      with self.subTest(label):
        errors = self.cross_errors(path, cross, self.cross_report(cross, units, wrong_target))
        self.assertTrue(key.split("|")[0] in errors and into.split("|")[0] in errors and "merge" in errors, errors)

  def test_legacy_cross_report_without_per_observation_destinations_is_reported_as_legacy(self):
    path, cross, units = self.cross_case()
    def legacy(report):
      del report["tracking_dispositions"]
    errors = self.cross_errors(path, cross, self.cross_report(cross, units, legacy))
    self.assertIn("legacy", errors)
    self.assertIn("tracking_dispositions", errors)

  def test_cross_rejects_a_second_destination_for_the_same_observation(self):
    path, cross, units = self.cross_case()
    def twice(report):
      report["tracking_dispositions"].append({"observation_key": "toolu_A1|chg-search", "disposition": "rejected", "reason": "also dropped"})
    mutated = self.cross_report(cross, units, twice)
    self.assertFalse(oracle_p1(fixture_inputs(units), mutated["tracking_dispositions"]))
    errors = self.cross_errors(path, cross, mutated)
    self.assertTrue("toolu_A1" in errors and "chg-search" in errors and "more than one" in errors, errors)

  def test_cross_requires_merge_with_every_source_listed_when_an_event_was_reported_twice(self):
    path, cross, units = self.cross_case()
    beta = units["beta"]
    def entry(report):
      return next(d for d in report["tracking_dispositions"] if d["observation_key"] == "toolu_B1|chg-search")
    def as_kept(report):
      for field in ("merged_into", "merged_from"):
        entry(report).pop(field)
      entry(report)["disposition"] = "kept"
    def missing_source(report):
      entry(report)["merged_from"] = [{"unit": beta, "issue_id": "iss-1"}]
    def invented_source(report):
      entry(report)["merged_from"].append({"unit": beta, "issue_id": "iss-9"})
    for label, mutate in (("kept though reported twice", as_kept), ("a source left out", missing_source), ("a source invented", invented_source)):
      with self.subTest(label):
        errors = self.cross_errors(path, cross, self.cross_report(cross, units, mutate))
        self.assertTrue("toolu_B1" in errors and "chg-search" in errors and "merged_from" in errors, errors)

  def test_cross_rejects_merging_an_observation_only_one_input_reported(self):
    path, cross, units = self.cross_case()
    def lone_merge(report):
      next(d for d in report["tracking_dispositions"] if d["observation_key"] == "toolu_C1|chg-search").update(
        {"disposition": "merged", "merged_into": "toolu_C1|chg-search", "merged_from": [{"unit": units["gamma"], "issue_id": "iss-2"}]})
    errors = self.cross_errors(path, cross, self.cross_report(cross, units, lone_merge))
    self.assertTrue("toolu_C1" in errors and "nothing to merge" in errors, errors)

  def test_cross_rejects_an_outcome_that_differs_from_the_input_without_being_reclassified(self):
    path, cross, units = self.cross_case()
    inputs = fixture_inputs(units)
    def silently_changed(report):
      entry = next(d for d in report["tracking_dispositions"] if d["observation_key"] == "toolu_B2|chg-search")
      entry.update({"disposition": "kept"})
      entry.pop("reason"), entry.pop("to_outcome")
    mutated = self.cross_report(cross, units, silently_changed)
    self.assertFalse(oracle_p2(inputs, mutated))
    errors = self.cross_errors(path, cross, mutated)
    self.assertTrue("toolu_B2" in errors and "chg-search" in errors and "outcome" in errors, errors)

  def test_cross_rejects_a_reclassification_that_the_output_does_not_show(self):
    path, cross, units = self.cross_case()
    def wrong_target(report):
      next(d for d in report["tracking_dispositions"] if d["observation_key"] == "toolu_B2|chg-search")["to_outcome"] = "not_applicable"
    errors = self.cross_errors(path, cross, self.cross_report(cross, units, wrong_target))
    self.assertTrue("toolu_B2" in errors and "to_outcome" in errors, errors)

  def test_cross_rejects_a_kept_observation_missing_from_the_output_and_a_rejected_one_still_in_it(self):
    path, cross, units = self.cross_case()
    def gamma_vanishes(report):
      report["tracking_observations"] = [o for o in report["tracking_observations"] if o["evidence"][0]["session"] != "gamma"]
    def rejected_returns(report):
      report["tracking_observations"][1]["evidence"].append({"session": "beta", "source_line": 4, "quote": "ls", "role": "action"})
    for label, mutate, key, wording in (("kept but gone", gamma_vanishes, "toolu_C1", "absent"),
                                         ("rejected but cited", rejected_returns, "toolu_B3", "still cited")):
      with self.subTest(label):
        errors = self.cross_errors(path, cross, self.cross_report(cross, units, mutate))
        self.assertTrue(key in errors and wording in errors, errors)

  def test_cross_rejects_an_unknown_destination_name(self):
    path, cross, units = self.cross_case()
    def odd(report):
      report["tracking_dispositions"][0]["disposition"] = "dropped"
    errors = self.cross_errors(path, cross, self.cross_report(cross, units, odd))
    self.assertTrue("toolu_A1" in errors and "dropped" in errors, errors)

  def test_all_three_stages_derive_the_same_event_key(self):
    path, _ = self.prepare([user("source finding"), call("toolu_F5", RECENT), assistant("x" * 850000)])
    items = self.stage(path, "reading")["items"]
    self.assertEqual(len(items), 2)
    evidence = [{"session": "human", "source_line": 2, "quote": "ls", "role": "action"}]
    observation = {"issue_id": "iss-1", "change_id": "chg-1", "outcome": "recurrence", "evidence": evidence}
    ids = [item["unit"] + ":f" for item in items]
    finding = lambda key: {"id": key, "evidence": [{"session": "human", "source_line": 1, "quote": "source finding"}],
                           "counterevidence": "bounded counterevidence"}
    dirs = [self.transcript(item, self.report(item, [finding(key)], tracking_observations=[observation] if n == 0 else []))
            for n, (item, key) in enumerate(zip(items, ids))]
    self.validate(path, "reading", dirs)
    merge = self.stage(path, "session-merge")["items"][0]
    quote = [{"session": "human", "source_line": 1, "quote": "source finding"}]
    pattern = {"id": merge["unit"] + "-P1", "source_finding_ids": ids, "evidence": quote, "counterevidence": "bounded counterevidence"}
    merged = self.report(merge, patterns=[pattern], tracking_observations=[observation],
                         dispositions=[{"source_finding_id": key, "disposition": "merged", "reason": "same cause"} for key in ids])
    self.validate(path, "session-merge", [self.transcript(merge, merged, reads=[])])
    cross = self.stage(path, "cross")["items"][0]
    sid = pattern["id"]
    report = self.report(cross, patterns=[{"id": "P1", "source_finding_ids": [sid], "evidence": quote, "counterevidence": "bounded counterevidence"}],
                         tracking_observations=[observation], dispositions=[{"source_record_id": sid, "disposition": "kept", "reason": "relevant"}],
                         tracking_dispositions=[{"observation_key": "toolu_F5|chg-1", "disposition": "kept"}])
    self.validate(path, "cross", [self.transcript(cross, report, reads=[])])
    keys = {}
    for stage, unit in (("reading", items[0]["unit"]), ("session-merge", merge["unit"]), ("cross", "cross-session")):
      validated = json.loads((path.parent / "validated" / (unit + ".json")).read_text())
      keys[stage] = [event["observation_key"] for obs in validated["tracking_observations"] for event in obs["events"]]
    self.assertEqual(keys, {"reading": ["toolu_F5|chg-1"], "session-merge": ["toolu_F5|chg-1"], "cross": ["toolu_F5|chg-1"]})


  # ---- real-data fixes (ticket 10 findings F1, F4, F9) ------------------------------------

  def test_every_line_of_one_tool_call_gives_the_same_event_time_in_validate(self):
    called, answered = "2026-10-20T01:05:00Z", "2026-10-20T01:07:00Z"
    path, _ = self.prepare([user(), call("toolu_R1", called), result_row("toolu_R1", answered)])
    dump(path.parent / "tracking-context.json", {"changes": [
      {"id": "chg-1", "kind": "hook", "effective_time": "2026-10-20T00:30:00Z"}]})
    observations = [
      {"issue_id": "iss-1", "change_id": "chg-1", "outcome": "recurrence",
       "evidence": [{"session": "human", "source_line": 2, "quote": "ls", "role": "action"}]},
      {"issue_id": "iss-1", "change_id": "chg-1", "outcome": "recurrence",
       "evidence": [{"session": "human", "source_line": 3, "quote": "output", "role": "action"}]}]
    items = self.stage(path, "reading")["items"]
    self.validate(path, "reading", [self.transcript(item, self.report(item, tracking_observations=observations)) for item in items])
    validated = json.loads((path.parent / "validated" / (items[0]["unit"] + ".json")).read_text())
    for observation in validated["tracking_observations"]:
      event = observation["events"][0]
      self.assertEqual((event["event_key"], event["event_time"], event["source_line"]), ("toolu_R1", called, 2))
      self.assertEqual(observation["evidence"][0]["event_time"], called)
    # The cited line and quote stay as written: the result line is still the evidence the model pointed at.
    self.assertEqual([o["evidence"][0]["source_line"] for o in validated["tracking_observations"]], [2, 3])
    self.assertEqual(validated["tracking_observations"][1]["evidence"][0]["quote"], "output")

  def tracking_errors(self, observations, code=2):
    path, _ = self.prepare([user(), call("toolu_T", RECENT)])
    items = self.stage(path, "reading")["items"]
    dirs = [self.transcript(item, self.report(item, tracking_observations=observations)) for item in items]
    result = self.validate(path, "reading", dirs, code=code)
    return " | ".join(error for unit in result["units"] for error in unit["errors"])

  def test_tracking_observation_without_a_change_id_fails_and_names_which_one(self):
    good = {"issue_id": "iss-ok", "change_id": "chg-1", "outcome": "recurrence",
            "evidence": [{"session": "human", "source_line": 2, "quote": "ls", "role": "action"}]}
    self.tracking_errors([good], code=0)
    for label, mutate in (("null", lambda o: o.update(change_id=None)), ("missing", lambda o: o.pop("change_id")),
                          ("blank", lambda o: o.update(change_id=" "))):
      bad = {**good, "issue_id": "iss-" + label}
      mutate(bad)
      errors = self.tracking_errors([good, bad])
      self.assertIn("tracking_observations[1]", errors, label)
      self.assertIn("iss-" + label, errors, label)
      self.assertIn("change_id", errors, label)
    # An unreviewed observation still has to say which change it is about.
    self.assertIn("change_id", self.tracking_errors([{"issue_id": "iss-u", "change_id": None, "outcome": "unreviewed"}]))

  def test_tracking_observation_needs_structured_evidence_unless_unreviewed(self):
    pointer = {"session": "human", "source_line": 2, "quote": "ls", "role": "action"}
    for outcome in ("recurrence", "opportunity_met", "not_applicable"):
      errors = self.tracking_errors([{"issue_id": "iss-" + outcome, "change_id": "chg-1", "outcome": outcome}])
      self.assertIn("iss-" + outcome, errors)
      self.assertIn("evidence", errors)
    free_text = {"issue_id": "iss-free", "change_id": "chg-1", "outcome": "recurrence", "evidence": "ran ls at line 2"}
    self.assertIn("iss-free", self.tracking_errors([free_text]))
    for label, broken in (("quote", {k: v for k, v in pointer.items() if k != "quote"}),
                          ("source_line", {**pointer, "source_line": "2"}), ("session", {**pointer, "session": ""})):
      errors = self.tracking_errors([{"issue_id": "iss-" + label, "change_id": "chg-1", "outcome": "recurrence", "evidence": [broken]}])
      self.assertIn("iss-" + label, errors, label)
    # Positive controls: the same shapes pass when they are complete, and unreviewed may have no evidence at all.
    self.tracking_errors([{"issue_id": "iss-1", "change_id": "chg-1", "outcome": "recurrence", "evidence": [pointer]},
                          {"issue_id": "iss-2", "change_id": "chg-1", "outcome": "unreviewed"}], code=0)

  def test_session_merge_and_cross_apply_the_same_tracking_checks(self):
    path, _ = self.prepare([user("source finding"), assistant("x" * 850000)])
    evidence = [{"session": "human", "source_line": 1, "quote": "source finding"}]
    seen = {"issue_id": "iss-1", "change_id": "chg-1", "outcome": "unreviewed"}
    ids, dirs = [], []
    for item in self.stage(path, "reading")["items"]:
      ids.append(item["unit"] + ":f")
      finding = {"id": ids[-1], "evidence": evidence, "counterevidence": "bounded counterevidence"}
      dirs.append(self.transcript(item, self.report(item, [finding], tracking_observations=[seen])))
    self.validate(path, "reading", dirs)
    merge = self.stage(path, "session-merge")["items"][0]
    pattern = {"id": merge["unit"] + "-P1", "source_finding_ids": ids, "evidence": evidence, "counterevidence": "bounded counterevidence"}
    merged = [{"source_finding_id": key, "disposition": "merged", "reason": "same cause"} for key in ids]

    def merge_with(observations, code):
      report = self.report(merge, patterns=[pattern], tracking_observations=observations, dispositions=merged)
      result = self.validate(path, "session-merge", [self.transcript(merge, report, reads=[])], code=code)
      return " | ".join(error for unit in result["units"] for error in unit["errors"])

    errors = merge_with([seen, {"issue_id": "iss-null", "change_id": None, "outcome": "unreviewed"}], 2)
    self.assertIn("tracking_observations[1]", errors)
    self.assertIn("iss-null", errors)
    errors = merge_with([seen, {"issue_id": "iss-bare", "change_id": "chg-1", "outcome": "recurrence"}], 2)
    self.assertIn("iss-bare", errors)
    merge_with([seen, {"issue_id": "iss-ok", "change_id": "chg-2", "outcome": "unreviewed"}], 0)
    cross = self.stage(path, "cross")["items"][0]
    cross_pattern = {"id": "P1", "source_finding_ids": [pattern["id"]], "evidence": evidence, "counterevidence": "bounded counterevidence"}
    kept = [{"source_record_id": pattern["id"], "disposition": "kept", "reason": "relevant"}]

    def cross_with(observations, code):
      report = self.report(cross, patterns=[cross_pattern], tracking_observations=observations, dispositions=kept)
      result = self.validate(path, "cross", [self.transcript(cross, report, reads=[])], code=code)
      return " | ".join(error for unit in result["units"] for error in unit["errors"])

    errors = cross_with([seen, {"issue_id": "iss-null", "change_id": None, "outcome": "unreviewed"}], 2)
    self.assertIn("tracking_observations[1]", errors)
    self.assertIn("iss-null", errors)
    self.assertIn("iss-bare", cross_with([seen, {"issue_id": "iss-bare", "change_id": "chg-1", "outcome": "not_applicable"}], 2))
    cross_with([seen, {"issue_id": "iss-ok", "change_id": "chg-2", "outcome": "unreviewed"}], 0)

  def test_an_observation_without_a_change_never_becomes_a_none_key(self):
    path, _ = self.prepare([user(), call("toolu_N", RECENT)])
    dump(path.parent / "tracking-context.json", {"changes": [
      {"id": "chg-1", "kind": "hook", "effective_time": "2026-10-20T00:30:00Z"}]})
    bad = {"issue_id": "iss-null", "change_id": None, "outcome": "recurrence",
           "evidence": [{"session": "human", "source_line": 2, "quote": "ls", "role": "action"}]}
    items = self.stage(path, "reading")["items"]
    dirs = [self.transcript(item, self.report(item, tracking_observations=[bad])) for item in items]
    self.validate(path, "reading", dirs, code=2)
    # A rejected unit leaves no validated copy for a later stage to read an "…|None" key from.
    self.assertFalse((path.parent / "validated" / (items[0]["unit"] + ".json")).exists())
    good = {**bad, "change_id": "chg-1"}
    dirs = [self.transcript(item, self.report(item, tracking_observations=[good])) for item in items]
    self.validate(path, "reading", dirs)
    validated = json.loads((path.parent / "validated" / (items[0]["unit"] + ".json")).read_text())
    self.assertEqual(validated["tracking_observations"][0]["events"][0]["observation_key"], "toolu_N|chg-1")

  # ---- evidence roles (ticket 10 finding F6): only an action is an event, a context supports one ----

  def point(self, session, line, role, quote="ls", **extra):
    return {"session": session, "source_line": line, "quote": quote, "role": role, **extra}

  def test_every_tracking_evidence_needs_a_role_and_the_error_names_which_one(self):
    good = {"issue_id": "iss-ok", "change_id": "chg-1", "outcome": "recurrence", "evidence": [self.point("human", 2, "action")]}
    self.tracking_errors([good], code=0)
    for label, role in (("missing", None), ("unknown", "bystander"), ("cased", "Action"), ("blank", "")):
      bad = {**good, "issue_id": "iss-" + label, "evidence": [self.point("human", 2, "action"), self.point("human", 2, role)]}
      if role is None:
        del bad["evidence"][1]["role"]
      errors = self.tracking_errors([good, bad])
      self.assertIn("tracking_observations[1]", errors, label)
      self.assertIn("iss-" + label, errors, label)
      self.assertIn("evidence[1]", errors, label)
      self.assertIn("role", errors, label)
      self.assertNotIn("evidence[0]", errors, label)
    # The same shape passes with either valid role on the second entry.
    for role in ("action", "context"):
      self.tracking_errors([{**good, "evidence": [self.point("human", 2, "action"), self.point("human", 2, role)]}], code=0)

  def test_an_observation_that_is_not_unreviewed_needs_at_least_one_action(self):
    for outcome in ("recurrence", "opportunity_met", "not_applicable"):
      only_context = {"issue_id": "iss-" + outcome, "change_id": "chg-1", "outcome": outcome, "evidence": [self.point("human", 2, "context")]}
      errors = self.tracking_errors([only_context])
      self.assertIn("iss-" + outcome, errors)
      self.assertIn("at least one evidence with role 'action'", errors)
      # Positive control: adding one action to the same evidence makes it pass.
      with_action = {**only_context, "evidence": [self.point("human", 2, "action"), self.point("human", 2, "context", quote="output")]}
      self.tracking_errors([with_action], code=0)
    # Unreviewed is exempt from the action requirement but not from the role value.
    self.tracking_errors([{"issue_id": "iss-u", "change_id": "chg-1", "outcome": "unreviewed"}], code=0)
    self.assertIn("role", self.tracking_errors([{"issue_id": "iss-u2", "change_id": "chg-1", "outcome": "unreviewed",
                                                 "evidence": [{"session": "human", "source_line": 2, "quote": "ls"}]}]))

  def too_large_session(self):
    """Deidentified 11-04 shape: two blown-up searches, each followed by TaskStop, a narrower retry and a read of the saved output."""
    stamps = {n: f"2026-10-20T01:0{n}:00Z" for n in range(2, 8)}
    path, _ = self.prepare([user(), call("toolu_S1", stamps[2]), call("toolu_STOP1", stamps[3]), call("toolu_NARROW", stamps[4]),
                            call("toolu_S2", stamps[5]), call("toolu_READ", stamps[6]), call("toolu_STOP2", stamps[7])])
    dump(path.parent / "tracking-context.json", {"changes": [
      {"id": "chg-search", "kind": "hook", "effective_time": "2026-10-20T00:30:00Z"},
      {"id": "chg-other", "kind": "hook", "effective_time": "2026-10-20T00:30:00Z"}]})
    return path, stamps

  def test_events_come_only_from_action_evidence_and_context_joins_the_nearest_earlier_action(self):
    path, stamps = self.too_large_session()
    two_actions = {"issue_id": "iss-1", "change_id": "chg-search", "outcome": "recurrence", "evidence": [
      self.point("human", 2, "action"), self.point("human", 3, "context"),
      self.point("human", 4, "context", event_key="toolu_FORGED", event_time="2000-01-01T00:00:00Z"),
      self.point("human", 5, "action"), self.point("human", 6, "context"), self.point("human", 7, "context")]}
    # Both contexts precede every action, so they fall back to that session's first action (line 5), not the last (6).
    context_first = {"issue_id": "iss-2", "change_id": "chg-other", "outcome": "recurrence", "evidence": [
      self.point("human", 3, "context"), self.point("human", 4, "context"), self.point("human", 5, "action"),
      self.point("human", 6, "action")]}
    items = self.stage(path, "reading")["items"]
    self.validate(path, "reading", [self.transcript(item, self.report(item, tracking_observations=[two_actions, context_first]))
                                    for item in items])
    validated = json.loads((path.parent / "validated" / (items[0]["unit"] + ".json")).read_text())
    first, second = validated["tracking_observations"]
    # Six evidence entries, two actions: two events, not six.
    self.assertEqual(len(first["evidence"]), 6)
    self.assertEqual([e["observation_key"] for e in first["events"]], ["toolu_S1|chg-search", "toolu_S2|chg-search"])
    self.assertEqual([e["event_time"] for e in first["events"]], [stamps[2], stamps[5]])
    self.assertEqual([(e["source_line"], e["role"], e.get("event_key")) for e in first["evidence"]],
                     [(2, "action", None), (3, "context", "toolu_S1"), (4, "context", "toolu_S1"),
                      (5, "action", None), (6, "context", "toolu_S2"), (7, "context", "toolu_S2")])
    # A model-written event_key or time on a context never survives; both come from the raw session.
    self.assertEqual(first["evidence"][2]["event_time"], stamps[4])
    self.assertEqual([e["event_key"] for e in first["evidence"] if e["role"] == "context" and e["source_line"] != 4],
                     ["toolu_S1", "toolu_S2", "toolu_S2"])
    self.assertEqual([e["observation_key"] for e in second["events"]], ["toolu_S2|chg-other", "toolu_READ|chg-other"])
    self.assertEqual([e["event_key"] for e in second["evidence"] if e["role"] == "context"], ["toolu_S2", "toolu_S2"])

  def test_a_context_on_the_result_line_of_an_action_joins_that_action_not_the_one_before(self):
    # A tool result resolves to its call's line, so the result of S2 sits on S2's own line, not after it.
    path, _ = self.prepare([user(), call("toolu_S1", RECENT), call("toolu_S2", RECENT), result_row("toolu_S2", RECENT)])
    dump(path.parent / "tracking-context.json", {"changes": [
      {"id": "chg-1", "kind": "hook", "effective_time": "2026-10-20T00:30:00Z"}]})
    observation = {"issue_id": "iss-1", "change_id": "chg-1", "outcome": "recurrence", "evidence": [
      self.point("human", 2, "action"), self.point("human", 3, "action"), self.point("human", 4, "context", quote="output")]}
    items = self.stage(path, "reading")["items"]
    self.validate(path, "reading", [self.transcript(item, self.report(item, tracking_observations=[observation])) for item in items])
    validated = json.loads((path.parent / "validated" / (items[0]["unit"] + ".json")).read_text())
    self.assertEqual(validated["tracking_observations"][0]["evidence"][2]["event_key"], "toolu_S2")

  def test_a_context_in_a_session_with_no_action_fails_and_names_which_one(self):
    self.source("alpha", [user(), call("toolu_A1", RECENT)])
    self.source("beta", [user(), call("toolu_B1", RECENT)])
    path, _ = self.prepare()
    items = {item["session"]: item for item in self.stage(path, "reading")["items"]}
    orphan = {"issue_id": "iss-orphan", "change_id": "chg-1", "outcome": "recurrence",
              "evidence": [self.point("alpha", 2, "action"), self.point("beta", 2, "context")]}

    def validate_with(observation, code):
      dirs = [self.transcript(items[name], self.report(items[name], tracking_observations=[observation] if name == "alpha" else []))
              for name in ("alpha", "beta")]
      result = self.validate(path, "reading", dirs, code=code)
      return " | ".join(error for unit in result["units"] for error in unit["errors"])

    errors = validate_with(orphan, 2)
    self.assertIn("iss-orphan", errors)
    self.assertIn("evidence[1]", errors)
    self.assertIn("beta", errors)
    self.assertIn("no action", errors)
    # Positive control: an action in the context's own session gives it a home, and it joins that action's event.
    homed = {**orphan, "evidence": [*orphan["evidence"], self.point("beta", 2, "action")]}
    validate_with(homed, 0)
    validated = json.loads((path.parent / "validated" / (items["alpha"]["unit"] + ".json")).read_text())
    context = validated["tracking_observations"][0]["evidence"][1]
    self.assertEqual((context["session"], context["event_key"]), ("beta", "toolu_B1"))

  def test_all_three_stages_check_roles_and_cross_accounts_per_action_event(self):
    path, _ = self.prepare([user("source finding"), call("toolu_R", RECENT), call("toolu_R2", RECENT), assistant("x" * 850000)])
    items = self.stage(path, "reading")["items"]
    quote = [{"session": "human", "source_line": 1, "quote": "source finding"}]
    seen = {"issue_id": "iss-1", "change_id": "chg-1", "outcome": "recurrence",
            "evidence": [self.point("human", 2, "action"), self.point("human", 3, "context")]}
    ids = [item["unit"] + ":f" for item in items]
    dirs = [self.transcript(item, self.report(item, [{"id": key, "evidence": quote, "counterevidence": "bounded counterevidence"}],
                                              tracking_observations=[seen] if n == 0 else []))
            for n, (item, key) in enumerate(zip(items, ids))]
    self.validate(path, "reading", dirs)
    merge = self.stage(path, "session-merge")["items"][0]
    pattern = {"id": merge["unit"] + "-P1", "source_finding_ids": ids, "evidence": quote, "counterevidence": "bounded counterevidence"}
    merged = [{"source_finding_id": key, "disposition": "merged", "reason": "same cause"} for key in ids]
    bad = {
      "no role": {**seen, "evidence": [{"session": "human", "source_line": 2, "quote": "ls"}]},
      "only context": {**seen, "evidence": [self.point("human", 3, "context")]},
    }

    def merge_with(observation, code):
      report = self.report(merge, patterns=[pattern], tracking_observations=[observation], dispositions=merged)
      result = self.validate(path, "session-merge", [self.transcript(merge, report, reads=[])], code=code)
      return " | ".join(error for unit in result["units"] for error in unit["errors"])

    for label, observation in bad.items():
      self.assertTrue(merge_with(observation, 2), label)
    merge_with(seen, 0)
    cross = self.stage(path, "cross")["items"][0]
    cross_pattern = {"id": "P1", "source_finding_ids": [pattern["id"]], "evidence": quote, "counterevidence": "bounded counterevidence"}
    kept = [{"source_record_id": pattern["id"], "disposition": "kept", "reason": "relevant"}]

    def cross_with(observation, destinations, code):
      report = self.report(cross, patterns=[cross_pattern], tracking_observations=[observation], dispositions=kept,
                           tracking_dispositions=destinations)
      result = self.validate(path, "cross", [self.transcript(cross, report, reads=[])], code=code)
      return " | ".join(error for unit in result["units"] for error in unit["errors"])

    one = [{"observation_key": "toolu_R|chg-1", "disposition": "kept"}]
    for label, observation in bad.items():
      self.assertTrue(cross_with(observation, one, 2), label)
    # One destination for the one action; the context's own call (toolu_R2) owes none and may not be given one.
    cross_with(seen, one, 0)
    validated = json.loads((path.parent / "validated" / "cross-session.json").read_text())
    kept_observation = validated["tracking_observations"][0]
    self.assertEqual([e["observation_key"] for e in kept_observation["events"]], ["toolu_R|chg-1"])
    self.assertEqual([(e["role"], e.get("event_key")) for e in kept_observation["evidence"]], [("action", None), ("context", "toolu_R")])
    extra = one + [{"observation_key": "toolu_R2|chg-1", "disposition": "kept"}]
    self.assertIn("unknown input observation", cross_with(seen, extra, 2))

  def test_sdk_cli_session_without_human_is_excluded_and_resolved_in_finish(self):
    self.source("human", [user("real human turn")])
    sdk_cli = self.source("sleeptest", [
      user("<command-message>sleeptest</command-message>\n<command-name>/sleeptest</command-name>",
           promptSource=None, origin=None, entrypoint="sdk-cli", turnOrigin="sdk"),
      assistant("done"),
    ])
    _, inv = self.inventory()
    self.assertNotIn("sleeptest", {r["session"] for r in inv["unknown"]})
    excluded = next(r for r in inv["excluded"] if r["session"] == "sleeptest")
    self.assertEqual(excluded["reasons"], ["sdk-without-human"])

    # A plan prepared before the classifier recognized sdk-cli still has the entry in plan.unknown;
    # finish re-checks the source rows without rewriting plan.json, while genuine unknown still blocks.
    path, plan = self.prepare([user("real human turn")])
    plan["unknown"] = [{"session": "sleeptest", "source": str(sdk_cli), "project": str(sdk_cli.parent),
                        "classification": "unknown", "reasons": ["human-origin-unconfirmed"],
                        "slash_only": False, "limitations": [], "estimated_chars": 100}]
    dump(path, plan)
    self.read_pass(path)
    self.validate(path, "session-merge", [])
    cross = self.stage(path, "cross")["items"][0]
    self.validate(path, "cross", [self.transcript(cross, self.report(cross, patterns=[], dispositions=[]), reads=[])])
    critics = self.stage(path, "verify")["items"]
    self.validate(path, "verify", [self.transcript(c, self.report(c, findings=[]), reads=c["input_reports"]) for c in critics])
    (path.parent / "final.md").write_text("complete report", encoding="utf-8")
    self.assertEqual(self.cli("finish", "--plan", path)["status"], "complete")

    genuine_unknown = self.source("mystery", [user("unmarked", promptSource=None, origin={}), assistant("reply")])
    plan["unknown"] = [{"session": "mystery", "source": str(genuine_unknown), "project": str(genuine_unknown.parent),
                        "classification": "unknown", "reasons": ["human-origin-unconfirmed"],
                        "slash_only": False, "limitations": [], "estimated_chars": 100}]
    dump(path, plan)
    (path.parent / "completion.json").unlink()
    self.cli("finish", "--plan", path, code=2)

  def test_verify_current_parts_finish_survives_external_file_edits_after_validation(self):
    path, manifest, _patterns = self.normal_verify_parts_fixture(part_count=1)
    live_file = self.root / "live_target.py"
    moved_file = self.root / "scratch_spec.md"
    live_file.write_text("header\nbuggy_window = len(events)\n", encoding="utf-8")
    moved_file.write_text("# Spec\nactive line\n", encoding="utf-8")

    _, _, source_dir = self.verify_source(path)
    data = json.loads(Path(manifest).read_text())
    part = data["parts"][0]
    item = {"session": "cross-session", "unit": part["unit"], "report_path": part["report_path"],
            "input_reports": [str(path.parent / "validated" / "cross-session.json")],
            "slice_path": part["slice_path"], "index_path": part["index_path"]}
    report = self.report(item, findings=[{
      "id": item["unit"] + "-F1",
      "pattern_id": "P1",
      "verdict": "CONFIRMED",
      "evidence": [{"session": "alpha", "source_line": 2, "quote": "ls"}],
      "current_evidence": [
        {"path": str(live_file), "line": 2, "observation": "unfiltered window"},
        {"path": str(moved_file), "line": 2, "observation": "spec exists"},
      ],
    }])
    plan = json.loads(path.read_text())
    reads = ([Path(part["slice_path"]), Path(part["index_path"])]
             + [Path(s["document"]) for s in plan["sessions"]]
             + [live_file, moved_file])
    part_dir = self.transcript(item, report, reads=reads)
    data["parts"][0]["transcript_dirs"] = [str(part_dir)]
    dump(manifest, data)

    validated = self.validate(path, "verify", [source_dir], critic_parts=manifest)
    self.assertTrue(validated["pass"])

    # After retro validation passes, fixing external files or archiving external scratch docs must not break reuse/finish.
    live_file.write_text("header\nfixed_window = [e for e in events if e >= cut]\n", encoding="utf-8")
    moved_file.unlink()
    self.assertEqual(self.stage(path, "verify", critic_parts=manifest)["items"], [])
    (path.parent / "final.md").write_text("post-fix finish", encoding="utf-8")
    self.assertEqual(self.cli("finish", "--plan", path)["status"], "complete")

  def test_verify_current_parts_validate_tolerates_concurrent_external_edits_and_reuses_passed_parts(self):
    path, manifest, _patterns = self.normal_verify_parts_fixture(part_count=2)
    ext_one = self.root / "startup_credits.md"
    ext_two = self.root / "competitive_memory.md"
    ext_one.write_text("title\nrow one\n", encoding="utf-8")
    ext_two.write_text("---\nname: check\n---\nPerkRadar: 0 incidents\n", encoding="utf-8")

    _, _, source_dir = self.verify_source(path)
    data = json.loads(Path(manifest).read_text())
    plan = json.loads(path.read_text())

    def make_part(index, pid, ext_path, line_no):
      part = data["parts"][index]
      item = {"session": "cross-session", "unit": part["unit"], "report_path": part["report_path"],
              "input_reports": [str(path.parent / "validated" / "cross-session.json")],
              "slice_path": part["slice_path"], "index_path": part["index_path"]}
      rep = self.report(item, findings=[{
        "id": item["unit"] + "-F1",
        "pattern_id": pid,
        "verdict": "CONFIRMED",
        "evidence": [{"session": "alpha", "source_line": 2, "quote": "ls"}],
        "current_evidence": [{"path": str(ext_path), "line": line_no, "observation": "present at read time"}],
      }])
      reads = ([Path(part["slice_path"]), Path(part["index_path"])]
               + [Path(s["document"]) for s in plan["sessions"]]
               + [ext_path])
      return self.transcript(item, rep, reads=reads)

    p1_dir = make_part(0, "P1", ext_one, 2)
    data["parts"][0]["transcript_dirs"] = [str(p1_dir)]
    dump(manifest, data)

    # First validate run: p1 passes, p2 is still missing -> validation fails overall, p1 recorded as passed.
    first = self.validate(path, "verify", [source_dir], critic_parts=manifest, code=2)
    self.assertEqual([u["pass"] for u in first["units"]], [True, False])

    # Another live session archives ext_one (already validated in p1) and prepends rows to ext_two AFTER p2 reads it.
    ext_one.unlink()
    p2_dir = make_part(1, "P2", ext_two, 4)
    ext_two.write_text("---\nname: check\n---\nNewEntry1: added concurrently\nNewEntry2: added concurrently\nPerkRadar: 0 incidents\n", encoding="utf-8")
    data["parts"][1]["transcript_dirs"] = [str(p2_dir)]
    dump(manifest, data)

    # Control: if ext_two were completely absent at initial validation of p2, validation must still reject it.
    ext_two_backup = ext_two.read_text(encoding="utf-8")
    ext_two.unlink()
    self.validate(path, "verify", [source_dir], critic_parts=manifest, code=2)
    ext_two.write_text(ext_two_backup, encoding="utf-8")

    # With ext_two present on disk and line 4 recorded in p2's Read transcript, both reused p1 and concurrent-edited p2 pass.
    second = self.validate(path, "verify", [source_dir], critic_parts=manifest)
    self.assertTrue(second["pass"])
    self.assertEqual([u["pass"] for u in second["units"]], [True, True])

  def test_shard_page_chunks_caps_at_two_pages_and_merges_small_tail_orphan(self):
    retro = self.retro()
    line = ("中" * 300 + "\n")
    page_block = line * 260
    five_with_small_tail = page_block * 4 + line * 25
    groups = retro.shard_page_chunks(five_with_small_tail)
    self.assertEqual([len(g) for g in groups], [2, 3])
    three_with_large_tail = page_block * 2 + line * 160
    self.assertEqual([len(g) for g in retro.shard_page_chunks(three_with_large_tail)], [2, 1])

  def test_reading_validate_accepts_two_step_partial_write_then_complete_edit(self):
    path, _ = self.prepare([user("source finding"), call("toolu_TW", RECENT)])
    item = self.stage(path, "reading")["items"][0]
    finding = {"id": item["unit"] + "-F1", "evidence": [{"session": "human", "source_line": 1, "quote": "source finding"}]}
    partial_report = self.report(item, [finding], status="partial", tracking_observations=[])
    obs = [{"issue_id": "iss-1", "change_id": "chg-1", "outcome": "recurrence",
            "evidence": [{"session": "human", "source_line": 2, "quote": "ls", "role": "action"}]}]
    complete_report = self.report(item, [finding], status="complete", tracking_observations=obs)
    folder = self.transcript(item, partial_report)
    agent_file = folder / "agent-fixture.jsonl"
    partial_json = json.dumps(partial_report, indent=2)
    complete_json = json.dumps(complete_report, indent=2)
    Path(item["report_path"]).write_text(complete_json, encoding="utf-8")
    rows = [json.loads(line) for line in agent_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    for row in rows:
      for block in row.get("message", {}).get("content", []):
        if isinstance(block, dict) and block.get("name") == "Write":
          block["input"]["content"] = partial_json
    rows.append(assistant([{"type": "tool_use", "id": "edit-step2", "name": "Edit", "input": {
      "file_path": item["report_path"], "old_string": partial_json, "new_string": complete_json, "replace_all": False}}]))
    rows.append(user([{"type": "tool_result", "tool_use_id": "edit-step2", "content": "The file has been updated."}]))
    self.assertIn('"status": "partial"', partial_json)
    agent_file.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")
    res = self.validate(path, "reading", [folder])
    self.assertTrue(res["pass"])

  def background_receipt(self, item, report, sent, output=None, status="completed"):
    folder = self.new("background")
    (folder / "requests").mkdir(parents=True)
    (folder / "responses").mkdir()
    unit = item["unit"]
    text = "rules\n" + "\n".join(f"===== FILE {p} =====\n{Path(p).read_text()}\n===== END FILE =====" for p in sent)
    request = folder / "requests" / f"{unit}.json"
    dump(request, {"model": "gpt-6.2-sol", "background": True,
                   "input": [{"role": "user", "content": [{"type": "input_text", "text": text}]}]})
    reply = json.dumps(report if output is None else output, ensure_ascii=False)
    response = folder / "responses" / f"{unit}.json"
    dump(response, {"id": "resp_1", "status": status, "usage": {
      "input_tokens": 100, "output_tokens": 7, "input_tokens_details": {"cached_tokens": 40, "cache_write_tokens": 10}},
      "output": [{"type": "message", "content": [{"type": "output_text", "text": "```json\n" + reply + "\n```"}]}]})
    report_text = json.dumps(report, ensure_ascii=False, indent=1)
    Path(item["report_path"]).parent.mkdir(parents=True, exist_ok=True)
    Path(item["report_path"]).write_text(report_text, encoding="utf-8")
    packet = json.loads(Path(item["packet_path"]).read_text())
    files = [page["path"] for page in packet["pages"]] + packet["request_index_pages"]
    dump(folder / f"bg-receipt-{unit}.json", {
      "kind": "openai-background-reading", "unit": unit, "session": item["session"], "response_id": "resp_1",
      "request_path": str(request), "response_path": str(response), "report_path": item["report_path"],
      "report_text": report_text, "inlined_files": files})
    return folder

  def test_reading_validate_accepts_background_receipt_only_for_sent_files_and_model_output(self):
    path, _ = self.prepare([user(), assistant("a" * 30000)])
    item = self.stage(path, "reading")["items"][0]
    packet = json.loads(Path(item["packet_path"]).read_text())
    files = [page["path"] for page in packet["pages"]] + packet["request_index_pages"]
    report = self.report(item)
    # A file listed in the receipt but missing from the request body was never seen by the model.
    self.validate(path, "reading", [self.background_receipt(item, report, files[1:])], code=2)
    # A report that is not what the model returned is main's writing, not the reader's.
    self.validate(path, "reading", [self.background_receipt(item, report, files, output={**report, "status": "partial"})], code=2)
    self.validate(path, "reading", [self.background_receipt(item, report, files, status="incomplete")], code=2)
    good = self.background_receipt(item, report, files)
    self.assertTrue(self.validate(path, "reading", [good])["pass"])
    validation = json.loads((path.parent / "validation-reading.json").read_text())
    self.assertEqual(validation["units"][0]["agent"], str(good / f"bg-receipt-{item['unit']}.json"))
    usage = self.cli("usage", "--transcript-dir", good)
    self.assertEqual(usage["totals"], {"input": 50, "output": 7, "cache_read": 40, "cache_creation": 10})


def inst(text, timestamp, path="/fixture/RULES.md"):
  return {"type": "attachment", "timestamp": timestamp, "attachment": {
    "type": "instructions", "files": [{"path": path, "type": "User", "content": text}]}}


def call(call_id, timestamp):
  return assistant([{"type": "tool_use", "id": call_id, "name": "Bash", "input": {"command": "ls"}}], timestamp=timestamp)


def result_row(call_id, timestamp):
  return {"type": "user", "timestamp": timestamp, "message": {"role": "user", "content": [
    {"type": "tool_result", "tool_use_id": call_id, "content": "output"}]}}


def skill_text(name, body, timestamp, meta=True):
  return {"type": "user", "isMeta": meta, "timestamp": timestamp, "message": {"role": "user", "content": [
    {"type": "text", "text": f"Base directory for this skill: /fixture/skills/{name}\n\n{body}"}]}}


def invoked(name, content, timestamp):
  return {"type": "attachment", "timestamp": timestamp, "attachment": {
    "type": "invoked_skills", "skills": [{"name": name, "path": "userSettings:" + name, "content": content}]}}


# Deidentified from the 2026-11-03/04 cross reports: one observation may cite several events, one action can break
# two changes, one event can be reported twice, and the four destinations all occur.
CROSS_SESSIONS = {
  "alpha": lambda: [user(), call("toolu_A1", RECENT), call("toolu_A2", RECENT), call("toolu_A3", RECENT)],
  "beta": lambda: [user(), call("toolu_B1", RECENT), call("toolu_B2", RECENT), call("toolu_B3", RECENT)],
  "gamma": lambda: [user(), call("toolu_C1", RECENT)],
}

CROSS_READINGS = {
  "alpha": [
    {"issue_id": "iss-1", "change_id": "chg-search", "outcome": "recurrence",
     "evidence": [{"session": "alpha", "source_line": 2, "quote": "ls", "role": "action"}, {"session": "alpha", "source_line": 3, "quote": "ls", "role": "action"}]},
    {"issue_id": "iss-1", "change_id": "chg-hook", "outcome": "recurrence",
     "evidence": [{"session": "alpha", "source_line": 2, "quote": "ls", "role": "action"}]},
    {"issue_id": "iss-2", "change_id": "chg-search", "outcome": "not_applicable",
     "evidence": [{"session": "alpha", "source_line": 4, "quote": "ls", "role": "action"}]}],
  "beta": [
    {"issue_id": "iss-1", "change_id": "chg-search", "outcome": "recurrence",
     "evidence": [{"session": "beta", "source_line": 2, "quote": "ls", "role": "action"}]},
    {"issue_id": "iss-4", "change_id": "chg-search", "outcome": "recurrence",
     "evidence": [{"session": "beta", "source_line": 2, "quote": "ls", "role": "action"}]},
    {"issue_id": "iss-1", "change_id": "chg-search", "outcome": "recurrence",
     "evidence": [{"session": "beta", "source_line": 3, "quote": "ls", "role": "action"}]},
    {"issue_id": "iss-3", "change_id": "chg-hook", "outcome": "recurrence",
     "evidence": [{"session": "beta", "source_line": 4, "quote": "ls", "role": "action"}]}],
  "gamma": [
    {"issue_id": "iss-2", "change_id": "chg-search", "outcome": "opportunity_met",
     "evidence": [{"session": "gamma", "source_line": 2, "quote": "ls", "role": "action"}]}],
}

CROSS_OUTPUT_OBSERVATIONS = [
  {"issue_id": "iss-1", "change_id": "chg-search", "outcome": "recurrence",
   "evidence": [{"session": "alpha", "source_line": 2, "quote": "ls", "role": "action"}, {"session": "alpha", "source_line": 3, "quote": "ls", "role": "action"},
                {"session": "beta", "source_line": 2, "quote": "ls", "role": "action"}]},
  {"issue_id": "iss-1", "change_id": "chg-hook", "outcome": "recurrence",
   "evidence": [{"session": "alpha", "source_line": 2, "quote": "ls", "role": "action"}]},
  {"issue_id": "iss-2", "change_id": "chg-search", "outcome": "not_applicable",
   "evidence": [{"session": "alpha", "source_line": 4, "quote": "ls", "role": "action"}]},
  {"issue_id": "iss-1", "change_id": "chg-search", "outcome": "unreviewed",
   "evidence": [{"session": "beta", "source_line": 3, "quote": "ls", "role": "action"}]},
  {"issue_id": "iss-2", "change_id": "chg-search", "outcome": "opportunity_met",
   "evidence": [{"session": "gamma", "source_line": 2, "quote": "ls", "role": "action"}]},
]


def cross_destinations(units):
  beta = units["beta"]
  return [
    {"observation_key": "toolu_A1|chg-search", "disposition": "kept"},
    {"observation_key": "toolu_A2|chg-search", "disposition": "kept"},
    {"observation_key": "toolu_A1|chg-hook", "disposition": "kept"},
    {"observation_key": "toolu_A3|chg-search", "disposition": "kept"},
    {"observation_key": "toolu_B1|chg-search", "disposition": "merged", "merged_into": "toolu_B1|chg-search",
     "merged_from": [{"unit": beta, "issue_id": "iss-1"}, {"unit": beta, "issue_id": "iss-4"}]},
    {"observation_key": "toolu_B2|chg-search", "disposition": "reclassified", "to_outcome": "unreviewed",
     "reason": "the event predates the change taking effect"},
    {"observation_key": "toolu_B3|chg-hook", "disposition": "rejected", "reason": "the hook never ran on this action"},
    {"observation_key": "toolu_C1|chg-search", "disposition": "kept"},
  ]


def fixture_tool_id(session, line):
  record = CROSS_SESSIONS[session]()[line - 1]
  return record["message"]["content"][0]["id"]


def fixture_inputs(units):
  """key -> {"outcomes": set, "sources": set of (unit, issue)}, recomputed only from the fixture above."""
  inputs = {}
  for session, observations in CROSS_READINGS.items():
    for observation in observations:
      for evidence in observation["evidence"]:
        key = f"{fixture_tool_id(session, evidence['source_line'])}|{observation['change_id']}"
        entry = inputs.setdefault(key, {"outcomes": set(), "sources": set()})
        entry["outcomes"].add(observation["outcome"])
        entry["sources"].add((units[session], observation["issue_id"]))
  return inputs


def output_outcomes(report):
  outcomes = {}
  for observation in report["tracking_observations"]:
    for evidence in observation["evidence"]:
      key = f"{fixture_tool_id(evidence['session'], evidence['source_line'])}|{observation['change_id']}"
      outcomes.setdefault(key, set()).add(observation["outcome"])
  return outcomes


def oracle_p1(inputs, destinations):
  keys = [d["observation_key"] for d in destinations]
  return all(keys.count(key) == 1 for key in inputs) and all(key in inputs for key in keys)


def oracle_p2(inputs, report):
  """Wherever the output differs from the input (or the observation is dropped), a nonblank reason exists."""
  outputs = output_outcomes(report)
  for entry in report["tracking_dispositions"]:
    key = entry["observation_key"]
    changed = key not in outputs or outputs[key] != inputs[key]["outcomes"]
    if changed and not (isinstance(entry.get("reason"), str) and entry["reason"].strip()):
      return False
  return True


EFFECTIVE = "2026-11-01T00:00:00Z"
OLD_RULE = "搜尋時不需排除目錄"
NEW_RULE = "搜尋大目錄時必須排除 .git 與 node_modules"
BEFORE = "2026-10-30T00:00:00Z"
AFTER = "2026-11-01T01:00:00Z"
LATER = "2026-11-02T03:04:05Z"


class EventEvidenceCLI(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.addCleanup(self.tmp.cleanup)
    self.root = Path(self.tmp.name).resolve()

  def session(self, name, rows, raw=None):
    path = self.root / f"{name}.jsonl"
    lines = [json.dumps({"sessionId": name, **row}, ensure_ascii=False) for row in rows]
    for position, text in (raw or {}).items():
      lines.insert(position - 1, text)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path

  def judge(self, path, change, line=None, tool_call_id=None, code=0):
    args = ["event-evidence", "--session-file", path, "--change", json.dumps(change)]
    if line is not None:
      args += ["--source-line", line]
    if tool_call_id is not None:
      args += ["--tool-call-id", tool_call_id]
    result = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), *map(str, args)], text=True, capture_output=True)
    self.assertEqual(result.returncode, code, result.stdout + result.stderr)
    return json.loads(result.stdout)

  def change(self, kind, change_id="chg-1", **extra):
    base = {"id": change_id, "kind": kind, "effective_time": EFFECTIVE}
    if kind in ("rule", "skill", "command"):
      base["new_text"] = NEW_RULE
    if kind in ("skill", "command"):
      base["name"] = "demo"
    return {**base, **extra}

  def test_event_key_prefers_tool_call_id_then_session_line(self):
    path = self.session("sess-alpha", [user(timestamp=AFTER), call("toolu_A", LATER), assistant("plain", timestamp=LATER)])
    hook = self.change("hook")
    by_line = self.judge(path, hook, line=2)
    self.assertEqual((by_line["event_key"], by_line["event_key_kind"], by_line["source_line"]), ("toolu_A", "tool_call_id", 2))
    by_id = self.judge(path, hook, line=99, tool_call_id="toolu_A")
    self.assertEqual((by_id["event_key"], by_id["source_line"]), ("toolu_A", 2))
    no_id = self.judge(path, hook, line=3)
    self.assertEqual((no_id["event_key"], no_id["event_key_kind"]), ("sess-alpha:3", "session_line"))
    missing = self.judge(path, hook, tool_call_id="toolu_nope")
    self.assertEqual((missing["loaded"], missing["event_key"]), ("unchecked", "toolu_nope"))
    self.assertTrue(missing["reason"])

  def test_one_action_two_changes_share_event_key_but_not_observation_key(self):
    path = self.session("sess-two", [user(timestamp=AFTER), call("toolu_B", LATER)])
    first = self.judge(path, self.change("hook", "chg-1"), line=2)
    second = self.judge(path, self.change("script", "chg-2"), line=2)
    self.assertEqual(first["event_key"], second["event_key"])
    self.assertEqual(first["observation_key"], "toolu_B|chg-1")
    self.assertEqual(second["observation_key"], "toolu_B|chg-2")

  def test_event_time_comes_from_the_raw_row(self):
    path = self.session("sess-time", [user(timestamp=AFTER), call("toolu_T", "2026-11-02T11:04:05+08:00")])
    result = self.judge(path, self.change("hook"), line=2)
    self.assertEqual(result["event_time"], "2026-11-02T03:04:05Z")

  def test_rule_loaded_only_when_last_instructions_attachment_has_new_text(self):
    rule = self.change("rule")
    loaded = self.session("rule-new", [inst(OLD_RULE, BEFORE), user(timestamp=AFTER), inst(NEW_RULE, AFTER), call("toolu_R", LATER)])
    result = self.judge(loaded, rule, line=4)
    self.assertEqual((result["loaded"], result["basis"], result["load_line"]), ("loaded", "instructions_attachment", 3))
    stale = self.session("rule-old", [inst(OLD_RULE, BEFORE), user(timestamp=AFTER), call("toolu_R", LATER)])
    result = self.judge(stale, rule, line=3)
    self.assertEqual((result["loaded"], result["basis"]), ("not_loaded", "last_load_is_old_version"))
    early = self.session("rule-early", [inst(NEW_RULE, BEFORE), call("toolu_R", LATER)])
    result = self.judge(early, rule, line=2)
    self.assertEqual((result["loaded"], result["basis"]), ("not_loaded", "load_time_outside_effective_window"))
    before = self.session("rule-pre", [inst(NEW_RULE, BEFORE), call("toolu_R", BEFORE)])
    self.assertEqual(self.judge(before, rule, line=2)["basis"], "event_before_effective")

  def test_compact_reinjection_separates_events_before_and_after_it(self):
    rows = [inst(OLD_RULE, BEFORE), call("toolu_E1", AFTER), {"type": "system", "subtype": "compact_boundary", "timestamp": AFTER},
            inst(NEW_RULE, "2026-11-01T02:00:00Z"), call("toolu_E2", LATER)]
    path = self.session("rule-compact", rows)
    rule = self.change("rule")
    self.assertEqual(self.judge(path, rule, line=2)["loaded"], "not_loaded")
    self.assertEqual(self.judge(path, rule, line=5)["loaded"], "loaded")
    # A re-injection of the old text after the new one supersedes it, since only the last injection counts.
    regress = self.session("rule-regress", [inst(NEW_RULE, AFTER), inst(OLD_RULE, "2026-11-01T02:00:00Z"), call("toolu_E3", LATER)])
    self.assertEqual(self.judge(regress, rule, line=3)["loaded"], "not_loaded")

  def test_skill_and_command_use_the_last_invoke_or_reinjection(self):
    skill = self.change("skill")
    rows = [skill_text("demo", OLD_RULE, BEFORE), call("toolu_S1", AFTER), skill_text("demo", NEW_RULE, "2026-11-01T02:00:00Z"),
            call("toolu_S2", LATER), invoked("demo", "stale " + OLD_RULE, "2026-11-02T04:00:00Z"), call("toolu_S3", "2026-11-02T05:00:00Z"),
            skill_text("other", NEW_RULE, "2026-11-02T06:00:00Z"), call("toolu_S4", "2026-11-02T07:00:00Z")]
    path = self.session("skill-flow", rows)
    self.assertEqual(self.judge(path, skill, line=2)["loaded"], "not_loaded")
    result = self.judge(path, skill, line=4)
    self.assertEqual((result["loaded"], result["basis"], result["load_line"]), ("loaded", "skill_invoke", 3))
    self.assertEqual(self.judge(path, skill, line=6)["loaded"], "not_loaded")
    # Another skill carrying the new text must not count as this skill's load.
    self.assertEqual(self.judge(path, skill, line=8)["loaded"], "not_loaded")
    never = self.session("skill-never", [user(timestamp=AFTER), call("toolu_S5", LATER)])
    self.assertEqual(self.judge(never, skill, line=2)["basis"], "never_loaded")
    command = self.change("command")
    marker = {"type": "user", "timestamp": AFTER, "message": {"role": "user", "content": "<command-name>/demo</command-name>"}}
    body = {"type": "user", "isMeta": True, "timestamp": AFTER, "message": {"role": "user", "content": [{"type": "text", "text": NEW_RULE}]}}
    path = self.session("command-flow", [marker, body, call("toolu_C1", LATER)])
    self.assertEqual(self.judge(path, command, line=3)["loaded"], "loaded")
    old_body = {**body, "message": {"role": "user", "content": [{"type": "text", "text": OLD_RULE}]}}
    path = self.session("command-old", [marker, old_body, call("toolu_C2", LATER)])
    self.assertEqual(self.judge(path, command, line=3)["loaded"], "not_loaded")

  def test_command_load_stops_at_the_next_command_instead_of_borrowing_its_expansion(self):
    command = self.change("command")
    text = lambda body: {"type": "user", "isMeta": True, "timestamp": AFTER, "message": {"role": "user", "content": [{"type": "text", "text": body}]}}
    marker = lambda name: {"type": "user", "timestamp": AFTER, "message": {"role": "user", "content": f"<command-name>/{name}</command-name>"}}
    # /demo only ever expanded to the old text; /other later expanded to the new text, which is not /demo's.
    rows = [marker("demo"), text(OLD_RULE), call("toolu_X1", LATER), marker("other"), text(NEW_RULE), call("toolu_X2", "2026-11-02T05:00:00Z")]
    path = self.session("command-borrowed", rows)
    result = self.judge(path, command, line=6)
    self.assertEqual((result["loaded"], result["basis"], result["load_line"]), ("not_loaded", "last_load_is_old_version", 1))
    # Control: the same new text expanded by /demo itself after the other command does count.
    again = self.session("command-reinvoked", rows[:5] + [marker("demo"), text(NEW_RULE), call("toolu_X3", "2026-11-02T05:00:00Z")])
    self.assertEqual(self.judge(again, command, line=8)["loaded"], "loaded")

  def test_hook_and_script_load_follows_effective_time_to_the_second(self):
    for kind in ("hook", "script"):
      exact = self.session(f"{kind}-exact", [user(timestamp=AFTER), call("toolu_H", EFFECTIVE)])
      result = self.judge(exact, self.change(kind), line=2)
      self.assertEqual((result["loaded"], result["basis"], result["load_time"]), ("loaded", "effective_time", EFFECTIVE))
      early = self.session(f"{kind}-early", [user(timestamp=AFTER), call("toolu_H", "2026-10-31T23:59:59Z")])
      result = self.judge(early, self.change(kind), line=2)
      self.assertEqual((result["loaded"], result["basis"]), ("not_loaded", "event_before_effective"))

  def test_unreadable_evidence_is_unchecked_with_a_reason_never_loaded(self):
    rule = self.change("rule")
    good = [inst(NEW_RULE, AFTER), call("toolu_U", LATER)]
    self.assertEqual(self.judge(self.session("u-good", good), rule, line=2)["loaded"], "loaded")
    results = {
      "missing-file": self.judge(self.root / "absent.jsonl", rule, line=2),
      "no-attachment": self.judge(self.session("u-none", [user(timestamp=AFTER), call("toolu_U", LATER)]), rule, line=2),
      "damaged-before": self.judge(self.session("u-damaged", good, raw={1: "{not json"}), rule, line=3),
      "damaged-event": self.judge(self.session("u-event", good, raw={2: "{not json"}), rule, line=2),
      "line-out-of-range": self.judge(self.session("u-range", good), rule, line=40),
      "no-new-text": self.judge(self.session("u-text", good), {**rule, "new_text": ""}, line=2),
    }
    for name, result in results.items():
      self.assertEqual(result["loaded"], "unchecked", name)
      self.assertTrue(result["reason"], name)
    # A damaged line after the event cannot change what was loaded before it.
    after = self.session("u-after", good, raw={3: "{not json"})
    self.assertEqual(self.judge(after, rule, line=2)["loaded"], "loaded")

  def test_every_line_of_one_tool_call_is_one_event_at_the_calls_own_time(self):
    answered = "2026-11-02T03:09:00Z"
    path = self.session("sess-beta", [user(timestamp=AFTER), call("toolu_A", LATER), result_row("toolu_A", answered),
                                      assistant("plain", timestamp="2026-11-02T05:00:00Z")])
    hook = self.change("hook")
    for line in (2, 3):
      found = self.judge(path, hook, line=line)
      self.assertEqual((found["event_key"], found["source_line"], found["event_time"]), ("toolu_A", 2, LATER), line)
    self.assertEqual(self.judge(path, hook, tool_call_id="toolu_A")["event_time"], LATER)
    # Controls: an action with no call keeps the line it was cited on, and a result whose call is missing keeps its own line.
    plain = self.judge(path, hook, line=4)
    self.assertEqual((plain["event_key"], plain["source_line"], plain["event_time"]), ("sess-beta:4", 4, "2026-11-02T05:00:00Z"))
    orphan = self.session("sess-orphan", [user(timestamp=AFTER), result_row("toolu_Z", answered)])
    found = self.judge(orphan, hook, line=2)
    self.assertEqual((found["event_key"], found["source_line"], found["event_time"]), ("toolu_Z", 2, answered))

  def test_event_evidence_needs_a_change_id_and_never_builds_a_none_key(self):
    path = self.session("sess-gamma", [user(timestamp=AFTER), call("toolu_A", LATER)])
    for change in ({"kind": "hook", "effective_time": EFFECTIVE}, {"id": None, "kind": "hook", "effective_time": EFFECTIVE}):
      error = self.judge(path, change, line=2, code=2)["error"]
      self.assertIn("id", error)
      self.assertNotIn("None", error)
    self.assertEqual(self.judge(path, self.change("hook", change_id="chg-ok"), line=2)["observation_key"], "toolu_A|chg-ok")

  def test_raw_session_rows_parses_a_file_once_until_it_changes(self):
    spec = importlib.util.spec_from_file_location("session_retro_cache", SCRIPT)
    retro = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(retro)
    path = self.session("sess-cache", [user(timestamp=AFTER)])
    first = retro.raw_session_rows(path)
    # Validate asks for the same session once per event; re-reading it each time cost 224 of 267 s on a 251-unit run.
    self.assertIs(retro.raw_session_rows(path), first)
    self.session("sess-cache", [user(timestamp=AFTER), call("toolu_A", LATER)])
    second = retro.raw_session_rows(path)
    self.assertEqual(len(second), 2)
    self.assertEqual(len(first), 1)

  def test_malformed_change_is_a_usage_error(self):
    path = self.session("bad-change", [user(timestamp=AFTER)])
    for change, line, word in (({"id": "c", "kind": "mystery", "effective_time": EFFECTIVE}, 1, "kind"),
                               ({"id": "c", "kind": "hook", "effective_time": "tomorrow"}, 1, "timestamp"),
                               (self.change("hook"), None, "source-line")):
      self.assertIn(word, self.judge(path, change, line=line, code=2)["error"])

  def test_cross_composition_manifest_check_requires_a_real_source_chain(self):
    manifest = self.root / "composition.json"
    dump(manifest, {"schema_version": 1, "kind": "cross-composition", "run_id": "run",
                    "source_partition": "partition.json", "analyst_artifacts": [],
                    "semantic_artifacts": [], "transcript_dirs": []})
    result = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), "compose-cross", "--manifest", manifest, "--check-only"],
                            text=True, capture_output=True)
    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
    payload = json.loads(result.stdout)
    self.assertIn("composition", payload["error"])
    self.assertNotIn("invalid choice", payload["error"])

  def test_cross_composition_rejects_a_report_without_a_matching_write_receipt(self):
    manifest = self.root / "composition.json"
    dump(manifest, {"schema_version": 1, "kind": "cross-composition", "run_id": "run",
                    "source_partition": "partition.json", "analyst_artifacts": [],
                    "semantic_artifacts": [], "transcript_dirs": []})
    report = self.root / "forged.json"
    dump(report, {"unit": "cross-b01", "session": "cross-session", "status": "complete"})
    result = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), "compose-cross", "--manifest", manifest, "--check-only"],
                            text=True, capture_output=True)
    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
    self.assertIn("composition", json.loads(result.stdout)["error"])

  def test_composition_reads_must_come_from_the_report_writer(self):
    fixture = RetroCLI()
    fixture.setUp()
    self.addCleanup(fixture.tmp.cleanup)
    retro, _run, manifest, _plan = fixture.composition_fixture(analyst_reads=False)
    with self.assertRaises(retro.Invalid) as error:
      retro.composition_manifest_chain(manifest)
    self.assertIn("did not fully read", str(error.exception))

  def test_composition_requires_batch_and_synthesis_seats_to_read_the_run_issue_index(self):
    # 11/23、11/24 兩輪的席位沒讀全部舊題索引也照樣通過組裝；run 內有索引時，分批與合成席都必須讀完它。
    for read, expect_error in ((True, None), (False, "issue-index.jsonl")):
      fixture = RetroCLI()
      fixture.setUp()
      self.addCleanup(fixture.tmp.cleanup)
      retro, _run, manifest, _plan = fixture.composition_fixture(issue_index=True, index_read=read)
      if expect_error is None:
        retro.composition_manifest_chain(manifest)
        continue
      with self.assertRaises(retro.Invalid) as error:
        retro.composition_manifest_chain(manifest)
      self.assertIn("did not fully read", str(error.exception))
      self.assertIn(expect_error, str(error.exception))

  def test_cross_script_computes_read_plans_and_rejects_incomplete_presets(self):
    fixture = RetroCLI()
    fixture.setUp()
    self.addCleanup(fixture.tmp.cleanup)
    run = fixture.root / "run-preset"
    run.mkdir()
    index = run / "issue-index.jsonl"
    index.write_text(json.dumps({"id": "I1", "title": "t"}) + "\n", encoding="utf-8")
    tc = run / "tracking-context.json"
    tc.write_text("{\n}\n", encoding="utf-8")
    src = run / "s01.json"
    src.write_text("{}\n" * 4, encoding="utf-8")
    index.write_text("".join(json.dumps({"id": f"I{n}", "title": "t"}) + "\n" for n in range(1, 4)), encoding="utf-8")
    pkt = run / "pkt.json"
    packet = {"session": "cross-session", "batches": [{"unit": "cross-b01", "patterns": [{"matched_issue_id": "I2"}, {"matched_issue_id": None}], "dispositions": []},
                                                      {"unit": "cross-b02", "patterns": [{"matched_issue_id": "I3"}, {"matched_issue_id": "I2"}], "dispositions": []}]}
    pkt.write_text(json.dumps(packet) + "\n" + "\n" * 2500, encoding="utf-8")
    part = run / "cross-partition.json"
    part.write_text("{}", encoding="utf-8")
    good = {"partition_path": str(part), "tracking_context_path": str(tc), "model": "m", "effort": "high", "concurrency": 2,
            "items": [{"unit": "cross-b01", "report_path": str(run / "b01.json"), "input_reports": [str(src)], "expected_source_ids": ["s01-F1"]}]}
    preset = run / "b.json"
    dump(preset, good)
    out = fixture.cli("cross-script", "--kind", "batches", "--preset", preset, "--issue-index", index, "--out-dir", run)
    script = Path(out["workflow_script_path"]).read_text(encoding="utf-8")
    embedded = json.loads(script.split("const preset = ", 1)[1].split("\n", 1)[0])
    self.assertEqual(embedded["tracking_context_lines"], 2)
    self.assertEqual(embedded["items"][0]["file_reads"], [{"path": str(src.resolve()), "lines": 4}])
    syn = run / "s.json"
    dump(syn, {"synthesis_packet_path": str(pkt), "tracking_context_path": str(tc), "report_path": str(run / "cross-session.json"),
               "model": "m", "effort": "high", "source_records": 1})
    out = fixture.cli("cross-script", "--kind", "synthesis", "--preset", syn, "--issue-index", index, "--out-dir", run)
    embedded = json.loads(Path(out["workflow_script_path"]).read_text(encoding="utf-8").split("const preset = ", 1)[1].split("\n", 1)[0])
    self.assertEqual(embedded["synthesis_packet_lines"], 2501)
    self.assertEqual(len(embedded["pkt_reads"]), 2)
    # 合成席只讀分批已掛回的舊題：全量索引加封包與追蹤背景在 11/24 實跑超過模型上限（Prompt is too long）。
    synthesis_index = Path(embedded["issue_index_path"])
    self.assertEqual(synthesis_index, (run / "issue-index-synthesis.jsonl").resolve())
    self.assertEqual([json.loads(line)["id"] for line in synthesis_index.read_text(encoding="utf-8").splitlines()], ["I2", "I3"])
    self.assertEqual(embedded["issue_index_lines"], 2)
    self.assertEqual(embedded["tracking_context_lines"], 2)
    for bad in ({**good, "concurrency": 0}, {**good, "model": ""}, {**good, "items": [dict(good["items"][0], report_path="/elsewhere/b01.json")]},
                {**good, "items": [good["items"][0]] * 17}, {k: v for k, v in good.items() if k != "tracking_context_path"}):
      dump(preset, bad)
      self.assertFalse(fixture.cli("cross-script", "--kind", "batches", "--preset", preset, "--issue-index", index, "--out-dir", run, code=2)["pass"])
    dump(preset, good)
    index.write_text("{not json\n", encoding="utf-8")
    self.assertFalse(fixture.cli("cross-script", "--kind", "batches", "--preset", preset, "--issue-index", index, "--out-dir", run, code=2)["pass"])

  def test_composition_empty_decision_seat_needs_no_report_or_reads(self):
    fixture = RetroCLI()
    fixture.setUp()
    self.addCleanup(fixture.tmp.cleanup)
    retro, run, manifest, _plan = fixture.composition_fixture()
    data = json.loads(manifest.read_text())
    for artifact in data["semantic_artifacts"]["decision_artifacts"]:
      Path(artifact.pop("report_path")).unlink()
      artifact.pop("transcript_dirs")
    dump(manifest, data)
    chain = retro.composition_manifest_chain(manifest)
    self.assertEqual([d["report"]["decisions"] for d in chain["decisions"]], [[]] * 6)
    self.assertNotIn("cross-decide-01", [row["unit"] for row in chain["writer_artifacts"]])

  def test_composition_empty_decision_seat_still_binds_its_input(self):
    fixture = RetroCLI()
    fixture.setUp()
    self.addCleanup(fixture.tmp.cleanup)
    retro, run, manifest, _plan = fixture.composition_fixture()
    dump(run / "cross-decide-04-input.json", {"unit": "cross-decide-04", "existing_patterns": [],
                                              "existing_secondary_patterns": [], "candidates": [{"id": "forged"}]})
    with self.assertRaises(retro.Invalid) as error:
      retro.composition_manifest_chain(manifest)
    self.assertIn("cross-decide-04 input differs", str(error.exception))

  def test_composition_decision_seats_grow_with_pending_candidates(self):
    fixture = RetroCLI()
    fixture.setUp()
    self.addCleanup(fixture.tmp.cleanup)
    retro = fixture.retro()
    six = [f"cross-decide-{i:02d}" for i in range(1, 7)]
    self.assertEqual(retro.decision_seat_units(0), six)
    self.assertEqual(retro.decision_seat_units(420), six)
    self.assertEqual(retro.decision_seat_units(421), six + ["cross-decide-07"])
    # 2026-12-09 run: 648 pending candidates did not fit the old fixed 6×70 seats.
    self.assertEqual(len(retro.decision_seat_units(648)), 10)

  def test_undecided_old_issue_surfaces_only_with_two_sessions_this_round(self):
    fixture = RetroCLI()
    fixture.setUp()
    self.addCleanup(fixture.tmp.cleanup)
    retro = fixture.retro()
    undecided = {"decision": None, "source_sessions": ["h1", "h2", "h3", "h4", "h5"]}
    # 2026-12-09: 23 of 82 primaries were undecided issues seen once this round, re-raised by history alone.
    self.assertFalse(retro.surfaces(undecided, {"s1"}))
    self.assertTrue(retro.surfaces(undecided, {"s1", "s2"}))
    self.assertFalse(retro.surfaces({"decision": None, "source_sessions": ["h1"]}, {"s1", "s2"}))
    self.assertFalse(retro.surfaces(None, {"s1", "s2", "s3"}))
    self.assertTrue(retro.surfaces(None, {"s1", "s2", "s3", "s4"}))
    held = {"decision": "hold", "sessions_since_decision": ["n1"]}
    self.assertTrue(retro.surfaces(held, {"s1"}))
    self.assertFalse(retro.surfaces({"decision": "approve", "source_sessions": ["h1"] * 9}, {"s1", "s2", "s3", "s4"}))

  def test_synthesis_packet_may_drop_only_the_rebuilt_fields(self):
    fixture = RetroCLI()
    fixture.setUp()
    self.addCleanup(fixture.tmp.cleanup)
    retro = fixture.retro()
    expected = [{"unit": "cross-b01", "limitations": [], "dispositions": [{"id": "s01-u01-F1", "verdict": "kept"}],
                 "patterns": [{"id": "cross-b01-P1", "observation": "o", "source_finding_ids": ["s01-u01-F1"],
                               "evidence": [{"session": "s", "source_line": 1, "quote": "q"}], "counterevidence": "c",
                               "environment_change_candidate": "e（未拍板）", "current_check_paths": ["/x"]}]}]
    slim = copy.deepcopy(expected)
    for key in ("evidence", "counterevidence", "environment_change_candidate", "current_check_paths"):
      slim[0]["patterns"][0].pop(key)
    self.assertTrue(retro.synthesis_packet_matches(expected, expected))
    self.assertTrue(retro.synthesis_packet_matches(slim, expected))
    self.assertEqual(retro.synthesis_batches(expected), slim)
    altered = copy.deepcopy(slim)
    altered[0]["patterns"][0]["observation"] = "rewritten"
    self.assertFalse(retro.synthesis_packet_matches(altered, expected))
    dropped = copy.deepcopy(slim)
    dropped[0]["dispositions"] = []
    self.assertFalse(retro.synthesis_packet_matches(dropped, expected))
    partial = copy.deepcopy(expected)
    partial[0]["patterns"][0].pop("evidence")
    self.assertFalse(retro.synthesis_packet_matches(partial, expected))

  def test_composition_rejects_decision_seats_beyond_the_pending_count(self):
    fixture = RetroCLI()
    fixture.setUp()
    self.addCleanup(fixture.tmp.cleanup)
    retro, run, manifest, _plan = fixture.composition_fixture()
    data = json.loads(manifest.read_text())
    extra = dict(data["semantic_artifacts"]["decision_artifacts"][-1], unit="cross-decide-07")
    data["semantic_artifacts"]["decision_artifacts"].append(extra)
    dump(manifest, data)
    with self.assertRaises(retro.Invalid) as error:
      retro.composition_manifest_chain(manifest)
    self.assertIn("cross-decide-01..cross-decide-06", str(error.exception))

  def test_composition_verify_requires_two_critic_seats_and_uses_composed_cross(self):
    fixture = RetroCLI()
    fixture.setUp()
    self.addCleanup(fixture.tmp.cleanup)
    retro, run, manifest, _plan = fixture.composition_fixture()
    retro.composition_check(manifest, write=True)
    plan_path = run / "plan.json"
    verify = fixture.cli("stage-args", "--plan", plan_path, "--stage", "verify")
    items = verify["items"]
    self.assertEqual([item["input_reports"] for item in items], [[str(run / "validated" / "cross-session.json")]] * 2)
    source_report = {"session": "cross-session", "unit": "verify-source", "status": "complete", "findings": []}
    source_dir = fixture.composition_agent("verify-source", [run / "validated" / "cross-session.json"], run / "reports" / "verify-source.json", source_report)
    fixture.validate(plan_path, "verify", [source_dir], code=2)
    parts = []
    for index, item in enumerate(items, 1):
      unit = f"verify-current-p{index}"
      report_path = run / "reports" / f"{unit}.json"
      report = {"session": "cross-session", "unit": unit, "status": "complete", "findings": []}
      directory = fixture.composition_agent(unit, [run / "validated" / "cross-session.json"], report_path, report)
      parts.append({"unit": unit, "report_path": str(report_path), "transcript_dirs": [str(directory)], "pattern_ids": []})
    parts_path = run / "verify-current-parts.json"
    dump(parts_path, {"schema_version": 1, "kind": "verify-current-parts", "run_id": run.name,
                      "unit": "verify-current", "parts": parts})
    result = fixture.cli("validate", "--plan", plan_path, "--stage", "verify", "--critic-parts", parts_path)
    self.assertTrue(result["pass"])
    self.assertTrue((run / "validated" / "verify-current.json").is_file())
    formal = json.loads((run / "validation-verify.json").read_text())
    self.assertTrue(formal["pass"])
    self.assertEqual({row["unit"] for row in formal["units"]}, {"verify-source", "verify-current"})
    (run / "final.md").write_text("Fixture final report", encoding="utf-8")
    self.assertEqual(fixture.cli("finish", "--plan", plan_path)["status"], "complete")
    missing = json.loads(parts_path.read_text())
    missing["parts"][0]["pattern_ids"] = ["missing-pattern"]
    dump(parts_path, missing)
    self.assertEqual(fixture.cli("validate", "--plan", plan_path, "--stage", "verify", "--critic-parts", parts_path, code=2)["pass"], False)
    duplicate = json.loads(parts_path.read_text())
    duplicate["parts"][0]["pattern_ids"] = ["duplicate-pattern"]
    duplicate["parts"][1]["pattern_ids"] = ["duplicate-pattern"]
    dump(parts_path, duplicate)
    self.assertEqual(fixture.cli("validate", "--plan", plan_path, "--stage", "verify", "--critic-parts", parts_path, code=2)["pass"], False)
    no_read = fixture.composition_agent("no-current-read", [], run / "reports" / "no-current-read.json",
                                        {"session": "cross-session", "unit": "verify-current-p1", "status": "complete", "findings": []})
    item = {"session": "cross-session", "unit": "verify-current-p1", "report_path": str(run / "reports" / "no-current-read.json"),
            "input_reports": [str(run / "validated" / "cross-session.json")]}
    self.assertIn("did not read", "; ".join(retro.critic_read_errors(retro.transcript_agents([no_read])[0], item, {"findings": []}, {}, {"sessions": []})))

  def test_composition_critic_slice_and_index_match_full_report_and_require_own_reads(self):
    retro = RetroCLI().retro()
    run = self.root
    cross = run / "cross.json"
    slice_path = run / "slice.json"
    index_path = run / "index.json"
    patterns = [{"id": "P1", "observation": "first", "evidence": ["complete"]}, {"id": "P2", "observation": "second"}]
    dump(cross, {"patterns": patterns})
    dump(slice_path, {"patterns": patterns[:1]})
    index = [{"id": x["id"], "observation": x["observation"], "sessions": 0, "matched_issue_id": None, "current_check_paths": []} for x in patterns]
    dump(index_path, index)
    item = {"unit": "verify-current-p1", "input_reports": [str(cross)], "pattern_ids": ["P1"], "slice_path": str(slice_path), "index_path": str(index_path)}
    self.assertEqual(retro.critic_input_paths(item), [str(slice_path), str(index_path)])
    writer = {"operations": [{"name": "Read", "input": {"file_path": str(path)}, "text": "\n".join(f"{n}\t{line}" for n, line in enumerate(path.read_text().split("\n"), 1))} for path in (slice_path, index_path)]}
    self.assertEqual(retro.critic_read_errors(writer, item, {"findings": []}, {}, {"sessions": []}), [])
    self.assertTrue(retro.critic_read_errors({"operations": []}, item, {"findings": []}, {}, {"sessions": []}))
    dump(slice_path, {"patterns": [{"id": "P1", "observation": "first"}]})
    with self.assertRaisesRegex(retro.Invalid, "slice differs"):
      retro.critic_input_paths(item)
    dump(slice_path, {"patterns": patterns[:1]})
    dump(index_path, index[:1])
    with self.assertRaisesRegex(retro.Invalid, "index differs"):
      retro.critic_input_paths(item)

  def test_critic_primary_only_read_skips_trailing_tracking_tail_but_rejects_partial_patterns(self):
    fixture = RetroCLI()
    fixture.setUp()
    self.addCleanup(fixture.tmp.cleanup)
    retro, run, manifest, plan_data = fixture.composition_fixture()
    retro.composition_check(manifest, write=True)
    verify = fixture.cli("stage-args", "--plan", run / "plan.json", "--stage", "verify")
    self.assertIn("primary_read_range", verify["items"][0])
    cross_path = run / "validated" / "cross-session.json"
    retro.save(cross_path, {
      "session": "cross-session",
      "unit": "cross-session",
      "status": "complete",
      "patterns": [
        {"id": "P1", "observation": "first", "evidence": [{"session": "human", "source_line": 1, "quote": "evidence"}]},
        {"id": "P2", "observation": "second", "evidence": [{"session": "human", "source_line": 1, "quote": "evidence"}]},
      ],
      "secondary_patterns": [{"id": "S1", "observation": "minor"}],
      "tracking_observations": [{"issue_id": f"I{i}", "change_id": f"C{i}", "outcome": "not_applicable", "evidence": []} for i in range(50)],
    })
    source_item = next(x for x in retro.stage_items(plan_data, run, "verify", enforce=False) if x["unit"] == "verify-source")
    read_range = source_item["primary_read_range"]
    all_lines = cross_path.read_text(encoding="utf-8").split("\n")
    self.assertLess(read_range["offset"] + read_range["limit"] - 1, len(all_lines) - 20)
    document = run / "source-doc.txt"
    document.write_text("evidence\n", encoding="utf-8")
    plan = {"sessions": [{"session": "human", "document": str(document)}]}
    report = {"verdicts": [
      {"pattern_id": "P1", "verdict": "CONFIRMED", "evidence": [{"session": "human", "source_line": 1, "quote": "evidence"}]},
      {"pattern_id": "P2", "verdict": "CONFIRMED", "evidence": [{"session": "human", "source_line": 1, "quote": "evidence"}]},
    ]}
    start, count = read_range["offset"], read_range["limit"]
    primary_slice_text = "\n".join(f"{n}\t{all_lines[n - 1]}" for n in range(start, start + count))
    doc_text = "1\tevidence"
    ok_agent = {"operations": [
      {"name": "Read", "input": {"file_path": str(cross_path), "offset": start, "limit": count}, "text": primary_slice_text},
      {"name": "Read", "input": {"file_path": str(document), "offset": 1, "limit": 5}, "text": doc_text},
    ]}
    self.assertEqual(retro.critic_read_errors(ok_agent, source_item, report, {}, plan), [])
    short_text = "\n".join(f"{n}\t{all_lines[n - 1]}" for n in range(start, start + count - 3))
    short_agent = {"operations": [
      {"name": "Read", "input": {"file_path": str(cross_path), "offset": start, "limit": count - 3}, "text": short_text},
      {"name": "Read", "input": {"file_path": str(document), "offset": 1, "limit": 5}, "text": doc_text},
    ]}
    self.assertIn("did not read assigned verify input fully", "; ".join(retro.critic_read_errors(short_agent, source_item, report, {}, plan)))

  def test_composition_critic_parts_preserve_primary_and_current_read_boundaries(self):
    fixture = RetroCLI()
    fixture.setUp()
    self.addCleanup(fixture.tmp.cleanup)
    retro, run, _manifest, _plan = fixture.composition_fixture()
    cross_path = run / "validated" / "cross-session.json"
    dump(cross_path, {"patterns": [{"id": "P1"}], "secondary_patterns": [{"id": "S1"}]})
    current = run / "current.txt"
    current.write_text("current guard\n", encoding="utf-8")
    report = {"findings": [{"pattern_id": "P1", "verdict": "CONFIRMED",
      "evidence": [{"session": "human", "source_line": 1, "quote": "evidence"}],
      "current_evidence": [{"path": str(current), "line": 1, "observation": "guard"}]}]}
    retro.verify_verdicts(report, {"input_reports": [str(cross_path)]}, {"human": [{"source_line": 1, "text": "evidence", "scope": "window", "event_time": RECENT}]})
    document = run / "source.txt"
    document.write_text("evidence\n", encoding="utf-8")
    item = {"unit": "verify-current-p1", "input_reports": [str(cross_path)]}
    plan = {"sessions": [{"session": "human", "document": str(document)}]}
    def writer(paths):
      return {"operations": [{"name": "Read", "input": {"file_path": str(path)}, "text": "\n".join(f"{i}\t{line}" for i, line in enumerate(path.read_text().split("\n"), 1))} for path in paths]}
    own = writer([cross_path, document, current])
    self.assertEqual(retro.critic_read_errors(own, item, report, {}, plan), [])
    self.assertTrue(retro.critic_read_errors(writer([cross_path, document]), item, report, {}, plan))
    current.write_text("changed guard\n", encoding="utf-8")
    self.assertTrue(retro.critic_read_errors(own, item, report, {}, plan))
    report["findings"][0]["current_evidence"] = []
    self.assertTrue(retro.critic_read_errors(own, item, report, {}, plan))
    part_path = run / "reports" / "part.json"
    dump(part_path, {})
    manifest = run / "parts.json"
    part = {"unit": "verify-current-p1", "report_path": str(part_path), "transcript_dirs": [str(fixture.root / "analyst-writer")], "pattern_ids": ["P1"]}
    dump(manifest, {"schema_version": 1, "kind": "verify-current-parts", "run_id": run.name, "unit": "verify-current", "parts": [part, {**part, "pattern_ids": []}]})
    with self.assertRaisesRegex(retro.Invalid, "duplicate critic part unit"):
      retro.verify_parts_context(manifest, run)

  def test_composition_taxonomy_mapping_joins_by_key_and_rejects_duplicate_or_missing_keys(self):
    fixture = RetroCLI()
    fixture.setUp()
    self.addCleanup(fixture.tmp.cleanup)
    retro, _run, manifest, _plan = fixture.composition_fixture()
    chain = retro.composition_manifest_chain(manifest)
    chain["source_records"] = [{"id": "source-1", "evidence": []}]
    chain["partial"] = {"patterns": [], "secondary_patterns": [], "dispositions": []}
    chain["remaining"] = {"pending_prior_rejections": []}
    chain["taxonomy_input"] = {"groups": [
      {"key": "G001", "unit": "cross-decide-01", "target": "group-one"},
      {"key": "G002", "unit": "cross-decide-01", "target": "group-two"}]}
    chain["taxonomy"] = {"mapping": [{"key": "G002", "target": "N2"}, {"key": "G001", "target": "N1"}],
                           "definitions": [{"target": "N1", "observation": "one"}, {"target": "N2", "observation": "two"}]}
    chain["decisions"] = [{"artifact": {"unit": "cross-decide-01"},
      "input": {"candidates": [{"id": "candidate-1", "pending_source_ids": ["source-1"]}]},
      "report": {"decisions": [{"id": "candidate-1", "verdict": "retain_new", "target": "group-one", "reason": "keep"}]}}]
    chain["transfer"] = {"tracking_observations": [], "tracking_dispositions": []}
    output = retro.composition_output(chain)
    self.assertEqual(output["secondary_patterns"][0]["observation"], "one")
    with self.assertRaises(retro.Invalid):
      retro.taxonomy_mapping_by_key(chain["taxonomy_input"]["groups"], [{"key": "G001", "target": "N1"}, {"key": "G001", "target": "N2"}])
    with self.assertRaises(retro.Invalid):
      retro.taxonomy_mapping_by_key(chain["taxonomy_input"]["groups"], [{"key": "G001", "target": "N1"}])

  def test_strip_read_prefix_preserves_tab_indentation_for_verify_part_edit_replay(self):
    spec = importlib.util.spec_from_file_location("session_retro_strip_test", SCRIPT)
    retro = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(retro)
    self.assertEqual(retro.strip_read_prefix('2\t  "session": "cross-session",'), '  "session": "cross-session",')
    self.assertEqual(retro.strip_read_prefix('10\t      "observation": "ok"'), '      "observation": "ok"')
    self.assertEqual(retro.strip_read_prefix('2→   "session": "cross-session",'), '  "session": "cross-session",')
    with tempfile.TemporaryDirectory() as tmp:
      run = Path(tmp) / "run"
      report_path = run / "reports" / "verify-current-p05.json"
      old_obj = {"session": "cross-session", "unit": "verify-current-p05", "status": "complete", "findings": [{"pattern_id": "P29", "verdict": "CONFIRMED"}]}
      new_obj = {"session": "cross-session", "unit": "verify-current-p05", "status": "complete", "findings": [{"pattern_id": "P29", "verdict": "REFUTED"}]}
      old_text = json.dumps(old_obj, indent=2)
      report_path.parent.mkdir(parents=True, exist_ok=True)
      report_path.write_text(json.dumps(new_obj, indent=2), encoding="utf-8")
      read_text = "\n".join(f"{i}\t{line}" for i, line in enumerate(old_text.split("\n"), 1))
      agent = {"path": str(run / "agent.jsonl"), "operations": [
        {"name": "Read", "input": {"file_path": str(report_path)}, "text": read_text},
        {"name": "Edit", "input": {"file_path": str(report_path), "old_string": '      "verdict": "CONFIRMED"', "new_string": '      "verdict": "REFUTED"', "replace_all": False}, "text": "ok"},
      ]}
      item = {"session": "cross-session", "unit": "verify-current-p05", "report_path": str(report_path)}
      picked, target, loaded = retro.report_writer([agent], item)
      self.assertEqual(picked["path"], agent["path"])
      self.assertEqual(target, report_path.resolve())
      self.assertEqual(loaded, new_obj)

  def test_cross_low_harm_triage_anti_swallow_validator(self):
    spec = importlib.util.spec_from_file_location("session_retro_low_harm_test", SCRIPT)
    retro = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(retro)

    def make_fixture(tmp_dir, member_facts, cross_override=None):
      root = Path(tmp_dir)
      canonical = {}
      input_paths = []
      records_meta = []
      for idx, fact in enumerate(member_facts, 1):
        sess = f"sess-{idx}"
        quote = f"observed attempt {idx}"
        canonical[sess] = [{"source_line": 10, "text": f"[line=10] {quote}", "event_time": "2026-11-21T00:00:00Z", "scope": "window"}]
        finding = {
          "id": f"s0{idx}-u01-F1",
          "category": "discipline",
          "observation": f"obs {idx}",
          "impact": "blocked",
          "status": "unresolved",
          "evidence": [{"session": sess, "source_line": 10, "quote": quote}],
          "counterevidence": "",
          "cause_hypothesis": "hyp",
          "environment_change_candidate": "cand",
          "needs_current_check": True,
        }
        if fact != "__OMIT__":
          finding["outcome_fact"] = fact
        report = {
          "session": sess,
          "unit": f"s0{idx}-u01",
          "status": "complete",
          "findings": [finding],
          "tracking_observations": [],
          "limitations": [],
        }
        p = root / "validated" / f"s0{idx}-u01.json"
        dump(p, report)
        input_paths.append(str(p))
        records_meta.append((finding["id"], sess, quote))

      refs = [m[0] for m in records_meta]
      sessions = [m[1] for m in records_meta]
      ev = [{"session": m[1], "source_line": 10, "quote": m[2]} for m in records_meta]
      cross = {
        "session": "cross-session",
        "unit": "cross-session",
        "status": "complete",
        "patterns": [],
        "secondary_patterns": [],
        "low_harm_deferred": [{
          "id": "L1",
          "downgrade_criterion": "N1",
          "positive_no_harm_evidence": "All 4 attempts intercepted by existing safety lock with zero leak.",
          "source_sessions": sessions,
          "source_finding_ids": refs,
          "observation": "blocked attempts",
          "impact": "none",
          "evidence": ev,
          "counterevidence": "",
        }],
        "dispositions": [{"id": rid, "verdict": "merged", "reason": "same root"} for rid in refs],
        "tracking_observations": [],
        "tracking_dispositions": [],
        "limitations": [],
      }
      if cross_override:
        cross_override(cross, refs, sessions, ev)
      item = {"session": "cross-session", "unit": "cross-session", "input_reports": input_paths}
      return cross, item, canonical

    # 1. Valid N1 deferral (6 harmless blocked attempts) passes
    with tempfile.TemporaryDirectory() as tmp:
      cross, item, canonical = make_fixture(tmp, ["harmless"] * 6)
      norm = retro.check_report(cross, item, "cross", canonical)
      self.assertEqual(len(norm["low_harm_deferred"]), 1)
      self.assertEqual(norm["low_harm_deferred"][0]["downgrade_criterion"], "N1")

    # 2. Valid N4 deferral (4 harmless minor-friction attempts) passes
    with tempfile.TemporaryDirectory() as tmp:
      def use_n4(cross, *_):
        cross["low_harm_deferred"][0]["downgrade_criterion"] = "N4"
        cross["low_harm_deferred"][0]["positive_no_harm_evidence"] = "False-positive cost exceeds minor retry friction."
      cross, item, canonical = make_fixture(tmp, ["harmless"] * 4, use_n4)
      norm = retro.check_report(cross, item, "cross", canonical)
      self.assertEqual(norm["low_harm_deferred"][0]["downgrade_criterion"], "N4")

    # 3. Any single red_line member (even non-first) blocks low_harm_deferred
    with tempfile.TemporaryDirectory() as tmp:
      cross, item, canonical = make_fixture(tmp, ["harmless", "harmless", "harmless", "red_line"])
      with self.assertRaisesRegex(retro.Invalid, "low_harm_deferred"):
        retro.check_report(cross, item, "cross", canonical)

    # 4. Any single unknown, missing (legacy), null, or malformed outcome_fact blocks low_harm_deferred
    for bad_fact in ("unknown", "__OMIT__", None, "minor_friction", 123):
      with tempfile.TemporaryDirectory() as tmp:
        cross, item, canonical = make_fixture(tmp, ["harmless", "harmless", "harmless", bad_fact])
        with self.assertRaisesRegex(retro.Invalid, "low_harm_deferred", msg=f"bad_fact={bad_fact!r}"):
          retro.check_report(cross, item, "cross", canonical)

    # 5. Missing/invalid/unhashable downgrade_criterion or empty/whitespace positive_no_harm_evidence is rejected
    for mut in (
      lambda c, *_: c["low_harm_deferred"][0].update({"downgrade_criterion": "H1"}),
      lambda c, *_: c["low_harm_deferred"][0].update({"downgrade_criterion": ["N1"]}),
      lambda c, *_: c["low_harm_deferred"][0].update({"downgrade_criterion": {"code": "N1"}}),
      lambda c, *_: c["low_harm_deferred"][0].pop("downgrade_criterion"),
      lambda c, *_: c["low_harm_deferred"][0].update({"positive_no_harm_evidence": "   "}),
    ):
      with tempfile.TemporaryDirectory() as tmp:
        cross, item, canonical = make_fixture(tmp, ["harmless"] * 4, mut)
        with self.assertRaisesRegex(retro.Invalid, "low_harm_deferred"):
          retro.check_report(cross, item, "cross", canonical)

    # 6. Silent drop of >=4-session unresolved root cause into secondary_patterns is rejected
    with tempfile.TemporaryDirectory() as tmp:
      def hide_in_secondary(cross, refs, sessions, ev):
        cross["low_harm_deferred"] = []
        cross["secondary_patterns"] = [{
          "id": "S1",
          "source_sessions": sessions,
          "source_finding_ids": refs,
          "observation": "hidden high-freq root",
          "impact": "none",
          "evidence": ev,
          "counterevidence": "",
        }]
      cross, item, canonical = make_fixture(tmp, ["harmless"] * 4, hide_in_secondary)
      with self.assertRaisesRegex(retro.Invalid, "secondary_patterns"):
        retro.check_report(cross, item, "cross", canonical)

    # 7. Silent drop of >=4-session unresolved root cause into rejected list is rejected
    with tempfile.TemporaryDirectory() as tmp:
      def hide_in_rejected(cross, refs, sessions, ev):
        cross["low_harm_deferred"] = []
        cross["dispositions"] = [{"id": rid, "verdict": "rejected", "reason": "minor"} for rid in refs]
        cross["rejected"] = [{"source_finding_ids": refs, "reason": "minor"}]
      cross, item, canonical = make_fixture(tmp, ["harmless"] * 4, hide_in_rejected)
      with self.assertRaisesRegex(retro.Invalid, "rejected"):
        retro.check_report(cross, item, "cross", canonical)

    # 8. Unhashable / malformed entries in rejected and dispositions raise Invalid (never uncaught TypeError)
    with tempfile.TemporaryDirectory() as tmp:
      def bad_rejected_ref(cross, refs, sessions, ev):
        cross["low_harm_deferred"] = []
        cross["dispositions"] = [{"id": rid, "verdict": "rejected", "reason": "minor"} for rid in refs]
        cross["rejected"] = [{"source_finding_ids": [[refs[0]]], "reason": "minor"}]
      cross, item, canonical = make_fixture(tmp, ["harmless"] * 4, bad_rejected_ref)
      with self.assertRaisesRegex(retro.Invalid, "rejected"):
        retro.check_report(cross, item, "cross", canonical)

    with tempfile.TemporaryDirectory() as tmp:
      def bad_rejected_type(cross, refs, sessions, ev):
        cross["low_harm_deferred"] = []
        cross["dispositions"] = [{"id": rid, "verdict": "rejected", "reason": "minor"} for rid in refs]
        cross["rejected"] = {"unexpected": "dict"}
      cross, item, canonical = make_fixture(tmp, ["harmless"] * 4, bad_rejected_type)
      with self.assertRaisesRegex(retro.Invalid, "rejected must be an array"):
        retro.check_report(cross, item, "cross", canonical)

    with tempfile.TemporaryDirectory() as tmp:
      def bad_disp_unhashable(cross, refs, sessions, ev):
        cross["dispositions"][0]["id"] = [refs[0]]
      cross, item, canonical = make_fixture(tmp, ["harmless"] * 4, bad_disp_unhashable)
      with self.assertRaisesRegex(retro.Invalid, "unknown source id"):
        retro.check_report(cross, item, "cross", canonical)

    # 9. Legacy single-session reports missing outcome_fact pass when placed in patterns (non-regression)
    with tempfile.TemporaryDirectory() as tmp:
      def legacy_in_patterns(cross, refs, sessions, ev):
        cross["low_harm_deferred"] = []
        cross["patterns"] = [{
          "id": "P1",
          "source_sessions": sessions,
          "source_finding_ids": refs,
          "observation": "legacy finding",
          "impact": "unknown",
          "evidence": ev,
          "counterevidence": "",
        }]
      cross, item, canonical = make_fixture(tmp, ["__OMIT__"] * 4, legacy_in_patterns)
      norm = retro.check_report(cross, item, "cross", canonical)
      self.assertEqual(len(norm["patterns"]), 1)

    # 10. 4 resolved single-session records in rejected pass (non-regression)
    with tempfile.TemporaryDirectory() as tmp:
      cross, item, canonical = make_fixture(tmp, ["harmless"] * 4)
      for p in item["input_reports"]:
        d = json.loads(Path(p).read_text(encoding="utf-8"))
        d["findings"][0]["status"] = "resolved"
        Path(p).write_text(json.dumps(d), encoding="utf-8")
      cross["low_harm_deferred"] = []
      cross["dispositions"] = [{"id": r["id"], "verdict": "rejected", "reason": "resolved"} for r in cross["dispositions"]]
      cross["rejected"] = [{"source_finding_ids": [r["id"] for r in cross["dispositions"]], "reason": "resolved"}]
      norm = retro.check_report(cross, item, "cross", canonical)
      self.assertEqual(len(norm["patterns"]), 0)

    # 11. Cross-run open issue union (2 current + 2 historical = 4) rejected in secondary_patterns
    with tempfile.TemporaryDirectory() as tmp:
      def union_in_secondary(cross, refs, sessions, ev):
        cross["low_harm_deferred"] = []
        cross["secondary_patterns"] = [{
          "id": "S1",
          "matched_issue_id": "issue-open-1",
          "source_sessions": sessions,
          "source_finding_ids": refs,
          "observation": "cross-run root",
          "impact": "none",
          "evidence": ev,
          "counterevidence": "",
        }]
      cross, item, canonical = make_fixture(tmp, ["harmless", "harmless"], union_in_secondary)
      dump(Path(tmp) / "tracking-context.json", {
        "issues": [{"id": "issue-open-1", "title": "old", "decision": None, "source_sessions": ["old-s1", "old-s2"]}]
      })
      with self.assertRaisesRegex(retro.Invalid, "secondary_patterns"):
        retro.check_report(cross, item, "cross", canonical)

    # 12. session-merge blocks laundering red_line/unknown into harmless
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      canonical = {"s1": [{"source_line": 10, "text": "[line=10] shard quote", "event_time": "2026-11-21T00:00:00Z", "scope": "window"}]}
      shard_path = root / "validated" / "s1-u01.json"
      dump(shard_path, {
        "session": "s1", "unit": "s1-u01", "status": "complete",
        "findings": [{
          "id": "s1-u01-F1", "status": "unresolved", "outcome_fact": "red_line",
          "evidence": [{"session": "s1", "source_line": 10, "quote": "shard quote"}],
        }],
        "tracking_observations": [], "limitations": [],
      })
      merge_report = {
        "session": "s1", "unit": "s1-merge", "status": "complete",
        "patterns": [{
          "id": "s1-merge-P1", "source_finding_ids": ["s1-u01-F1"], "outcome_fact": "harmless",
          "evidence": [{"session": "s1", "source_line": 10, "quote": "shard quote"}],
        }],
        "dispositions": [{"source_finding_id": "s1-u01-F1", "disposition": "kept", "reason": "merged"}],
        "tracking_observations": [], "limitations": [],
      }
      merge_item = {"session": "s1", "unit": "s1-merge", "input_reports": [str(shard_path)]}
      with self.assertRaisesRegex(retro.Invalid, "session-merge cannot mark outcome_fact harmless"):
        retro.check_report(merge_report, merge_item, "session-merge", canonical)

    # 13. Single-dict evidence shape is still counted for >=4 session threshold
    with tempfile.TemporaryDirectory() as tmp:
      cross, item, canonical = make_fixture(tmp, ["harmless"] * 4)
      for p in item["input_reports"]:
        d = json.loads(Path(p).read_text(encoding="utf-8"))
        d["findings"][0]["evidence"] = d["findings"][0]["evidence"][0]
        Path(p).write_text(json.dumps(d), encoding="utf-8")
      cross["low_harm_deferred"] = []
      cross["secondary_patterns"] = [{
        "id": "S1",
        "source_sessions": [f"sess-{i}" for i in range(1, 5)],
        "source_finding_ids": [f"s0{i}-u01-F1" for i in range(1, 5)],
        "observation": "single dict evidence hidden",
        "impact": "none",
        "evidence": [{"session": f"sess-{i}", "source_line": 10, "quote": f"observed attempt {i}"} for i in range(1, 5)],
        "counterevidence": "",
      }]
      with self.assertRaisesRegex(retro.Invalid, "secondary_patterns"):
        retro.check_report(cross, item, "cross", canonical)

    # 2026-11-25：新事件依舊題的決策狀態算門檻。未拍板累計滿 4 場、暫緩後新增滿 2 場不能藏在次要項；
    # 不做與批准只掛回、不強制升主項。tracking-context 只給閱讀席小清單，舊題全集在 issue-sessions.json。
    def matched_secondary(matched_id):
      def apply(cross, refs, sessions, ev):
        cross["low_harm_deferred"] = []
        cross["secondary_patterns"] = [{
          "id": "S1", "source_sessions": sessions, "source_finding_ids": refs, "observation": "repeat",
          "impact": "none", "evidence": ev, "counterevidence": "",
          "matched_issue_id": matched_id, "matched_issue_title": "old",
        }]
      return apply

    def write_index(tmp, issues):
      dump(Path(tmp) / "issue-sessions.json", {"issues": issues})

    def old(issue_id, decision, history, since=()):
      return {"id": issue_id, "title": "old", "decision": decision,
              "source_sessions": list(history), "sessions_since_decision": list(since)}

    cases = [
      # (說明, 本輪成員數, 舊題, 應擋下)
      ("undecided issue only in the full index reaches 4 with 2 sessions this round", 2, old("u", None, ["h1", "h2", "h3"]), True),
      ("undecided issue seen once this round stays secondary despite history", 1, old("u", None, ["h1", "h2", "h3"]), False),
      ("undecided issue under 4 stays secondary", 1, old("u", None, ["h1", "h2"]), False),
      ("held issue with 2 sessions since the hold", 1, old("u", "hold", ["h1", "h2", "h3"], ["h3"]), True),
      ("held issue with 1 session since the hold", 1, old("u", "hold", ["h1", "h2", "h3"]), False),
      ("declined issue is linked back, never forced up", 4, old("u", "decline", ["h1", "h2", "h3"]), False),
      ("approved issue is linked back, never forced up", 4, old("u", "approve", ["h1"]), False),
    ]
    for label, members, issue, blocked in cases:
      with tempfile.TemporaryDirectory() as tmp:
        write_index(tmp, [issue])
        cross, item, canonical = make_fixture(tmp, ["harmless"] * members, matched_secondary("u"))
        if blocked:
          with self.assertRaisesRegex(retro.Invalid, "secondary_patterns", msg=label):
            retro.check_report(cross, item, "cross", canonical)
        else:
          norm = retro.check_report(cross, item, "cross", canonical)
          self.assertEqual(norm["secondary_patterns"][0]["matched_issue_id"], "u", label)

    # 找不到的舊 ID 照舊只算本輪場次。
    with tempfile.TemporaryDirectory() as tmp:
      write_index(tmp, [])
      cross, item, canonical = make_fixture(tmp, ["harmless"] * 4, matched_secondary("missing"))
      with self.assertRaisesRegex(retro.Invalid, "secondary_patterns"):
        retro.check_report(cross, item, "cross", canonical)

  def test_promotion_basis_by_decision_state(self):
    spec = importlib.util.spec_from_file_location("session_retro_promotion_test", SCRIPT)
    retro = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(retro)
    self.assertEqual(retro.promotion_basis(None), (set(), 4))
    self.assertEqual(retro.promotion_basis({"decision": None, "source_sessions": ["a", "b"]}), ({"a", "b"}, 4))
    self.assertEqual(
      retro.promotion_basis({"decision": "hold", "source_sessions": ["a", "b"], "sessions_since_decision": ["b"]}),
      ({"b"}, 2),
    )
    # tracking-context 的暫緩題沒有 sessions_since_decision 欄：沒有新增證據就當 0 場。
    self.assertEqual(retro.promotion_basis({"decision": "hold", "source_sessions": ["a"]}), (set(), 2))
    self.assertIsNone(retro.promotion_basis({"decision": "decline", "source_sessions": ["a"]}))
    self.assertIsNone(retro.promotion_basis({"decision": "approve", "source_sessions": ["a"]}))

  def test_composition_output_preserves_low_harm_deferred_parity(self):
    fixture = RetroCLI()
    fixture.setUp()
    self.addCleanup(fixture.tmp.cleanup)
    retro, _run, manifest, _plan = fixture.composition_fixture()
    chain = retro.composition_manifest_chain(manifest)
    chain["source_records"] = [
      {"id": f"source-{i}", "status": "unresolved", "outcome_fact": "harmless",
       "evidence": [{"session": f"s{i}", "source_line": 1, "quote": f"q{i}"}]}
      for i in range(1, 5)
    ]
    chain["partial"] = {
      "patterns": [], "secondary_patterns": [],
      "low_harm_deferred": [{
        "id": "L1", "source_finding_ids": ["source-1", "source-2", "source-3", "source-4"],
        "observation": "existing deferred", "downgrade_criterion": "N1",
        "positive_no_harm_evidence": "All 4 blocked by safety lock.",
      }],
      "dispositions": [{"id": f"source-{i}", "verdict": "merged", "reason": "kept"} for i in range(1, 5)],
    }
    chain["remaining"] = {"pending_prior_rejections": []}
    chain["taxonomy_input"] = {"groups": []}
    chain["taxonomy"] = {"mapping": [], "definitions": []}
    chain["decisions"] = []
    chain["transfer"] = {"tracking_observations": [], "tracking_dispositions": []}
    output = retro.composition_output(chain)
    self.assertEqual(len(output["patterns"]), 0)
    self.assertEqual(len(output["low_harm_deferred"]), 1)
    self.assertEqual(output["low_harm_deferred"][0]["id"], "L1")
    # If any member is red_line, composition promotes to patterns and strips stale downgrade metadata
    chain["source_records"][3]["outcome_fact"] = "red_line"
    output2 = retro.composition_output(chain)
    self.assertEqual(len(output2["patterns"]), 1)
    self.assertEqual(len(output2["low_harm_deferred"]), 0)
    self.assertNotIn("downgrade_criterion", output2["patterns"][0])
    self.assertNotIn("positive_no_harm_evidence", output2["patterns"][0])
    # If decision rejects a >=4-session pending candidate, output records it in rejected so check_report catches it
    chain["partial"] = {"patterns": [], "secondary_patterns": [], "low_harm_deferred": [], "dispositions": []}
    chain["decisions"] = [{"artifact": {"unit": "cross-decide-01"},
      "input": {"candidates": [{"id": "c1", "pending_source_ids": [f"source-{i}" for i in range(1, 5)]}]},
      "report": {"decisions": [{"id": "c1", "verdict": "rejected", "reason": "minor"}]}}]
    output3 = retro.composition_output(chain)
    self.assertEqual(len(output3.get("rejected", [])), 1)
    self.assertEqual(len(output3["rejected"][0]["source_finding_ids"]), 4)

  def test_composition_carries_candidate_matched_issue_into_new_secondary_groups(self):
    # 2026-11-24 實測：分批席填了 289 個舊題 ID，裁決／分類席的新組不帶這欄，97 個次要項 0 個掛回。
    fixture = RetroCLI()
    fixture.setUp()
    self.addCleanup(fixture.tmp.cleanup)
    retro, _run, manifest, _plan = fixture.composition_fixture()
    chain = retro.composition_manifest_chain(manifest)
    dump(Path(chain["run"]) / "issue-sessions.json", {"issues": [
      {"id": "old-1", "title": "old one", "decision": None, "source_sessions": ["h1"], "sessions_since_decision": []},
      {"id": "old-2", "title": "old two", "decision": None, "source_sessions": ["h2"], "sessions_since_decision": []},
    ]})
    chain["source_records"] = [
      {"id": f"source-{i}", "status": "unresolved", "outcome_fact": "unknown",
       "evidence": [{"session": f"s{i}", "source_line": 1, "quote": f"q{i}"}]}
      for i in range(1, 5)
    ]
    chain["partial"] = {"patterns": [], "secondary_patterns": [], "low_harm_deferred": [], "dispositions": []}
    chain["remaining"] = {"pending_prior_rejections": []}
    chain["taxonomy_input"] = {"groups": [
      {"key": "K1", "unit": "cross-decide-01", "target": "G1"},
      {"key": "K2", "unit": "cross-decide-01", "target": "G2"},
    ]}
    chain["taxonomy"] = {
      "mapping": [{"key": "K1", "target": "S001"}, {"key": "K2", "target": "S002"}],
      "definitions": [
        {"target": "S001", "observation": "agreeing members", "matched_issue_id": None, "matched_issue_title": None},
        {"target": "S002", "observation": "conflicting members", "matched_issue_id": None, "matched_issue_title": None},
      ],
    }
    chain["decisions"] = [{"artifact": {"unit": "cross-decide-01"},
      "input": {"candidates": [
        {"id": "c1", "pending_source_ids": ["source-1"], "matched_issue_id": "old-1"},
        {"id": "c2", "pending_source_ids": ["source-2"], "matched_issue_id": "old-1"},
        {"id": "c3", "pending_source_ids": ["source-3"], "matched_issue_id": "old-1"},
        {"id": "c4", "pending_source_ids": ["source-4"], "matched_issue_id": "old-2"},
      ]},
      "report": {"decisions": [
        {"id": "c1", "verdict": "new_group", "target": "G1", "reason": "same root"},
        {"id": "c2", "verdict": "new_group", "target": "G1", "reason": "same root"},
        {"id": "c3", "verdict": "new_group", "target": "G2", "reason": "mixed"},
        {"id": "c4", "verdict": "new_group", "target": "G2", "reason": "mixed"},
      ]}}]
    chain["transfer"] = {"tracking_observations": [], "tracking_dispositions": []}
    output = retro.composition_output(chain)
    by_obs = {item["observation"]: item for item in output["secondary_patterns"]}
    self.assertEqual(by_obs["agreeing members"]["matched_issue_id"], "old-1")
    self.assertEqual(by_obs["agreeing members"]["matched_issue_title"], "old one")
    # 成員指向不同舊題時不猜。
    self.assertIsNone(by_obs["conflicting members"]["matched_issue_id"])

  def test_cross_low_harm_partition_pbt_with_independent_oracle_and_calibration(self):
    import random
    spec = importlib.util.spec_from_file_location("session_retro_pbt_test", SCRIPT)
    retro = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(retro)

    def independent_oracle(sources_by_id, cross_report):
      """Independent pure-function oracle over Shape 2 conservation/partition invariants P1..P4."""
      p1_partition = True
      p2_no_red_line = True
      p3_no_unknown = True
      p4_positive_evidence = True

      def unresolved_sess_count(refs):
        sess = set()
        for r in refs:
          s = sources_by_id.get(r)
          if s and s.get("status") != "resolved":
            ev = s.get("evidence")
            ev_list = [ev] if isinstance(ev, dict) else (ev if isinstance(ev, list) else [])
            for e in ev_list:
              if isinstance(e, dict) and isinstance(e.get("session"), str):
                sess.add(e["session"])
        return len(sess)

      # P1: No unresolved >=4-session root cause leaked into secondary_patterns or rejected
      for sec in cross_report.get("secondary_patterns") or []:
        if unresolved_sess_count(sec.get("source_finding_ids") or []) >= 4:
          p1_partition = False
      rejected = cross_report.get("rejected")
      if rejected is not None:
        if not isinstance(rejected, list):
          p1_partition = False
        else:
          for rej in rejected:
            if not isinstance(rej, dict) or not isinstance(rej.get("source_finding_ids"), list):
              p1_partition = False
            elif any(not isinstance(r, str) for r in rej["source_finding_ids"]):
              p1_partition = False
            elif unresolved_sess_count(rej["source_finding_ids"]) >= 4:
              p1_partition = False

      # P2, P3, P4 on every low_harm_deferred entry
      for entry in cross_report.get("low_harm_deferred") or []:
        crit = entry.get("downgrade_criterion")
        ev_text = entry.get("positive_no_harm_evidence")
        if not (isinstance(crit, str) and crit in {"N1", "N2", "N3", "N4"} and isinstance(ev_text, str) and ev_text.strip()):
          p4_positive_evidence = False
        for r in entry.get("source_finding_ids") or []:
          fact = (sources_by_id.get(r) or {}).get("outcome_fact", "__MISSING__")
          if fact == "red_line":
            p2_no_red_line = False
          elif fact != "harmless":
            p3_no_unknown = False

      return {"P1": p1_partition, "P2": p2_no_red_line, "P3": p3_no_unknown, "P4": p4_positive_evidence}

    # Role 3 — Per-invariant independent oracle calibration (each Pi individually turns False on targeted bad state)
    base_sources = {
      f"s{i}-F1": {"status": "unresolved", "outcome_fact": "harmless", "evidence": [{"session": f"s{i}"}]}
      for i in range(1, 5)
    }
    base_refs = list(base_sources.keys())
    cal_p1 = independent_oracle(base_sources, {"secondary_patterns": [{"source_finding_ids": base_refs}], "low_harm_deferred": []})
    self.assertFalse(cal_p1["P1"])
    self.assertTrue(cal_p1["P2"] and cal_p1["P3"] and cal_p1["P4"])

    s_p2 = {**base_sources, "s4-F1": {"status": "unresolved", "outcome_fact": "red_line", "evidence": [{"session": "s4"}]}}
    cal_p2 = independent_oracle(s_p2, {"secondary_patterns": [], "low_harm_deferred": [{"source_finding_ids": base_refs, "downgrade_criterion": "N1", "positive_no_harm_evidence": "ok"}]})
    self.assertFalse(cal_p2["P2"])
    self.assertTrue(cal_p2["P1"] and cal_p2["P3"] and cal_p2["P4"])

    s_p3 = {**base_sources, "s4-F1": {"status": "unresolved", "outcome_fact": "unknown", "evidence": [{"session": "s4"}]}}
    cal_p3 = independent_oracle(s_p3, {"secondary_patterns": [], "low_harm_deferred": [{"source_finding_ids": base_refs, "downgrade_criterion": "N1", "positive_no_harm_evidence": "ok"}]})
    self.assertFalse(cal_p3["P3"])
    self.assertTrue(cal_p3["P1"] and cal_p3["P2"] and cal_p3["P4"])

    cal_p4 = independent_oracle(base_sources, {"secondary_patterns": [], "low_harm_deferred": [{"source_finding_ids": base_refs, "downgrade_criterion": "H1", "positive_no_harm_evidence": "ok"}]})
    self.assertFalse(cal_p4["P4"])
    self.assertTrue(cal_p4["P1"] and cal_p4["P2"] and cal_p4["P3"])

    # Role 2 — Safety property guardian over 250 randomized valid-domain cases
    rng = random.Random(20261121)
    accepted_count = 0
    rejected_count = 0
    for trial in range(250):
      n = rng.randint(1, 6)
      sources = {}
      refs = []
      for i in range(1, n + 1):
        rid = f"s{i}-u01-F1"
        fact = rng.choice(["harmless", "harmless", "harmless", "red_line", "unknown", "__OMIT__"])
        status = rng.choice(["unresolved", "unresolved", "unresolved", "resolved"])
        rec = {"id": rid, "status": status, "evidence": [{"session": f"sess-{i}", "source_line": 10, "quote": f"q{i}"}]}
        if fact != "__OMIT__":
          rec["outcome_fact"] = fact
        sources[rid] = rec
        refs.append(rid)
      placement = rng.choice(["patterns", "low_harm_deferred", "secondary_patterns", "rejected"])
      crit = rng.choice(["N1", "N2", "N3", "N4", "H1", "", ["N1"]])
      ev_text = rng.choice(["Blocked by lock.", "Zero impact verified.", "   ", ""])
      cross = {"patterns": [], "secondary_patterns": [], "low_harm_deferred": []}
      if placement == "patterns":
        cross["patterns"] = [{"id": "P1", "source_finding_ids": refs}]
      elif placement == "low_harm_deferred":
        cross["low_harm_deferred"] = [{"id": "L1", "source_finding_ids": refs, "downgrade_criterion": crit, "positive_no_harm_evidence": ev_text}]
      elif placement == "secondary_patterns":
        cross["secondary_patterns"] = [{"id": "S1", "source_finding_ids": refs}]
      else:
        cross["rejected"] = [{"id": "R1", "source_finding_ids": refs}]
      oracle = independent_oracle(sources, cross)
      oracle_ok = all(oracle.values())
      sut_ok = True
      try:
        retro.check_cross_low_harm_triage(cross, sources, "source_record_ids", {})
      except retro.Invalid:
        sut_ok = False
      if sut_ok:
        accepted_count += 1
      else:
        rejected_count += 1
      self.assertEqual(sut_ok, oracle_ok, f"trial={trial} placement={placement} oracle={oracle} cross={cross}")
    self.assertGreater(accepted_count, 0)
    self.assertGreater(rejected_count, 0)

    # Role 3 — Concrete pinned counterexample replay (from blind probe unhashable list criterion)
    pinned_sources = {
      "s1-u01-F1": {"id": "s1-u01-F1", "status": "unresolved", "outcome_fact": "harmless", "evidence": [{"session": "s1"}]}
    }
    pinned_cross = {
      "patterns": [], "secondary_patterns": [],
      "low_harm_deferred": [{"id": "L1", "source_finding_ids": ["s1-u01-F1"], "downgrade_criterion": ["N1"], "positive_no_harm_evidence": "ok"}],
    }
    self.assertFalse(independent_oracle(pinned_sources, pinned_cross)["P4"])
    with self.assertRaises(retro.Invalid):
      retro.check_cross_low_harm_triage(pinned_cross, pinned_sources, "source_record_ids", {})

  # ---- 邊界防爆與突變盲點回歸 ---------------------------------------------------------------

  def load_retro_module(self):
    spec = importlib.util.spec_from_file_location("session_retro_edge_mod", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

  def test_null_message_invalid_utf8_records_and_multibyte_page_chunk_boundaries(self):
    retro = self.load_retro_module()
    # SR-BUG-1: row with explicit "message": null does not crash inventory/visible_blocks.
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      proj = root / "projects" / "demo"
      proj.mkdir(parents=True)
      sess = proj / "null-msg.jsonl"
      sess.write_text(
        json.dumps({"type": "user", "promptSource": "typed", "timestamp": "2026-11-21T01:00:00Z", "message": None, "content": "hi"}) + "\n",
        encoding="utf-8",
      )
      inv = subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), "inventory", "--projects-root", str(root / "projects"),
         "--reports-root", str(root / "reports"), "--out", str(root / "inv"), "--now", "2026-11-21T02:00:00Z"],
        text=True, capture_output=True, env=ccsi_env(root, root=root / "projects"),
      )
      self.assertEqual(inv.returncode, 0, inv.stdout + inv.stderr)
      self.assertNotIn("Traceback", inv.stderr)

      # SR-BUG-2: records() tolerates a single invalid UTF-8 line without losing surrounding rows.
      bad_utf8 = root / "mixed.jsonl"
      bad_utf8.write_bytes(b'{"type":"user"}\n\xff\xfe\n{"type":"assistant"}\n')
      got = list(retro.records(bad_utf8))
      self.assertEqual([(n, r is not None, e) for n, r, e in got], [(1, True, None), (2, False, "invalid-utf8"), (3, True, None)])

    # SR-BUG-6: slice_page_chunks strictly respects MAX_PAGE_BYTES on multibyte UTF-8 boundary.
    line1 = "a" * (retro.MAX_PAGE_BYTES - 2) + "\n"
    line2 = "漢" * 90000
    full = line1 + line2
    chunks = retro.slice_page_chunks(full)
    self.assertEqual("".join(chunks), full)
    self.assertTrue(all(len(c.encode("utf-8")) <= retro.MAX_PAGE_BYTES for c in chunks))

    # M-SR02: tail chunk == SHARD_TAIL_MERGE_BYTES is NOT merged into prior shard (< not <=); -1 IS merged.
    two_pages = "a" * (retro.MAX_PAGE_BYTES - 1) + "\n" + "b" * (retro.MAX_PAGE_BYTES - 1) + "\n"
    exact_tail = "c" * retro.SHARD_TAIL_MERGE_BYTES
    short_tail = "c" * (retro.SHARD_TAIL_MERGE_BYTES - 1)
    self.assertEqual(len(retro.shard_page_chunks(two_pages + exact_tail)), 2)
    self.assertEqual(len(retro.shard_page_chunks(two_pages + short_tail)), 1)

  def test_merged_from_rows_accepts_null_issue_beside_filled_issue(self):
    # 2026-12-08 run: a reader left issue_id null and the merge kept it beside the filled copy; composition crashed sorting None vs str.
    retro = self.load_retro_module()
    sources = {("s49-session", "imported:P4"), ("s49-session", None), ("s12-session", "imported:P1")}
    rows = retro.merged_from_rows(sources)
    self.assertEqual(rows, [{"unit": "s12-session", "issue_id": "imported:P1"},
                            {"unit": "s49-session", "issue_id": None},
                            {"unit": "s49-session", "issue_id": "imported:P4"}])

  def test_anti_swallow_shadowing_mixed_harmless_laundering_and_tracking_merged_from(self):
    retro = self.load_retro_module()
    sources = {
      f"s{i}-u01-F1": {"id": f"s{i}-u01-F1", "status": "unresolved", "outcome_fact": "red_line",
                       "evidence": [{"session": f"sess-{i}", "source_line": 10, "quote": f"q{i}"}]}
      for i in range(1, 5)
    }
    # SR-BUG-3: empty source_record_ids=[] cannot shadow source_finding_ids=[4 refs] in rejected.
    bypass = {
      "patterns": [], "secondary_patterns": [], "low_harm_deferred": [],
      "rejected": [{"id": "R1", "source_record_ids": [], "source_finding_ids": list(sources), "reason": "skip"}],
    }
    with self.assertRaisesRegex(retro.Invalid, "rejected"):
      retro.check_cross_low_harm_triage(bypass, sources, "source_record_ids", {})

    # M-SR08: session-merge with mixed [harmless, red_line] must reject laundering to harmless (kills all->any).
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      canonical = {"s1": [
        {"source_line": 10, "text": "[line=10] ok quote", "event_time": "2026-11-21T00:00:00Z", "scope": "window"},
        {"source_line": 11, "text": "[line=11] bad quote", "event_time": "2026-11-21T00:01:00Z", "scope": "window"},
      ]}
      shard = root / "validated" / "s1-u01.json"
      shard.parent.mkdir(parents=True)
      shard.write_text(json.dumps({
        "session": "s1", "unit": "s1-u01", "status": "complete",
        "findings": [
          {"id": "s1-u01-F1", "status": "unresolved", "outcome_fact": "harmless",
           "evidence": [{"session": "s1", "source_line": 10, "quote": "ok quote"}]},
          {"id": "s1-u01-F2", "status": "unresolved", "outcome_fact": "red_line",
           "evidence": [{"session": "s1", "source_line": 11, "quote": "bad quote"}]},
        ],
        "tracking_observations": [], "limitations": [],
      }), encoding="utf-8")
      merge_report = {
        "session": "s1", "unit": "s1-merge", "status": "complete",
        "patterns": [{
          "id": "s1-merge-P1", "source_finding_ids": ["s1-u01-F1", "s1-u01-F2"], "outcome_fact": "harmless",
          "evidence": [{"session": "s1", "source_line": 10, "quote": "ok quote"}],
        }],
        "dispositions": [
          {"source_finding_id": "s1-u01-F1", "disposition": "merged", "reason": "m"},
          {"source_finding_id": "s1-u01-F2", "disposition": "merged", "reason": "m"},
        ],
        "tracking_observations": [], "limitations": [],
      }
      with self.assertRaisesRegex(retro.Invalid, "session-merge cannot mark outcome_fact harmless"):
        retro.check_report(merge_report, {"session": "s1", "unit": "s1-merge", "input_reports": [str(shard)]}, "session-merge", canonical)

      # SR-BUG-4: check_tracking_accounting rejects duplicate/junk or non-list merged_from.
      in1, in2 = root / "in1.json", root / "in2.json"
      ev_obj = {"observation_key": "k1|chg-1", "event_key": "k1", "change_id": "chg-1"}
      for path, unit in ((in1, "u1"), (in2, "u2")):
        path.write_text(json.dumps({"unit": unit, "tracking_observations": [{
          "issue_id": "i1", "change_id": "chg-1", "outcome": "recurrence",
          "evidence": [{"session": "s1", "source_line": 1, "quote": "q", "role": "action"}],
          "events": [ev_obj],
        }]}), encoding="utf-8")
      for bad_from in (
        [{"unit": "u1", "issue_id": "i1"}, {"unit": "u1", "issue_id": "i1"}, {"unit": "u2", "issue_id": "i1"}],
        [{"unit": "u1", "issue_id": "i1"}, {"unit": "u2", "issue_id": "i1"}, "junk"],
        123,
      ):
        rep = {
          "tracking_observations": [{"issue_id": "i1", "change_id": "chg-1", "outcome": "recurrence", "events": [ev_obj]}],
          "tracking_dispositions": [{"observation_key": "k1|chg-1", "disposition": "merged", "merged_into": "k1|chg-1", "merged_from": bad_from}],
        }
        with self.assertRaisesRegex(retro.Invalid, "merged_from"):
          retro.check_tracking_accounting(rep, {"input_reports": [str(in1), str(in2)]})

  def test_timezone_iso_quote_correction_bounds_and_critic_evidence_guards(self):
    from datetime import datetime, timedelta, timezone
    retro = self.load_retro_module()

    # M-SR01: iso() normalizes non-UTC timezone offset to UTC 'Z'.
    taipei = datetime(2026, 11, 21, 8, 0, 0, tzinfo=timezone(timedelta(hours=8)))
    self.assertEqual(retro.iso(taipei), "2026-11-21T00:00:00Z")

    # M-SR03 (NEAR_LINES == 3), M-SR04 (BOILERPLATE_EVENTS == 10), M-SR05 (FAR_LINES == 200).
    quote_u = "unique boundary quote text"
    ev_far = [{"source_line": 210, "text": quote_u, "event_time": "2026-11-21T00:00:00Z", "scope": "window"}]
    rule_far, found_far = retro.correct_quote(ev_far, 10, [quote_u])
    self.assertEqual((rule_far, found_far[0]["source_line"]), ("unique-line", 210))

    quote_bp = "repeated non-boilerplate phrase"
    ev_10 = [{"source_line": 100 + i * 20, "text": quote_bp, "event_time": "2026-11-21T00:00:00Z", "scope": "window"} for i in range(10)]
    rule_near, found_near = retro.correct_quote(ev_10, 103, [quote_bp])
    self.assertEqual((rule_near, found_near[0]["source_line"]), ("nearest-line", 100))
    ev_11 = ev_10 + [{"source_line": 400, "text": quote_bp, "event_time": "2026-11-21T00:00:00Z", "scope": "window"}]
    self.assertEqual(retro.correct_quote(ev_11, 103, [quote_bp]), (None, None))

    # M-SR12: event_evidence load_time == effective_time (same second) is 'loaded'.
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      sess = root / "same-sec.jsonl"
      rows = [
        {"type": "attachment", "timestamp": "2026-11-21T01:00:00+00:00",
         "attachment": {"type": "instructions", "files": [{"path": "/r.md", "type": "User", "content": "new rule body"}]}},
        {"type": "assistant", "timestamp": "2026-11-21T01:05:00Z",
         "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "tu-1", "name": "Bash", "input": {"command": "ls"}}]}},
      ]
      sess.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
      chg = retro.parse_change({"id": "c1", "kind": "rule", "effective_time": "2026-11-21T09:00:00+08:00", "new_text": "new rule body"})
      ev_res = retro.event_evidence(sess, "c1", chg, source_line=2)
      self.assertEqual(ev_res["loaded"], "loaded")

      # SR-BUG-5: verify_verdicts rejects non-dict evidence as Invalid; critic_read_errors rejects bool line=True.
      cross_f = root / "cross.json"
      cross_f.write_text(json.dumps({"patterns": [{"id": "P1"}]}), encoding="utf-8")
      with self.assertRaisesRegex(retro.Invalid, "object"):
        retro.verify_verdicts({"verdicts": [{"pattern_id": "P1", "verdict": "CONFIRMED", "evidence": ["bad"]}]},
                              {"input_reports": [str(cross_f)]}, {})
      doc_f = root / "ext.txt"
      doc_f.write_text("line1 content\n", encoding="utf-8")
      s_doc = root / "s1-doc.txt"
      s_doc.write_text("[line=1] q1\n", encoding="utf-8")
      agent = {"operations": [
        {"name": "Read", "input": {"file_path": str(cross_f)}, "text": "1\t" + cross_f.read_text(encoding="utf-8")},
        {"name": "Read", "input": {"file_path": str(s_doc)}, "text": "1\t[line=1] q1"},
        {"name": "Read", "input": {"file_path": str(doc_f)}, "text": "1\tline1 content"},
      ]}
      errs = retro.critic_read_errors(
        agent, {"unit": "verify-current", "input_reports": [str(cross_f)]},
        {"verdicts": [{"pattern_id": "P1", "verdict": "CONFIRMED",
                       "evidence": [{"session": "s1", "source_line": 1, "quote": "q1"}],
                       "current_evidence": [{"path": str(doc_f), "line": True}]}]},
        {}, {"sessions": [{"session": "s1", "document": str(s_doc)}]},
      )
      self.assertTrue(any("current-state evidence" in e for e in errs), errs)

  def test_redaction_multiline_backticks_and_nested_json_secrets(self):
    retro = self.load_retro_module()
    audit = retro.sanitizer()
    row = {
      "type": "assistant",
      "message": {"role": "assistant", "content": [
        {"type": "text", "text": "多行測試\n密碼：`mySuperSecretPass99`\nAuthorization: Bearer tok_live_abc1234567890xyz\n正常說明：SAFE_TEXT"},
        {"type": "tool_result", "tool_use_id": "t1", "content": json.dumps({
          "outer": json.dumps({"api_key": "sk-secret-nested-9876543210", "label": "SAFE_NESTED"})
        })},
      ]},
    }
    blocks, _ = retro.visible_blocks(row, audit)
    joined = "\n".join(text for _, text in blocks)
    for leak in ("mySuperSecretPass99", "tok_live_abc1234567890xyz", "sk-secret-nested-9876543210"):
      self.assertNotIn(leak, joined)
    for safe in ("SAFE_TEXT", "SAFE_NESTED"):
      self.assertIn(safe, joined)

  def test_w40_streaming_parallel_window_and_hardening(self):
    # W40 BF3 regressions: prior-human window page count with thinking-only in-window row (B1),
    # ISO week-date normalization (B4), unhashable entrypoint hardening (A1), 0600 snapshot mode (M3),
    # and parallel fork scan (>= 8 sessions) with duplicate stems and dual-window last-success.
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      projects = root / "projects"
      reports = root / "reports"
      (reports / "prev-run").mkdir(parents=True)
      (reports / "prev-run" / "completion.json").write_text(json.dumps({
        "schema_version": 1, "scope": "all", "status": "complete", "validation_pass": True,
        "run_id": "prev-run", "window_start": "2026-11-24T00:00:00Z", "cutoff": "2026-11-25T12:00:00Z",
      }), encoding="utf-8")

      # Session 1 (B1): 300k prior human + in-window thinking-only assistant row -> window_estimated_pages == 2
      p1 = projects / "proj-a"
      p1.mkdir(parents=True)
      (p1 / "s-b1.jsonl").write_text(
        json.dumps({"type": "user", "promptSource": "typed", "timestamp": "2026-11-25T00:00:00.000Z",
                    "message": {"content": "a" * 300000}}) + "\n" +
        json.dumps({"type": "assistant", "timestamp": "2026-11-26T12:00:00.000Z",
                    "message": {"id": "m1", "content": [{"type": "thinking", "thinking": "x"}]}}) + "\n",
        encoding="utf-8",
      )

      # Session 2 (B4 + A1): ISO week-date timestamp + unhashable entrypoint list
      (p1 / "s-b4-a1.jsonl").write_text(
        json.dumps({"type": "assistant", "entrypoint": ["x"], "timestamp": "2025-W01-1T00:00:00Z",
                    "message": {"content": "ok"}}) + "\n",
        encoding="utf-8",
      )

      # Sessions 3..10 (including duplicate stem across proj-a and proj-b to exercise parallel fork + dup-stem path)
      p2 = projects / "proj-b"
      p2.mkdir(parents=True)
      for idx in range(6):
        (p1 / f"s-par-{idx:02d}.jsonl").write_text(
          json.dumps({"type": "user", "promptSource": "typed", "timestamp": "2026-11-26T10:00:00.000Z",
                      "message": {"content": f"hello {idx}"}}) + "\n",
          encoding="utf-8",
        )
      (p1 / "dup-stem.jsonl").write_text(
        json.dumps({"type": "user", "promptSource": "typed", "timestamp": "2026-11-26T08:00:00.000Z",
                    "message": {"content": "short"}}) + "\n",
        encoding="utf-8",
      )
      (p2 / "dup-stem.jsonl").write_text(
        json.dumps({"type": "user", "promptSource": "typed", "timestamp": "2026-11-26T09:00:00.000Z",
                    "message": {"content": "z" * 260000}}) + "\n",
        encoding="utf-8",
      )

      inv_out = root / "inv"
      inv = subprocess.run(
        [sys.executable, "-I", "-B", str(SCRIPT), "inventory",
         "--projects-root", str(projects), "--reports-root", str(reports),
         "--out", str(inv_out), "--now", "2026-11-27T00:00:00Z"],
        text=True, capture_output=True, env=ccsi_env(root, root=projects),
      )
      self.assertEqual(inv.returncode, 0, inv.stdout + inv.stderr)
      data = json.loads((inv_out / "inventory.json").read_text(encoding="utf-8"))
      self.assertEqual(len(data["sessions"]), 10)
      by_name = {s["session"]: s for s in data["sessions"]}

      # B4 + A1 verified
      self.assertEqual(by_name["s-b4-a1"]["classification"], "unknown")
      self.assertEqual(by_name["s-b4-a1"]["activity"], ["2024-12-30T00:00:00Z"])

      # B1 verified: s-b1 (2 pages) + 6*1 + dup-stem (2 entries both using last eligible snapshot = 2*2=4) = 12 pages
      self.assertEqual(data["options"]["day"]["window_estimated_pages"], 12)
      self.assertEqual(data["options"]["last-success"]["window_estimated_pages"], 12)

      # M3 verified: all snapshots are 0600 and no .worker-*.pkl artifacts remain
      private_files = sorted(p.name for p in (inv_out / "private").iterdir())
      self.assertEqual(private_files, [f"s{i:02d}.jsonl" for i in range(1, 11)])
      for p in (inv_out / "private").iterdir():
        self.assertEqual(p.stat().st_mode & 0o777, 0o600, p)


class CcsiInventoryTest(unittest.TestCase):
  def test_inventory_explicit_root_accepts_ccsi_source_alias(self):
    with tempfile.TemporaryDirectory() as temp:
      home = Path(temp).resolve()
      root = home / 'projects'
      source = root / 'project' / 'session.jsonl'
      nested = root / 'project' / 'nested' / 'too-deep.jsonl'
      outside = home / 'outside' / 'project' / 'unrelated.jsonl'
      dump(source, user('request through an alias'))
      dump(nested, user('nested request'))
      dump(outside, user('outside request'))
      alias = home / 'projects-alias'
      alias.symlink_to(root, target_is_directory=True)
      for requested, listed_root in ((alias, root), (root, alias)):
        with self.subTest(requested=requested.name, listed=listed_root.name):
          paths = [listed_root / path.relative_to(root) for path in (source, nested)] + [outside]
          out = home / f'inv-{requested.name}'
          env = {**ccsi_env(home, paths=paths), 'HOME': str(home)}
          run = subprocess.run([sys.executable, '-I', '-B', str(SCRIPT), 'inventory',
                                '--projects-root', str(requested), '--reports-root', str(home / 'reports'),
                                '--out', str(out), '--now', NOW], env=env, capture_output=True, text=True)
          self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
          inv = json.loads((out / 'inventory.json').read_text())
          self.assertEqual(inv['options']['day']['sessions_count'], 1)
          self.assertEqual([(row['source'], row['classification']) for row in inv['sessions']],
                           [(str(source), 'human')])

  def test_ccsi_inventory_preserves_custom_window_and_report(self):
    for listing, recheck in ((0, 0), (3, 0), (0, 3), (7, 0), (0, 7)):
      with self.subTest(listing=listing, recheck=recheck), tempfile.TemporaryDirectory() as temp:
        home = Path(temp).resolve()
        archive = home / 'archive' / 'p' / 'old.jsonl'
        dump(archive, user('archived request', OLD))
        local = home / '.claude' / 'projects' / 'p' / 'today.jsonl'
        dump(local, user('today request', RECENT))
        out = home / 'inv'
        report = out / 'inventory.json'
        old_report = b'{"sessions":[{"session":"prior"}]}\n'
        if 7 in (listing, recheck):
          out.mkdir()
          report.write_bytes(old_report)
        env = {**ccsi_env(home, paths=[archive, local], listing=listing, recheck=recheck), 'HOME': str(home)}
        run = subprocess.run([sys.executable, '-I', '-B', str(SCRIPT), 'inventory', '--reports-root', str(home / 'reports'),
                              '--out', str(out), '--now', NOW], env=env, capture_output=True, text=True)
        if 3 in (listing, recheck):
          self.assertEqual((run.returncode, report.read_text()), (0, UNAVAILABLE))
        elif 7 in (listing, recheck):
          with self.subTest(property='protected report'):
            self.assertEqual(report.read_bytes(), old_report)
          with self.subTest(property='ordinary error'):
            self.assertEqual(run.returncode, 7, run.stdout + run.stderr)
        else:
          inventory = json.loads(report.read_bytes())
          self.assertEqual(inventory['options']['day']['sessions_count'], 1)
          plan = subprocess.run([sys.executable, '-I', '-B', str(SCRIPT), 'prepare', '--inventory', str(report),
                                 '--out', str(home / 'plan'), '--window', 'custom', '--start', OLD],
                                env=env, capture_output=True, text=True)
          self.assertEqual(plan.returncode, 0, plan.stdout + plan.stderr)
          data = json.loads((home / 'plan' / 'plan.json').read_bytes())
          self.assertIn('old', {row['session'] for row in data['sessions']})
        with self.subTest(property='query'):
          self.assertEqual(ccsi_calls(home), expected_calls()[:1 if listing else 2])


if __name__ == "__main__":
  unittest.main(verbosity=2)
