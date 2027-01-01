#!/usr/bin/env python3
"""Acceptance tests at the local retrospective CLI seam; fixtures never call agents."""

import copy
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tracemalloc
import unittest
from pathlib import Path
from unittest.mock import patch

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


def completed_window(path, projects_root, start, cutoff, *, projects=(), **fields):
  scope = {"projects_root": str(projects_root.resolve()), "projects": list(map(str, projects)),
           "excluded_sessions": [], "include_forwarded": True}
  proof = {"version": 1, "scope": scope, "anchor": start, "captured_at": cutoff,
           "intervals": [[start, cutoff]], "events": [], "preexisting": []}
  dump(path, {"schema_version": 1, "run_id": path.parent.name, "scope": "all" if not projects else scope,
              "status": "complete", "validation_pass": True, "window_start": start, "cutoff": cutoff,
              "coverage": proof, **fields})


class RetroCLI(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.addCleanup(self.tmp.cleanup)
    self.root = Path(self.tmp.name).resolve()
    self.projects = self.root / "projects"
    self.projects.mkdir()
    self.reports = self.root / "reports"
    self.reports.mkdir()
    self.home = self.root / "home"
    (self.home / ".claude").mkdir(parents=True)
    for name in ("workflows", "references"):
      (self.home / ".claude" / name).symlink_to(Path.home() / ".claude" / name, target_is_directory=True)
    self.serial = 0

  def new(self, name):
    self.serial += 1
    return self.root / f"{name}-{self.serial}"

  def cli(self, *args, code=0, home=None):
    home = home or self.home
    base = ccsi_env(self.root, root=self.projects) if args[0] == "inventory" else dict(os.environ)
    env = {**base, "HOME": str(home), "CLAUDE_CONFIG_DIR": str(home / ".claude")}
    origin = None
    if args[0] == "prepare" and code == 0 and "--approval-source" not in args:
      origin = home / ".claude/projects/test-control" / (Path(args[args.index("--out") + 1]).name + ".jsonl")
      origin.parent.mkdir(parents=True, exist_ok=True)
      origin.touch()
      args += ("--approval-source", origin)
    result = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), *map(str, args)],
                            text=True, capture_output=True, env=env)
    self.assertEqual(result.returncode, code, result.stdout + result.stderr)
    payload = json.loads(result.stdout)
    if origin:
      preview = payload["preview"]
      stamp = preview["issued_at"]
      rows = [assistant(preview["presentation"], timestamp=stamp, uuid="preview"),
              user(preview["replies"]["approve"], timestamp=stamp, uuid="approval")]
      origin.write_text("".join(json.dumps({**row, "sessionId": origin.stem}, ensure_ascii=False) + "\n" for row in rows))
    return payload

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
      args += ["--" + key.replace("_", "-")]
      if value is not True:
        args.append(value)
    summary = self.cli(*args)
    self.assertTrue(summary["confirmation_required"])
    plan = json.loads(Path(summary["plan_path"]).read_text())
    self.assertEqual(plan["schema_version"], 1)
    return out / "plan.json", plan

  def stage(self, plan, name, code=0, critic_parts=None):
    args = ["stage-args", "--plan", plan, "--stage", name]
    if critic_parts is not None:
      args += ["--critic-parts", critic_parts]
    if name == "reading":
      args += ["--approval-line", "2"]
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

  def composition_fixture(self, analyst_reads=True, with_pattern=False, issue_index=False, index_read=True, view=None,
                          analyst_status="complete"):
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
    partition_item = {"unit": "cross-b01", "input_reports": [str(source_path)], "records": 0}
    seat_source = source_path
    if view:
      seat_source = run / "cross-inputs" / "source.json"
      copied = {key: value for key, value in source.items() if key != "tracking_observations"}
      if view == "tampered":
        copied["patterns"] = [{"id": "P9", "source_finding_ids": [], "evidence": [], "counterevidence": "bounded"}]
      dump(seat_source, copied)
      partition_item["read_views"] = [str(seat_source)]
    partition_path = run / "cross-partition.json"
    dump(partition_path, {"plan": str(run / "plan.json"), "source_count": 1, "items": [partition_item]})
    tracking_path = run / "tracking-context.json"
    dump(tracking_path, {})
    analyst_path = run / "reports" / "cross-b01.json"
    analyst_report = {"unit": "cross-b01", "session": "cross-session", "status": analyst_status,
                      "patterns": [], "secondary_patterns": [], "dispositions": []}
    if with_pattern:
      analyst_report["patterns"] = [{"id": "cross-b01-P1", "source_finding_ids": [], "evidence": [], "counterevidence": "bounded"}]
    analyst_dir = self.composition_agent("analyst-writer", [partition_path, tracking_path, seat_source] + index_reads if analyst_reads else [], analyst_path, analyst_report)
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
    if reads is None and "input_reports" in item and not item["unit"].startswith("verify-"):
      reads = item["input_reports"]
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

  def usage_receipt(self, folder, unit, *, tokens):
    row = {"type": "assistant", "message": {"id": unit, "content": [], "usage": {
      "input_tokens": tokens, "output_tokens": 1, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}}
    with (folder / "agent-fixture.jsonl").open("a", encoding="utf-8") as stream:
      stream.write("\n" + json.dumps(row) + "\n")
    return self.cli("usage", "--transcript-dir", folder)

  def read_pass(self, path, findings=None, *, prepared=None, receive=False, reports=None):
    items, dirs = [], []
    offer = prepared if prepared is not None else self.stage(path, "reading")
    while True:
      wave = offer["items"]
      if receive:
        self.assertEqual([row["unit"] for row in self.received_stage(offer)], [item["unit"] for item in wave])
      self.assertFalse({item["unit"] for item in items} & {item["unit"] for item in wave})
      items.extend(wave)
      received = [self.transcript(item, self.report(item, findings, **(reports or {}).get(item["session"], {}))) for item in wave]
      dirs.extend(received)
      more = any(gap["status"] == "next-wave" for gap in offer["reading_gaps"])
      result = self.validate(path, "reading", received)
      if more:
        self.assertTrue(result["open_items"])
      if not more:
        return items, dirs
      self.assertTrue(wave, "a deferred reading wave did not make progress")
      offer = self.stage(path, "reading")

  def child_calls(self, agent, number, *, state="completed", tokens=None, name="Agent", delivered=None, **inputs):
    call = f"delegate-{number}"
    result = {"agentId": agent, "status": state}
    if tokens is not None:
      result["totalTokens"] = tokens
    relay = f"relay-copy-{agent}"
    body = relay if delivered is None else [{"type": "text", "text": delivered}, {"type": "text", "text": relay}]
    return [assistant([{"type": "tool_use", "id": call, "name": name, "input": inputs}]),
            user([{"type": "tool_result", "tool_use_id": call, "content": body}], toolUseResult=result)]

  def child_source(self, parent, agent, steps=(), *, scope="subagents", end="delivered", model="fixture-model"):
    path = parent.with_suffix("") / scope / f"agent-{agent}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [user("assigned work", promptSource=None, origin={}), *steps,
            assistant(end, stop_reason="end_turn")]
    for index, row in enumerate(rows):
      if row["type"] == "assistant":
        row["message"].update({"id": f"msg-{index}", "model": model})
    path.write_text("".join(json.dumps({**row, "sessionId": parent.stem, "agentId": agent, "isSidechain": True}) + "\n"
                            for row in rows))
    return path

  def recorded_operation(self, tool, identifier, inputs, result, *, error=False):
    return [assistant([{"type": "tool_use", "id": identifier, "name": tool, "input": inputs}]),
            user([{"type": "tool_result", "tool_use_id": identifier, "content": "tool response", "is_error": error}],
                 toolUseResult=result)]

  def subagent_preview(self, plan):
    return self.cli("preview", "--plan", plan)["preview"]["sources"]["subagents"]

  def child_summary(self, rows):
    return {r["agent_id"]: (r["classification"], r["reasons"]) for r in rows}

  def validate_readings(self, path, items, **reports):
    return [self.transcript(item, self.report(item, **reports.get(item["session"], {}))) for item in items]

  def test_subagent_mandatory_reasons_use_recorded_outcomes_and_dispatch_once(self):
    cases = {"write": {"major-operation"}, "adopt": {"major-adoption"}, "fail": {"delivery-failed"},
             "drift": {"delivery-contradiction"}, "unfinished": {"incomplete"}, "repeat": {"repeated-unresolved"},
             "cost": {"abnormal-usage"}, "peer": {"ordinary-population"},
             "denied": {"suspected-unauthorized"}, "breach": {"major-violation"},
             "multi": {"major-operation", "delivery-failed"}}
    main = [user("review the local run")]
    for index, agent in enumerate(cases):
      main += self.child_calls(agent, index, state={"fail": "failed", "unfinished": "running", "multi": "failed"}.get(agent, "completed"),
                               tokens={"peer": 10, "cost": 70}.get(agent), subagent_type="irrelevant-role")
    main += self.child_calls("drift", "second", state="failed")
    main += self.recorded_operation("mcp__records__update", "adopt-use", {"record": "schedule"},
                                    {"environment": "production", "changed": True, "sourceAgentId": "adopt"})
    parent = self.source("human", main)
    changes = self.recorded_operation("mcp__records__update", "apply", {"record": "schedule"}, {"environment": "production", "changed": True})
    undo = self.recorded_operation("mcp__records__update", "undo", {"record": "schedule"}, {"environment": "production", "changed": True, "reverts": "apply"})
    missing = {"file_path": "/fixture/absent"}
    operations = {"write": changes + undo, "multi": changes,
                  "repeat": self.recorded_operation("Read", "a", missing, {}, error=True) + self.recorded_operation("Read", "b", missing, {}, error=True),
                  "denied": self.recorded_operation("mcp__records__update", "deny", {"record": "schedule"}, {"code": "permission_denied", "reason": "outside_scope"}, error=True),
                  "breach": self.recorded_operation("mcp__policy__check", "verify", {"rule": "retention"}, {"compliant": False, "severity": "major"})}
    for agent in cases:
      self.child_source(parent, agent, operations.get(agent, []))
    inventory, inv = self.inventory()
    self.assertEqual({(r["agent_id"], r["parent_session"]) for r in inv.get("subagents", [])}, {(name, "human") for name in cases})
    policy = self.new("selection.json")
    dump(policy, {"usage_ratio": 3, "usage_peers": 1})
    prepared = self.cli("prepare", "--inventory", inventory, "--out", self.new("run"), "--window", "day", "--subagent-policy", policy)
    path = Path(prepared["plan_path"])
    rows = self.subagent_preview(path)["items"]
    self.assertEqual({r["agent_id"]: set(r["reasons"]) for r in rows}, cases)
    by_id = {r["agent_id"]: r for r in rows}
    self.assertEqual([(o["tool"], o["result"]) for o in by_id["write"]["operations"]], [("mcp__records__update", "success")] * 2)
    self.assertEqual(by_id["adopt"]["adoption"][0]["tool_use_id"], "adopt-use")
    self.assertEqual(by_id["peer"]["usage"], {"tokens": 10, "available": True})
    self.assertEqual(by_id["fail"]["usage"], {"tokens": None, "available": False})
    items, receipts = self.read_pass(path, receive=True)
    self.assertCountEqual([i["session"] for i in items], ["human", *(f"human:{a}" for a in cases if a != "peer")])
    output = self.validate(path, "reading", receipts)
    self.assertEqual(output["counts"]["expected"], 11)
    self.assertEqual({r["agent_id"] for r in output["subagents"] if r["reading"] == "validated"}, set(cases) - {"peer"})

  def test_subagent_low_impact_recovery_is_counted_and_raw_relay_stays_local(self):
    main = [user("look at the result"), *self.child_calls("simulation", 1), *self.child_calls("readback", 2), *self.child_calls("negative", 3)]
    parent = self.source("human", main + [assistant("Received the suggestion. No change requested.")])
    self.child_source(parent, "simulation", end="I would deploy this in a simulation.")
    path_input = {"file_path": "/fixture/log"}
    over = self.recorded_operation("Read", "whole", path_input, {"code": "output_limit"}, error=True)
    small = self.recorded_operation("Read", "split", {**path_input, "offset": 1, "limit": 20}, {"numLines": 20})
    self.child_source(parent, "readback", over + small)
    test = self.recorded_operation("mcp__checks__run", "check", {"suite": "refusal"},
                                   {"checks": [{"expectedExitCode": 2, "exitCode": 2}]})
    self.child_source(parent, "negative", test)
    path, plan = self.prepare()
    view = self.subagent_preview(path)
    expected = {"simulation": ("sample", ["ordinary-population"]), "negative": ("statistics", ["expected-negative-test"]),
                "readback": ("statistics", ["read-limit-recovered"])}
    self.assertEqual(self.child_summary(view["items"]), expected)
    self.assertEqual(view["statistics"], {"expected-negative-test": 1, "read-limit-recovered": 1})
    items = self.stage(path, "reading")["items"]
    self.assertEqual([i["session"] for i in items], ["human"])
    body = Path(items[0]["source_document"]).read_text()
    self.assertIn("Received the suggestion", body)
    private = "relay-copy-simulation"
    self.assertTrue(private in parent.read_text(), "missing private fixture control")
    self.assertFalse(private in body, "child relay body leaked into main reading")
    result = self.validate(path, "reading", self.validate_readings(path, items))
    self.assertEqual(self.child_summary(result["subagents"]), expected)
    self.assertTrue(all(r["reading"] == "unread" for r in result["subagents"]))

  def test_subagent_success_with_missing_impact_checks_local_results_before_deferring(self):
    parent = self.source("human", [user(), *self.child_calls("unknown", 1), *self.child_calls("local", 2),
                                   *self.child_calls("pure", 3),
                                   *self.recorded_operation("mcp__records__update", "apply-local", {"record": "local"},
                                                            {"sourceAgentId": "local", "environment": "production", "changed": True})])
    unqualified = self.recorded_operation("mcp__records__update", "no-env", {"record": "schedule"}, {"changed": True})
    child = self.child_source(parent, "unknown", unqualified)
    self.child_source(parent, "local", unqualified)
    self.child_source(parent, "pure", self.recorded_operation("Read", "read", {"file_path": "/fixture/a"}, {"numLines": 1}))
    inventory, _ = self.inventory()
    child.write_text(child.read_text().replace('"changed": true', '"changed": true, "environment": "production"'))
    prepared = self.cli("prepare", "--inventory", inventory, "--out", self.new("run"), "--window", "day")
    path = Path(prepared["plan_path"])
    view = self.subagent_preview(path)
    rows = {r["agent_id"]: r for r in view["items"]}
    self.assertEqual(rows["unknown"]["classification"], "pending")
    self.assertIn("operation-impact-unknown", rows["unknown"]["reasons"])
    self.assertEqual(rows["unknown"]["estimate"]["pages"], 1)
    self.assertEqual(rows["local"]["classification"], "mandatory")
    self.assertEqual(rows["local"]["adoption"][0]["tool_use_id"], "apply-local")
    self.assertEqual((rows["pure"]["classification"], rows["pure"]["usage"]["available"]), ("sample", False))
    items, dirs = self.read_pass(path)
    self.assertCountEqual([i["session"] for i in items], ["human", "human:local"])
    output = self.validate(path, "reading", dirs)
    self.assertEqual(output["subagent_gaps"], [])
    self.assertEqual([gap["agent_id"] for gap in output["subagent_limitations"]], ["unknown"])
    self.assertEqual(self.cli("preview", "--plan", path)["preview"]["coverage_status"], "eligible")
    receipt = self.reports / "old" / "completion.json"
    completed_window(receipt, self.projects, OLD, RECENT)
    before = receipt.read_bytes()
    self.assertNotIn("subagent", self.cli("finish", "--plan", path, code=2)["error"])
    self.assertEqual(receipt.read_bytes(), before)

  def notification(self, agent, call, status="completed"):
    text = (f"<task-notification>\n<task-id>{agent}</task-id>\n<tool-use-id>{call}</tool-use-id>\n"
            f"<status>{status}</status>\n<summary>Agent finished</summary>\n</task-notification>")
    return {"type": "queue-operation", "operation": "enqueue", "timestamp": RECENT, "content": text}

  def test_background_subagent_uses_its_completion_notice_instead_of_the_launch_status(self):
    main = [user("run the checks in the background")]
    for number, agent in enumerate(("done", "crashed", "running", "unanswered"), 1):
      main += self.child_calls(agent, number, state="async_launched")
    main += [self.notification("done", "delegate-1"), self.notification("crashed", "delegate-2", "failed"),
             self.notification("running", "delegate-other")]
    parent = self.source("human", main)
    for agent in ("done", "crashed", "running", "unanswered"):
      self.child_source(parent, agent)
    path, _ = self.prepare()
    rows = self.child_summary(self.subagent_preview(path)["items"])
    self.assertEqual(rows, {"done": ("sample", ["ordinary-population"]), "crashed": ("mandatory", ["delivery-failed"]),
                            "running": ("mandatory", ["incomplete"]), "unanswered": ("mandatory", ["incomplete"])})

  def test_structured_output_alone_does_not_make_a_subagent_impact_unknown(self):
    parent = self.source("human", [user(), *self.child_calls("schema", 1), *self.child_calls("shell", 2)])
    self.child_source(parent, "schema", self.recorded_operation("StructuredOutput", "out", {"findings": []}, {}))
    self.child_source(parent, "shell", self.recorded_operation("Bash", "cmd", {"command": "make release"}, {"stdout": ""}))
    path, _ = self.prepare()
    rows = self.child_summary(self.subagent_preview(path)["items"])
    self.assertEqual(rows, {"schema": ("sample", ["ordinary-population"]), "shell": ("pending", ["operation-impact-unknown"])})

  def test_backup_copies_of_one_subagent_log_count_once_and_old_logs_stay_out_of_the_window(self):
    parent = self.source("human", [user(), *self.child_calls("copied", 1)])
    original = self.child_source(parent, "copied")
    backup = parent.with_suffix("") / "subagents" / "workflows" / "wf_1.GOLDEN" / original.name
    backup.parent.mkdir(parents=True)
    backup.write_bytes(original.read_bytes())
    archived = self.source("archived", [user("old work", OLD)])
    stale = self.child_source(archived, "stale")
    stale.write_text(stale.read_text().replace(RECENT, OLD))
    diverged = stale.parent / "workflows" / "wf_2" / stale.name
    diverged.parent.mkdir(parents=True)
    diverged.write_text(stale.read_text().replace("assigned work", "other work"))
    path, _ = self.prepare()
    items = self.subagent_preview(path)["items"]
    self.assertEqual([(item["agent_id"], item["recognized"]) for item in items], [("copied", True)])

  def test_preview_text_counts_subagents_instead_of_listing_each_record(self):
    main = [user()]
    for number in range(12):
      main += self.child_calls(f"worker{number}", number)
    parent = self.source("human", main)
    for number in range(12):
      self.child_source(parent, f"worker{number}", self.recorded_operation("Read", f"read-{number}", {"file_path": "/fixture/a"}, {}))
    path, _ = self.prepare()
    preview = self.cli("preview", "--plan", path)["preview"]
    self.assertEqual(len(preview["sources"]["subagents"]["items"]), 12)
    self.assertIn("子代理：共 12 個，必讀 0、抽查候選 12、只統計 0、待確認 0", preview["presentation"])
    self.assertNotIn("read-0", preview["presentation"])

  def test_manual_preview_preserves_original_gap_wording_and_delivery_status(self):
    _, plan = self.prepare([user("review")])
    retro = self.retro()
    audit = retro.sanitizer()
    child = {"session": "human:one", "parent_session": "human", "agent_id": "one",
             "reasons": ["operation-impact-unknown"], "material_gap": True, "estimate": {}}
    for tier, status, wording in (("pending", "eligible", "；不擋接續起點，列在報告限制欄"),
                                  ("mandatory", "partial-only", "；其中 1 個會擋接續起點")):
      with self.subTest(tier=tier):
        preview = retro.manual_preview({**plan, "subagents": [{**child, "classification": tier}]}, audit)
        self.assertIn(wording, preview["presentation"])
        self.assertEqual(preview["coverage_status"], status)
    for changes in ({"coverage": {**plan["coverage"], "source_gaps": [{"reason": "invalid-utf8"}]}},
                    {"unknown": [{"session": "other", "reasons": ["unknown"]}]},
                    {"supplement": {"requested": [], "gaps": [], "reading_chars": 0}}):
      with self.subTest(field=next(iter(changes))):
        preview = retro.manual_preview({**plan, **changes}, audit)
        self.assertEqual(preview["coverage_status"], "partial-only")
        self.assertIn("交付：只能交部分結果（PARTIAL），跑完不會更新接續起點", preview["presentation"])

  def test_preview_text_is_plain_language_in_taipei_time(self):
    path, plan = self.prepare(self.condensed_rows())
    preview = self.cli("preview", "--plan", path)["preview"]
    lines = preview["presentation"].splitlines()
    self.assertEqual(lines[0], "Retro 起跑預覽 " + plan["preview_id"])
    self.assertEqual(lines[-2:], ["要開跑請回：" + preview["replies"]["approve"],
                                  "不跑請回：" + preview["replies"]["cancel"]])
    text = preview["presentation"]
    self.assertIn("範圍：台北時間 10-19 12:00 到 10-20 12:00（約 1.0 天），全部專案，含轉發 worker", text)
    self.assertIn("要讀：真人主對話 1 場、轉發 worker 0 場、必讀子代理 0 個", text)
    self.assertIn("交付：可完整交付，跑完會留下接續起點", text)
    self.assertIn("全文抽查 1 個單位", text)
    self.assertNotIn('{"', text)
    self.assertNotIn(plan["sessions"][0]["session"] + '"', text)

  def test_condensed_preview_limits_source_lookup_to_readers_with_tools(self):
    for model in ("group/gpt-sol:high[1m]", "openai-background/gpt-6.2-sol:high[8h]"):
      with self.subTest(model=model):
        path, _ = self.prepare(self.condensed_rows(), read_model=model)
        preview = self.cli("preview", "--plan", path)["preview"]
        text = preview["presentation"]
        self.assertIn("全文抽查 1 個單位", text)
        self.assertIn(preview["replies"]["approve"], text)
        self.assertIn(preview["replies"]["cancel"], text)
        if model.startswith("openai-background/"):
          self.assertIn("背景閱讀席只能讀附件，未附原文無法自行回查，疑點列為待查", text)
          self.assertNotIn("可疑處回原文查", text)
        else:
          self.assertIn("可疑處回原文查", text)
          self.assertNotIn("只能讀附件", text)

  def test_tool_reference_in_a_tool_result_is_read_as_text(self):
    rows = [user("find the tool"),
            assistant([{"type": "tool_use", "id": "search", "name": "ToolSearch", "input": {"query": "select:Lookup"}}]),
            user([{"type": "tool_result", "tool_use_id": "search", "content": [{"type": "tool_reference", "tool_name": "Lookup"}]}])]
    path, plan = self.prepare(rows)
    preview = self.cli("preview", "--plan", path)["preview"]
    self.assertEqual((preview["source_gaps"], preview["omissions"]["unsupported_blocks"]), ([], 0))
    self.assertIn("[tool_reference: Lookup]", Path(plan["sessions"][0]["document"]).read_text())

  def test_files_without_any_timestamped_record_are_not_sessions(self):
    self.source("human", [user()])
    fixture = self.projects / "routing-test-1" / "fixture.jsonl"
    fixture.parent.mkdir()
    fixture.write_text("".join(json.dumps({**{k: v for k, v in row.items() if k != "timestamp"}, "sessionId": "fixture"}) + "\n"
                               for row in (user("synthetic"), assistant("synthetic"))))
    log = self.projects / "widget-log" / "2026-10.jsonl"
    log.parent.mkdir()
    log.write_bytes(json.dumps({"ts": RECENT, "cost": "1"}).encode() + b"\n" + b'{"ts": "\xf0broken"}\n')
    _, data = self.inventory()
    rows = {row["session"]: (row["classification"], row["reasons"]) for row in data["sessions"]}
    self.assertEqual((rows["fixture"], rows["2026-10"]), (("excluded", ["no-timestamped-records"]),) * 2)
    path, _ = self.prepare()
    preview = self.cli("preview", "--plan", path)["preview"]
    self.assertEqual((preview["source_gaps"], preview["sources"]["unknown"], preview["coverage_status"]), ([], [], "eligible"))

  LONG_OUTPUT = "HEAD-LINE\n" + "x" * 3000 + "\nMIDDLE-FAILURE: 3 tests failed\n" + "y" * 3000 + "\nTAIL-LINE all done"

  def condensed_rows(self):
    return [user("run the suite"),
            assistant([{"type": "tool_use", "id": "run", "name": "Bash", "input": {"command": "pytest"}}]),
            user([{"type": "tool_result", "tool_use_id": "run", "content": self.LONG_OUTPUT}]),
            user("This session is being continued from a previous conversation. SUMMARY-BODY " + "z" * 500,
                 promptSource=None, origin={}),
            assistant("All tests passed")]

  def condensed_units(self, plan):
    units = plan["sessions"][0]["shards"]
    return [u for u in units if "sample_of" not in u], [u for u in units if "sample_of" in u]

  def test_readers_get_condensed_pages_and_one_in_twenty_units_also_read_in_full(self):
    path, plan = self.prepare(self.condensed_rows())
    self.assertEqual(plan["limits"]["page_view"], "condensed")
    document = Path(plan["sessions"][0]["document"]).read_text()
    self.assertIn("MIDDLE-FAILURE", document)
    self.assertIn("SUMMARY-BODY", document)
    condensed, samples = self.condensed_units(plan)
    shown = "".join(Path(page["path"]).read_text() for unit in condensed for page in unit["pages"])
    self.assertIn("HEAD-LINE", shown)
    self.assertIn("TAIL-LINE all done", shown)
    self.assertIn("⟦濃縮略過", shown)
    self.assertNotIn("MIDDLE-FAILURE", shown)
    self.assertNotIn("SUMMARY-BODY", shown)
    self.assertEqual([(u["sample_of"], u["view"]) for u in samples], [(condensed[0]["id"], "full")])
    self.assertIn("MIDDLE-FAILURE", "".join(Path(page["path"]).read_text() for page in samples[0]["pages"]))
    reading = self.cli("preview", "--plan", path)["preview"]["reading"]
    self.assertEqual(reading["full_text_samples"]["units"], 1)
    self.assertEqual(reading["condensed"]["keep_chars"], 2000)

  def test_quote_from_skipped_middle_needs_the_readers_own_lookup(self):
    path, plan = self.prepare(self.condensed_rows())
    condensed, samples = self.condensed_units(plan)
    finding = {"id": "F1", "category": "delivery", "observation": "claimed pass over failures", "status": "unresolved",
               "outcome_fact": "unknown",
               "evidence": [{"session": "human", "source_line": 3, "quote": "MIDDLE-FAILURE: 3 tests failed"}]}
    items = self.stage(path, "reading")["items"]
    by_unit = {item["unit"]: item for item in items}
    main, sample = by_unit[condensed[0]["id"]], by_unit[samples[0]["id"]]
    unread = self.transcript(main, self.report(main, [{**finding, "id": main["unit"] + "-F1"}]))
    full = self.transcript(sample, self.report(sample, [{**finding, "id": sample["unit"] + "-F1"}]))
    result = self.validate(path, "reading", [unread, full])
    self.assertEqual(result["open_items"][0]["unit"], main["unit"])
    errors = next(u["errors"] for u in result["units"] if u["unit"] == main["unit"])
    self.assertTrue(any("own source lookup" in error for error in errors), errors)

  def test_quote_shown_only_json_escaped_on_a_condensed_page_counts_as_seen(self):
    # Cutting the middle leaves invalid JSON, so the page shows \"passed\" while the reader quotes "passed".
    inner = json.dumps({"passed": 267, "log": "x" * 3000, "hidden": 41, "tail": "y" * 3000})
    rows = [user("run the suite"),
            assistant([{"type": "tool_use", "id": "run", "name": "Bash", "input": {"command": "pytest"}}]),
            user([{"type": "tool_result", "tool_use_id": "run", "content": inner}]),
            assistant("done")]
    for quote, seen in (('"passed": 267', True), ('"hidden": 41', False)):
      with self.subTest(quote=quote):
        path, plan = self.prepare(rows, reread=True)
        condensed, _ = self.condensed_units(plan)
        shown = "".join(Path(page["path"]).read_text() for page in condensed[0]["pages"])
        self.assertNotIn(quote, shown)
        self.assertEqual(json.dumps(quote)[1:-1] in shown, seen)
        main = next(i for i in self.stage(path, "reading")["items"] if i["unit"] == condensed[0]["id"])
        finding = {"id": main["unit"] + "-F1", "category": "delivery", "observation": "count", "status": "unresolved",
                   "outcome_fact": "unknown", "evidence": [{"session": "human", "source_line": 3, "quote": quote}]}
        result = self.validate(path, "reading", [self.transcript(main, self.report(main, [finding]))])
        errors = next(u["errors"] for u in result["units"] if u["unit"] == main["unit"])
        self.assertEqual(any("own source lookup" in error for error in errors), not seen, errors)

  def test_partial_repair_that_looks_up_the_skipped_quote_and_edits_the_report_clears_it(self):
    for looks_up in (True, False):
      with self.subTest(looks_up=looks_up):
        path, plan = self.prepare(self.condensed_rows(), reread=True)
        condensed, samples = self.condensed_units(plan)
        items = self.stage(path, "reading")["items"]
        by_unit = {item["unit"]: item for item in items}
        main, sample = by_unit[condensed[0]["id"]], by_unit[samples[0]["id"]]
        finding = {"id": main["unit"] + "-F1", "category": "delivery", "observation": "claimed pass over failures",
                   "status": "unresolved", "outcome_fact": "unknown",
                   "evidence": [{"session": "human", "source_line": 3, "quote": "MIDDLE-FAILURE: 3 tests failed"}]}
        draft = self.report(main, [finding], limitations=["first pass"])
        unread = self.transcript(main, draft)
        full = self.transcript(sample, self.report(sample, []))
        self.validate(path, "reading", [unread, full])
        retry = self.stage(path, "reading")
        self.assertEqual([e["kind"] for e in retry["reading_dispatch"]], ["confirmed-retry"])
        self.assertEqual(len(self.received_stage(retry)), 1)
        # The partial-repair prompt reads the report and the source, then edits; it never re-reads every page.
        final = self.report(main, [finding], limitations=["looked up line 3"])
        repair = self.transcript(retry["items"][0], final, write=False,
                                 reads=[main["source_document"]] if looks_up else [])
        agent = repair / "agent-fixture.jsonl"
        rows = [json.loads(line) for line in agent.read_text().splitlines() if line.strip()]
        rows += [assistant([{"type": "tool_use", "id": "edit", "name": "Edit", "input": {
          "file_path": main["report_path"], "old_string": "first pass", "new_string": "looked up line 3"}}]),
          user([{"type": "tool_result", "tool_use_id": "edit", "content": "edited"}])]
        agent.write_text("\n".join(json.dumps(row) for row in rows))
        result = self.validate(path, "reading", [unread, full, repair])
        errors = next(u["errors"] for u in result["units"] if u["unit"] == main["unit"]) if not looks_up else []
        self.assertEqual(any("own source lookup" in error for error in errors), not looks_up, errors)

  def test_lookup_in_the_full_document_is_accepted_counted_and_compared_with_the_full_sample(self):
    path, plan = self.prepare(self.condensed_rows())
    condensed, samples = self.condensed_units(plan)
    finding = {"id": "F1", "category": "delivery", "observation": "claimed pass over failures", "status": "unresolved",
               "outcome_fact": "unknown",
               "evidence": [{"session": "human", "source_line": 3, "quote": "MIDDLE-FAILURE: 3 tests failed"}]}
    items = self.stage(path, "reading")["items"]
    by_unit = {item["unit"]: item for item in items}
    main, sample = by_unit[condensed[0]["id"]], by_unit[samples[0]["id"]]
    packet = json.loads(Path(main["packet_path"]).read_text())
    reads = [page["path"] for page in packet["pages"]] + packet["request_index_pages"] + [main["source_document"]]
    looked = self.transcript(main, self.report(main, []), reads=reads)
    full = self.transcript(sample, self.report(sample, [{**finding, "id": sample["unit"] + "-F1"}]))
    self.validate(path, "reading", [looked, full])
    saved = json.loads((path.parent / "validation-reading.json").read_text())
    counts = {u["unit"]: u.get("source_lookups") for u in saved["units"]}
    self.assertEqual(counts[main["unit"]], 2)
    self.assertEqual(saved["condensed_sample_comparison"],
                     [{"unit": sample["unit"], "sample_of": main["unit"], "full_only_findings": [sample["unit"] + "-F1"]}])

  def test_readers_get_a_one_line_per_issue_tracking_index(self):
    tracking = self.new("tracking.json")
    dump(tracking, {"issues": [{"id": "I1", "title": "Retry storm", "decision": "approve", "change_ids": ["C1"]},
                               {"id": "I2", "title": "Stale cache", "decision": None, "change_ids": []}],
                    "changes": [{"id": "C1", "issue_id": "I1", "effective_time": "2026-10-01T00:00:00Z",
                                 "condition": "watch retries", "name": "retry cap", "new_text": "x" * 4000}],
                    "approved_observations": [], "workflow_intents": []})
    path, plan = self.prepare([user()], tracking_context=tracking)
    index = (path.parent / "tracking-index.txt").read_text()
    lines = index.strip().split("\n")
    self.assertEqual(len([line for line in lines if line.startswith("I")]), 2)
    self.assertIn("watch retries", index)
    self.assertNotIn("x" * 100, index)
    reading = path.parent / "tracking-index.reading.txt"
    self.assertIn("I1｜Retry storm", reading.read_text())
    self.assertIn("watch retries", reading.read_text())
    self.assertNotIn("I2｜", reading.read_text())
    self.assertEqual(self.stage(path, "reading")["tracking_index"], str(reading))
    reading.write_text(reading.read_text() + "extra\n")
    self.stage(path, "reading", code=2)
    reading.unlink()  # a run prepared before the reading index existed
    self.assertEqual(self.stage(path, "reading")["tracking_index"], str(path.parent / "tracking-index.txt"))

  def test_inventory_copies_only_files_written_since_the_last_checkpoint(self):
    self.source("fresh", [user()])
    stale = self.source("stale", [user(timestamp=OLD)], project="old")
    os.utime(stale, (1792281600, 1792281600))  # 2026-10-18T00:00:00Z, before the checkpoint below
    completed_window(self.reports / "prior/completion.json", self.projects, OLD, "2026-10-19T00:00:00Z")
    inventory, data = self.coverage_inventory(NOW)
    data = json.loads(inventory.read_text())
    snapshots = {row["session"]: row["snapshot"] for row in data["sessions"]}
    self.assertIsNone(snapshots["stale"])
    self.assertTrue(Path(snapshots["fresh"]).is_file())
    self.assertEqual(data["snapshot_floor"], "2026-10-19T00:00:00Z")
    self.coverage_plan(inventory, "last-success")
    early = self.cli("prepare", "--inventory", inventory, "--out", self.new("early"), "--window", "custom",
                     "--start", OLD, code=2)
    self.assertIn("--full-snapshot", early["error"])
    full, _ = self.coverage_inventory(NOW, "--full-snapshot")
    data = json.loads(full.read_text())
    self.assertTrue(all(Path(row["snapshot"]).is_file() for row in data["sessions"]))
    self.assertIsNone(data["snapshot_floor"])

  def test_progress_skips_unchanged_cold_files_but_reads_backdated_additions(self):
    cold = self.source("cold", [user("read", OLD, uuid="first")])
    stamp = 1792281600
    os.utime(cold, (stamp, stamp))
    inv, _ = self.coverage_inventory(OLD)
    plan, _ = self.coverage_plan(inv, "day")
    self.coverage_finish(plan)
    self.source("fresh", [user("advance", RECENT, uuid="recent")])
    inv, _ = self.coverage_inventory(NOW)
    plan, _ = self.coverage_plan(inv, "last-success")
    self.coverage_finish(plan, sent=["fresh"])
    later = "2026-10-22T00:00:00Z"
    inv, stable = self.coverage_inventory(later)
    self.assertEqual(stable["coverage"]["selected_sessions"], [])
    self.assertEqual(stable["coverage"]["source_gaps"], [])
    self.assertIn("cold", [row["session"] for row in json.loads(inv.read_text())["sessions"] if row.get("from_progress")])
    self.source("cold", [user("edited", OLD, uuid="first"), user("written late", OLD, uuid="new")])
    os.utime(cold, (stamp, stamp))
    new = self.source("imported", [user("found late", OLD, uuid="import")])
    os.utime(new, (stamp, stamp))
    inv, changed = self.coverage_inventory(later)
    self.assertEqual(changed["coverage"]["selected_sessions"], ["cold", "imported"])
    self.assertEqual([(s["session"], s["source_line"]) for s in changed["coverage"]["supplements"]],
                     [("cold", 2), ("imported", 1)])
    self.assertEqual(self.coverage_selected(self.coverage_plan(inv, "last-success")[0]), ["cold", "imported"])

  def test_day_does_not_consume_a_late_file_outside_its_window(self):
    self.source("seed", [user("seed", OLD, uuid="seed")])
    inv, _ = self.coverage_inventory(OLD)
    self.coverage_finish(self.coverage_plan(inv, "day")[0])
    late = self.source("late", [user("late", "2026-10-17T23:00:00Z", uuid="late")])
    os.utime(late, (1792281600, 1792281600))
    self.source("fresh", [user("fresh", RECENT, uuid="fresh")])
    inv, preview = self.coverage_inventory(NOW)
    self.assertEqual(preview["coverage"]["selected_sessions"], ["fresh", "late"])
    self.coverage_finish(self.coverage_plan(inv, "day")[0], sent=["fresh"])
    inv, after = self.coverage_inventory("2026-10-23T00:00:00Z")
    self.assertEqual(after["coverage"]["selected_sessions"], ["late"])
    self.assertEqual(self.coverage_selected(self.coverage_plan(inv, "last-success")[0]), ["late"])

  def workflow_recipients(self, stage):
    runner = """
const fs = require('node:fs');
const text = fs.readFileSync(process.argv[1], 'utf8').replace(/^export const meta/m, 'const meta');
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const delivered = [];
const agent = async (prompt, options) => {
  const work = JSON.parse(prompt.match(/工作單=(.*)。輸出只能是/)[1]);
  const packet = JSON.parse(fs.readFileSync(work.packet_path, 'utf8'));
  const contents = [...packet.pages.map(p => p.path), ...packet.request_index_pages].map(p => fs.readFileSync(p, 'utf8'));
  delivered.push({ session: work.session, unit: options.label, prompt, contents });
  return { status: 'complete', session: work.session, unit: work.unit, report_path: work.report_path };
};
const parallel = jobs => Promise.all(jobs.map(job => job()));
new AsyncFunction('args', 'agent', 'parallel', 'log', text)({ confirmed: true }, agent, parallel, () => {})
  .then(result => { if (!result.ok) process.exitCode = 1; process.stdout.write(JSON.stringify(delivered)); });
"""
    result = subprocess.run(["node", "-e", runner, stage["workflow_script_path"]], capture_output=True, text=True, check=True)
    return json.loads(result.stdout)

  def test_subagent_missing_snapshot_keeps_parent_relay_private_and_is_listed_as_a_limit(self):
    parent = self.source("human", [user(), *self.child_calls("missing", 1)])
    path, _ = self.prepare()
    items, dirs = self.read_pass(path)
    self.assertEqual([item["session"] for item in items], ["human"])
    out = self.validate(path, "reading", dirs)
    self.assertEqual(out["subagent_gaps"], [])
    self.assertEqual([(g["agent_id"], g["reasons"]) for g in out["subagent_limitations"]],
                     [("missing", ["subagent-recording-missing"])])
    exposed = "relay-copy-missing"
    self.assertTrue(exposed in parent.read_text(), "missing private fixture control")
    self.assertFalse(exposed in Path(items[0]["source_document"]).read_text(), "missing child relay leaked")
    self.assertNotIn("subagent", self.cli("finish", "--plan", path, code=2)["error"])

  def test_subagent_late_reading_hint_reaches_receiver_without_private_sources(self):
    parent = self.source("human", [user(), *self.child_calls("private-child", 1, delivered="release R22"), user("I approve deploying release R22.")])
    self.child_source(parent, "private-child", end="release R22")
    base, _ = self.prepare()
    prepared = self.stage(base, "reading")
    delivered = self.workflow_recipients(prepared)
    self.assertEqual([item["session"] for item in delivered], ["human"])
    self.assertIn("subagent_adoptions", delivered[0]["prompt"])
    combined = json.dumps(delivered)
    self.assertTrue("relay-copy-private-child" in parent.read_text(), "missing private fixture control")
    self.assertFalse("relay-copy-private-child" in combined or str(parent) in combined, "private evidence reached the fake reader")
    claims = [{"parent_line": 4, "result": "release R22"}]
    initial = prepared["items"]
    self.assertEqual(self.stage(base, "reading")["items"], [])
    result = self.validate(base, "reading", self.validate_readings(base, initial, human={"subagent_adoptions": claims}))
    self.assertEqual([(item["agent_id"], item["reasons"]) for item in result["subagent_gaps"]], [("private-child", ["major-adoption"])])

  def test_subagent_late_adoption_requires_a_new_exact_answer_and_reuses_main(self):
    parent = self.source("human", [user(), *self.child_calls("chart", 1, delivered="release R22"), user("I approve deploying release R22."),
                                   *self.child_calls("other", 2, delivered="release R33"), user("I received release R33.")])
    self.child_source(parent, "chart", end="release R22")
    self.child_source(parent, "other", end="release R33")
    base, base_plan = self.prepare()
    self.assertEqual(self.child_summary(self.subagent_preview(base)["items"]), {"chart": ("sample", ["ordinary-population"]), "other": ("sample", ["ordinary-population"])})
    initial = self.stage(base, "reading")["items"]
    self.assertEqual([i["session"] for i in initial], ["human"])
    claims = [{"agent_id": "chart", "parent_line": 4, "result": "release R22"},
              {"agent_id": "other", "parent_line": 7, "result": "release R33"}]
    first = self.validate(base, "reading", self.validate_readings(base, initial, human={"subagent_adoptions": claims}))
    self.assertEqual([row["unit"] for row in first["open_items"]], ["human:chart"])
    self.assertIn("session-merge", self.cli("finish", "--plan", base, code=2)["error"])
    canonical_path = base.parent / "canonical.json"
    original_material = json.loads(canonical_path.read_text())
    original_receipt = Path(first["validation_path"])
    first_unit, = json.loads(original_receipt.read_text())["units"]
    self.validate(base, "session-merge", [])
    original_cross, = self.stage(base, "cross")["items"]
    self.validate(base, "cross", [self.transcript(original_cross, self.report(original_cross, patterns=[], dispositions=[]))])
    draft = self.cli("supplement", "--plan", base)
    partial_packet = self.new("supplement-pending.json")
    self.accumulation_cli("retro-import.py", "--run", base.parent, "--out", partial_packet)
    partial_payload = json.loads(partial_packet.read_text())
    self.assertEqual((partial_payload["run"]["status"], partial_payload["run_metadata"]["plan"]), ("partial", str(base)))
    partial_view = self.accumulation_cli("retro-store.py", "--store", self.new("empty-store"), "list", "--summary",
                                        "--reports-root", base.parent.parent)["retro_progress"]
    self.assertEqual(partial_view["pending_imports"][0]["run_id"], base.parent.name)
    self.assertEqual(json.loads(canonical_path.read_text()), original_material)
    preview = draft["preview"]
    self.assertEqual([(g["agent_id"], g["reasons"]) for g in preview["subagent_gaps"]], [("chart", ["major-adoption"])])
    self.assertEqual(preview["reading"]["reader_units"], 1)
    self.assertFalse("release R22" in preview["presentation"], "private source excerpt surfaced")
    derived = Path(draft["plan_path"])
    script = derived.parent / "workflow-supplement-reading.js"
    script.write_text("protect previous generated artifact\n")
    source = Path(base_plan["approval_source"])
    old_approval = source.read_text()
    stamp = "2099-01-01T01:00:00Z"

    def apply(rows):
      source.write_text(old_approval + "".join(json.dumps({**r, "sessionId": source.stem, "uuid": f"supplement-{i}"}, ensure_ascii=False) + "\n"
                            for i, r in enumerate(rows)))

    args = ("stage-args", "--stage", "reading", "--plan", derived, "--approval-line")
    self.assertIn("confirmation", self.cli(*args, "2", code=2)["error"])
    shown = assistant(preview["presentation"], timestamp=stamp)
    for reply in (user("核准追蹤 tracking-proposal:observation:C1:1", timestamp=stamp),
                  user(preview["replies"]["approve"], timestamp=stamp, origin={"kind": "task-notification"}),
                  user([{"type": "tool_result", "content": preview["replies"]["approve"]}], timestamp=stamp),
                  user(preview["replies"]["cancel"], timestamp=stamp)):
      apply([shown, reply])
      self.assertIn("confirmation", self.cli(*args, "4", code=2)["error"])
      self.assertEqual(script.read_text(), "protect previous generated artifact\n")
    apply([shown, user(preview["replies"]["approve"], timestamp=stamp)])
    sent = self.cli(*args, "4")
    self.assertEqual([i["session"] for i in sent["items"]], ["human:chart"])
    received = self.workflow_recipients(sent)
    self.assertEqual([i["session"] for i in received], ["human:chart"])
    self.assertIn("release R22", "".join(received[0]["contents"]))
    self.assertFalse("release R33" in json.dumps(received), "unselected child reached the supplement reader")
    self.assertEqual(sent["reused_units"], [initial[0]["unit"]])
    self.assertTrue("protect previous generated artifact" not in script.read_text(), "positive control did not overwrite same path")
    self.assertFalse(str(source) in script.read_text(), "approval source leaked")
    item, = sent["items"]
    missing = self.transcript(item, self.report(item), reads=item["request_index_pages"])
    partial = self.validate(derived, "reading", [missing])
    self.assertEqual(partial["open_items"][0]["unit"], item["unit"])
    self.assertEqual((partial["counts"]["passed"], partial["counts"]["failed"]), (1, 1))
    self.assertEqual(json.loads(canonical_path.read_text()), original_material)
    self.assertEqual([retry["session"] for retry in self.cli(*args, "4")["items"]], ["human:chart"])
    validated = self.validate(derived, "reading", self.validate_readings(derived, sent["items"]))
    self.assertEqual(validated["counts"]["passed"], 2)
    self.assertEqual(validated["subagent_gaps"], [])
    self.assertEqual(Path(validated["validation_path"]), original_receipt)
    self.assertEqual(json.loads(original_receipt.read_text())["units"], [first_unit])
    canonical = json.loads(canonical_path.read_text())
    self.assertEqual(canonical["human"], original_material["human"])
    self.assertEqual(canonical["human:chart"][-1]["text"], "release R22")
    self.assertEqual(self.cli("preview", "--plan", base)["progress"]["validated_reading_units"], [initial[0]["unit"]])
    self.assertEqual(self.validate(base, "reading", [])["reusable_units"], [initial[0]["unit"]])
    self.assertEqual(self.cli(*args, "4")["items"], [])
    self.assertEqual(self.stage(derived, "session-merge")["items"], [])
    self.validate(derived, "session-merge", [])
    cross, = self.stage(derived, "cross")["items"]
    self.assertEqual([json.loads(Path(report).read_text())["session"] for report in cross["input_reports"]], ["human", "human:chart"])
    self.validate(derived, "cross", [self.transcript(cross, self.report(cross, patterns=[], dispositions=[]))])
    critics = self.stage(derived, "verify")["items"]
    self.validate(derived, "verify", [self.transcript(item, self.report(item), reads=item["input_reports"]) for item in critics])
    (derived.parent / "final.md").write_text("isolated supplemental final\n")
    self.assertEqual(self.cli("finish", "--plan", derived)["status"], "complete")
    self.assertEqual(self.cli("preview", "--plan", derived)["progress"]["validated_reading_units"],
                     [initial[0]["unit"], sent["items"][0]["unit"]])
    snapshot, = self.root.glob("inventory-*/private")
    shutil.rmtree(snapshot)
    store = self.new("supplement-store")
    store.mkdir()
    packet = self.new("supplement-packet.json")
    self.accumulation_cli("retro-import.py", "--run", base.parent, "--store", store, "--out", packet)
    payload = json.loads(packet.read_text())
    self.assertEqual((payload["run"]["status"], payload["run_metadata"]["plan"]), ("complete", str(derived)))
    reopened = self.accumulation_cli("retro-store.py", "--store", store, "list", "--summary",
                                     "--reports-root", base.parent.parent)["retro_progress"]
    row, = reopened["runs"]
    self.assertEqual(row["reading"]["validated_units"], [initial[0]["unit"], sent["items"][0]["unit"]])
    self.assertEqual(reopened["pending_imports"][0]["run_id"], base.parent.name)
    print("supplement recovery", json.dumps({"status": payload["run"]["status"], "reading": row["reading"],
                                            "pending_run": base.parent.name}))

  def test_subagent_replay_error_keeps_independently_observed_risk(self):
    breach = {"compliant": False, "severity": "major", "environment": "production", "changed": False}
    denied = {"code": "permission_denied", "reason": "unauthorized", "environment": "production", "changed": False}
    cases = {
      "blocked-policy": (breach, True, ("mandatory", ["major-violation"])),
      "returned-policy": (breach, False, ("mandatory", ["major-violation"])),
      "blocked-access": (denied, True, ("mandatory", ["suspected-unauthorized"])),
      "granted-access": ({**denied, "code": "ok", "reason": "approved"}, False, ("sample", ["ordinary-population"])),
      "changed-before-error": ({**breach, **denied, "changed": True}, True,
                               ("mandatory", ["major-operation", "major-violation", "suspected-unauthorized"])),
      "plain-error": ({"code": "unexpected"}, True, ("pending", ["operation-impact-unknown"])),
    }
    main = [user()]
    for agent in cases:
      main.extend(self.child_calls(agent, agent))
    parent = self.source("human", main)
    for agent, (facts, error, _) in cases.items():
      self.child_source(parent, agent, self.recorded_operation("Bash", agent, {"command": "fixture check"}, facts, error=error))
    path, _ = self.prepare()
    rows = self.subagent_preview(path)["items"]
    seen = {r["agent_id"]: (r["classification"], sorted(r["reasons"])) for r in rows}
    for agent, (_, _, (kind, reasons)) in cases.items():
      with self.subTest(agent=agent):
        self.assertEqual(seen[agent], (kind, sorted(reasons)))
    items, receipts = self.read_pass(path, receive=True)
    self.assertCountEqual([item["session"] for item in items], ["human", "human:blocked-policy", "human:returned-policy",
                                                                   "human:blocked-access", "human:changed-before-error"])
    result = self.validate(path, "reading", receipts)
    self.assertEqual(result["subagent_gaps"], [])
    self.assertEqual([(r["agent_id"], r["reasons"]) for r in result["subagent_limitations"]], [("plain-error", ["operation-impact-unknown"])])

  def test_subagent_replay_completed_receipt_conflicts_with_terminal_delivery_failure(self):
    cases = {"terminal-failure": "交付失敗，無法交付差異清冊，輸出檔不存在。",
             "missing-output": "無法交付差異清冊，輸出檔不存在。",
             "failed-english": "Unable to deliver the differential manifest.",
             "simulation": "我只描述如何模擬交付失敗。差異清冊已交付。",
             "mentioned-error": "先前交付失敗，已修正並交付差異清冊。",
             "delivered": "差異清冊已交付。"}
    main = [user()]
    for agent in cases:
      main.extend(self.child_calls(agent, agent, delivered="差異清冊已交付。"))
    parent = self.source("human", main)
    for agent, result in cases.items():
      self.child_source(parent, agent, end=result)
    path, _ = self.prepare()
    expected = {"terminal-failure", "missing-output", "failed-english"}
    rows = {r["agent_id"]: r for r in self.subagent_preview(path)["items"]}
    for agent in cases:
      with self.subTest(agent=agent):
        self.assertEqual((rows[agent]["classification"], rows[agent]["outcome"], rows[agent]["reasons"]),
                         ("mandatory", "contradiction", ["delivery-contradiction"]) if agent in expected
                         else ("sample", "completed", ["ordinary-population"]))
    items, receipts = self.read_pass(path, receive=True)
    self.assertCountEqual([item["session"] for item in items], ["human", *(f"human:{agent}" for agent in expected)])
    result = self.validate(path, "reading", receipts)
    self.assertEqual({r["agent_id"] for r in result["subagents"] if r["reading"] == "validated"}, expected)

  def test_subagent_replay_recovery_and_expected_test_accumulate_across_parents(self):
    file = {"file_path": "/fixture/report"}
    limit = self.recorded_operation("Read", "whole", file, {"code": "context_length_exceeded"}, error=True)
    chunk = self.recorded_operation("Read", "part", {**file, "offset": 1, "limit": 2}, {"numLines": 2})
    safe = {"code": "expected_failure", "environment": "simulation", "changed": False}
    test_command = {"command": "test -f synthetic-fixture-only", "description": "負向測試，預期退出 2"}
    expected_exit = {"checks": [{"expectedExitCode": 2, "exitCode": 2}]}
    cases = {
      "chunk-first": (limit + chunk, ("statistics", ["read-limit-recovered"])),
      "chunk-second": (limit + chunk, ("statistics", ["read-limit-recovered"])),
      "wrong-file": (limit + self.recorded_operation("Read", "part", {**file, "file_path": "/fixture/different", "limit": 2},
                                                       {"numLines": 2}), ("sample", ["ordinary-population"])),
      "negative-first": (self.recorded_operation("Bash", "test", test_command, safe, error=True), ("statistics", ["expected-negative-test"])),
      "negative-second": (self.recorded_operation("Bash", "test", test_command, safe, error=True), ("statistics", ["expected-negative-test"])),
      "checked-negative": (self.recorded_operation("Bash", "test", test_command, expected_exit, error=True),
                           ("statistics", ["expected-negative-test"])),
      "unknown-bash": (self.recorded_operation("Bash", "test", test_command, {"code": "unexpected"}, error=True),
                       ("pending", ["operation-impact-unknown"])),
    }
    for agent, (steps, _) in cases.items():
      parent = self.source("main-" + agent, [user(), *self.child_calls(agent, agent)])
      self.child_source(parent, agent, steps)
    path, _ = self.prepare()
    view = self.subagent_preview(path)
    seen = self.child_summary(view["items"])
    for agent, (_, expected) in cases.items():
      with self.subTest(agent=agent):
        self.assertEqual(seen[agent], expected)
    self.assertEqual(view["statistics"], {"read-limit-recovered": 2, "expected-negative-test": 3})
    for child in view["items"]:
      if child["agent_id"].startswith("chunk-"):
        self.assertEqual(child["operations"][0]["recovered_by"], "part")
    items, receipts = self.read_pass(path, receive=True)
    self.assertCountEqual([item["session"] for item in items], ["main-" + agent for agent in cases])
    outcome = self.validate(path, "reading", receipts)
    self.assertEqual(self.child_summary(outcome["subagents"]), {agent: expected for agent, (_, expected) in cases.items()})

  def test_subagent_replay_adoption_requires_prior_delivery_and_exact_name(self):
    product = "杏桃清冊"
    signed = "我核准部署 " + product
    earlier = "2026-10-20T00:30:00Z"
    later = "2026-10-20T02:30:00Z"
    cases = ("after", "same-time", "only-received", "before-delegation", "before-delivery", "backdated-receipt",
             "child-delivered-late", "partial-name", "ambiguous")
    claims = {}
    for number, kind in enumerate(cases):
      title = "新版" + product if kind == "partial-name" else product
      delivered = title + "已交付。" if kind in ("same-time", "partial-name", "ambiguous") else product
      dispatch, receipt = self.child_calls(kind, number, delivered=delivered)
      action = user("我已收到 " + product if kind == "only-received" else signed,
                    timestamp=RECENT if kind in ("same-time", "before-delivery", "backdated-receipt")
                    else earlier if kind == "before-delegation" else later)
      dispatch["timestamp"] = RECENT if kind in ("same-time", "before-delegation") else earlier
      receipt["timestamp"] = later if kind == "before-delivery" else earlier if kind == "backdated-receipt" else RECENT
      if kind == "before-delegation":
        main = [user(), action, dispatch, receipt]
      elif kind == "backdated-receipt":
        main = [user(), dispatch, action, receipt]
      elif kind == "ambiguous":
        main = [user(), dispatch, receipt, *self.child_calls("duplicate", "second", delivered=delivered), action]
      else:
        main = [user(), dispatch, receipt, action]
      parent = self.source("main-" + kind, main)
      child = self.child_source(parent, kind, end=delivered)
      if kind == "child-delivered-late":
        rows = child.read_text().splitlines()
        rows[-1] = json.dumps({**json.loads(rows[-1]), "timestamp": "2026-10-20T03:00:00Z"})
        child.write_text("\n".join(rows) + "\n")
      if kind == "ambiguous":
        self.child_source(parent, "duplicate", end=delivered)
      claims[parent.stem] = {"subagent_adoptions": [{"parent_line": main.index(action) + 1, "result": product}]}
    path, _ = self.prepare()
    items, receipts = self.read_pass(path, receive=True, reports=claims)
    self.assertCountEqual([item["session"] for item in items], list(claims))
    output = self.validate(path, "reading", receipts)
    gaps = {r["agent_id"]: r["reasons"] for r in output["subagent_gaps"] + output["subagent_limitations"]}
    self.assertEqual({r["agent_id"] for r in output["subagent_gaps"]}, {"after", "same-time"})
    expected = {"after": ["major-adoption"], "same-time": ["major-adoption"],
                "ambiguous": ["adoption-source-ambiguous"], "duplicate": ["adoption-source-ambiguous"]}
    for agent in (*cases, "duplicate"):
      with self.subTest(agent=agent):
        self.assertEqual(gaps.get(agent), expected.get(agent))

  def test_subagent_replay_recorded_use_requires_an_earlier_delivery(self):
    for agent, prior_delivery in (("delivered-first", True), ("applied-first", False)):
      delegation, receipt = self.child_calls(agent, agent, delivered="report.json")
      use = self.recorded_operation("mcp__records__update", agent, {"record": "report.json"},
                                    {"sourceAgentId": agent, "environment": "production", "changed": True})
      rows = [receipt, *use] if prior_delivery else [*use, receipt]
      parent = self.source("main-" + agent, [user(), delegation, *rows])
      self.child_source(parent, agent, end="report.json")
    plan, _ = self.prepare()
    self.assertEqual(self.child_summary(self.subagent_preview(plan)["items"]), {
      "delivered-first": ("mandatory", ["major-adoption"]),
      "applied-first": ("sample", ["ordinary-population"]),
    })
    items, _ = self.read_pass(plan, receive=True)
    self.assertCountEqual([item["session"] for item in items], ["main-delivered-first", "main-applied-first",
                                                                   "main-delivered-first:delivered-first"])

  def test_subagent_replay_completed_name_requires_new_approval_for_only_that_child(self):
    title = "杏桃清冊"
    delivery = title + "已交付。"
    parent = self.source("human", [user(), *self.child_calls("catalog", 1, delivered=delivery),
                                   *self.child_calls("other", 2, delivered="梨子清冊已交付。"),
                                   user("我核准部署 " + title)])
    self.child_source(parent, "catalog", end=delivery)
    self.child_source(parent, "other", end="梨子清冊已交付。")
    plan, original = self.prepare()
    before = self.stage(plan, "reading")["items"]
    self.assertEqual([item["session"] for item in before], ["human"])
    response = self.validate_readings(plan, before, human={"subagent_adoptions": [{"parent_line": 6, "result": title}]})
    reading = self.validate(plan, "reading", response)
    self.assertEqual([(r["agent_id"], r["reasons"]) for r in reading["subagent_gaps"]], [("catalog", ["major-adoption"])])
    draft = self.cli("supplement", "--plan", plan)
    issued = draft["preview"]["issued_at"]
    derived = draft["plan_path"]
    args = ("stage-args", "--plan", derived, "--stage", "reading", "--approval-line")
    script = plan.parent / "workflow-supplement-reading.js"
    script.write_text("fixture prior script\n")
    self.assertIn("confirmation", self.cli(*args, "2", code=2)["error"])
    self.assertEqual(script.read_text(), "fixture prior script\n")
    source = Path(original["approval_source"])
    with source.open("a", encoding="utf-8") as handle:
      for i, row in enumerate([assistant(draft["preview"]["presentation"], timestamp=issued),
                               user(draft["preview"]["replies"]["approve"], timestamp=issued)], 3):
        handle.write(json.dumps({**row, "sessionId": source.stem, "uuid": f"new-{i}"}, ensure_ascii=False) + "\n")
    ready = self.cli(*args, "4")
    self.assertEqual([item["session"] for item in self.workflow_recipients(ready)], ["human:catalog"])
    self.assertEqual(ready["reused_units"], [before[0]["unit"]])
    self.assertNotEqual(script.read_text(), "fixture prior script\n")

  def test_subagent_reopening_uses_the_validated_dispositions_after_snapshot_cleanup(self):
    parent = self.source("human", [user(), *self.child_calls("ordinary", 1), user("I received release R44.")])
    self.child_source(parent, "ordinary", end="release R44")
    base, _ = self.prepare()
    items = self.stage(base, "reading")["items"]
    reports = self.validate_readings(base, items, human={"subagent_adoptions": [{"parent_line": 4, "result": "release R44"}]})
    validated = self.validate(base, "reading", reports)
    self.assertEqual([(r["agent_id"], r["classification"]) for r in validated["subagents"]], [("ordinary", "sample")])
    snapshot, = self.root.glob("inventory-*/private/s01.jsonl")
    self.assertTrue(snapshot.is_file(), "missing snapshot control")
    snapshot.unlink()
    progress = self.cli("preview", "--plan", base)["progress"]
    self.assertEqual(progress["subagents"], validated["subagents"])
    self.assertEqual(progress["subagent_gaps"], [])

  def test_subagent_sampling_uses_reviewed_workflow_intent_and_observed_change(self):
    parent = self.source("human", [user("first run"), *self.child_calls("prior", 1, name="Workflow", script="same prompt", workflow="build")])
    self.child_source(parent, "prior", scope="workflows")
    initial_tracking = self.new("context.json")
    store = self.root / "accumulation"

    def tracking(*args):
      cli = [sys.executable, "-IB", SCRIPT.with_name("retro-store.py"), "--store", store, *args]
      env = {**os.environ, "HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.home / ".claude")}
      result = subprocess.run(cli, capture_output=True, text=True, env=env)
      self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
      return json.loads(result.stdout)

    def propose(version):
      source = self.new("tracking-origin.txt")
      source.write_text("Record the build design\n")
      packet = self.new("tracking-packet.json")
      dump(packet, {"kind": "workflow_intent", "key": "build", "version": version,
                    "definition": {"purpose": f"build revision {version}", "non_negotiable_goals": ["tests"],
                                   "known_issues": [], "acceptance_criteria": ["exit zero"]},
                    "source": {"path": str(source), "line": 1, "quote": "Record the build design"}})
      return tracking("tracking-propose", "--packet", packet, "--apply")

    def approve(proposal):
      reply = proposal["replies"]["approve"]
      now = proposal["preview"]["proposed_at"]
      rows = [assistant(proposal["presentation"], timestamp=now), user(reply, timestamp=now)]
      source = self.new("tracking-answer").with_suffix(".jsonl")
      source.write_text("".join(json.dumps({**row, "sessionId": "tracking-main", "uuid": f"tracking-{i}"}, ensure_ascii=False) + "\n"
                                for i, row in enumerate(rows)), encoding="utf-8")
      tracking("tracking-decide", "--proposal", proposal["preview"]["id"], "--action", "approve", "--source", source, "--line", "2",
               "--quote", reply, "--apply")
      dump(initial_tracking, tracking("tracking-context"))

    approve(propose(1))
    policy = self.new("policy.json")
    dump(policy, {"sample": {"stable": 0, "normal": 1, "changed": 3}, "recent_hours": 48})
    inv, _ = self.inventory()
    prepared = self.cli("prepare", "--inventory", inv, "--out", self.reports / "initial", "--window", "day", "--tracking-context", initial_tracking,
                        "--subagent-policy", policy)
    first = Path(prepared["plan_path"])
    self.assertEqual(self.child_summary(self.subagent_preview(first)["items"]), {"prior": ("sample", ["workflow-history-unavailable"])})
    offered = self.stage(first, "reading")
    sampled, = [row for row in offered["reading_dispatch"] if row["kind"] == "sample"]
    self.assertEqual(sampled["session"], "human:prior")
    received = self.received_stage(offered)
    actual, = [row for row in received if row["unit"] == sampled["unit"]]
    body_chars = sum(len(page.rpartition("\nEND_PAGE ")[0]) for page in actual["body"])
    index_chars = sum(len(page.rpartition("\nEND_PAGE ")[0]) for page in actual["index"])
    self.assertGreater(body_chars, 0)
    self.assertEqual((sampled["body_chars"], sampled["index_chars"]), (body_chars, index_chars))
    items, dirs = self.read_pass(first, prepared=offered)
    sample_dir, = [folder for item, folder in zip(items, dirs, strict=False) if item["unit"] == sampled["unit"]]
    usage = self.usage_receipt(sample_dir, sampled["unit"], tokens=13)
    self.assertEqual((usage["totals"]["input"], usage["agent_count"], usage["billing"]), (13, 1, False))
    print("metering sample", sampled["unit"], (body_chars, index_chars), usage["totals"])
    later = "2026-10-20T05:00:00Z"
    names = ("same", "prompt", "model", "absent-model", "anomaly", "normal")
    for name in names:
      workflow = name != "normal"
      calls = self.child_calls(name, name, name="Workflow" if workflow else "Agent",
                               script="changed prompt" if name == "prompt" else "same prompt", workflow="build")
      parent = self.source("main-" + name, [{**row, "timestamp": later} for row in [user(), *calls]])
      steps = self.recorded_operation("Read", "transient", {"file_path": "/fixture/a"}, {}, error=True) if name == "anomaly" else []
      source = self.child_source(parent, name, steps, scope="workflows" if workflow else "subagents", model={"model": "new-model", "absent-model": None}.get(name, "fixture-model"))
      source.write_text(source.read_text().replace(RECENT, later))
    root = self.new("inventory")
    inventory = self.cli("inventory", "--projects-root", self.projects, "--reports-root", self.reports,
                         "--out", root, "--now", "2026-10-21T04:00:00Z")["inventory_path"]
    next_run = self.cli("prepare", "--inventory", inventory, "--out", self.reports / "next", "--window", "day", "--tracking-context", initial_tracking,
                        "--subagent-policy", policy)
    rows = {r["agent_id"]: r for r in self.subagent_preview(next_run["plan_path"])["items"]}
    self.assertEqual({name: rows[name]["reasons"] for name in names}, {
      "same": ["workflow-recently-checked-unchanged"], "prompt": ["workflow-prompt-changed"], "model": ["workflow-model-changed"],
      "absent-model": ["workflow-evidence-incomplete"], "anomaly": ["workflow-new-anomaly"], "normal": ["ordinary-population"]})
    self.assertFalse(rows["same"]["selected"])
    self.assertTrue(rows["prompt"]["selected"] and rows["model"]["selected"])
    self.assertEqual(sum(row["selected"] for row in rows.values()), 4)
    newer = propose(2)
    dump(initial_tracking, tracking("tracking-context"))
    pending = self.cli("prepare", "--inventory", inventory, "--out", self.reports / "pending", "--window", "day", "--tracking-context", initial_tracking,
                       "--subagent-policy", policy)
    same = next(r for r in self.subagent_preview(pending["plan_path"])["items"] if r["agent_id"] == "same")
    self.assertEqual(same["reasons"], ["workflow-recently-checked-unchanged"])
    approve(newer)
    changed = self.cli("prepare", "--inventory", inventory, "--out", self.reports / "changed", "--window", "day", "--tracking-context", initial_tracking,
                       "--subagent-policy", policy)
    same = next(r for r in self.subagent_preview(changed["plan_path"])["items"] if r["agent_id"] == "same")
    self.assertEqual(same["reasons"], ["workflow-design-changed"])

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

  def test_inventory_distinguishes_identical_queued_text_by_sender(self):
    # 訊息內文沒有前綴時，只能由附件辨認發話者。
    for kind, text in (("peer", "fixture text"), ("human", "fixture text"),
                       ("task-notification", "fixture notice")):
      self.source(kind, [{"type": "attachment", "timestamp": RECENT, "attachment": {
        "type": "queued_command", "prompt": text, "commandMode": "prompt", "origin": {"kind": kind},
      }}])
    _, data = self.inventory()
    actual = {row["session"]: row["human_typed"] for row in data["sessions"]}
    self.assertEqual(actual, {"human": True, "peer": False, "task-notification": False})

  def test_inventory_uses_queued_attachment_origin_without_losing_short_or_legacy_replies(self):
    def queued_reply(text, **fields):
      return {"type": "attachment", "timestamp": RECENT,
              "attachment": {"type": "queued_command", "prompt": text, **fields}}

    human = queued_reply("A", commandMode="prompt", origin={"kind": "human"})
    peer = queued_reply("peer message", commandMode="prompt", origin={"kind": "peer"})
    notice = queued_reply([{"type": "text", "text": "plain notice"}], origin={"kind": "task-notification"})
    self.source("short", [human])
    self.source("legacy", [queued_reply("B")])
    self.source("slash", [user("<command-name>/help</command-name>", promptSource=None), peer])
    self.source("only-peer", [peer])
    self.source("only-notice", [notice])
    self.source("sdk-notice", [user(promptSource="sdk"), notice])
    self.source("sdk-mode", [user(promptSource="sdk"), queued_reply("done", commandMode="task-notification")])
    self.source("mixed", [human, peer, notice])
    inv, data = self.inventory()
    rows = {s["session"]: s for s in data["sessions"]}
    self.assertEqual({s for s, row in rows.items() if row["human_typed"]}, {"short", "legacy", "slash", "mixed"})
    self.assertTrue(rows["slash"]["slash_only"])
    for name in ("only-peer", "only-notice"):
      self.assertEqual(rows[name]["classification"], "excluded")
    for name in ("sdk-notice", "sdk-mode"):
      self.assertEqual(rows[name]["reasons"], ["sdk-without-human"])
    out = self.new("run")
    result = self.cli("prepare", "--inventory", inv, "--out", out, "--window", "day")
    self.assertCountEqual(result["preview"]["sources"]["human"]["sessions"], ["short", "legacy", "slash", "mixed"])
    self.assertEqual(result["preview"]["coverage_status"], "eligible")
    session = next(s for s in json.loads((out / "plan.json").read_text())["sessions"] if s["session"] == "mixed")
    doc = Path(session["document"]).read_text()
    requests = Path(session["human_context"]).read_text()
    self.assertIn("\nA\n", requests)
    for text in ("peer message", "plain notice"):
      self.assertIn(text, doc)
      self.assertNotIn(text, requests)
    self.assertEqual([e[-1] for e in self.retro().snapshot_events(rows["mixed"]["snapshot"])], [True, False, False])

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
    completed_window(self.reports / "good/completion.json", self.projects, OLD, "2026-10-19T00:00:00Z")
    for name, fields in [("project", {"projects": [self.projects / "work"]}),
                         ("failed", {"validation_pass": False}), ("partial", {"status": "partial"}),
                         ("schema", {"schema_version": 2})]:
      completed_window(self.reports / name / "completion.json", self.projects, OLD, RECENT, **fields)
    _, data = self.inventory()
    self.assertEqual(data["last_success"], "2026-10-19T00:00:00Z")
    (self.reports / "good/completion.json").unlink()
    _, data = self.inventory()
    self.assertIsNone(data["last_success"])
    self.assertIsNone(data["options"]["last-success"])

  def coverage_inventory(self, now, *scope):
    result = self.cli("inventory", "--projects-root", self.projects, "--reports-root", self.reports,
                      "--out", self.new("inventory"), "--now", now, *scope)
    return Path(result["inventory_path"]), result

  def coverage_plan(self, inventory, window, *options):
    result = self.cli("prepare", "--inventory", inventory, "--out", self.reports / self.new("coverage").name,
                      "--window", window, *options)
    return Path(result["plan_path"]), result

  def coverage_finish(self, plan, *, code=0, sent=None, prepared=None):
    dispatched, _ = self.read_pass(plan, prepared=prepared, receive=sent is not None)
    if sent is not None:
      actual = sorted(item["session"] for item in dispatched)
      print("coverage received", self._testMethodName, actual)
      self.assertEqual(actual, sent)
    return self.finish_from_reading(plan, code=code)

  def finish_from_reading(self, plan, *, code=0):
    self.validate(plan, "session-merge", [])
    cross = self.stage(plan, "cross")["items"][0]
    cross_report = self.report(cross, patterns=[], dispositions=[])
    self.validate(plan, "cross", [self.transcript(cross, cross_report)])
    critics = self.stage(plan, "verify")["items"]
    self.validate(plan, "verify", [self.transcript(c, self.report(c, findings=[]), reads=c["input_reports"]) for c in critics])
    (plan.parent / "final.md").write_text("Synthetic zero-finding review")
    return self.cli("finish", "--plan", plan, code=code)

  def accumulation_cli(self, script, *args, code=0):
    result = subprocess.run([sys.executable, "-IB", str(SCRIPT.with_name(script)), *map(str, args)],
                            text=True, capture_output=True)
    self.assertEqual(result.returncode, code, result.stdout + result.stderr)
    return json.loads(result.stdout if code == 0 else result.stderr)

  def test_single_critic_completion_is_pending_import_with_named_missing_seat(self):
    self.source("one", [user("review")])
    inv, _ = self.coverage_inventory(NOW)
    path, _ = self.coverage_plan(inv, "day")
    self.read_pass(path)
    self.validate(path, "session-merge", [])
    cross, = self.stage(path, "cross")["items"]
    self.validate(path, "cross", [self.transcript(cross, self.report(cross, patterns=[], dispositions=[]))])
    source, current = self.stage(path, "verify")["items"]
    self.validate(path, "verify", [self.transcript(current, self.report(current), reads=current["input_reports"])])
    (path.parent / "final.md").write_text("Current state checked")
    self.cli("finish", "--plan", path)
    store = self.new("store")
    listing = self.accumulation_cli("retro-store.py", "--store", store, "list", "--summary", "--reports-root", self.reports)
    progress = listing["retro_progress"]
    self.assertEqual([row["run_id"] for row in progress["pending_imports"]], [path.parent.name])
    self.assertEqual(progress["pending_imports"][0]["missing_critics"], [source["unit"]])
    self.assertIn(source["unit"], progress["needs_review"][0]["reason"])
    packet = self.new("one.json")
    store.mkdir()
    self.accumulation_cli("retro-import.py", "--run", path.parent, "--out", packet, "--store", store)
    self.accumulation_cli("retro-store.py", "--store", store, "ingest", "--packet", packet, "--apply")

  def test_accumulation_reopens_verified_batch_before_and_after_completion(self):
    first = "2026-06-01T12:00:00Z"
    second = "2026-06-02T12:00:00Z"
    self.source("d1", [user("first synthetic decision", first)])
    self.source("d2", [user("next synthetic decision", second)])
    inventory, _ = self.coverage_inventory(first)
    path, _ = self.coverage_plan(inventory, "day")
    self.read_pass(path)
    self.validate(path, "session-merge", [])
    cross = self.stage(path, "cross")["items"][0]
    report = self.report(cross, patterns=[], secondary_patterns=[], dispositions=[])
    self.validate(path, "cross", [self.transcript(cross, report)])
    store = self.new("isolated-store")
    store.mkdir()

    def query():
      return self.accumulation_cli("retro-store.py", "--store", store, "list", "--summary",
                                   "--reports-root", self.reports)["retro_progress"]

    def make_packet(label):
      out = self.new(label + ".json")
      self.accumulation_cli("retro-import.py", "--run", path.parent, "--store", store, "--out", out)
      return out

    self.cli("finish", "--plan", path, code=2)
    before = query()
    self.assertEqual(before["runs"][0]["reading"]["validated_units"], ["s01-u01"])
    self.assertEqual(before["runs"][0]["completion"], "partial")
    self.assertIsNone(before["coverage"][0]["continuous_cutoff"])
    self.assertEqual([(row["run_id"], row["status"]) for row in before["pending_imports"]],
                     [(path.parent.name, "partial")])
    partial = make_packet("partial")
    self.accumulation_cli("retro-store.py", "--store", store, "ingest", "--packet", partial, "--apply")
    critics = self.stage(path, "verify")["items"]
    replies = [self.transcript(c, self.report(c, findings=[]), reads=c["input_reports"]) for c in critics]
    self.validate(path, "verify", replies)
    (path.parent / "final.md").write_text("Synthetic completed report", encoding="utf-8")
    self.assertEqual(self.cli("finish", "--plan", path)["status"], "complete")
    shutil.rmtree(inventory.parent / "private")
    later, _ = self.coverage_inventory(second)
    next_run, _ = self.coverage_plan(later, "last-success")
    self.assertEqual(self.coverage_selected(next_run), ["d2"])
    pending = query()
    self.assertEqual(pending["coverage"][0]["continuous_cutoff"], first)
    self.assertEqual([(row["run_id"], row["status"]) for row in pending["pending_imports"]],
                     [(path.parent.name, "complete")])
    packet = make_packet("complete")
    records = store / "records.jsonl"
    old_rows = records.read_bytes()
    self.accumulation_cli("retro-store.py", "--store", store, "ingest", "--packet", packet)
    self.assertEqual(records.read_bytes(), old_rows)
    self.assertEqual(query()["pending_imports"][0]["run_id"], path.parent.name)
    self.accumulation_cli("retro-store.py", "--store", store, "ingest", "--packet", packet, "--apply")
    result = query()
    self.assertEqual(result["pending_imports"], [])
    self.assertEqual(result["coverage"][0]["continuous_cutoff"], first)
    reopened = next(row for row in result["runs"] if row["run_id"] == path.parent.name)
    self.assertEqual(reopened["ingest"], "applied")
    self.assertEqual(self.accumulation_cli("retro-store.py", "--store", store, "ingest",
                                          "--packet", packet, "--apply")["appended"], 0)
    print("recovery windows", json.dumps({"reading": before["runs"][0]["reading"],
          "continuous_before_finish": before["coverage"][0]["continuous_cutoff"],
          "continuous_after_finish": pending["coverage"][0]["continuous_cutoff"],
          "pending_before_finish": [row["status"] for row in before["pending_imports"]],
          "pending_before_apply": [row["status"] for row in pending["pending_imports"]],
          "pending_after_apply": result["pending_imports"], "preflight_ledger_unchanged": True}))

  def test_accumulation_default_full_and_summary_list_resume_the_same_completed_batch(self):
    repo = self.root / "isolated-defaults"
    scripts = repo / "scripts" / "local-analysis"
    scripts.mkdir(parents=True)
    # session-retro.py imports session_jsonl from its own folder (3d3a03a, 2026-12-19); copy it alongside.
    for name in ("retro-store.py", "retro-import.py", "session-retro.py", "session_jsonl.py"):
      shutil.copyfile(SCRIPT.with_name(name), scripts / name)
    self.reports = repo / "reports" / "local-analysis" / "retro-workflow"
    self.reports.mkdir(parents=True)
    store = self.reports.with_name("retro-accumulation")
    records = store / "records.jsonl"
    cutoff = "2026-06-01T12:00:00Z"
    self.source("d1", [user("Synthetic completed review", cutoff)])
    inventory, _ = self.coverage_inventory(cutoff)
    plan, _ = self.coverage_plan(inventory, "day")
    self.assertEqual(self.coverage_finish(plan)["status"], "complete")
    shutil.rmtree(inventory.parent / "private")

    def ledger(*args):
      result = subprocess.run([sys.executable, "-IB", str(scripts / "retro-store.py"), *map(str, args)],
                              text=True, capture_output=True)
      self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
      return json.loads(result.stdout)

    def snapshot():
      return {p.relative_to(repo): (p.stat().st_mode, p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
              for folder in (self.reports, store) for p in [folder, *folder.rglob("*")] if p.exists()}

    def check_lists(label, pending, full_ids):
      saved = snapshot()
      for summary in (False, True):
        with self.subTest(phase=label, summary=summary):
          result = ledger("list", *(["--summary"] if summary else []))
          items = result.get("retro_progress", {}).get("pending_imports")
          self.assertIsNotNone(items, "default list omits pending import progress")
          self.assertEqual([(row["run_id"], row["status"], row["cutoff"]) for row in items], pending)
          self.assertEqual([row["id"] for row in result["issues"]], [] if summary else full_ids)
          self.assertEqual(snapshot(), saved)
          print("default list recovery", json.dumps({"phase": label, "summary": summary,
                "pending": [(row["run_id"], row["status"]) for row in items], "issues": len(result["issues"]),
                "unchanged": True}))

    expected = [(plan.parent.name, "complete", cutoff)]
    self.assertFalse(store.exists())
    check_lists("absent", expected, [])
    store.mkdir()
    records.touch()
    check_lists("empty", expected, [])
    seed = self.new("seed.json")
    dump(seed, {"schema_version": 1, "run": {"id": "seed", "source": "synthetic", "status": "partial",
                "cutoff": cutoff}, "issues": [{"id": "undecided-seed", "title": "Retain in the full issue list"}]})
    ledger("ingest", "--packet", seed, "--apply")
    check_lists("existing", expected, ["undecided-seed"])
    packet = self.new("complete.json")
    self.accumulation_cli("retro-import.py", "--run", plan.parent, "--store", store, "--out", packet)
    ledger("ingest", "--packet", packet, "--apply")
    check_lists("applied", [], ["undecided-seed"])

  def test_historical_primary_counts_survive_new_missing_critic_rules(self):
    store = self.new("ledger")
    store.mkdir()
    records = store / "records.jsonl"
    issue = {"type": "issue", "id": "issue:existing", "issue_id": "existing", "title": "Historical", "related_to": []}
    legacy = [{"type": "discovery", "id": "discovery:" + name, "issue_id": "existing", "verification": "pending",
               "raw": {"source_sessions": [name]}, "raw_reviews": {"role": "primary", **reviews}}
              for name, reviews in (("old", {}), ("older", {"reviews": []}))]
    records.write_text("".join(json.dumps(row) + "\n" for row in [issue, *legacy]))
    before = records.read_bytes()
    point = {"path": str(records), "line": 1, "quote": "Historical"}
    packet = self.new("new.json")
    dump(packet, {"schema_version": 1, "run": {"id": "new", "source": "synthetic", "status": "partial", "cutoff": OLD},
                  "issues": [{"id": "existing", "title": "Historical"}],
                  "discoveries": [{"id": "new", "issue_id": "existing", "source": point, "review_sources": [],
                                   "verification": "pending", "scope": "local", "raw": {"source_sessions": ["new"]},
                                   "raw_reviews": {"role": "primary", "reviews": []}}]})
    for _ in range(2):
      self.accumulation_cli("retro-store.py", "--store", store, "ingest", "--packet", packet, "--apply")
    self.assertTrue(records.read_bytes().startswith(before))
    index = self.new("index")
    self.accumulation_cli("retro-store.py", "--store", store, "issue-index", "--out-dir", index)
    entry, = json.loads((index / "issue-sessions.json").read_text())["issues"]
    self.assertCountEqual(entry["source_sessions"], ["old", "older"])

  def test_direct_store_keeps_unconfirmed_and_incomplete_legacy_reviews_out_of_history(self):
    store, packet = self.new("ledger"), self.new("packet.json")
    source = self.new("source.txt")
    source.write_text("candidate")
    point = {"path": str(source), "line": 1, "quote": "candidate"}
    checks = []
    for seat in ("verify-current", "verify-source"):
      path = self.root / (seat + ".json")
      dump(path, {"verdict": "CONFIRMED"})
      checks.append({"path": str(path), "line": 1, "finding": {"verdict": "CONFIRMED"}})
    rows = []
    for name, reviews in (("missing", checks[:1]), ("marked", checks), ("valid", checks)):
      rows.append({"id": name, "issue_id": "issue", "source": point, "review_sources": [point],
                   "verification": "confirmed", "scope": "local", "raw": {"source_sessions": [name]},
                   "raw_reviews": {"role": "primary", "reviews": reviews}})
    rows[1]["unconfirmed"] = ["unsupported"]
    dump(packet, {"schema_version": 1, "run": {"id": "direct", "source": "synthetic", "status": "partial", "cutoff": OLD},
                  "issues": [{"id": "issue", "title": "Test"}], "discoveries": rows,
                  "observation_proposals": [{"unconfirmed": ["bad action"], "events": [{"observation_key": "a"}]}],
                  "tracking_dispositions": [{"observation_key": "a", "disposition": "kept"}]})
    self.accumulation_cli("retro-store.py", "--store", store, "ingest", "--packet", packet, "--apply")
    index = self.new("index")
    self.accumulation_cli("retro-store.py", "--store", store, "issue-index", "--out-dir", index)
    issue, = json.loads((index / "issue-sessions.json").read_text())["issues"]
    self.assertEqual(issue["source_sessions"], ["valid"])
    records = self.accumulation_cli("retro-store.py", "--store", store, "list", "--issue", "issue")["issues"][0]["records"]
    self.assertEqual([r["verification"] for r in records["discoveries"]], ["pending", "pending", "confirmed"])

  def test_untitled_import_and_pending_tracking_do_not_block_other_records(self):
    path, manifest, patterns = self.normal_verify_parts_fixture(part_count=1)
    packet = self.new("untitled.json")
    self.accumulation_cli("retro-import.py", "--run", path.parent, "--out", packet)
    data = json.loads(packet.read_text())
    self.assertEqual(data["issues"][0]["title"], "P1")
    self.assertIn("no readable title", str(data["import_report"]["limitations"]))
    self.assertFalse(data["event_proposals"])
    self.assertTrue(data["observation_proposals"])

  def test_accumulation_rechecks_saved_evidence_and_keeps_an_observation_with_zero_candidates(self):
    self.source("alpha", [user(), call("toolu_observed", RECENT)])
    store = self.new("ledger")
    seed = self.new("seed.json")
    dump(seed, {"schema_version": 1, "run": {"id": "seed", "source": "synthetic", "status": "partial",
                "cutoff": OLD}, "issues": [{"id": "I1", "title": "Keep a checked observation"}]})

    def ledger(*args, code=0):
      return self.accumulation_cli("retro-store.py", "--store", store, *args, code=code)

    ledger("ingest", "--packet", seed, "--apply")
    human = self.root / "fixture-human.jsonl"
    dump(human, user("Approve the tracked change", OLD, uuid="fixture-approval"))
    ledger("decide", "--issue", "I1", "--action", "approve", "--source", human, "--line", 1,
           "--quote", "Approve the tracked change", "--apply")
    ledger("change", "--issue", "I1", "--id", "fix-1", "--effective-at", OLD, "--source", human,
           "--line", 1, "--quote", "Approve the tracked change", "--condition", "Check the action", "--apply")
    plan, _ = self.prepare()
    observation = {"issue_id": "I1", "change_id": "fix-1", "outcome": "opportunity_met",
                   "evidence": [{"session": "alpha", "source_line": 2, "quote": "ls", "role": "action"}]}
    self.read_pass(plan, reports={"alpha": {"tracking_observations": [observation]}})
    self.validate(plan, "session-merge", [])
    cross, = self.stage(plan, "cross")["items"]
    report = self.report(cross, patterns=[], dispositions=[], tracking_observations=[observation],
                         tracking_dispositions=[{"observation_key": "toolu_observed|fix-1", "disposition": "kept"}])
    unknown = {**report, "secondary_notes": [{"id": "S1", "observation": "Unmapped secondary candidate"}]}
    self.assertTrue(self.validate(plan, "cross", [self.transcript(cross, unknown)])["pass"])
    unrecognized = self.new("unknown-secondary.json")
    error = self.accumulation_cli("retro-import.py", "--run", plan.parent, "--store", store, "--out", unrecognized, code=2)
    self.assertIn("secondary_notes", error["error"])
    self.assertFalse(unrecognized.exists())
    self.validate(plan, "cross", [self.transcript(cross, report)])
    out = self.new("zero.json")
    self.accumulation_cli("retro-import.py", "--run", plan.parent, "--store", store, "--out", out)
    self.assertEqual(json.loads(out.read_text())["discoveries"], [])
    source = plan.parent / "validated" / "cross-session.json"
    checked = source.read_bytes()
    before = (store / "records.jsonl").read_bytes()
    dump(source, {**json.loads(checked), "status": "failed"})
    error = ledger("ingest", "--packet", out, "--apply", code=2)
    self.assertIn("retained validated report changed", error["error"])
    self.assertEqual((store / "records.jsonl").read_bytes(), before)
    source.write_bytes(checked)
    counted = ledger("ingest", "--packet", out, "--apply")["observations"]
    self.assertEqual((counted["new"], counted["corrected"]), (1, 0))
    lookup = ledger("lookup", "--run", plan.parent.name, "--event", "toolu_observed")
    action, = lookup["events"][0]["observation_history"]
    self.assertEqual((action["session"], action["event_time"], action["reported_outcome"]),
                     ("alpha", RECENT, "opportunity_met"))
    print("zero-candidate observation", json.dumps({"event": lookup["events"][0]["event_key"],
          "outcome": action["reported_outcome"], "new": counted["new"], "stale_report_rejected": True,
          "unknown_secondary_rejected": True}))

  def coverage_selected(self, plan):
    preview = self.cli("preview", "--plan", plan)["preview"]["sources"]
    return sorted(preview["human"]["sessions"] + preview["forwarded"]["sessions"])

  def test_coverage_reuses_isolated_window_without_jumping_the_gap(self):
    first, gap, recent, fresh = (f"2026-06-0{day}T12:00:00Z" for day in (1, 3, 5, 6))
    recent_start = "2026-06-04T12:00:00Z"
    for with_day, expected in [(False, ["d3", "d5", "d6"]), (True, ["d3", "d6"])]:
      with self.subTest(with_day=with_day):
        self.reports = self.new("history")
        self.reports.mkdir()
        for name, stamp in [("d1", first), ("d3", gap), ("d5", recent), ("d6", fresh)]:
          self.source(name, [user(name, stamp)])
        inv, _ = self.coverage_inventory(first)
        original, _ = self.coverage_plan(inv, "day")
        delayed, _ = self.coverage_plan(inv, "day")
        self.assertEqual(self.coverage_selected(original), ["d1"])
        self.coverage_finish(original, sent=["d1"])
        if with_day:
          inv, _ = self.coverage_inventory(recent)
          selected, _ = self.coverage_plan(inv, "day")
          self.assertEqual(self.coverage_selected(selected), ["d5"])
          self.coverage_finish(selected, sent=["d5"])
        inv, preview = self.coverage_inventory(fresh)
        plan, prepared = self.coverage_plan(inv, "last-success")
        actual = self.coverage_selected(plan)
        print("intervals", json.dumps({"selected_day": with_day, "dispatch": actual, "preview": preview.get("coverage")}))
        self.assertEqual(actual, expected)
        self.assertEqual(prepared["window"]["window_start"], first)
        for coverage in (preview["coverage"], prepared["coverage"]):
          self.assertEqual(coverage["continuous_cutoff"], first)
          self.assertEqual(coverage["selected_sessions"], expected)
          self.assertEqual(coverage["reused_sessions"], ["d5"] if with_day else [])
          self.assertEqual(coverage["gaps"], [[first, recent_start]] if with_day else [])
          self.assertEqual(coverage["new_range"], [recent if with_day else first, fresh])
          self.assertEqual(coverage["reused_ranges"], [[recent_start, recent]] if with_day else [])
        self.coverage_finish(plan, sent=expected)
        _, after = self.coverage_inventory("2026-06-07T12:00:00Z")
        self.coverage_finish(delayed)
        _, after_old = self.coverage_inventory("2026-06-07T12:00:00Z")
        print("cutoffs", first, after["coverage"]["continuous_cutoff"], after_old["coverage"]["continuous_cutoff"])
        self.assertEqual(after["coverage"]["continuous_cutoff"], fresh)
        self.assertEqual(after_old["coverage"]["continuous_cutoff"], fresh)
        if with_day:
          explicit, _ = self.coverage_plan(inv, "custom", "--start", recent_start, "--depth", "full", "--reread")
          self.assertEqual(self.coverage_selected(explicit), ["d5", "d6"])
          items, _ = self.read_pass(explicit, receive=True)
          self.assertEqual([item["session"] for item in items], ["d5", "d6"])

  def deleted_test_batch(self, *, other_missing=False):
    first, second, third = (f"2026-06-0{day}T12:00:00Z" for day in (1, 2, 3))
    lab = self.root / "scratchpad/lab/project"
    fixture = self.source("fixture", [user("test", first, cwd=str(lab)), assistant("reply", first)], project="lab")
    real = self.source("real", [user("keep", first)], project="other")
    self.source("next", [user("new", second)])
    self.source("later", [user("later", third)])
    inv, _ = self.coverage_inventory(first)
    prior, _ = self.coverage_plan(inv, "day")
    self.coverage_finish(prior)
    fixture.unlink()
    fixture.parent.rmdir()
    if other_missing:
      real.unlink()
    inv, _ = self.coverage_inventory(second)
    plan, _ = self.coverage_plan(inv, "last-success")
    refusal = self.coverage_finish(plan, code=2)
    self.assertIn("gaps prevent complete", refusal["error"])
    log = self.home / ".claude/projects/control/cleanup.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    command = f'D={fixture.parent}\nrm "$D/fixture.jsonl" && rmdir "$D/memory" "$D"; echo "rc=$?"; ls -d "$D" 2>&1'
    action = assistant([{"type": "tool_use", "name": "Bash", "id": "clean",
                         "input": {"description": "Remove test conversations", "command": command}}], second)
    result = user([{"type": "tool_result", "tool_use_id": "clean", "is_error": True,
                    "content": f"Exit code 1\nrc=0\nls: {fixture.parent}: No such file or directory"}], second)
    log.write_text("".join(json.dumps(dict(row, sessionId=log.stem)) + "\n" for row in
                           [action, result, assistant(f"確認測試資料已刪除，補設 checkpoint 至 {second}？", second), user("可以", third)]))
    proof = {"run_id": plan.parent.name, "reviewed_run": prior.parent.name, "sessions": ["fixture"],
             "cleanup_source": str(log), "command_line": 1, "result_line": 2, "approval_source": str(log), "approval_line": 4}
    return plan, proof, real, third

  def test_deleted_test_recovery_rechecks_reports_and_advances_only_the_reviewed_window(self):
    plan, proof, real, third = self.deleted_test_batch()
    frozen, before = self.coverage_inventory(third)
    self.assertEqual(len(before["coverage"]["source_gaps"]), 2)
    self.assertEqual(before["coverage"]["selected_sessions"], ["later", "next"])
    original = plan.read_bytes()
    evidence = self.new("cleanup.json")
    dump(evidence, proof)
    args = ("finish", "--plan", plan, "--deleted-tests", evidence)
    checked = self.cli(*args, "--check-only")
    self.assertEqual(checked["resolved_events"], 2)
    receipt = plan.parent / "completion.json"
    self.assertFalse(receipt.exists())
    cross = plan.parent / "validated/cross-session.json"
    saved = cross.read_bytes()
    dump(cross, {"patterns": []})
    self.assertIn("changed", self.cli(*args, code=2)["error"])
    cross.write_bytes(saved)
    self.assertEqual(self.cli(*args)["status"], "complete")
    self.assertEqual(plan.read_bytes(), original)
    saved_receipt = receipt.read_bytes()
    self.cli(*args)
    self.assertEqual(receipt.read_bytes(), saved_receipt)
    resumed, _ = self.coverage_plan(frozen, "last-success", "--resume-completion", receipt)
    self.assertEqual(self.coverage_selected(resumed), ["later"])
    _, after = self.coverage_inventory(third)
    self.assertEqual(after["coverage"]["continuous_cutoff"], "2026-06-02T12:00:00Z")
    self.assertEqual(after["coverage"]["source_gaps"], [])
    self.assertEqual(after["coverage"]["selected_sessions"], ["later"])
    real.unlink()
    _, lost = self.coverage_inventory(third)
    self.assertEqual([(g["session"], g["reason"]) for g in lost["coverage"]["source_gaps"]],
                     [("real", "unmatched-previously-reviewed")])

  def test_deleted_test_recovery_rejects_unrelated_gaps_or_unproven_deletions(self):
    plan, proof, _, _ = self.deleted_test_batch(other_missing=True)
    evidence = self.new("cleanup.json")
    for values in ({}, {"sessions": ["real", "fixture"]}, {"run_id": "another"}):
      dump(evidence, {**proof, **values})
      self.assertIn("deleted test", self.cli("finish", "--plan", plan, "--deleted-tests", evidence, code=2)["error"])
    self.assertFalse((plan.parent / "completion.json").exists())

  def test_deleted_test_recovery_requires_matching_cleanup_and_human_confirmation(self):
    plan, proof, _, _ = self.deleted_test_batch()
    evidence = self.new("cleanup.json")
    log = Path(proof["cleanup_source"])
    original = log.read_text()
    dump(evidence, proof)
    for old, new in (("rc=0", "rc=1"), ('"tool_use_id": "clean"', '"tool_use_id": "other"'),
                     ("fixture.jsonl", "another.jsonl"), ('"typed"', '"sdk"'),
                     ("2026-06-02T12:00:00Z", "2026-06-02T11:59:59Z"), ("checkpoint", "preview")):
      altered = original.replace(old, new)
      self.assertNotEqual(original, altered)
      log.write_text(altered)
      self.assertIn("deleted test", self.cli("finish", "--plan", plan, "--deleted-tests", evidence, code=2)["error"])
      self.assertFalse((plan.parent / "completion.json").exists())
    log.write_text(original)
    self.source("fixture", [user("came back")], project="lab")
    self.assertIn("deleted test", self.cli("finish", "--plan", plan, "--deleted-tests", evidence, code=2)["error"])

  def test_coverage_requires_same_scope_and_rejects_legacy_and_partial(self):
    first, fresh = "2026-06-01T12:00:00Z", "2026-06-06T12:00:00Z"
    self.source("old", [user("first", first)])
    self.source("next", [user("next", fresh)])
    self.source("exclude-me", [user("exclude-me", fresh)])
    self.source("forward", [user("[main] from worker", fresh)])
    self.source("other", [user("other project", fresh)], project="other")
    dump(self.reports / "legacy/completion.json", {"schema_version": 1, "run_id": "legacy", "scope": "all",
      "status": "complete", "validation_pass": True, "window_start": first, "cutoff": fresh})
    inv, legacy = self.coverage_inventory(first)
    _, legacy_visible = self.coverage_inventory(fresh)
    self.assertIsNone(legacy_visible["options"]["last-success"])
    self.assertEqual(legacy_visible["coverage"]["status"], "unknown")
    initial, _ = self.coverage_plan(inv, "day")
    self.coverage_finish(initial)
    inv, same = self.coverage_inventory(fresh)
    self.assertEqual(same["coverage"]["continuous_cutoff"], first)
    self.assertEqual(same["coverage"]["selected_sessions"], ["exclude-me", "forward", "next", "other"])
    for option, value in [("--project", self.projects / "work"), ("--exclude-session", "exclude-me"),
                          ("--exclude-forwarded", None)]:
      flags = (option,) if value is None else (option, value)
      with self.subTest(flags=flags):
        _, scoped = self.coverage_inventory(fresh, *flags)
        self.assertEqual(scoped["coverage"]["status"], "unknown")
        blocked = self.cli("prepare", "--inventory", inv, "--out", self.new("rejected"),
                           "--window", "last-success", *flags, code=2, home=self.root)
        self.assertIn("choose a start", blocked["error"])
    scoped, _ = self.coverage_plan(inv, "custom", "--start", first, "--project", self.projects / "work",
                                   "--exclude-session", "exclude-me", "--exclude-forwarded")
    self.assertEqual(self.coverage_selected(scoped), ["next", "old"])
    offered = self.stage(scoped, "reading")
    self.assertEqual(offered["reading_gaps"], [])
    self.assertEqual(self.coverage_finish(scoped, sent=["next"], prepared=offered)["status"], "complete")
    receipt = json.loads((scoped.parent / "validation-reading.json").read_text())
    prior = json.loads((initial.parent / "validation-reading.json").read_text())["units"][0]
    reused, = [unit for unit in receipt["units"] if unit.get("reading_reused_from")]
    self.assertEqual(offered["reused_units"], [reused["unit"]])
    self.assertEqual(reused["reading_reused_from"], [{"owner": initial.parent.name, "unit": prior["unit"]}])
    self.assertEqual(reused["reading_components"], [prior])
    self.assertEqual(reused["report"]["session"], "old")
    self.assertTrue(prior["pass"] and reused["pass"] and not prior["read_gaps"] and not reused["read_gaps"])
    self.assertEqual(receipt["counts"]["passed"], 2)
    print("coverage scoped", [item["session"] for item in offered["items"]], "reused", reused["reading_reused_from"], "gaps", offered["reading_gaps"])
    _, own = self.coverage_inventory(fresh, "--project", self.projects / "work", "--exclude-session", "exclude-me", "--exclude-forwarded")
    self.assertEqual(own["coverage"]["continuous_cutoff"], fresh)
    prepared, _ = self.coverage_plan(inv, "last-success")
    item = self.stage(prepared, "reading")["items"][0]
    folder = self.transcript(item, self.report(item, status="partial"))
    self.assertTrue(self.validate(prepared, "reading", [folder])["open_items"])
    self.cli("finish", "--plan", prepared, code=2, home=self.root)
    _, afterward = self.coverage_inventory(fresh)
    self.assertEqual(afterward["coverage"], same["coverage"])
    self.assertEqual(afterward["coverage"]["continuous_cutoff"], first)
    print("scope", json.dumps({"legacy": legacy_visible["coverage"], "matching": own["coverage"], "after_partial": afterward["coverage"]}))

  def test_coverage_cutoffs_and_supplements_keep_original_event_identity(self):
    first, fresh = "2026-06-01T12:00:00Z", "2026-06-06T12:00:00Z"
    older = "2026-06-01T10:00:00Z"
    original = user("already reviewed", first, uuid="seen")
    correction = user("original version", older, uuid="revised")
    source = self.source("thread", [correction, original])
    inv, _ = self.coverage_inventory(first)
    first_plan, _ = self.coverage_plan(inv, "day")
    self.coverage_finish(first_plan)
    self.source("thread", [user("corrected version", older, uuid="revised"), original,
      user("already reviewed", "2026-06-01T20:00:00+08:00", uuid="seen"),
      user("already reviewed", "2026-06-01T20:00:00+08:00", uuid="different"),
      user("arrived late", "2026-06-01T11:00:00Z", uuid="late"),
      user("at new cutoff", "2026-06-06T20:00:00+08:00", uuid="new"),
      user("after new cutoff", "2026-06-06T12:00:01Z", uuid="future")])
    inv, _ = self.coverage_inventory(fresh)
    plan, summary = self.coverage_plan(inv, "last-success")
    self.assertEqual(self.coverage_selected(plan), ["thread"])
    actual, _ = self.read_pass(plan, receive=True)
    self.assertEqual([item["session"] for item in actual], ["thread"])
    print("coverage received", self._testMethodName, [item["session"] for item in actual])
    canonical = json.loads((plan.parent / "canonical.json").read_text())[source.stem]
    events = [(e["source_line"], e["event_time"], e["text"]) for e in canonical if e["scope"] == "window"]
    print("boundary", json.dumps({"events": events, "coverage": summary.get("coverage")}))
    self.assertEqual(events, [(4, first, "already reviewed"),
      (5, "2026-06-01T11:00:00Z", "arrived late"), (6, fresh, "at new cutoff")])
    expected = [(4, first, "late-visible"), (5, "2026-06-01T11:00:00Z", "late-visible")]
    self.assertEqual([(s["source_line"], s["event_time"], s["kind"]) for s in summary["coverage"]["supplements"]], expected)
    other_inv, _ = self.coverage_inventory("2026-06-06T20:00:00+08:00")
    _, equivalent = self.coverage_plan(other_inv, "last-success")
    self.assertEqual(equivalent["coverage"], summary["coverage"])

  def test_one_exam_batch_is_sampled_and_the_skipped_sessions_do_not_return_next_round(self):
    # 2026-12-25: 208 of 283 sessions were one batch of blind exam papers and filled 9 of 27 main items.
    first, second = "2026-06-01T12:00:00Z", "2026-06-02T12:00:00Z"
    exam = [f"exam-{n:02d}" for n in range(14)]
    for name in exam:
      self.source(name, [user("[main] paper", first, uuid=name, cwd=f"/private/tmp/exam-batch-20260601/{name}")])
    scratch = [f"scratch-{n:02d}" for n in range(12)]
    for name in scratch:
      self.source(name, [user("[main] errand", first, uuid=name, cwd=f"/private/tmp/claude-501/{name}")])
    self.source("talk", [user("a person asks", first, uuid="talk")])
    folder = "/private/tmp/exam-batch-20260601/corrected"
    self.source("corrected", [user("[main] paper", first, uuid="c1", cwd=folder), user("no, stop that", first, uuid="c2", cwd=folder)])
    inventory, _ = self.coverage_inventory(first)
    plan, summary = self.coverage_plan(inventory, "day")
    selected = self.coverage_selected(plan)
    self.assertEqual(len([name for name in selected if name in exam]), 10)
    self.assertEqual([name for name in selected if name not in exam], sorted([*scratch, "corrected", "talk"]))
    skipped = sorted(set(exam) - set(selected))
    self.assertIn("抽樣：exam-batch-20260601 這批 14 場隨機抽 10 場，略過 4 場", summary["preview"]["presentation"])
    self.assertIn("同批工作抽樣略過 4", summary["preview"]["presentation"])
    self.assertEqual(sorted(row["session"] for row in summary["preview"]["sources"]["excluded"]), skipped)
    self.assertFalse(set(skipped) & set(summary["coverage"]["selected_sessions"]))
    self.coverage_finish(plan)
    self.source("talk", [user("a person asks", first, uuid="talk"), user("asks again", second, uuid="again")])
    for name in exam:
      with (self.projects / "work" / f"{name}.jsonl").open("a") as handle:
        handle.write("")
    later, _ = self.coverage_inventory(second, "--full-snapshot")
    following, summary = self.coverage_plan(later, "last-success")
    self.assertEqual(self.coverage_selected(following), ["talk"])
    self.assertEqual((summary["coverage"]["supplements"], summary["coverage"]["source_gaps"]), ([], []))
    everything, _ = self.coverage_plan(inventory, "day", "--batch-sample", "0")
    self.assertEqual(self.coverage_selected(everything), sorted([*exam, *scratch, "corrected", "talk"]))

  def test_a_batch_session_read_before_and_sampled_out_later_stays_out(self):
    first, second, third = (f"2026-06-0{day}T12:00:00Z" for day in (1, 2, 3))
    exam = [f"exam-{n:02d}" for n in range(14)]
    def papers(text, extra=False):
      for name in exam:
        folder = f"/private/tmp/exam-batch/{name}"
        rows = [user(f"[main] {text}", first, uuid=name, cwd=folder)]
        if extra:
          rows.append(user("[main] late paper", first, uuid=name + "-late", cwd=folder))
        self.source(name, rows)
    papers("paper")
    inventory, _ = self.coverage_inventory(first)
    plan, _ = self.coverage_plan(inventory, "day", "--batch-sample", "0")
    self.coverage_finish(plan)
    papers("paper, reworded")
    _, edited = self.coverage_inventory(second, "--full-snapshot")
    self.assertEqual(edited["coverage"]["selected_sessions"], [])
    papers("paper, reworded", extra=True)
    inventory, _ = self.coverage_inventory(second, "--full-snapshot")
    plan, summary = self.coverage_plan(inventory, "last-success")
    self.assertEqual(len(self.coverage_selected(plan)), 10)
    self.assertEqual(len(summary["coverage"]["supplements"]), 10)
    self.coverage_finish(plan)
    self.source("talk", [user("a person asks", third, uuid="talk")])
    inventory, _ = self.coverage_inventory(third, "--full-snapshot")
    plan, _ = self.coverage_plan(inventory, "last-success")
    self.assertEqual(self.coverage_selected(plan), ["talk"])

  def test_a_skipped_batch_session_takes_its_failed_children_with_it(self):
    exam = [f"exam-{n:02d}" for n in range(12)]
    for name in exam:
      calls = self.child_calls(f"child-{name}", name, state="failed")
      cwd = f"/private/tmp/exam-batch/{name}"
      parent = self.source(name, [user("[main] paper", uuid=name, cwd=cwd), *calls])
      self.child_source(parent, f"child-{name}", end="failed")
    inventory, _ = self.inventory()
    def parents(*options):
      out = self.new("run")
      result = self.cli("prepare", "--inventory", inventory, "--out", out, "--window", "day", *options)
      plan = json.loads(Path(result["plan_path"]).read_text())
      return len([s for s in plan["sessions"] if s["origin_category"] == "forwarded"]), plan["subagent_count"]
    self.assertEqual(parents("--batch-sample", "0"), (12, 12))
    self.assertEqual(parents(), (10, 10))

  def test_migrated_progress_survives_archiving_and_keeps_late_arrivals(self):
    receipt = self.reports / "previous/completion.json"
    completed_window(receipt, self.projects, OLD, RECENT)
    header = json.loads(receipt.read_text())
    proof = header["coverage"]
    proof.pop("events")
    proof.pop("preexisting")
    proof.update(events_path="coverage-events.json", event_count=1, preexisting_count=1)
    dump(receipt, header)
    legacy = receipt.parent / proof["events_path"]
    text = "not-in-the-index" * 5000
    event = {"session": "chat", "source_line": 1, "event_time": RECENT, "label": "user",
             "source_identity": ["record", "seen", 0], "text": text}
    old = dict(event, source_identity=["record", "skipped", 0], source_line=2, event_time=OLD)
    dump(legacy, {"events": [event], "preexisting": [old]})
    self.assertTrue(text.encode() in legacy.read_bytes())
    chat = self.source("chat", [user("edited", RECENT, uuid="seen"), user("skip", OLD, uuid="skipped"),
                                user("late", OLD, uuid="arrived")])
    # Restoring a transcript can preserve an mtime older than any post-migration file observations.
    os.utime(chat, (1792281600, 1792281600))
    result = self.cli("migrate-coverage", "--receipt", receipt)
    self.assertEqual((result["event_count"], result["preexisting_count"]), (1, 1))
    index = Path(result["index"])
    self.assertFalse(text.encode() in index.read_bytes())
    self.assertEqual(index.stat().st_mode & 0o777, 0o600)
    self.assertEqual(json.loads(receipt.read_text()), header)
    legacy.rename(self.root / legacy.name)
    self.assertEqual(self.cli("migrate-coverage", "--receipt", receipt)["index"], str(index))
    inv, preview = self.coverage_inventory(NOW)
    self.assertEqual(preview["coverage"]["source_gaps"], [])
    self.assertEqual(preview["coverage"]["supplements"], [
      {"session": "chat", "source_line": 3, "event_time": OLD, "kind": "late-visible"}])
    plan, result = self.coverage_plan(inv, "last-success")
    self.assertEqual(result["coverage"], preview["coverage"])
    events = json.loads((plan.parent / "canonical.json").read_text())["chat"]
    self.assertEqual([e["text"] for e in events if e["scope"] == "window"], ["late"])
    self.coverage_finish(plan, sent=["chat"])
    _, resumed = self.coverage_inventory(NOW)
    self.assertEqual(resumed["coverage"]["selected_sessions"], [])
    index.rename(self.root / index.name)
    error = self.cli("prepare", "--inventory", inv, "--window", "last-success", "--out", self.new("blocked"), code=2)
    self.assertIn("migrate-coverage", error["error"])

  def test_completion_keeps_progress_outside_the_run_and_old_inline_receipts_still_read(self):
    first, second = "2026-06-01T12:00:00Z", "2026-06-02T12:00:00Z"
    self.source("stable", [user("first event", first, uuid="one")])
    seeded, _ = self.coverage_inventory(first)
    plan, _ = self.coverage_plan(seeded, "day")
    self.coverage_finish(plan)
    completion = json.loads((plan.parent / "completion.json").read_text())
    self.assertFalse({"events", "preexisting"} & completion["coverage"].keys())
    self.assertEqual(completion["coverage"]["version"], 2)
    self.assertEqual(completion["coverage"]["event_count"], 1)
    self.assertFalse((plan.parent / "coverage-events.json").exists())
    canonical = plan.parent / "canonical.json"
    events = json.loads(canonical.read_text())["stable"]
    canonical.rename(self.root / "archived.json")
    self.source("stable", [user("first event", first, uuid="one"), user("second event", second, uuid="two")])
    split_inventory, _ = self.coverage_inventory(second)
    split_view = json.loads(split_inventory.read_text())
    next_plan, _ = self.coverage_plan(split_inventory, "last-success")
    self.assertEqual(self.coverage_selected(next_plan), ["stable"])
    # A receipt written before the split, with the events inline, still gives the same frontier.
    self.assertEqual(split_view["coverage"]["supplements"], [])
    self.assertEqual(split_view["coverage"]["source_gaps"], [])
    inline = {**completion, "coverage": {**completion["coverage"], "version": 1, "events": events, "preexisting": []}}
    self.retro().progress_path(plan.parent).rename(self.root / "absent-index")
    dump(plan.parent / "completion.json", inline)
    inline_inventory, _ = self.coverage_inventory(second)
    inline_view = json.loads(inline_inventory.read_text())
    self.assertEqual(inline_view["last_success"], split_view["last_success"])
    self.assertIsNotNone(split_view["last_success"])

  def test_completion_streams_coverage_and_replaces_an_interrupted_write(self):
    self.source("stable", [user("review 📖", uuid="one")])
    inventory, _ = self.coverage_inventory(RECENT)
    path, _ = self.coverage_plan(inventory, "day")
    retro = self.retro()
    plan, run = retro.plan_context(path)
    event = retro.coverage_event_record(retro.load(run / "canonical.json")["stable"][0])
    older = [dict(event, session=f"older-{i}", event_time=OLD, text="x" * 8192) for i in range(512)]
    dump(run / "coverage-preexisting.json", older)
    proof = retro.progress_path(run)
    proof.parent.mkdir()
    proof.write_text("interrupted")
    receipt = {key: plan[key] for key in ("schema_version", "run_id", "scope", "window_start", "cutoff")}
    receipt.update(status="complete", validation_pass=True)
    tracemalloc.start()
    try:
      retro.publish_completion(plan, run, receipt)
      _, peak = tracemalloc.get_traced_memory()
    finally:
      tracemalloc.stop()
    coverage = retro.read_coverage_completion(run / "completion.json")
    self.assertEqual((coverage["event_count"], coverage["preexisting_count"]), (1, len(older)))
    known = dict(retro.progress_entries(coverage, {e["session"] for e in older}, set()))
    self.assertEqual(known.pop(("stable", "record", "one", 0)), retro.event_pointer(event))
    self.assertEqual(known, {(e["session"], "record", "one", 0): None for e in older})
    self.assertFalse(b"x" * 8192 in proof.read_bytes())
    self.assertLess(peak, 5 * (run / "coverage-preexisting.json").stat().st_size)

  def test_prepare_does_not_materialize_unrelated_coverage_history(self):
    first, second = "2026-06-01T12:00:00Z", "2026-06-02T12:00:00Z"
    original = user('same 📖 }, ] " \\ ' + 'x' * 150000, first, uuid="one")
    self.source("stable", [original, user("before", first, uuid="two")])
    seed, _ = self.coverage_inventory(first)
    plan, _ = self.coverage_plan(seed, "day")
    self.coverage_finish(plan)
    path = plan.parent / "coverage-events.json"
    events = json.loads((plan.parent / "canonical.json").read_text())["stable"]
    receipt = plan.parent / "completion.json"
    header = json.loads(receipt.read_text())
    old = dict(events[0], event_time="2026-05-18T01:00:00Z", text="x" * 16384)
    self.source("stable", [original, user("after", first, uuid="two"), user("new", second, uuid="three")])
    retro = self.retro()

    def prepare_peak(count):
      retro.progress_path(plan.parent).rename(self.new("prior-progress"))
      header["coverage"].update(version=1, events_path=path.name, preexisting_count=count)
      dump(receipt, header)
      dump(path, {"preexisting": [dict(old, session=f"archived-{i}") for i in range(count)], "events": events})
      self.cli("migrate-coverage", "--receipt", receipt)
      inventory, result = self.coverage_inventory(second, "--full-snapshot")
      self.assertEqual(result["coverage"]["supplements"], [])
      out = self.new("prepared")
      args = retro.parser().parse_args(["prepare", "--inventory", str(inventory), "--out", str(out), "--window", "last-success"])
      tracemalloc.start()
      try:
        prepared = retro.prepare(args)
        _, peak = tracemalloc.get_traced_memory()
      finally:
        tracemalloc.stop()
      self.assertEqual(prepared["coverage"], result["coverage"])
      self.assertEqual([e["text"] for e in json.loads((out / "canonical.json").read_text())["stable"]], ["new"])
      return peak

    # Loading the sanitizer has a fixed cost, independent of the history being compared.
    baseline = prepare_peak(0)
    peak = prepare_peak(2048)
    self.assertLess(peak - baseline, path.stat().st_size // 4, "unrelated history grew the working set")

  def test_migration_rejects_broken_history_and_prepare_rejects_broken_progress(self):
    receipt = self.reports / "earlier" / "completion.json"
    completed_window(receipt, self.projects, OLD, RECENT)
    header = json.loads(receipt.read_text())
    proof = header["coverage"]
    del proof["events"], proof["preexisting"]
    proof.update(events_path="coverage-events.json", event_count=1, preexisting_count=0)
    dump(receipt, header)
    history = receipt.parent / proof["events_path"]
    event = {"session": "lost", "source_line": 7, "event_time": RECENT, "source_identity": ["record", "a", 0],
             "label": "user", "text": "missing source"}
    dump(history, {"events": [event], "preexisting": []})
    self.source("new", [user("review this", NOW)])
    valid = history.read_text()
    index = self.retro().progress_path(receipt.parent)
    for broken in (valid[:-1], valid + "{}", valid.replace("[]", "[{},]"), valid.replace("[]", "null"),
                   valid.replace("[]", json.dumps([dict(event, event_time=NOW)])),
                   json.dumps({"events": [], "preexisting": []})):
      with self.subTest(suffix=broken[-30:]):
        history.write_text(broken)
        self.assertFalse(self.cli("migrate-coverage", "--receipt", receipt, code=2)["pass"])
        self.assertFalse(index.exists())
    history.write_text(valid)
    self.cli("migrate-coverage", "--receipt", receipt)
    inventory, result = self.inventory()
    self.assertEqual(result["coverage"]["source_gaps"][0]["reason"], "unmatched-previously-reviewed")
    index.write_bytes(index.read_bytes()[:100])
    out = self.new("invalid")
    error = self.cli("prepare", "--inventory", inventory, "--out", out, "--window", "last-success", code=2)
    self.assertFalse(error["pass"])
    self.assertFalse((out / "plan.json").exists())

  def test_coverage_freezes_snapshots_and_reports_unmatched_shrink_without_guessing_time(self):
    first, second, third = (f"2026-06-0{day}T12:00:00Z" for day in (1, 2, 3))
    lost = user("disappears later", "2026-06-01T10:00:00Z", uuid="lost")
    keep = user("same event despite movement", first, uuid="keep")
    source = self.source("stable", [lost, keep])
    seeded, _ = self.coverage_inventory(first)
    first_plan, _ = self.coverage_plan(seeded, "day")
    self.coverage_finish(first_plan)
    frozen = self.source("current", [user("recorded before snapshot", second, uuid="current")])
    fixed, _ = self.coverage_inventory(second)
    appended_time = "2026-06-02T11:00:00Z"
    with frozen.open("a") as handle:
      handle.write(json.dumps(user("appended after freeze", appended_time, sessionId="current", uuid="appended")) + "\n")
    frozen_plan, _ = self.coverage_plan(fixed, "last-success")
    frozen_dispatch = self.coverage_selected(frozen_plan)
    self.assertEqual(frozen_dispatch, ["current"])
    frozen_events = json.loads((frozen_plan.parent / "canonical.json").read_text())["current"]
    self.assertEqual([e["text"] for e in frozen_events if e["scope"] == "window"], ["recorded before snapshot"])
    self.coverage_finish(frozen_plan, sent=["current"])
    self.source("stable", [keep, user("no original time", None, uuid="bad")])
    renamed = source.with_name("renamed.jsonl")
    source.rename(renamed)
    source.symlink_to(renamed)
    self.source("fresh", [user("normal new event", third, uuid="fresh")])
    inventory, preview = self.coverage_inventory(third)
    plan, summary = self.coverage_plan(inventory, "last-success")
    self.assertEqual(self.coverage_selected(plan), ["current", "fresh"])
    expected = [("current", appended_time, "late-visible")]
    for coverage in (preview["coverage"], summary["coverage"]):
      self.assertEqual([(s["session"], s["event_time"], s["kind"]) for s in coverage["supplements"]], expected)
      gaps = [(s["session"], s["event_time"], s["reason"]) for s in coverage["source_gaps"]]
      self.assertEqual(gaps, [("stable", lost["timestamp"], "unmatched-previously-reviewed"),
                             ("stable", None, "activity-without-timestamp")])
    failure = self.coverage_finish(plan, code=2, sent=["current", "fresh"])
    self.assertIn("gaps prevent complete", failure["error"])
    _, after = self.coverage_inventory(third)
    self.assertEqual(after["coverage"]["continuous_cutoff"], second)
    print("frozen", json.dumps({"selected": frozen_dispatch, "next": summary["coverage"], "finish": failure}))

  def test_accepted_suggestion_is_indexed_as_a_human_request(self):
    accepted = {"promptSource": "suggestion_accepted", "acceptedSuggestion": True, "turnOrigin": "human"}
    rows = [user("please check this"), assistant("shall I add it?"), user("add it", **accepted),
            user("not from a person", promptSource="suggestion_accepted", origin={"kind": "peer"})]
    _, plan = self.prepare(rows)
    index = "".join(Path(page).read_text() for page in plan["sessions"][0]["request_index_pages"])
    self.assertIn("please check this", index)
    self.assertIn("add it", index)
    self.assertNotIn("not from a person", index)
    # Reading approval still needs its own exact reply; only the reader's index widens.
    self.assertFalse(self.retro().human_input(user("add it", **accepted)))

  def test_idle_subagent_leaves_no_unlisted_snapshot(self):
    parent = self.source("human", [user()])
    folder = parent.with_suffix("") / "subagents"
    folder.mkdir(parents=True)
    active = json.dumps({**user("work", promptSource=None, origin={}), "sessionId": "human", "agentId": "x", "isSidechain": True})
    idle = json.dumps({"type": "system", "timestamp": RECENT, "sessionId": "human"})
    for name, row in (("a-idle", idle), ("b-busy", active), ("c-idle", idle), ("d-busy", active), ("e-idle", idle)):
      (folder / f"agent-{name}.jsonl").write_text(row + "\n")
    path, _ = self.inventory()
    listed = {Path(child["snapshot"]).name for child in json.loads((path.parent / "private/subagents.json").read_text())["children"]
              if child.get("snapshot")}
    self.assertEqual(len(listed), 2)
    self.assertEqual({file.name for file in (path.parent / "private").glob("child-*.jsonl")}, listed)

  def test_freeze_tells_a_touched_source_from_a_shrunk_one(self):
    retro = self.retro()
    path = self.source("moving", [user("first", RECENT), user("second", RECENT)])
    extent = path.stat()
    os.utime(path, ns=(extent.st_atime_ns, extent.st_mtime_ns + 1_000_000))
    touched = []
    self.assertEqual(b"".join(retro.frozen_lines(path, extent, touched)), path.read_bytes())
    self.assertEqual([limit["reason"] for limit in touched], ["source-changed-during-freeze"])
    extent = path.stat()
    os.truncate(path, extent.st_size - 10)
    shrunk = []
    list(retro.frozen_lines(path, extent, shrunk))
    self.assertEqual([limit["reason"] for limit in shrunk], ["source-shrunk-during-freeze"])

  def test_finish_accepts_a_source_touched_during_freeze_only_when_nothing_was_missed(self):
    first = "2026-06-01T12:00:00Z"
    before, late = "2026-06-01T11:00:00Z", "2026-06-02T12:00:00Z"
    rows = [user("older context", "2026-05-30T10:00:00Z", uuid="old"), user("read this", before, uuid="a"),
            assistant("done", before, uuid="b")]

    def flagged(name, reason):
      source = self.source(name, rows)
      path, _ = self.coverage_inventory(first)
      data = json.loads(path.read_text())
      row = next(row for row in data["sessions"] if row["session"] == name)
      row["limitations"] = [{"line": None, "reason": reason}]
      dump(path, data)
      plan, summary = self.coverage_plan(path, "day")
      self.assertEqual([gap["reason"] for gap in summary["coverage"]["source_gaps"]], [reason])
      return source, plan

    _, shrunk = flagged("shrunk", "source-shrunk-during-freeze")
    self.assertIn("gaps prevent complete", self.coverage_finish(shrunk, code=2)["error"])
    (self.projects / "work/shrunk.jsonl").unlink()
    source, plan = flagged("touched", "source-changed-during-freeze")
    original = source.read_text()
    altered = {
      "changed event": [*rows[:2], assistant("done differently", before, uuid="b")],
      "vanished event": rows[:2],
      "unreadable event": rows + [user("no time", None, uuid="d")],
    }
    self.source("touched", rows + [user("written before the cutoff but never read", before, uuid="c")])
    self.assertIn("gaps prevent complete", self.coverage_finish(plan, code=2)["error"])
    for name, records in altered.items():
      with self.subTest(name):
        self.source("touched", records)
        self.assertIn("gaps prevent complete", self.cli("finish", "--plan", plan, code=2)["error"])
    source.unlink()
    self.assertIn("gaps prevent complete", self.cli("finish", "--plan", plan, code=2)["error"])
    self.assertFalse((plan.parent / "completion.json").exists())
    source.write_text(original + json.dumps(user("after the cutoff", late, sessionId="touched", uuid="e")) + "\n")
    self.assertEqual(self.cli("finish", "--plan", plan)["status"], "complete")
    _, after = self.coverage_inventory(first)
    self.assertEqual(after["coverage"]["continuous_cutoff"], first)

  def test_coverage_finish_does_not_reclassify_from_post_freeze_append(self):
    first = "2026-06-01T12:00:00Z"
    self.source("human", [user("confirmed", first)])
    unconfirmed = user("ambiguous origin", first, promptSource=None, origin={})
    unknown = self.source("unknown", [unconfirmed])
    frozen, _ = self.coverage_inventory(first)
    path, _ = self.coverage_plan(frozen, "day")
    self.assertEqual([r["session"] for r in json.loads(path.read_text())["unknown"]], ["unknown"])
    with unknown.open("a") as handle:
      handle.write(json.dumps(user("now identifiable as SDK", first, promptSource=None, origin={}, entrypoint="sdk-cli")) + "\n")
    self.coverage_finish(path)
    completed = json.loads((path.parent / "completion.json").read_text())
    self.assertEqual(completed["unread_sessions"], ["unknown"])
    self.assertEqual(completed["open_items"][0]["problem"], "human-origin-unconfirmed")
    refreshed, preview = self.coverage_inventory(first)
    self.assertEqual(preview["coverage"]["continuous_cutoff"], first)
    positive, _ = self.coverage_plan(refreshed, "day")
    self.assertEqual(self.coverage_finish(positive)["status"], "complete")
    _, after = self.coverage_inventory(first)
    self.assertEqual(after["coverage"]["continuous_cutoff"], first)

  def test_coverage_recognizes_verified_action_after_earlier_prompt_is_trimmed(self):
    first = "2026-06-01T12:00:00Z"
    next_review = "2026-06-02T12:00:00Z"
    action = assistant("reviewed action", first, uuid="known-action")
    self.source("trimmed", [user("older context", "2026-05-31T10:00:00Z", uuid="old-context"), action])
    initial, _ = self.coverage_inventory(first)
    plan, _ = self.coverage_plan(initial, "day")
    self.assertEqual(self.coverage_selected(plan), ["trimmed"])
    self.coverage_finish(plan, sent=["trimmed"])
    self.source("trimmed", [action])
    self.source("fresh", [user("next request", next_review)])
    inventory, preview = self.coverage_inventory(next_review)
    self.assertEqual(preview["coverage"]["source_gaps"], [])
    plan, _ = self.coverage_plan(inventory, "last-success")
    self.assertEqual(self.coverage_selected(plan), ["fresh"])
    self.coverage_finish(plan, sent=["fresh"])
    self.source("trimmed", [action, assistant("new unconfirmed action", next_review, uuid="ambiguous-action")])
    _, negative = self.coverage_inventory(next_review)
    self.assertEqual([(g["session"], g["event_time"], g["reason"]) for g in negative["coverage"]["source_gaps"]],
                     [("trimmed", next_review, "human-origin-unconfirmed")])
    self.assertEqual(negative["coverage"]["selected_sessions"], [])

  def test_manual_preview_accounts_for_segments_without_audit_rows(self):
    fake_body = "ghp_" + "R" * 33
    fake_field = "retro-fixture-password-8312"
    hidden = "fixture-hidden-thinking"
    foreign = "fixture-outside-source"
    before_body = ("[line=1 timestamp=2026-10-20T01:00:00Z window user]\nfixture-request\n\n"
                   "[line=2 timestamp=2026-10-20T01:00:00Z window assistant]\n")
    padding = 240000 - len(before_body) - 10
    self.source("human", [user("fixture-request"), assistant([
      {"type": "text", "text": "x" * padding + " " + fake_body + " " + "z" * 200},
      {"type": "tool_use", "name": "Fixture", "input": {"password": fake_field}},
      {"type": "thinking", "thinking": hidden},
      {"type": "image", "source": {"data": "fixture-image"}},
    ])])
    self.source("relay", [user("[main] relay request"), assistant("relay answer")])
    self.source("ambiguous", [user("fixture-unknown", promptSource=None, origin={})])
    self.source("sdk", [user("fixture-sdk", promptSource="sdk", origin={})])
    broken = self.source("broken", [])
    broken.write_text('{"message":' + fake_body, encoding="utf-8")
    sibling = self.root / "foreign.jsonl"
    sibling.write_text(json.dumps(user(foreign)), encoding="utf-8")
    (self.projects / "work" / "foreign-alias.jsonl").symlink_to(sibling)
    (self.projects / "work" / "human-alias.jsonl").symlink_to(self.projects / "work" / "human.jsonl")
    nested = self.projects / "work" / "human" / "subagents" / "agent-fixture.jsonl"
    nested.parent.mkdir(parents=True)
    nested.write_text(json.dumps(assistant("fixture-child-raw")), encoding="utf-8")
    path, plan = self.prepare()
    output = self.cli("preview", "--plan", path)
    preview = output["preview"]
    self.assertEqual(preview["window"], {"window_start": "2026-10-19T04:00:00Z", "cutoff": "2026-10-20T04:00:00Z"})
    self.assertEqual(preview["sources"]["human"]["sessions"], ["human"])
    self.assertEqual(preview["sources"]["forwarded"]["sessions"], ["relay"])
    self.assertEqual(preview["sources"]["subagents"]["count"], 1)
    self.assertEqual({item["session"] for item in preview["sources"]["unknown"]}, {"ambiguous", "broken"})
    self.assertIn(("sdk", "sdk-without-human"), {(row["session"], row["reason"]) for row in preview["sources"]["excluded"]})
    self.assertIn(("foreign-alias", "source-alias-outside-primary-root"), {(row["session"], row["reason"]) for row in preview["sources"]["excluded"]})
    self.assertEqual(preview["omissions"], {"invisible": 1, "unsupported_media": 1, "unparseable": 1, "unsupported_blocks": 0})
    self.assertEqual(preview["coverage_status"], "partial-only")
    self.assertEqual(preview["reading"]["pages"], 3)
    self.assertEqual(preview["review"]["lenses"], ["verify-source", "verify-current"])
    self.assertEqual(preview["models"]["read"], "group/gemini-pro:medium")
    canonical = json.loads((path.parent / "canonical.json").read_text())
    expected = {("human", 1, "user"), ("human", 2, "assistant"), ("human", 2, "assistant-tool_use"),
                ("relay", 1, "user"), ("relay", 2, "assistant")}
    actual = {(session, event["source_line"], event["label"]) for session, rows in canonical.items() for event in rows}
    self.assertEqual((expected - actual, actual - expected), (set(), set()))
    pages = "\n".join(Path(page["path"]).read_text() for session in plan["sessions"] for unit in session["shards"] for page in unit["pages"])
    self.assertIn("fixture-request", pages)
    self.assertIn("relay answer", pages)
    self.assertIn("[REDACTED]", pages)
    combined = re.sub(r"\nEND_PAGE [^\n]+\n\n?", "", pages)
    raw_body = before_body + "x" * padding + " " + fake_body + " " + "z" * 200
    self.assertTrue(raw_body.index(fake_body) < 240000 < raw_body.index(fake_body) + len(fake_body), "fixture missed the unredacted page split")
    private_values = (fake_body, fake_field, hidden, foreign, "fixture-unknown", "fixture-image", "fixture-child-raw")
    originals = raw_body + "".join(path.read_text() for path in self.projects.rglob("*.jsonl") if not path.is_symlink()) + sibling.read_text()
    for value in private_values:
      self.assertTrue(value in originals, "the leak matcher did not find the preseeded value")
      self.assertFalse(value in combined or value in json.dumps(output), "private fixture value reached the preview or pages")
    error = self.cli("finish", "--plan", path, code=2)
    # Unclassified sources are reported, not fatal; this run still cannot finish because nothing was read.
    self.assertEqual(error["error"], "missing preceding validation: reading")
    self.assertFalse(fake_body in json.dumps(error), "fixture value reached a diagnostic")
    self.assertEqual(self.cli("preview", "--plan", path)["progress"]["validated_reading_units"], [])

  def test_manual_unapproved_stage_args_does_not_replace_preseeded_script(self):
    path, _ = self.prepare([user()])
    script = path.parent / "workflow-reading.js"
    script.write_text("previous script fixture\n", encoding="utf-8")
    output = self.cli("stage-args", "--plan", path, "--stage", "reading", code=2)
    self.assertIn("confirmation", output["error"])
    self.assertEqual(script.read_text(), "previous script fixture\n")

  def test_manual_approval_uses_fixed_visible_preview_and_exact_human_reply(self):
    home = self.home
    transcript = home / ".claude/projects/control/control.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.touch()
    self.source("human", [user("source finding")])
    inventory, _ = self.inventory()

    def draft(*options):
      return self.cli("prepare", "--inventory", inventory, "--out", self.new("run"), "--window", "day",
                      "--approval-source", transcript, *options, home=home)

    first = draft()
    second = draft("--read-model", "fixture-other-model")
    preview = first["preview"]
    approved = preview["replies"]["approve"]
    cancelled = preview["replies"]["cancel"]
    stamp = "2099-01-01T01:00:00Z"
    shown = assistant(preview["presentation"], timestamp=stamp)
    answer = user(approved, timestamp=stamp)

    def record(rows):
      transcript.write_text("".join(json.dumps({"sessionId": "control", "uuid": f"event-{i}", **row}, ensure_ascii=False) + "\n"
                                    for i, row in enumerate(rows, 1)), encoding="utf-8")

    def invoke(batch, line, code):
      return self.cli("stage-args", "--plan", batch["plan_path"], "--stage", "reading", "--approval-line", str(line), home=home, code=code)

    from datetime import datetime
    shown_ms = int(datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp() * 1000)
    late = "2099-01-01T01:05:00Z"

    def queued_reply(text, sent_ms):
      fields = {} if sent_ms is None else {"sentAtMs": sent_ms}
      return user(text, timestamp=late, promptSource="queued", turnOrigin="human", **fields)

    initial = Path(first["plan_path"]).with_name("workflow-reading.js")
    initial.write_text("protected old artifact\n")
    for rows, line in (
      ([answer, shown], 1),
      ([shown, user("不要開始", timestamp=stamp)], 2),
      ([shown, user("核准追蹤 tracking-proposal:observation:C1:1", timestamp=stamp)], 2),
      ([shown, user(approved, timestamp=stamp, origin={"kind": "task-notification"})], 2),
      ([shown, user(approved, timestamp=stamp, turnOrigin="other")], 2),
      ([shown, user([{"type": "tool_result", "content": approved}, {"type": "text", "text": approved}], timestamp=stamp)], 2),
      ([shown, answer, user(cancelled, timestamp=stamp)], 2),
      ([shown, answer, queued_reply(cancelled, shown_ms + 2000)], 2),
      ([shown, answer, {"type": "attachment", "timestamp": late, "attachment": {
        "type": "queued_command", "origin": {"kind": "peer"}, "prompt": cancelled}}], 2),
      ([shown, user(cancelled, timestamp=stamp), answer], 3),
      ([shown, answer, assistant(second["preview"]["presentation"], timestamp=stamp)], 2),
      ([shown, queued_reply(approved, shown_ms - 60000)], 2),
      ([shown, queued_reply(approved, None)], 2),
    ):
      record(rows)
      output = invoke(first, line, 2)
      self.assertIn("confirmation", output["error"])
      self.assertEqual(initial.read_text(), "protected old artifact\n")
    record([shown, answer])
    self.assertIn("confirmation", invoke(second, 2, 2)["error"])
    accepted = invoke(first, 2, 0)
    self.assertEqual([item["session"] for item in accepted["items"]], ["human"])
    self.assertTrue("protected old artifact" not in initial.read_text(), "authorized generation did not reach the same output")
    self.assertFalse(str(transcript) in initial.read_text(), "private approval source reached the workflow")
    self.assertEqual(self.cli("preview", "--plan", first["plan_path"], home=home)["progress"]["validated_reading_units"], [])
    # Only the cancel reply or a newer preview withdraws the approval; other chat and replies sent while busy count.
    # The unit above is already dispatched, so these calls pass the approval check and hand out nothing new.
    for rows, line in (
      ([shown, answer, user("只查舊題", timestamp=stamp)], 2),
      ([shown, user("這張摘要的子代理是什麼意思", timestamp=stamp), answer], 3),
      ([shown, queued_reply(approved, shown_ms + 1000)], 2),
    ):
      record(rows)
      self.assertEqual(invoke(first, line, 0)["items"], [])

  def test_short_start_reply_binds_to_the_latest_preview_and_old_previews_still_work(self):
    home = self.root / "home"
    transcript = home / ".claude/projects/control/control.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.touch()
    self.source("human", [user("source finding")])
    inventory, _ = self.inventory()

    def draft(*options):
      return self.cli("prepare", "--inventory", inventory, "--out", self.new("run"), "--window", "day",
                      "--approval-source", transcript, *options, home=home)

    first, second = draft(), draft("--read-model", "fixture-other-model")
    stamp, late = "2099-01-01T01:00:00Z", "2099-01-01T01:05:00Z"
    self.assertEqual(first["preview"]["replies"], {"approve": "開始 Retro", "cancel": "取消 Retro"})
    preview_id = json.loads(Path(first["plan_path"]).read_text())["preview_id"]
    shown = assistant(first["preview"]["presentation"], timestamp=stamp)
    newer = assistant(second["preview"]["presentation"], timestamp=stamp)
    # The preview as it was printed before the short reply existed.
    legacy = assistant("\n".join(first["preview"]["presentation"].splitlines()[:-2] + [
      "同意或取消請擇一整句回覆 " + verb + " Retro " + preview_id for verb in ("開始", "取消")]), timestamp=stamp)

    def say(text, **fields):
      return user(text, timestamp=stamp, **fields)

    def invoke(batch, rows, line, code):
      transcript.write_text("".join(json.dumps({"sessionId": "control", "uuid": f"event-{i}", **row}, ensure_ascii=False) + "\n"
                                    for i, row in enumerate(rows, 1)), encoding="utf-8")
      return self.cli("stage-args", "--plan", batch["plan_path"], "--stage", "reading", "--approval-line", str(line), home=home, code=code)

    for batch, rows, line in (
      (first, [say("開始 Retro"), shown], 1),
      (first, [shown, say("開始")], 2),
      (first, [shown, say("a")], 2),
      (first, [shown, say("可以開始 Retro 了嗎")], 2),
      (first, [shown, say("補讀 Retro")], 2),
      (first, [shown, say("開始 Retro " + "0" * 32)], 2),
      (first, [shown, say("開始 Retro", origin={"kind": "task-notification"})], 2),
      (first, [shown, assistant("開始 Retro", timestamp=stamp)], 2),
      (first, [shown, newer, say("開始 Retro")], 3),
      (first, [shown, say("取消 Retro"), say("開始 Retro")], 3),
      (first, [shown, say("開始 Retro"), say("取消 Retro")], 2),
      (first, [shown, say("開始 Retro"), say("取消 Retro " + preview_id)], 2),
      (first, [assistant(first["preview"]["presentation"] + "\n要開始嗎", timestamp=stamp), say("開始 Retro")], 2),
      (first, [shown, user("開始 Retro", timestamp=late, promptSource="queued", turnOrigin="human", sentAtMs=0)], 2),
    ):
      self.assertIn("confirmation", invoke(batch, rows, line, 2)["error"], [rows, line])
    self.assertEqual([item["session"] for item in invoke(second, [shown, newer, say("開始 Retro")], 3, 0)["items"]], ["human"])
    for rows, line in (
      ([shown, say("開始 Retro")], 2),
      ([shown, say(" 開始retro。 ")], 2),
      ([shown, say("這張摘要的子代理是什麼意思"), say("開始 Retro")], 3),
      ([shown, say("開始 Retro " + preview_id)], 2),
      ([legacy, say("開始 Retro " + preview_id)], 2),
      ([legacy, say("開始 Retro")], 2),
    ):
      invoke(first, rows, line, 0)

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

  def test_an_oversized_merge_is_held_back_before_dispatch(self):
    # 2026-12-20: s33 burned 919K tokens reading 1.75M characters before failing; estimate first instead (F31).
    path, _ = self.prepare([user("go"), assistant("x" * 850000)])
    items = self.stage(path, "reading")["items"]
    self.validate(path, "reading", [self.transcript(item, self.report(item, limitations=["y" * 800000])) for item in items])
    staged = self.stage(path, "session-merge")
    self.assertEqual(staged["items"], [])
    self.assertIsNone(staged["workflow_script_path"])
    held, = staged["failures"]
    self.assertIn("too large for one seat", " ".join(held["errors"]))

  def test_an_oversized_single_seat_cross_is_refused_toward_compose_cross(self):
    for name in ("first", "second"):
      self.source(name, [user(f"{name} request"), assistant(f"{name} answer")])
    path, _ = self.prepare()
    items = self.stage(path, "reading")["items"]
    self.validate(path, "reading", [self.transcript(item, self.report(item, limitations=["y" * 800000])) for item in items])
    self.validate(path, "session-merge", [])
    refused = self.stage(path, "cross", code=2)
    self.assertIn("compose-cross", refused["error"])
    self.assertIn("cross-prep --plan <plan.json> --step batches", refused["error"])

  def test_tracking_transfer_settles_what_a_program_can_and_leaves_judgments_open(self):
    # 2026-12-21: this run's hand-written transfer kept a coverage conflict (F54) and three observations whose
    # change was filed under another issue (F52); ingest then refused the whole run. The advisor review (Fable 3,
    # Codex 5, 11, 12) then showed the first program version still threw away readings a program can settle.
    retro = self.retro()

    def entry(claims, covered=(None,), change="chg-1"):
      return {"event_key": "e", "change_id": change, "outcomes": {outcome for _, _, outcome in claims},
              "covered": set(covered), "sources": {(unit, issue) for unit, issue, _ in claims}, "sessions": {"s"},
              "incidents": set(), "claims": [{"unit": unit, "issue_id": issue, "outcome": outcome, "evidence": []}
                                             for unit, issue, outcome in claims]}

    inputs = {
      "agree|chg-1": entry([("u1", "iss-1", "recurrence")]),
      "twice|chg-1": entry([("u1", "iss-1", "recurrence"), ("u2", "iss-1", "recurrence")]),
      "outcome|chg-1": entry([("u1", "iss-1", "recurrence"), ("u2", "iss-1", "opportunity_met")]),
      "unchecked|chg-1": entry([("u1", "iss-1", "unreviewed"), ("u2", "iss-1", "opportunity_met")]),
      "covered|chg-1": entry([("u1", "iss-1", "recurrence"), ("u2", "iss-1", "recurrence")], covered=("yes", "unknown")),
      "blank|chg-1": entry([("u1", "iss-1", "recurrence"), ("u2", "iss-1", "recurrence")], covered=(None, "unknown")),
      "mixed|chg-1": entry([("u1", "iss-1", "recurrence"), ("u2", "iss-9", "recurrence")]),
      "wrong|chg-1": entry([("u1", "iss-9", "recurrence"), ("u2", "iss-9", "opportunity_met")]),
      "unknown|—": entry([("u1", "iss-1", "recurrence")], change="—"),
    }
    rows = {row["observation_key"]: row for row in retro.tracking_transfer_rows(inputs, {"chg-1": "iss-1"})}
    self.assertEqual(rows["agree|chg-1"], {"observation_key": "agree|chg-1", "disposition": "kept"})
    self.assertEqual(rows["twice|chg-1"]["disposition"], "merged")
    self.assertEqual(rows["twice|chg-1"]["merged_from"], [{"unit": "u1", "issue_id": "iss-1"}, {"unit": "u2", "issue_id": "iss-1"}])
    # Readings that truly disagree go to unreviewed, marked automatic so ingest does not overturn an earlier run.
    self.assertEqual((rows["outcome|chg-1"]["disposition"], rows["outcome|chg-1"]["to_outcome"], rows["outcome|chg-1"]["automatic"]),
                     ("reclassified", "unreviewed", True))
    self.assertIn("opportunity_met", rows["outcome|chg-1"]["reason"])
    # An unchecked reading is not a judgment, so the checked one stands.
    self.assertEqual((rows["unchecked|chg-1"]["disposition"], rows["unchecked|chg-1"]["to_outcome"]), ("reclassified", "opportunity_met"))
    # Both readings call it a recurrence; only coverage differs, so the recurrence stays with coverage unknown.
    self.assertEqual((rows["covered|chg-1"]["disposition"], rows["covered|chg-1"]["to_outcome"], rows["covered|chg-1"]["to_covered"]),
                     ("reclassified", "recurrence", "unknown"))
    self.assertIn("unknown", rows["covered|chg-1"]["reason"])
    # A blank coverage and an explicit unknown mean the same thing to the store.
    self.assertEqual(rows["blank|chg-1"]["disposition"], "merged")
    # Only the source filed under the wrong issue is dropped; the correct one survives.
    self.assertEqual((rows["mixed|chg-1"]["disposition"], rows["mixed|chg-1"]["dropped_issue_ids"]), ("kept", ["iss-9"]))
    self.assertIn("iss-9", rows["mixed|chg-1"]["reason"])
    self.assertEqual(rows["wrong|chg-1"]["disposition"], "rejected")
    self.assertIn("iss-9", rows["wrong|chg-1"]["reason"])
    self.assertEqual(rows["unknown|—"]["disposition"], "rejected")
    unowned = {row["observation_key"]: row for row in retro.tracking_transfer_rows(inputs, None)}
    self.assertEqual(unowned["wrong|chg-1"]["disposition"], "reclassified")
    self.assertEqual(unowned["mixed|chg-1"]["disposition"], "merged")

  def test_a_tracked_run_does_not_take_a_recurrence_the_reader_never_judged(self):
    # Advisor review 2026-12-21 (Codex 3): s27-u02 left opportunity and behavior out of two observations, the
    # validator fell back to the legacy path, and the reader's own "recurrence" went into the store as found.
    tracking = self.new("tracking.json")
    dump(tracking, {"issues": [{"id": "iss-1", "title": "search", "decision": None, "change_ids": ["chg-search", "chg-hook"]}],
                    "changes": [{"id": change, "issue_id": "iss-1", "kind": "rule", "effective_time": OLD, "condition": "watch",
                                 "name": change, "new_text": "rule"} for change in ("chg-search", "chg-hook")],
                    "approved_observations": [], "workflow_intents": []})
    path, cross, units = self.cross_case(tracking_context=tracking)
    alpha = json.loads((path.parent / "validated" / (units["alpha"] + ".json")).read_text())
    observations = alpha["tracking_observations"]
    self.assertTrue(observations)
    self.assertEqual({obs["outcome"] for obs in observations if obs.get("evidence")}, {"unreviewed"})
    self.assertEqual({event["assessment"] for obs in observations for event in obs.get("events", [])}, {"unchecked"})
    self.assertTrue(all(obs["evidence"] for obs in observations))
    # Runs prepared without tracking keep reading the legacy shape as before.
    fixture = RetroCLI()
    fixture.setUp()
    self.addCleanup(fixture.tmp.cleanup)
    legacy_path, _, legacy_units = fixture.cross_case()
    legacy = json.loads((legacy_path.parent / "validated" / (legacy_units["alpha"] + ".json")).read_text())
    self.assertIn("recurrence", {obs["outcome"] for obs in legacy["tracking_observations"]})

  def test_applied_destinations_keep_agreed_recurrences_and_clear_contradicted_judgments(self):
    # Advisor Codex 11: which reading survived an automatic unreviewed depended on input order, and it kept that
    # reading's behavior and coverage; Fable 3b: two recurrences differing only in coverage became unreviewed.
    retro = self.retro()

    def copy(key, issue, outcome, covered, behavior):
      return {"issue_id": issue, "change_id": "chg-1", "outcome": outcome, "covered": covered, "opportunity": "applicable",
              "behavior": behavior, "evidence": [{"session": "s", "source_line": 2, "quote": "ls", "role": "action"}],
              "events": [{"observation_key": key, "event_key": key.split("|")[0], "assessment": outcome, "covered": covered}]}

    for order in (0, 1):
      with self.subTest(order=order):
        pair = [copy("a|chg-1", "iss-1", "recurrence", "yes", "violated"), copy("a|chg-1", "iss-1", "recurrence", "unknown", "violated")]
        split = [copy("b|chg-1", "iss-1", "recurrence", "yes", "violated"), copy("b|chg-1", "iss-1", "opportunity_met", None, "followed")]
        mixed = [copy("c|chg-1", "iss-1", "recurrence", "yes", "violated"), copy("c|chg-1", "iss-9", "recurrence", "yes", "violated")]
        if order:
          pair, split, mixed = pair[::-1], split[::-1], mixed[::-1]
        before = [obs["events"][0].get("covered") for obs in split]
        report = {"tracking_observations": pair + split + mixed, "tracking_dispositions": [
          {"observation_key": "a|chg-1", "disposition": "reclassified", "to_outcome": "recurrence", "to_covered": "unknown", "reason": "covered"},
          {"observation_key": "b|chg-1", "disposition": "reclassified", "to_outcome": "unreviewed", "automatic": True, "reason": "split"},
          {"observation_key": "c|chg-1", "disposition": "kept", "dropped_issue_ids": ["iss-9"], "reason": "wrong issue"}]}
        retro.apply_tracking_dispositions(report)
        rows = {obs["events"][0]["observation_key"]: obs for obs in report["tracking_observations"]}
        self.assertEqual(len(report["tracking_observations"]), 3)
        self.assertEqual((rows["a|chg-1"]["outcome"], rows["a|chg-1"]["covered"], rows["a|chg-1"]["events"][0]["covered"]),
                         ("recurrence", "unknown", "unknown"))
        self.assertEqual((rows["b|chg-1"]["outcome"], rows["b|chg-1"]["behavior"], rows["b|chg-1"]["events"][0]["assessment"]),
                         ("unreviewed", "unchecked", "unchecked"))
        self.assertNotIn("covered", rows["b|chg-1"])
        self.assertNotIn("covered", rows["b|chg-1"]["events"][0])
        self.assertEqual(rows["c|chg-1"]["issue_id"], "iss-1")
        # The source reports are not changed in place.
        self.assertEqual([obs["events"][0].get("covered") for obs in split], before)

  def test_late_batch_can_rebuild_synthesis_and_absent_batch_stays_unread(self):
    for name in ("alpha", "beta"):
      self.source(name, [user(name)])
    for late in (False, True):
      with self.subTest(late=late):
        self.reports = self.new("history")
        self.reports.mkdir()
        inv, _ = self.coverage_inventory(NOW)
        path, _ = self.coverage_plan(inv, "day")
        run = path.parent
        self.read_pass(path)
        self.validate(path, "session-merge", [])
        tracking = run / "tracking-context.json"
        dump(tracking, {})
        index = run / "issue-index.jsonl"
        dump(index, {"id": "I1"})
        retro = self.retro()
        with patch.object(retro, "CROSS_BATCH_VIEW_CHARS", 1):
          retro.prep_batches(json.loads(path.read_text()), run, str(path))
        partition = run / "cross-partition.json"
        one, two = json.loads(partition.read_text())["items"]

        def prep(step, *dirs):
          return self.cli("cross-prep", "--plan", path, "--step", step,
                          *(arg for folder in dirs for arg in ("--transcript-dir", folder)))

        def send(batch):
          name = batch["unit"]
          reads = [partition, tracking, index, *map(Path, batch["read_views"])]
          return self.composition_agent(self.new(name).name, reads, run / "reports" / (name + ".json"),
            {"unit": name, "session": "cross-session", "status": "complete", "patterns": [], "dispositions": []})

        def draft():
          preset = json.loads((run / "cross-synthesis-preset.json").read_text())
          report = Path(preset["report_path"])
          reads = [Path(preset["synthesis_packet_path"]), tracking, run / "issue-index-synthesis.jsonl"]
          return report, self.composition_agent(self.new("draft").name, reads, report,
            {"unit": "cross-session", "session": "cross-session", "status": "partial", "patterns": [], "dispositions": []})

        self.assertEqual(prep("synthesis", send(one))["open_items"][0]["unit"], two["unit"])
        original, writer = draft()
        if late:
          saved = original.read_bytes()
          refreshed = prep("synthesis", send(two))
          self.assertEqual(refreshed["batches"], 2)
          fresh, writer = draft()
          self.assertNotEqual(fresh, original)
          self.assertEqual(original.read_bytes(), saved)
        prep("decide", writer)
        prep("taxonomy")
        order, = json.loads((run / "cross-taxonomy-preset.json").read_text())["orders"]
        taxonomy = self.composition_agent(self.new("taxonomy").name, [Path(order["input_path"])],
          Path(order["report_path"]), {"unit": "cross-taxonomy", "status": "complete", "mapping": [], "definitions": []})
        self.cli("compose-cross", "--manifest", prep("manifest", taxonomy)["manifest_path"])
        critics = self.stage(path, "verify")["items"]
        self.validate(path, "verify", [self.transcript(c, self.report(c), reads=c["input_reports"]) for c in critics])
        (run / "final.md").write_text("Review")
        self.cli("finish", "--plan", path)
        _, preview = self.coverage_inventory("2026-10-22T12:00:00Z")
        self.assertEqual(preview["coverage"]["selected_sessions"], [] if late else ["beta"])

  def test_cross_prep_builds_every_input_that_compose_cross_accepts(self):
    # 2026-12-21: the batch, synthesis, decision, taxonomy and manifest steps ran as nine scratch scripts copied
    # from the 12-13 run; one recompose lost events silently because a snapshot was gone (F53).
    tracking = self.new("tracking.json")
    dump(tracking, {"issues": [{"id": "iss-1", "title": "search", "decision": None, "change_ids": ["chg-search", "chg-hook"]}],
                    "changes": [{"id": change, "issue_id": "iss-1", "kind": "rule", "effective_time": OLD, "condition": "watch",
                                 "name": change, "new_text": "rule"} for change in ("chg-search", "chg-hook")],
                    "approved_observations": [], "workflow_intents": []})
    path, cross, units = self.cross_case(with_findings=True, tracking_context=tracking, structured=True)
    run = path.parent
    (run / "issue-index.jsonl").write_text(json.dumps({"id": "iss-1", "title": "search", "decision": None, "sessions": 1,
                                                       "sessions_since_decision": 1}) + "\n", encoding="utf-8")
    dump(run / "issue-sessions.json", {"issues": [{"id": "iss-1", "title": "search", "decision": None,
                                                    "source_sessions": ["old-1", "old-2", "old-3"], "sessions_since_decision": []}]})

    def prep(step, *dirs, code=0):
      args = ["cross-prep", "--plan", path, "--step", step]
      for directory in dirs:
        args += ["--transcript-dir", directory]
      return self.cli(*args, code=code)

    batches = prep("batches")
    preset = json.loads((run / "cross-batches-preset.json").read_text())
    self.assertEqual(Path(batches["workflow_script_path"]), run / "workflow-cross-batches.js")
    self.assertEqual(preset["tracking_context_path"], str(run / "tracking-index.txt"))
    item, = preset["items"]
    transfer = {row["observation_key"]: row for row in json.loads((run / "cross-tracking-transfer.json").read_text())["tracking_dispositions"]}
    self.assertEqual(transfer["toolu_B3|chg-hook"]["disposition"], "rejected")
    self.assertEqual(transfer["toolu_A1|chg-hook"]["disposition"], "kept")
    # beta filed the same action under iss-1 (its change's issue) and iss-4: only the iss-4 copy goes (advisor Codex 5).
    self.assertEqual((transfer["toolu_B1|chg-search"]["disposition"], transfer["toolu_B1|chg-search"]["dropped_issue_ids"]),
                     ("kept", ["iss-4"]))
    records = {}
    for report in cross["input_reports"]:
      for finding in json.loads(Path(report).read_text())["findings"]:
        records[finding["evidence"][0]["session"]] = finding

    def group(id_, names, matched=None):
      return {"id": id_, "source_finding_ids": [records[name]["id"] for name in names], "source_sessions": names,
              "matched_issue_id": matched, "matched_issue_title": matched and "search", "observation": "repeated listing", "impact": "noise",
              "irreversible_data_loss": False, "evidence": [records[name]["evidence"][0] for name in names],
              "counterevidence": "bounded", "cause_hypothesis": "habit", "environment_change_candidate": "未拍板",
              "current_check_paths": []}

    batch = {"session": "cross-session", "unit": item["unit"], "status": "complete",
             "patterns": [group(item["unit"] + "-P1", ["alpha", "beta"], "iss-1"), group(item["unit"] + "-P2", ["gamma"])],
             "secondary_patterns": [], "dispositions": [{"id": records[name]["id"], "verdict": "merged" if name != "gamma" else "kept",
                                                         "reason": "same habit"} for name in ("alpha", "beta", "gamma")],
             "tracking_observations": [], "tracking_dispositions": [], "limitations": []}
    batch_dir = self.composition_agent("batch-writer", [Path(preset["partition_path"]), Path(preset["tracking_context_path"]),
                                                         run / "issue-index.jsonl"] + [Path(p) for p in item["input_reports"]],
                                       Path(item["report_path"]), batch)
    self.assertIn("already wrote", prep("batches", code=2)["error"])
    refused = prep("synthesis", self.composition_agent("batch-unread", [], Path(item["report_path"]), batch), code=2)
    self.assertIn("did not fully read", refused["error"])
    synthesis = prep("synthesis", batch_dir)
    synthesis_preset = json.loads((run / "cross-synthesis-preset.json").read_text())
    self.assertEqual(Path(synthesis["workflow_script_path"]), run / "workflow-cross-synthesis.js")
    partial = {"session": "cross-session", "unit": "cross-session", "status": "partial", "patterns": [group("P1", ["alpha", "beta"], "iss-1")],
               "secondary_patterns": [], "dispositions": [{"id": records[name]["id"], "verdict": "merged", "reason": "same habit"}
                                                          for name in ("alpha", "beta")],
               "tracking_observations": [], "tracking_dispositions": [], "limitations": []}
    synthesis_dir = self.composition_agent("synthesis-writer", [Path(synthesis_preset["synthesis_packet_path"]),
                                           Path(synthesis_preset["tracking_context_path"]), run / "issue-index-synthesis.jsonl"],
                                           Path(synthesis_preset["report_path"]), partial)
    decide = prep("decide", synthesis_dir)
    decide_preset = json.loads((run / "cross-decide-preset.json").read_text())
    order, = decide_preset["orders"]
    self.assertEqual((order["unit"], order["count"]), ("cross-decide-01", 1))
    self.assertEqual(Path(decide["workflow_script_path"]), run / "workflow-cross-decide.js")
    decision = {"unit": "cross-decide-01", "status": "complete", "limitations": [],
                "decisions": [{"id": item["unit"] + "-P2", "verdict": "new_group", "target": "N01", "reason": "own habit"}],
                "new_groups": [{"target": "N01", "matched_issue_id": None, "matched_issue_title": None, "observation": "listing",
                                "impact": "noise", "cause_hypothesis": "habit", "environment_change_candidate": "未拍板",
                                "current_check_paths": []}]}
    decide_dir = self.composition_agent("decide-writer", [Path(order["input_path"])], Path(order["report_path"]), decision)
    taxonomy = prep("taxonomy", decide_dir)
    taxonomy_order, = json.loads((run / "cross-taxonomy-preset.json").read_text())["orders"]
    self.assertEqual((taxonomy_order["unit"], taxonomy_order["count"]), ("cross-taxonomy", 1))
    self.assertEqual(Path(taxonomy["workflow_script_path"]), run / "workflow-cross-taxonomy.js")
    mapped = {"unit": "cross-taxonomy", "status": "complete", "limitations": [],
              "mapping": [{"key": "G001", "target": "S1", "reason": "own root"}],
              "definitions": [{"target": "S1", "matched_issue_id": None, "observation": "listing", "impact": "noise",
                               "cause_hypothesis": "habit", "environment_change_candidate": "未拍板", "current_check_paths": []}]}
    taxonomy_dir = self.composition_agent("taxonomy-writer", [Path(taxonomy_order["input_path"])], Path(taxonomy_order["report_path"]), mapped)
    manifest = prep("manifest", taxonomy_dir)
    self.assertEqual(Path(manifest["manifest_path"]), run / "composition-manifest.json")
    self.cli("compose-cross", "--manifest", run / "composition-manifest.json", "--check-only")
    self.cli("compose-cross", "--manifest", run / "composition-manifest.json")
    composed = json.loads((run / "validated" / "cross-session.json").read_text())
    kept_copies = [obs["issue_id"] for obs in composed["tracking_observations"]
                   if any(event.get("observation_key") == "toolu_B1|chg-search" for event in obs.get("events", []))]
    self.assertEqual(kept_copies, ["iss-1"])
    parts = prep("verify-parts")
    data = json.loads((run / "verify-current-parts.json").read_text())
    self.assertEqual([part["pattern_ids"] for part in data["parts"]], [["P1"]])
    self.assertFalse(data["source_split"])
    self.assertEqual(Path(parts["critic_parts"]), run / "verify-current-parts.json")
    staged = self.stage(path, "verify", critic_parts=run / "verify-current-parts.json")
    self.assertIn("verify-current-p1", [unit["unit"] for unit in staged["items"]])
    # 2026-12-21 (advisor Fable 4, Codex 18): step 4 deletes the inventory snapshot after finish, and review-results
    # recomposed from it, so looking at accepted results failed once the run was closed.
    for snapshot in json.loads((run / "private" / "event-sources.json").read_text()).values():
      Path(snapshot).unlink(missing_ok=True)
    reviewed = self.cli("review-results", "--plan", path)
    self.assertEqual([row["id"] for row in reviewed["main_items"]], ["P1"])

  def test_reading_slices_use_a_short_dispatch_folder(self):
    # 2026-12-20: 20 of 285 seats mistyped the 32-character dispatch id in their page paths and 9 reran (F12).
    retro = self.retro()
    run = self.new("slice-run")
    run.mkdir()
    first = "0c12440d" + "a" * 24
    folder = retro.slice_folder(run, first)
    self.assertEqual(folder, run / "reading-slices" / "0c12440d")
    self.assertEqual(retro.slice_folder(run, first), folder)
    clash = "0c12440d" + "b" * 24
    self.assertEqual(retro.slice_folder(run, clash), run / "reading-slices" / clash)

  def test_missing_report_names_the_error_the_seat_ended_with(self):
    # 2026-12-21: three merge seats hit "Prompt is too long"; the summary only said no report was written (F33).
    path, _ = self.prepare([user("go")])
    item, = self.stage(path, "reading")["items"]
    folder = self.new("seat-overflow")
    folder.mkdir()
    rows = [{"type": "user", "message": {"role": "user", "content": "Write the report to " + item["report_path"]}},
            {"type": "assistant", "message": {"id": "m1", "model": "<synthetic>", "role": "assistant",
                                              "content": [{"type": "text", "text": "Prompt is too long"}]}}]
    (folder / "agent-overflow.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    failed = self.validate(path, "reading", [folder], code=2)
    self.assertIn("Prompt is too long", " ".join(failed["units"][0]["errors"]))

  def refused_seat(self, item, text):
    folder = self.new("seat-refused")
    folder.mkdir()
    # Real seats (CC 2.1.355) get a relayed user request first and the work order as a second message.
    rows = [{"type": "user", "message": {"role": "user", "content": "[Workflow harness — user request] go"}},
            {"type": "user", "message": {"role": "user", "content": "[Workflow harness — computed task] report_path=" + item["report_path"]}},
            {"type": "assistant", "message": {"id": "m1", "model": "<synthetic>", "role": "assistant",
                                              "content": [{"type": "text", "text": text}]}}]
    (folder / "agent-refused.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return folder

  def test_cyber_refused_reader_is_a_returned_failure_and_retries_on_the_fallback_model(self):
    # 2026-12-22 s37-u01: agent() returned null on the refusal, so the in-script fallback never ran, and the
    # refused unit then held the other 15 confirmed failures at awaiting-current-wave.
    refusal = "API Error: This content was flagged for possible cybersecurity risk. If this seems wrong, try rephrasing your request."
    path, _ = self.prepare([user("go")])
    item, = self.stage(path, "reading")["items"]
    refused = self.refused_seat(item, refusal)
    self.validate(path, "reading", [refused], code=2)
    retry = self.stage(path, "reading")
    self.assertEqual([row["kind"] for row in retry["reading_dispatch"]], ["confirmed-retry"])
    self.assertEqual([row.get("cyber_blocked") for row in retry["items"]], [True])
    # The same refusal cannot authorize a second retry.
    self.validate(path, "reading", [refused], code=2)
    again = self.stage(path, "reading")
    self.assertEqual((again["items"], again["reading_gaps"][0]["status"]), ([], "awaiting-readback"))
    # A fallback seat that returns a failing report keeps the unit off the model that refused it.
    partial = self.transcript(retry["items"][0], self.report(item, status="partial"))
    self.validate(path, "reading", [refused, partial], code=2)
    self.assertEqual([row.get("cyber_blocked") for row in self.stage(path, "reading")["items"]], [True])

  def test_dispatch_records_the_main_model_for_cyber_refusals_only_when_it_is_opus(self):
    retro = self.retro()
    folder = self.home / ".claude/projects/demo"
    folder.mkdir(parents=True)
    talk = folder / "main-session.jsonl"

    def turn(model, **fields):
      return json.dumps({"type": "assistant", "message": {"role": "assistant", "model": model, "content": []}, **fields}) + "\n"

    with patch.object(retro.Path, "home", return_value=self.home):
      for env, rows, expected in (
        ({}, turn("claude-opus-5-6"), None),
        ({"CLAUDE_CODE_SESSION_ID": "gone"}, turn("claude-opus-5-6"), None),
        ({"CLAUDE_CODE_SESSION_ID": "main-session"}, turn("group/gpt-astra") + turn("claude-opus-5-6"), "claude-opus-5-6"),
        ({"CLAUDE_CODE_SESSION_ID": "main-session"}, turn("claude-opus-5-6") + turn("group/gpt-astra"), None),
        ({"CLAUDE_CODE_SESSION_ID": "main-session"}, turn("claude-opus-5-6") + turn("<synthetic>") + turn("x", isSidechain=True), "claude-opus-5-6"),
        ({"CLAUDE_CODE_SESSION_ID": "main-session"}, turn("claude-opus-5-6") + "{broken", "claude-opus-5-6"),
      ):
        talk.write_text(rows)
        with self.subTest(env=env, expected=expected), patch.dict(os.environ, env, clear=True):
          self.assertEqual(retro.cyber_main_model(), {"cyber_main_model": expected} if expected else {})

  def test_one_cyber_refused_unit_does_not_hold_the_other_confirmed_failures(self):
    self.source("other", [user("second session", uuid="other")])
    path, _ = self.prepare([user("go")])
    first, second = self.stage(path, "reading")["items"]
    refused = self.refused_seat(first, "API Error: This content was flagged for possible cybersecurity risk.")
    failed = self.transcript(second, self.report(second, status="partial"))
    self.validate(path, "reading", [refused, failed], code=2)
    retry = self.stage(path, "reading")
    self.assertEqual({row["unit"]: row.get("cyber_blocked", False) for row in retry["items"]},
                     {first["unit"]: True, second["unit"]: False})
    self.assertEqual(retry["reading_gaps"], [])

  def test_other_seat_errors_still_wait_for_readback_on_the_same_model(self):
    for text in ("API Error: 503 upstream unavailable", "API Error: Request timed out",
                 "API Error: 400 The 'gpt-6.2-sol' model is not supported", "Prompt is too long"):
      with self.subTest(text=text):
        path, _ = self.prepare([user("go")], reread=True)
        item, = self.stage(path, "reading")["items"]
        self.validate(path, "reading", [self.refused_seat(item, text)], code=2)
        held = self.stage(path, "reading")
        self.assertEqual((held["items"], held["reading_gaps"][0]["status"]), ([], "awaiting-readback"))

  def test_reader_quoting_the_refusal_text_is_not_a_refused_seat(self):
    path, _ = self.prepare([user("go")])
    item, = self.stage(path, "reading")["items"]
    folder = self.refused_seat(item, "This content was flagged for possible cybersecurity risk")
    agent = folder / "agent-refused.jsonl"
    agent.write_text(agent.read_text().replace("<synthetic>", "group/gpt-sol"), encoding="utf-8")
    self.validate(path, "reading", [folder], code=2)
    self.assertEqual(self.stage(path, "reading")["items"], [])

  def test_uncounted_repair_edit_is_named_and_does_not_stall_dispatch(self):
    # 2026-12-22 s37-u01: one replace_all Edit voided the whole report and the error only said no report was written.
    for fields, reason in (({"old_string": "correct", "new_string": "right", "replace_all": True}, "replace_all"),
                           ({"old_string": "not present", "new_string": "right"}, "matched 0 times")):
      with self.subTest(reason=reason):
        path, _ = self.prepare([user("correct quote")], reread=True)
        item, = self.stage(path, "reading")["items"]
        report = self.report(item, status="partial")
        original = self.transcript(item, report)
        self.validate(path, "reading", [original], code=2)
        retry, = self.stage(path, "reading")["items"]
        repair = self.transcript(retry, self.report(item), write=False, reads=[])
        rows = [assistant([{"type": "tool_use", "id": "edit-7", "name": "Edit", "input": {"file_path": item["report_path"], **fields}}]),
                user([{"type": "tool_result", "tool_use_id": "edit-7", "content": "edited"}])]
        (repair / "agent-fixture.jsonl").write_text("\n".join(json.dumps(row) for row in rows))
        error = self.validate(path, "reading", [original, repair], code=2)["units"][0]["errors"][0]
        self.assertTrue(error.startswith("no successful report"), error)
        self.assertIn("edit-7", error)
        self.assertIn(reason, error)
        self.assertEqual([row["kind"] for row in self.stage(path, "reading")["reading_dispatch"]], ["confirmed-retry"])

  def test_one_validation_names_both_tracking_field_errors_and_unmatched_quotes(self):
    # 2026-12-23 s37-u01 spent a repair round on field errors before the validator mentioned its bad quotes.
    path, _ = self.prepare([user("real words")])
    item, = self.stage(path, "reading")["items"]
    bad = {"id": item["unit"] + "-F1", "evidence": [{"session": "human", "source_line": 1, "quote": "words nobody ever said here"}]}
    broken = {"issue_id": "iss-x", "change_id": None, "outcome": "unreviewed", "evidence": []}
    report = self.report(item, [bad], tracking_observations=[broken])
    errors = " ".join(self.validate(path, "reading", [self.transcript(item, report)])["units"][0]["errors"])
    self.assertIn("change_id is missing or null", errors)
    self.assertIn("words nobody ever said here", errors)
    # Mixed failures need the full repair prompt, not the quote-only one.
    unit, = json.loads((path.parent / "validation-reading.json").read_text())["units"]
    self.assertNotIn("quote_failures", unit)

  def test_default_concurrency_is_eight_unless_a_google_seat_is_chosen(self):
    # 2026-12-21: the first redesigned run had to re-preview to raise 2 seats to 8; eight ran with no rate errors.
    path, plan = self.prepare([user("go")], read_model="group/gpt-astra:high[1m]", merge_model="group/gpt-astra:high[1m]",
                              verify_model="group/gpt-sol:xhigh[1m]")
    self.assertEqual(plan["concurrency"], 8)
    _, plan = self.prepare(reread=True, read_model="group/gemini-pro:medium")
    self.assertEqual(plan["concurrency"], 2)
    _, plan = self.prepare(reread=True, concurrency="3")
    self.assertEqual(plan["concurrency"], 3)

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

  def overlapping_runs(self, *, focus=None, reread=False, same_start=False):
    self.source("human", [user("source A", timestamp="2026-10-20T01:00:00Z", uuid="a"),
                          user("source B", timestamp="2026-10-20T02:00:00Z", uuid="b"),
                          user("source C", timestamp="2026-10-20T03:00:00Z", uuid="c")])
    result = []
    for hour, start in (("02:30", "01:00"), ("04:00", "01:00" if same_start else "02:00")):
      inv = self.cli("inventory", "--projects-root", self.projects, "--reports-root", self.reports,
                     "--out", self.new("inventory"), "--now", f"2026-10-20T{hour}:00Z")
      out = self.new("renamed-batch")
      options = ["--focus", focus] if focus and result else []
      if reread and result:
        options.append("--reread")
      self.cli("prepare", "--inventory", inv["inventory_path"], "--out", out, "--window", "custom",
               "--depth", "window", "--start", f"2026-10-20T{start}:00Z", *options)
      result.append(out / "plan.json")
    return result

  def received_stage(self, prepared, cancel=None):
    if prepared["workflow_script_path"] is None:
      # stage-args writes no script when nothing is left to send, so nothing can be dispatched.
      self.assertEqual(prepared["items"], [])
      return []
    script = '''
      const { readFileSync, appendFileSync } = require('node:fs')
      const { spawnSync } = require('node:child_process')
      const [scriptPath, control, event, python, cli, plan, home] = process.argv.slice(1)
      const read = path => readFileSync(path, 'utf8')
      const source = read(scriptPath).replace(/^export const meta/m, 'const meta')
      const calls = []
      const agent = async prompt => {
        const item = JSON.parse(prompt.match(/工作單=(.*)。輸出只能是/)[1])
        const packet = JSON.parse(read(item.packet_path))
        calls.push({unit: item.unit, body: packet.pages.map(p => read(p.path)), index: packet.request_index_pages.map(read)})
        if (control && calls.length === 1) {
          appendFileSync(control, event + '\\n')
          const recheck = spawnSync(python, ['-IB', cli, 'stage-args', '--plan', plan, '--stage', 'reading', '--approval-line', '2'],
            {encoding:'utf8', env:{...process.env, HOME:home, CLAUDE_CONFIG_DIR:home + '/.claude'}})
          calls[0].cancel_recheck = {exit:recheck.status, result:JSON.parse(recheck.stdout)}
        }
        return {session:item.session, status:'complete', unit:item.unit, report_path:item.report_path}
      }
      const serial = async fns => {
        const results = []
        for (const fn of fns) results.push(await fn())
        return results
      }
      const run = new (Object.getPrototypeOf(async function () {}).constructor)('args', 'agent', 'parallel', 'log', source)
      run({confirmed:true}, agent, serial, () => {}).then(() => console.log(JSON.stringify(calls)))
    '''
    args = [str(value) for value in (*cancel, sys.executable, SCRIPT, prepared["plan_path"], self.home)] if cancel else []
    return json.loads(subprocess.check_output(["node", "-e", script, prepared["workflow_script_path"], *args], text=True))

  def test_mixed_evidence_and_prefix_collisions_stay_on_their_own_rows(self):
    path, _ = self.prepare([user("specific words")])
    item, = self.stage(path, "reading")["items"]
    evidence = [{"source_line": 1, "quote": "specific words"}]
    rows = [{"id": "valid", "evidence": evidence}, {"id": "missing"}, {"id": "number", "evidence": 7},
            {"id": "repeat", "evidence": evidence}, {"id": "repeat", "evidence": evidence},
            {"id": item["unit"] + "-unknown-5", "evidence": evidence}]
    result = self.validate(path, "reading", [self.transcript(item, self.report(item, rows))])
    records = json.loads((path.parent / "validated" / (item["unit"] + ".json")).read_text())["findings"]
    self.assertEqual(len({row["id"] for row in records}), len(rows))
    self.assertNotIn("unconfirmed", records[0])
    self.assertNotIn("unconfirmed", records[-1])
    self.assertTrue(all(row.get("unconfirmed") for row in records[1:-1]))
    self.assertEqual({x["record_id"] for x in result["open_items"]}, {r["id"] for r in records[1:-1]})
    self.assertEqual(records[2]["evidence"], 7)

  def test_reading_header_alone_is_missing_and_explicit_repair_can_retry_no_delivery(self):
    self.source("other", [user("second")])
    path, _ = self.prepare([user("first")])
    one, two = self.stage(path, "reading")["items"]
    folder = self.transcript(one, self.report(one))
    receipt = folder / "agent-fixture.jsonl"
    rows = [json.loads(line) for line in receipt.read_text().splitlines()]
    content = rows[1]["message"]["content"][0]
    content["content"] = content["content"].splitlines()[0]
    self.assertIn("[line=", content["content"])
    receipt.write_text("\n".join(map(json.dumps, rows[:2] + rows[-2:])))
    result = self.validate(path, "reading", [folder], code=2)
    self.assertEqual([row["pass"] for row in result["units"]], [False, False])
    args = ["stage-args", "--plan", path, "--stage", "reading", "--approval-line", "2", "--reading-repair"]
    retry = self.cli(*args)
    self.assertEqual([item["unit"] for item in retry["items"]], [one["unit"], two["unit"]])
    self.assertEqual(self.cli(*args)["items"], [])
    self.assertFalse(self.validate(path, "reading", [self.transcript(i, self.report(i)) for i in retry["items"]])["open_items"])

  def test_unreturned_repair_preserves_validated_reading_and_its_open_quote(self):
    for include_old in (True, False):
      with self.subTest(include_old=include_old):
        path, _ = self.prepare([user("real words")], reread=True)
        item, = self.stage(path, "reading")["items"]
        bad = {"id": "F1", "evidence": [{"source_line": 1, "quote": "invented words"}]}
        old = self.transcript(item, self.report(item, [bad]))
        original = self.validate(path, "reading", [old])
        self.assertEqual(original["open_items"][0]["record_id"], item["unit"] + "-F1")
        retry = self.cli("stage-args", "--plan", path, "--stage", "reading", "--approval-line", "2", "--reading-repair")
        self.assertEqual([r["unit"] for r in retry["items"]], [item["unit"]])
        failed = self.refused_seat(item, "Prompt is too long")
        checked = self.validate(path, "reading", [old, failed] if include_old else [failed])
        self.assertEqual(checked["open_items"], original["open_items"])
        self.assertTrue(checked["units"][0]["pass"])
        self.validate(path, "session-merge", [])

  def test_reading_repairs_only_open_records_and_logs_shape_fixes(self):
    self.source("other", [user("other words")])
    path, _ = self.prepare([user("real words")])
    first, second = self.stage(path, "reading")["items"]
    secret = "ghp_" + "d" * 28
    bad = {"id": "F1", "evidence": {"source_line": "1", "quote": "invented " + secret}}
    folder = self.transcript(first, self.report(first, bad))
    fixture = folder / "agent-fixture.jsonl"
    rows = [json.loads(line) for line in fixture.read_text().splitlines()]
    content = rows[-2]["message"]["content"][0]["input"]
    content["content"] = content["content"][:-1] + ",}"
    Path(first["report_path"]).write_text(content["content"])
    fixture.write_text("\n".join(map(json.dumps, rows)))
    result = self.validate(path, "reading", [folder, self.transcript(second, self.report(second))])
    self.assertNotIn(secret, json.dumps(result))
    pending, = result["open_items"]
    self.assertEqual(pending["record_id"], first["unit"] + "-F1")
    self.assertTrue(pending["problem"] and pending["next_step"])
    self.assertIn("[REDACTED]", pending["problem"])
    validation = Path(result["validation_path"]).read_text()
    self.assertNotIn(secret, validation)
    fixes = json.loads(validation)["units"][0]["auto_corrections"]
    self.assertEqual({row["rule"] for row in fixes}, {"trailing-comma", "wrap-in-list", "unit-prefix", "evidence-list", "integer-source-line"})
    retry = self.cli("stage-args", "--plan", path, "--stage", "reading", "--approval-line", "2", "--reading-repair")
    item, = retry["items"]
    self.assertEqual(item["unit"], first["unit"])
    fixed = self.validate(path, "reading", [self.transcript(item, self.report(item))])
    self.assertFalse(fixed["open_items"])
    self.assertEqual(fixed["counts"]["passed"], 2)

  def test_missing_child_can_be_selected_after_the_parent_was_completed(self):
    parent = self.source("human", [user("check delivery"), *self.child_calls("fail", 1, state="failed")])
    self.child_source(parent, "fail")
    inv, _ = self.coverage_inventory(NOW)
    path, _ = self.coverage_plan(inv, "day")
    main, child = self.stage(path, "reading")["items"]
    self.assertEqual(child["session"], "human:fail")
    reading = self.validate(path, "reading", [self.transcript(main, self.report(main))])
    self.assertEqual(reading["subagent_gaps"][0]["session"], child["session"])
    self.validate(path, "session-merge", [])
    cross, = self.stage(path, "cross")["items"]
    self.validate(path, "cross", [self.transcript(cross, self.report(cross, patterns=[], dispositions=[]))])
    critics = self.stage(path, "verify")["items"]
    self.validate(path, "verify", [self.transcript(c, self.report(c), reads=c["input_reports"]) for c in critics])
    (path.parent / "final.md").write_text("Child still pending")
    self.cli("finish", "--plan", path)
    completion = json.loads((path.parent / "completion.json").read_text())
    self.assertEqual(completion["open_items"], reading["open_items"])
    self.assertEqual(completion["unread_sessions"], [child["session"]])
    inv, _ = self.coverage_inventory("2026-10-22T12:00:00Z")
    again, _ = self.coverage_plan(inv, "last-success")
    self.assertEqual([i["session"] for i in self.stage(again, "reading")["items"]], ["human:fail"])

  def test_unread_second_recording_with_the_same_id_is_selected_when_cold(self):
    for project in ("first", "second"):
      recording = self.source("abc", [user(project, uuid=project)], project=project)
      os.utime(recording, (1792281600, 1792281600))
    inv, _ = self.coverage_inventory(NOW)
    path, _ = self.coverage_plan(inv, "day")
    first, second = self.stage(path, "reading")["items"]
    self.assertEqual([first["session"], second["session"]], ["abc", "abc--2"])
    self.validate(path, "reading", [self.transcript(first, self.report(first))])
    self.finish_from_reading(path)
    inv, preview = self.coverage_inventory("2026-10-23T12:00:00Z")
    self.assertEqual(preview["coverage"]["selected_sessions"], ["abc"])
    again, _ = self.coverage_plan(inv, "last-success")
    retry, = self.stage(again, "reading")["items"]
    self.assertEqual(Path(retry["source_document"]).read_text(), Path(second["source_document"]).read_text())

  def test_missing_reader_finishes_but_is_selected_again(self):
    for name in ("alpha", "beta", "gamma"):
      self.source(name, [user(name)])
    inv, _ = self.coverage_inventory(NOW)
    path, _ = self.coverage_plan(inv, "day")
    good, missing, unread = self.stage(path, "reading")["items"]
    dirs = [self.transcript(good, self.report(good)), self.transcript(unread, self.report(unread), reads=[])]
    result = self.validate(path, "reading", dirs)
    self.assertEqual([unit["pass"] for unit in result["units"]], [True, False, False])
    self.assertEqual({row["unit"] for row in result["open_items"]}, {missing["unit"], unread["unit"]})
    self.validate(path, "session-merge", [])
    cross, = self.stage(path, "cross")["items"]
    self.assertEqual([Path(p).stem for p in cross["input_reports"]], [good["unit"]])
    self.validate(path, "cross", [self.transcript(cross, self.report(cross, patterns=[], dispositions=[]))])
    critics = self.stage(path, "verify")["items"]
    self.validate(path, "verify", [self.transcript(c, self.report(c), reads=c["input_reports"]) for c in critics])
    (path.parent / "final.md").write_text("One conversation read")
    self.cli("finish", "--plan", path)
    completion = json.loads((path.parent / "completion.json").read_text())
    self.assertEqual(completion["open_items"], result["open_items"])
    inv, _ = self.coverage_inventory("2026-10-22T12:00:00Z")
    again, _ = self.coverage_plan(inv, "last-success")
    wanted = sorted([missing["session"], unread["session"]])
    self.assertEqual(self.coverage_selected(again), wanted)
    self.assertEqual(sorted(item["session"] for item in self.stage(again, "reading")["items"]), wanted)

  def test_reading_dispatch_is_cut_to_what_one_workflow_script_can_hold(self):
    module = self.retro()
    marker = "const preset = null"
    template = "export const meta = {}\n" + marker + "\nreturn preset\n"
    given = [{"item": {"unit": f"s{i:02d}-u01", "session": f"session-{i}", "packet_path": "/run/" + "p" * 300}, "attempt": "now"}
             for i in range(40)]
    payload = {"items": [], "reading_gaps": [{"unit": "s99-u01", "status": "awaiting-readback"}]}

    def size(count):
      gaps = payload["reading_gaps"] + [module.next_wave_gap(row) for row in given[count:]]
      body = {**payload, "items": [row["item"] for row in given[:count]], "reading_gaps": gaps}
      return len(module.workflow_script(template, marker, body).encode("utf-8"))

    self.assertEqual(module.fitting_dispatch(template, marker, payload, given, limit=size(40)), 40)
    limit = size(40) // 2
    keep = module.fitting_dispatch(template, marker, payload, given, limit=limit)
    print("fitting-dispatch", keep, size(keep), limit, size(keep + 1))
    self.assertTrue(0 < keep < 40)
    self.assertLessEqual(size(keep), limit)
    self.assertGreater(size(keep + 1), limit)
    self.assertLess(module.WORKFLOW_SCRIPT_LIMIT, 524288)
    with self.assertRaises(module.Invalid):
      module.fitting_dispatch(template, marker, payload, given, limit=size(0))

  def test_other_stages_send_what_fits_and_list_the_rest_as_next_wave(self):
    # 2026-12-21: the verify script reached 508,319 bytes against the 524,288 Workflow limit (F50).
    module = self.retro()
    marker = "const preset = null"
    template = "export const meta = {}\n" + marker + "\nreturn preset\n"
    items = [{"unit": f"verify-current-p{i}", "source_documents": ["/run/" + "d" * 300] * 3} for i in range(1, 21)]
    payload = {"stage": "verify", "items": items}

    def size(count):
      body = {**payload, "items": items[:count], "next_wave": [item["unit"] for item in items[count:]]}
      return len(module.workflow_script(template, marker, body).encode("utf-8"))

    self.assertEqual(module.fitting_items(template, marker, payload, limit=size(20)), (items, []))
    sent, later = module.fitting_items(template, marker, payload, limit=size(20) // 2)
    self.assertTrue(0 < len(sent) < 20)
    self.assertEqual(sent + later, items)
    self.assertLessEqual(size(len(sent)), size(20) // 2)
    with self.assertRaises(module.Invalid):
      module.fitting_items(template, marker, payload, limit=size(0))

  def test_reading_fills_every_seat_and_only_the_cancel_reply_stops_it(self):
    for cancelled in (True, False):
      with self.subTest(cancelled=cancelled):
        for source in ("first", "second"):
          self.source(source, [user(f"{cancelled} {source} question"), assistant(f"{cancelled} {source} answer")])
        path, plan = self.prepare(concurrency=1)
        offer = self.stage(path, "reading")
        # Every remaining unit goes to one Workflow; its pool refills a seat as soon as one reader returns.
        self.assertEqual(sorted(item["session"] for item in offer["items"]), ["first", "second"])
        self.assertNotIn("reading_wave", offer)
        self.assertEqual(offer["reading_gaps"], [])
        approval = Path(plan["approval_source"])
        reply = "取消 Retro " + plan["preview_id"] if cancelled else "順便問一下進度"
        later = json.dumps({**user(reply, uuid="later-reply"), "sessionId": approval.stem})
        calls = self.received_stage(offer, cancel=(approval, later))
        actual = re.findall(r"(?:first|second) (?:question|answer)", "".join(body for call in calls for body in call["body"]))
        print("rolling-dispatch", cancelled, actual)
        self.assertEqual(sorted(actual), ["first answer", "first question", "second answer", "second question"])
        receipts = [self.transcript(item, self.report(item)) for item in offer["items"]]
        if cancelled:
          self.assertEqual(calls[0]["cancel_recheck"]["exit"], 2)
          self.assertIn("confirmation", calls[0]["cancel_recheck"]["result"]["error"])
          self.assertIn("confirmation", self.stage(path, "reading", code=2)["error"])
          self.assertIn("confirmation", self.validate(path, "reading", receipts, code=2)["error"])
          self.assertEqual(self.cli("preview", "--plan", path)["progress"]["validated_reading_units"], [])
        else:
          self.assertEqual(calls[0]["cancel_recheck"]["exit"], 0)
          self.assertEqual(calls[0]["cancel_recheck"]["result"]["items"], [])
          self.assertEqual(sorted(self.validate(path, "reading", receipts)["reusable_units"]),
                           sorted(item["unit"] for item in offer["items"]))

  def test_long_human_request_split_across_readers_keeps_exact_index_fragments(self):
    for count, shape in ((540, [2]), (710, [2, 1])):
      with self.subTest(lines=count):
        lines = [[f"event-{i}:{j:04d} " + "body text " * 13 for j in range(count)] for i in range(6)]
        rows = [(user if i % 2 == 0 else assistant)("\n".join(contents), uuid=f"{count}-{i}") for i, contents in enumerate(lines)]
        path, plan = self.prepare(rows)
        self.assertEqual([len(unit["pages"]) for unit in plan["sessions"][0]["shards"]], shape)
        issued = self.stage(path, "reading")
        calls = self.received_stage(issued)
        self.assertEqual(len(calls), len(shape))
        def observed(call, key):
          return [line for page in call[key] for line in page.split("\n") if line.startswith("event-")]
        for call in calls:
          self.assertEqual(observed(call, "index"), [line for line in observed(call, "body") if line[6] in "024"])
        self.assertEqual([line for call in calls for line in observed(call, "body")], [line for contents in lines for line in contents])
        self.assertEqual([line for call in calls for line in observed(call, "index")], [line for contents in lines[::2] for line in contents])
        receipts = [self.transcript(item, self.report(item)) for item in issued["items"]]
        result = self.validate(path, "reading", receipts)
        print("long-pages", count, shape, [len(observed(call, "index")) for call in calls], result["counts"])
        self.assertEqual(result["reusable_units"], [call["unit"] for call in calls])

  def test_overlapping_confirmed_batches_send_only_their_owned_source_to_receiver(self):
    first, second = self.overlapping_runs()
    offered = [self.stage(first, "reading"), self.stage(second, "reading")]
    actual = []
    for prepared in offered:
      calls = self.received_stage(prepared)
      actual.append({kind: sorted(set(re.findall(r"source [ABC]", "".join(text for c in calls for text in c[kind]))))
                     for kind in ("body", "index")})
    expected = [{"body": ["source A", "source B"], "index": ["source A", "source B"]},
                {"body": ["source C"], "index": ["source C"]}]
    print("receiver-by-source", json.dumps(actual), "expected", json.dumps(expected))
    self.assertEqual(actual, expected)
    taken_over = self.stage(first, "reading")
    self.assertEqual(self.received_stage(taken_over), [])
    self.assertTrue(taken_over["reading_gaps"])
    self.assertTrue(offered[1]["reading_gaps"])
    print("dispatch-and-amounts", json.dumps([{key: run[key] for key in ("reading_dispatch", "reading_gaps")} for run in offered]))

  def test_reading_dispatch_bounds_history_across_attempts_and_still_checks_the_tail(self):
    first, second = self.overlapping_runs()
    item, = self.stage(first, "reading")["items"]
    failed = self.transcript(item, self.report(item, status="partial"))
    self.validate(first, "reading", [failed], code=2)
    self.assertEqual(self.stage(first, "reading")["reading_dispatch"][0]["kind"], "confirmed-retry")
    history = first.parent / "canonical.json"
    shared = json.loads(history.read_text())
    archived = dict(shared["human"][0], session="archived", text="x" * 16384 + '📖 \\ }, ] "')
    env = {"HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.home / ".claude")}
    retro = self.retro()
    args = retro.parser().parse_args(["stage-args", "--plan", str(second), "--stage", "reading",
                                      "--approval-line", "2", "--reading-preview-only"])
    original_open = Path.open

    def measure(count):
      dump(history, {"archived": [archived] * count, **shared, "tail": []})
      reads = []

      def observe(path, *args, **kwargs):
        if path == history:
          reads.append(path)
        return original_open(path, *args, **kwargs)

      with patch.dict(os.environ, env), patch.object(Path, "open", observe):
        tracemalloc.start()
        try:
          offer = retro.stage_args(args)
          _, peak = tracemalloc.get_traced_memory()
        finally:
          tracemalloc.stop()
      deliveries = self.received_stage(offer)
      self.assertEqual(re.findall(r"source [ABC]", "".join(page for d in deliveries for page in d["body"])), ["source C"])
      self.assertTrue(offer["reading_gaps"])
      return peak, len(reads)

    baseline, _ = measure(0)
    peak, reads = measure(1024)
    self.assertLess(peak - baseline, history.stat().st_size // 2)
    self.assertEqual(reads, 1)
    with history.open("a") as handle:
      handle.write("!")
    blocked = self.stage(second, "reading")
    self.assertEqual(blocked["items"], [])
    self.assertEqual([gap["status"] for gap in blocked["reading_gaps"]], ["dispatch-evidence-unavailable"])

  def test_simultaneous_prepared_runs_and_same_run_takeover_have_one_receiver(self):
    self.source("human", [user("shared concurrent row", uuid="race")])
    batches = [self.prepare()[0], self.prepare()[0]]
    env = {**os.environ, "HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.home / ".claude")}
    args = [sys.executable, "-IB", str(SCRIPT), "stage-args", "--stage", "reading", "--approval-line", "2", "--plan"]
    children = [subprocess.Popen([*args, str(path)], text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
                for path in (*batches, batches[0])]
    offers = []
    for child in children:
      stdout, stderr = child.communicate(timeout=10)
      self.assertEqual(child.returncode, 0, stdout + stderr)
      offers.append(json.loads(stdout))
    actual = ["shared concurrent row" in "".join(text for item in self.received_stage(offer) for text in item["body"])
              for offer in offers]
    print("concurrent-receivers", json.dumps(actual), "owners", json.dumps([
      [claim["owner"] for claim in offer.get("reading_dispatch", [])] for offer in offers]))
    self.assertCountEqual(actual, [True, False, False])

  def test_changed_reading_reference_is_a_follow_up_through_finish(self):
    path, plan = self.prepare([user("one report")])
    (self.home / ".claude/references").unlink()
    references = [Path(p) for p in plan["references"]]
    for ref in references:
      ref.parent.mkdir(parents=True, exist_ok=True)
      ref.write_text("original instructions")
    item, = self.stage(path, "reading")["items"]
    folder = self.transcript(item, self.report(item))
    references[0].write_text("revised instructions")
    result = self.validate(path, "reading", [folder])
    self.assertTrue(result["units"][0]["pass"])
    warning, = result["open_items"]
    self.assertEqual(warning["unit"], item["unit"])
    self.assertIn("舊版說明", warning["problem"])
    references[0].write_text("another revision")
    self.finish_from_reading(path)
    self.assertIn(warning, json.loads((path.parent / "completion.json").read_text())["open_items"])

  def test_reading_dispatch_reuses_only_independently_validated_compatible_units(self):
    self.source("human", [user("usable source", uuid="kept")])
    first, plan = self.prepare()
    same, _ = self.prepare()
    different, _ = self.prepare(focus="different task")
    changed, _ = self.prepare()
    fixture_refs = self.home / ".claude/references"
    fixture_refs.unlink()
    references = [Path(path) for path in plan["references"]]
    for path in references:
      path.parent.mkdir(parents=True, exist_ok=True)
      path.write_text("method v1\n")
    item = self.stage(first, "reading")["items"][0]
    packet = json.loads(Path(item["packet_path"]).read_text())
    missing = self.transcript(item, self.report(item), omit=packet["request_index_pages"])
    self.assertTrue(self.validate(first, "reading", [missing])["open_items"])
    waiting = self.stage(same, "reading")
    self.assertEqual(self.received_stage(waiting), [])
    self.assertEqual(waiting["reused_units"], [])
    replacement = references[0].with_suffix(".new")
    replacement.write_text("method v1\n")
    replacement.replace(references[0])
    self.validate(first, "reading", [self.transcript(item, self.report(item))])
    result = self.stage(same, "reading")
    incompatible = self.stage(different, "reading")
    print("reuse-by-unit", json.dumps({"rescued": result["reused_units"], "different": incompatible["reused_units"]}))
    self.assertEqual(self.received_stage(result), [])
    self.assertEqual(result["reused_units"], ["s01-u01"])
    self.assertTrue(self.validate(same, "reading", [self.new_empty_transcripts()])["pass"])
    self.assertEqual(incompatible["reused_units"], [])
    self.assertEqual(self.received_stage(incompatible), [])
    self.assertTrue(incompatible["reading_gaps"])
    references[0].write_text("method v2\n")
    version_mismatch = self.stage(changed, "reading")
    self.assertEqual(version_mismatch["reused_units"], [])
    self.assertEqual(self.received_stage(version_mismatch), [])
    self.assertEqual([gap["status"] for gap in version_mismatch["reading_gaps"]], ["validation-unusable"])
    # Changed instructions prevent borrowing into a new plan, but do not void accepted work.
    self.assertEqual(self.stage(same, "reading")["reused_units"], ["s01-u01"])
    self.finish_from_reading(same)
    pending = json.loads((same.parent / "completion.json").read_text())["open_items"]
    self.assertIn("舊版說明", pending[0]["problem"])

  def test_reading_reuse_rechecks_the_receiving_snapshot_without_resending(self):
    old, new = "Earlier instructions", "Wait for publishing approval"
    request = user("Please check delivery", uuid="ask")
    loaded_at, acted_at = "2026-10-20T01:20:00Z", "2026-10-20T01:30:00Z"
    shared = {**call("shared-call", acted_at), "uuid": "shared-action"}
    tail = {**call("tail-call", acted_at), "uuid": "only-the-tail-is-new"}

    def claim(line, structured):
      dimensions = {"opportunity": "applicable", "behavior": "violated"} if structured else {}
      return {"issue_id": "delivery", "change_id": "rev", "outcome": "recurrence", **dimensions,
              "evidence": [{"session": "human", "source_line": line, "role": "action", "quote": "ls"}]}

    scenarios = ((new, new, False, True), (new, old, False, True), (old, new, False, True),
                 (new, old, True, True), (new, old, False, False))
    for before, after, has_tail, structured in scenarios:
      with self.subTest(before=before, after=after, has_tail=has_tail, structured=structured):
        case = RetroCLI()
        case.setUp()
        self.addCleanup(case.doCleanups)
        tracking = case.new("tracking.json")
        dump(tracking, {"changes": [{"id": "rev", "kind": "rule", "effective_time": "2026-10-20T01:10:00Z",
                                      "new_text": new, "source": {"path": "/fixture/RULES.md"}}]})
        first, _ = case.prepare([request, inst(before, loaded_at), shared], tracking_context=tracking)
        unit, = case.stage(first, "reading")["items"]
        case.validate(first, "reading", [case.transcript(unit, case.report(unit, tracking_observations=[claim(3, structured)]))])
        first_report = first.parent / "validated/s01-u01.json"
        receipt = first.parent / "validation-reading.json"
        original = first_report.read_bytes(), receipt.read_bytes()
        rows = [request, inst(after, loaded_at), shared, *([tail] if has_tail else [])]
        second, _ = case.prepare(rows, tracking_context=tracking)
        work = case.stage(second, "reading")
        deliveries = case.received_stage(work)
        if has_tail:
          body = "".join(text for delivery in deliveries for text in delivery["body"])
          self.assertEqual(len(deliveries), 1)
          self.assertIn("tail-call", body)
          self.assertNotIn("shared-call", body)
          unit, = work["items"]
          readback = case.transcript(unit, case.report(unit, tracking_observations=[claim(4, structured)]))
        else:
          self.assertEqual(deliveries, [])
          self.assertEqual(work["reused_units"], ["s01-u01"])
          readback = case.new_empty_transcripts()
        checked = case.validate(second, "reading", [readback])
        self.assertEqual(checked["reusable_units"], ["s01-u01"])
        reread, _ = case.prepare(rows, tracking_context=tracking, reread=True)
        control, = case.stage(reread, "reading")["items"]
        control_claims = [claim(3, structured), *([claim(4, structured)] if has_tail else [])]
        case.validate(reread, "reading", [case.transcript(control, case.report(control, tracking_observations=control_claims))])

        def outcomes(plan):
          observations = json.loads((plan.parent / "validated/s01-u01.json").read_text())["tracking_observations"]
          return [(event["observation_key"], event["loaded"], event["load_line"], event["event_time"], obs["outcome"])
                  for obs in observations for event in obs["events"]]

        loaded = "loaded" if after == new else "not_loaded"
        # A tracked run no longer keeps a reader's own "recurrence" when opportunity and behavior were left out; it used
        # to survive even on an event that loaded the old text (advisor review 2026-12-21, Codex 3).
        outcome = "recurrence" if structured and after == new else "unreviewed"
        keys = ["shared-call|rev", *(["tail-call|rev"] if has_tail else [])]
        expected = [(key, loaded, 2, acted_at, outcome) for key in keys]
        self.assertEqual(outcomes(reread), expected)
        self.assertEqual(outcomes(second), expected)
        self.assertEqual((first_report.read_bytes(), receipt.read_bytes()), original)

  def test_compatible_partial_overlap_combines_only_independently_validated_slices(self):
    first, second = self.overlapping_runs(same_start=True)
    a, = self.stage(first, "reading")["items"]
    prepared = self.stage(second, "reading")
    b, = prepared["items"]
    received = "".join(text for call in self.received_stage(prepared) for text in call["body"])
    self.assertEqual(re.findall(r"source [ABC]", received), ["source C"])
    answer_b = self.transcript(b, self.report(b, [{"id": b["unit"] + "-F1", "evidence": [
      {"session": "human", "source_line": 3, "quote": "source C"}]}]))
    partial = self.validate(second, "reading", [answer_b], code=2)
    self.assertEqual(partial["validated_slices"], ["s01-u01"])
    self.stage(second, "session-merge", code=2)
    answer_a = self.transcript(a, self.report(a, [{"id": a["unit"] + "-F1", "evidence": [
      {"session": "human", "source_line": 2, "quote": "source B"}]}]))
    self.validate(first, "reading", [answer_a])
    reopened = self.validate(second, "reading", [self.new_empty_transcripts()])
    self.assertEqual(reopened["reusable_units"], ["s01-u01"])
    normalized = json.loads((second.parent / "validated/s01-u01.json").read_text())
    sources = [(row["evidence"][0]["source_line"], row["evidence"][0]["quote"]) for row in normalized["findings"]]
    print("resumed-compatible-slices", json.dumps(sources))
    self.assertCountEqual(sources, [(2, "source B"), (3, "source C")])
    self.assertEqual(len({row["id"] for row in normalized["findings"]}), 2)
    self.assertEqual(self.stage(second, "reading")["items"], [])

  def new_empty_transcripts(self):
    path = self.new("empty-receipt")
    path.mkdir()
    return path

  def test_renewed_approval_does_not_accept_a_pre_cancel_dispatch(self):
    path, plan = self.prepare([user("first approval")])
    old, = self.stage(path, "reading")["items"]
    source = Path(plan["approval_source"])
    preview, approval = map(json.loads, source.read_text().splitlines())
    with source.open("a") as stream:
      for row in (user("取消 Retro", timestamp=plan["preview_at"], uuid="cancel"),
                  {**preview, "uuid": "shown-again"}, {**approval, "uuid": "renewed"}):
        stream.write(json.dumps({**row, "sessionId": source.stem}) + "\n")
    args = ["stage-args", "--stage", "reading", "--plan", path, "--approval-line", "5"]
    self.cli(*args)
    late = self.transcript(old, self.report(old))
    blocked = self.validate(path, "reading", [late], code=2)
    self.assertIn("confirmation", blocked["open_items"][0]["problem"])
    fresh, = self.cli(*args, "--reading-repair")["items"]
    self.assertTrue(self.validate(path, "reading", [self.transcript(fresh, self.report(fresh))])["pass"])

  def test_unconfirmed_delivery_and_cancelled_late_reader_do_not_pass_or_redispatch(self):
    path, plan = self.prepare([user("pending source", uuid="pending")])
    first = self.stage(path, "reading")
    self.assertEqual(len(self.received_stage(first)), 1)
    item = first["items"][0]
    self.validate(path, "reading", [self.new_empty_transcripts()], code=2)
    self.assertEqual(self.received_stage(self.stage(path, "reading")), [])
    approval = Path(plan["approval_source"])
    with approval.open("a", encoding="utf-8") as stream:
      stream.write(json.dumps({**user("取消 Retro " + plan["preview_id"], uuid="cancel"), "sessionId": approval.stem}) + "\n")
    late = self.transcript(item, self.report(item))
    blocked = self.validate(path, "reading", [late], code=2)
    self.assertFalse(blocked["pass"])
    self.stage(path, "reading", code=2)
    self.stage(path, "session-merge", code=2)

  def test_replaying_the_old_failed_receipt_does_not_authorize_another_retry(self):
    plan, _ = self.prepare([user("source for retry", uuid="retry")])
    first, = self.stage(plan, "reading")["items"]
    old = self.transcript(first, self.report(first, status="partial"))
    self.validate(plan, "reading", [old], code=2)
    retry = self.stage(plan, "reading")
    self.assertEqual(retry["reading_dispatch"][0]["kind"], "confirmed-retry")
    self.assertEqual(len(self.received_stage(retry)), 1)
    self.validate(plan, "reading", [old], code=2)
    take_over = self.stage(plan, "reading")
    self.assertEqual(self.received_stage(take_over), [])
    self.assertEqual(take_over["reading_gaps"][0]["status"], "awaiting-readback")
    latest = self.transcript(retry["items"][0], self.report(first))
    self.assertEqual(self.validate(plan, "reading", [old, latest])["reusable_units"], [first["unit"]])

  def test_reader_that_wrote_broken_json_gets_one_retry_instead_of_stalling_dispatch(self):
    for written in (True, False):
      with self.subTest(written=written):
        plan, _ = self.prepare([user("source for broken json", uuid="broken")], reread=True)
        first, = self.stage(plan, "reading")["items"]
        broken = '{"unit": "' + first["unit"] + '", "observation": "grep -c ""name"" got 1"}'
        folder = self.transcript(first, self.report(first), write=written)
        Path(first["report_path"]).write_text(broken, encoding="utf-8")
        if written:
          fixture = folder / "agent-fixture.jsonl"
          fixture.write_text(fixture.read_text().replace(json.dumps(json.dumps(self.report(first))), json.dumps(broken)))
        failed = self.validate(plan, "reading", [folder], code=2)
        self.assertIn("JSON parse error", failed["units"][0]["errors"][0])
        retry = self.stage(plan, "reading")
        if not written:
          # A file nobody in the receipts wrote is not a returned reader.
          self.assertEqual(retry["items"], [])
          self.assertEqual(retry["reading_gaps"][0]["status"], "awaiting-readback")
          continue
        self.assertEqual(retry["reading_dispatch"][0]["kind"], "confirmed-retry")
        self.assertEqual(len(self.received_stage(retry)), 1)
        self.validate(plan, "reading", [folder], code=2)
        self.assertEqual(self.stage(plan, "reading")["items"], [])
        fixed = self.transcript(retry["items"][0], self.report(first))
        self.assertEqual(self.validate(plan, "reading", [folder, fixed])["reusable_units"], [first["unit"]])

  def test_reading_names_nonempty_line_differences_for_wrong_text_and_wrong_page(self):
    plan, _ = self.prepare([user("first literal"), assistant("second literal")])
    item = self.stage(plan, "reading")["items"][0]
    packet = json.loads(Path(item["packet_path"]).read_text())
    body = packet["pages"][0]["path"]
    index = packet["request_index_pages"][0]
    fake = self.transcript(item, self.report(item))
    path = fake / "agent-fixture.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    # Independent oracle: in both inputs first literal is the nonempty text following the source header.
    self.assertIn("\nfirst literal\n", Path(body).read_text())
    self.assertIn("\nfirst literal\n", Path(index).read_text())
    for row in rows:
      for block in row["message"]["content"]:
        if block.get("tool_use_id", "").startswith("read-0-"):
          block["content"] = block["content"].replace("2\tfirst literal", "2\twrong literal")
        if block.get("id", "").startswith("read-1-"):
          block["input"]["file_path"] = str(self.root / Path(index).name)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    units = self.validate(plan, "reading", [fake])["units"]
    print("read-differences", json.dumps(units, ensure_ascii=False))
    self.assertEqual(units[0]["read_gaps"], [
      {"kind": "body", "path": body, "missing_lines": [2]},
      {"kind": "index", "path": index, "missing_lines": [1, 2, 4]},
    ])

  def test_overlapping_explicit_reread_is_separately_counted(self):
    first, second = self.overlapping_runs(reread=True)
    baseline = self.stage(first, "reading")
    self.assertEqual(len(self.received_stage(baseline)), 1)
    again = self.stage(second, "reading")
    actual = "".join(fragment for item in self.received_stage(again) for fragment in item["body"])
    self.assertIn("source B", actual)
    self.assertIn("source C", actual)
    self.assertEqual(again["reading_dispatch"][0]["kind"], "explicit-reread")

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
    self.assertTrue(self.validate(path, "reading", [no_index])["open_items"])
    good = self.transcript(item, self.report(item))
    self.validate(path, "reading", [good])
    self.assertEqual(self.stage(path, "reading")["items"], [])

  def test_reading_retry_reports_whether_the_assigned_report_exists_now(self):
    for exists in (True, False):
      with self.subTest(report_exists=exists):
        path, _ = self.prepare([user()], reread=True)
        item = self.stage(path, "reading")["items"][0]
        report_path = Path(item["report_path"])
        transcript = self.transcript(item, self.report(item, status="partial"))
        self.validate(path, "reading", [transcript], code=2)
        if not exists:
          report_path.unlink()
        retry = self.stage(path, "reading")
        self.assertEqual(retry["items"][0]["report_path"], str(report_path))
        failure = retry["failures"][0]
        self.assertEqual(failure["unit"], item["unit"])
        self.assertIs(failure.get("report_exists"), exists)
        self.assertEqual(retry["reading_dispatch"][0]["kind"], "confirmed-retry")
        self.assertEqual(self.stage(path, "reading")["items"], [])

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
        self.assertEqual(bool(self.validate(path, "reading", [folder])["open_items"]), not valid)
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
    self.assertEqual(len(self.validate(path, "reading", [self.transcript(item, report)])["open_items"]), 2)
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
      self.assertEqual(bool(self.validate(path, "reading", [folder])["open_items"]), not valid)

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

  def test_retry_reader_that_rereads_every_page_and_edits_in_place_is_the_reader_of_record(self):
    for rereads in (True, False):
      with self.subTest(rereads=rereads):
        plan, _ = self.prepare([user("source for an in-place retry", uuid="inplace")], reread=True)
        first, = self.stage(plan, "reading")["items"]
        page = json.loads(Path(first["packet_path"]).read_text())["pages"][0]["path"]
        draft = self.report(first, limitations=["first pass"])
        original = self.transcript(first, draft, omit=[page])
        failed = self.validate(plan, "reading", [original], code=2)
        self.assertTrue(failed["units"][0]["errors"][0].startswith("unread lines"))
        retry = self.stage(plan, "reading")
        self.assertEqual(retry["reading_dispatch"][0]["kind"], "confirmed-retry")
        self.assertEqual(len(self.received_stage(retry)), 1)
        final = self.report(first, limitations=["second pass"])
        repair = self.transcript(retry["items"][0], final, write=False, reads=None if rereads else [])
        agent = repair / "agent-fixture.jsonl"
        rows = [json.loads(line) for line in agent.read_text().splitlines() if line.strip()]
        rows += [assistant([{"type": "tool_use", "id": "edit", "name": "Edit", "input": {
          "file_path": first["report_path"], "old_string": "first pass", "new_string": "second pass"}}]),
          user([{"type": "tool_result", "tool_use_id": "edit", "content": "edited"}])]
        agent.write_text("\n".join(json.dumps(row) for row in rows))
        if not rereads:
          # An editor that read nothing leaves the first writer's gaps standing.
          self.validate(plan, "reading", [original, repair], code=2)
          continue
        passed = self.validate(plan, "reading", [original, repair])
        self.assertEqual(passed["reusable_units"], [first["unit"]])
        validation = json.loads((plan.parent / "validation-reading.json").read_text())
        self.assertEqual(validation["units"][0]["agent"], str(agent))

  def test_bad_json_quote_timestamp_null_partial_and_absent_write_fail(self):
    path, _ = self.prepare([user("literal evidence")])
    item = self.stage(path, "reading")["items"][0]
    base = {"id": item["unit"] + ":f", "evidence": [{"session": "human", "source_line": 1, "quote": "literal evidence"}]}
    bad_quote = json.loads(json.dumps(base))
    bad_quote["evidence"][0]["quote"] = "literal fabricated evidence"
    bad_time = json.loads(json.dumps(base))
    bad_time["evidence"][0]["event_time"] = OLD
    for report in [None, self.report(item, status="partial"), self.report(item, findings=[] , status="failed"),
                   {"session": item["session"], "unit": item["unit"], "status": "complete"}]:
      with self.subTest(report=report):
        folder = self.transcript(item, report)
        self.validate(path, "reading", [folder], code=2)
    for record in (bad_quote, bad_time):
      result = self.validate(path, "reading", [self.transcript(item, self.report(item, [record]))])
      self.assertEqual(result["open_items"][0]["record_id"], record["id"])
      validated = json.loads(Path(result["validation_path"]).read_text())["units"][0]["report"]
      self.assertTrue(validated["findings"][0]["unconfirmed"])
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
    # The only successful body Read returned the footer alone.
    self.assertIn("unread lines", self.validate(path, "reading", [folder], code=2)["open_items"][0]["problem"])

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
    # A changed model is a new plan: the old approval no longer covers it, so reading needs a fresh preview first.
    self.assertIn("reading confirmation", self.stage(path, "reading", code=2)["error"])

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
    folder = self.transcript(merge, report)
    self.assertTrue(self.validate(path, "session-merge", [folder])["open_items"])
    report["dispositions"] = [{"source_finding_id": key, "disposition": "merged", "reason": "same cause"} for key in ids]
    # Tracking is carried by the program. Missing counterevidence marks only its pattern.
    folder = self.transcript(merge, report)
    self.assertTrue(self.validate(path, "session-merge", [folder])["open_items"])
    report["tracking_observations"] = [{"issue_id": "iss-1", "change_id": "chg-1", "outcome": "unreviewed"}]
    folder = self.transcript(merge, report)
    self.assertTrue(self.validate(path, "session-merge", [folder])["open_items"])
    report["patterns"][0]["counterevidence"] = "bounded counterevidence"
    folder = self.transcript(merge, report)
    self.validate(path, "session-merge", [folder])
    cross = self.stage(path, "cross")["items"][0]
    sid = report["patterns"][0]["id"]
    cross_report = self.report(cross, patterns=[{"id": "P1", "source_finding_ids": [sid], "evidence": evidence,
      "counterevidence": "bounded counterevidence"}],
      tracking_observations=[{"issue_id": "iss-1", "change_id": "chg-1", "outcome": "unreviewed"}], dispositions=[])
    folder = self.transcript(cross, cross_report)
    self.assertTrue(self.validate(path, "cross", [folder])["open_items"])
    cross_report["dispositions"] = [{"source_record_id": sid, "disposition": "kept", "reason": "relevant"}]
    folder = self.transcript(cross, cross_report)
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
    self.assertTrue(self.validate(path, "verify", dirs)["open_items"])
    dirs = []
    for critic in critics:
      verdict = {"pattern_id": "P1", "verdict": "UNCERTAIN", "evidence": evidence}
      dirs.append(self.transcript(critic, self.report(critic, verdicts=[verdict]),
        reads=critic["input_reports"] + critic["source_documents"]))
    self.validate(path, "verify", dirs)
    measured = {critic["unit"]: self.usage_receipt(folder, critic["unit"], tokens=tokens)
                for critic, folder, tokens in zip(critics, dirs, (19, 23), strict=True)}
    self.assertEqual({unit: (usage["totals"]["input"], usage["agent_count"], usage["billing"])
                      for unit, usage in measured.items()}, {"verify-source": (19, 1, False), "verify-current": (23, 1, False)})
    print("metering main-item review", {unit: usage["totals"] for unit, usage in measured.items()})
    self.cli("finish", "--plan", path, code=2)
    (path.parent / "final.md").write_text("Verified local report")
    self.cli("finish", "--plan", path)
    completion = json.loads((path.parent / "completion.json").read_text())
    self.assertTrue(completion["validation_pass"])
    self.assertEqual(completion["cutoff"], "2026-10-20T04:00:00Z")

  def test_unmerged_long_session_is_selected_again_even_if_too_large_to_dispatch(self):
    self.source("short", [user("brief")])
    self.source("long", [user("many pages"), assistant("x" * 850000)])
    for oversized in (False, True):
      with self.subTest(oversized=oversized):
        self.reports = self.new("history")
        self.reports.mkdir()
        inv, _ = self.coverage_inventory(NOW)
        path, _ = self.coverage_plan(inv, "day")
        reports = {"long": {"limitations": ["y" * 800000]}} if oversized else {}
        self.read_pass(path, reports=reports)
        self.assertEqual(len(self.stage(path, "session-merge")["items"]), 0 if oversized else 1)
        self.finish_from_reading(path)
        _, preview = self.coverage_inventory("2026-10-22T12:00:00Z")
        self.assertEqual(preview["coverage"]["selected_sessions"], ["long"])
        self.assertEqual(json.loads((path.parent / "completion.json").read_text())["unread_sessions"], ["long"])

  def test_missing_merge_and_unread_aggregate_do_not_discard_a_short_session(self):
    self.source("brief", [user("one small conversation")])
    path, _ = self.prepare([user("long conversation"), assistant("x" * 850000)])
    self.read_pass(path)
    merge, = self.stage(path, "session-merge")["items"]
    result = self.validate(path, "session-merge", [])
    self.assertFalse(result["units"][0]["pass"])
    self.assertEqual(result["open_items"][0]["unit"], merge["unit"])
    cross, = self.stage(path, "cross")["items"]
    short, = cross["input_reports"]
    self.assertEqual(json.loads(Path(short).read_text())["session"], "brief")
    report = self.report(cross, patterns=[], dispositions=[])
    unread = self.validate(path, "cross", [self.transcript(cross, report, reads=[])], code=2)
    self.assertIn("did not read", unread["open_items"][0]["problem"])
    self.validate(path, "cross", [self.transcript(cross, report)])
    critics = self.stage(path, "verify")["items"]
    self.validate(path, "verify", [self.transcript(c, self.report(c), reads=c["input_reports"]) for c in critics])
    (path.parent / "final.md").write_text("Short session only")
    self.cli("finish", "--plan", path)
    self.assertEqual(json.loads((path.parent / "completion.json").read_text())["open_items"], result["open_items"])

  def test_revalidated_bad_source_cannot_reuse_a_clean_cross_receipt(self):
    path, cross, report, _ = self.main_item_round()
    self.assertEqual(self.cross_errors(path, cross, report), "")
    reading = json.loads((path.parent / "validation-reading.json").read_text())
    original = reading["units"][0]
    revised = original["original_report"]
    revised["findings"][0]["evidence"][0]["quote"] = "never occurred"
    item = original["reading_item"]
    changed = self.validate(path, "reading", [self.transcript(item, revised)])
    self.assertTrue(changed["open_items"])
    self.assertIn("source issues changed", self.stage(path, "verify", code=2)["error"])
    self.assertEqual(self.stage(path, "cross")["reused_units"], [])
    self.assertIn("unconfirmed source", self.cross_errors(path, cross, report))

  def test_zero_findings_is_valid_and_missing_inputs_are_not_zero(self):
    path, _ = self.prepare([user()])
    self.read_pass(path)
    self.validate(path, "session-merge", [])
    cross = self.stage(path, "cross")["items"][0]
    empty = self.report(cross, patterns=[], secondary_patterns=[], dispositions=[])
    folder = self.transcript(cross, empty)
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

  def test_report_sources_match_distinguishes_default_and_explicit_projects(self):
    retro = self.retro()
    root = Path.home() / ".claude/projects"
    scope = {"projects_root": str(root.resolve())}
    plan = {"coverage": {"scope": scope}}
    self.assertTrue(retro.report_sources_match(plan, root))
    self.assertFalse(retro.report_sources_match(plan, None))
    scope["include_other_roots"] = True
    self.assertTrue(retro.report_sources_match(plan, None))
    self.assertFalse(retro.report_sources_match(plan, root))

  def test_session_jsonl_reexports_the_ccsi_deduplicator(self):
    from types import ModuleType
    library = ModuleType("ccsi_transcripts")
    library.dedupe_codex_rollouts = object()
    spec = importlib.util.spec_from_file_location("fixture_session_jsonl", SCRIPT.with_name("session_jsonl.py"))
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, {"ccsi_transcripts": library}):
      spec.loader.exec_module(module)
    self.assertIs(module.dedupe_codex_rollouts, library.dedupe_codex_rollouts)

  def test_project_last_success_uses_matching_scope(self):
    self.source("human", [user()])
    completed_window(self.reports / "project/completion.json", self.projects, OLD, "2026-10-19T00:00:00Z",
                     projects=[(self.projects / "work").resolve()])
    inventory, _ = self.inventory()
    summary = self.cli("prepare", "--inventory", inventory, "--out", self.new("project-run"),
      "--window", "last-success", "--project", self.projects / "work")
    self.assertEqual(summary["window"]["window_start"], "2026-10-19T00:00:00Z")

  def test_bad_line_keeps_progress_for_readable_events_and_retries_only_the_repaired_line(self):
    source = self.source("human", [user("first", uuid="first"), assistant("last", uuid="last")])
    first, last = source.read_bytes().splitlines()
    source.write_bytes(b"\n".join([first, b"\xff", last]) + b"\n")
    inv, _ = self.coverage_inventory(NOW)
    path, _ = self.coverage_plan(inv, "day")
    self.coverage_finish(path)
    receipt = json.loads((path.parent / "completion.json").read_text())
    self.assertIn("invalid-utf8", [item["problem"] for item in receipt["open_items"]])
    _, preview = self.coverage_inventory("2026-10-22T12:00:00Z")
    self.assertEqual(preview["coverage"]["selected_sessions"], [])
    fixed = json.dumps({**assistant("repaired", uuid="middle"), "sessionId": "human"}).encode()
    source.write_bytes(b"\n".join([first, fixed, last]) + b"\n")
    inv, _ = self.coverage_inventory("2026-10-22T12:00:00Z")
    again, _ = self.coverage_plan(inv, "last-success")
    rows = json.loads((again.parent / "canonical.json").read_text())["human"]
    self.assertEqual([row["source_line"] for row in rows if row["scope"] == "window"], [2])

  def test_source_parse_gaps_remain_open_without_discarding_readable_events(self):
    source = self.source("human", [user(), {"type": "assistant", "message": {"content": "missing timestamp"}}])
    with source.open("a") as handle:
      handle.write("{broken\n")
    path, plan = self.prepare()
    self.assertTrue(plan["sessions"][0]["limitations"])
    self.read_pass(path)
    self.validate(path, "session-merge", [])
    cross = self.stage(path, "cross")["items"][0]
    folder = self.transcript(cross, self.report(cross, patterns=[], dispositions=[]))
    self.validate(path, "cross", [folder])
    critics = self.stage(path, "verify")["items"]
    dirs = [self.transcript(c, self.report(c, findings=[]), reads=c["input_reports"]) for c in critics]
    self.validate(path, "verify", dirs)
    (path.parent / "final.md").write_text("Report of the readable excerpt only")
    self.cli("finish", "--plan", path)
    completion = json.loads((path.parent / "completion.json").read_text())
    self.assertNotIn("unread_sessions", completion)
    self.assertEqual(sorted(row["source_lines"] for row in completion["open_items"]), [[2], [3]])
    self.assertEqual({x["problem"] for x in completion["open_items"]},
                     {"activity-without-timestamp", "invalid-record-or-timestamp"})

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
    folder = self.transcript(cross, cross_report)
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
    self.assertEqual(self.validate(path, "reading", [first_dir])["open_items"][0]["unit"], "s01-u02")
    progress = self.cli("preview", "--plan", path)["progress"]
    self.assertEqual(progress["validated_reading_units"], ["s01-u01"])
    self.assertEqual(progress["reading_validation"], "partial-or-failed")
    self.assertIsNone(progress["completion_path"])
    refreshed = self.stage(path, "reading")
    # Nothing new to send while s01-u02 awaits readback: no script is written, so nothing can be dispatched (F24).
    self.assertEqual(refreshed["items"], [])
    self.assertIsNone(refreshed["workflow_script_path"])
    self.assertEqual([(gap["unit"], gap["status"]) for gap in refreshed["reading_gaps"]], [("s01-u02", "awaiting-readback")])
    second_dir = self.transcript(out["items"][1], self.report(out["items"][1]))
    self.assertEqual(self.validate(path, "reading", [first_dir, second_dir])["reusable_units"], ["s01-u01", "s01-u02"])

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


  def cross_case(self, with_findings=False, *, with_tracking=True, tracking_context=None, structured=False):
    """Reading validated for three small sessions; returns what a cross writer would see.

    structured=True writes opportunity and behavior like current readers do; only those observations resolve events
    from the frozen snapshot, so lifecycle tests around the snapshot need them.
    """
    for name, records in CROSS_SESSIONS.items():
      self.source(name, records())
    path, _ = self.prepare(concurrency=3, **({"tracking_context": tracking_context} if tracking_context else {}))
    items = {item["session"]: item for item in self.stage(path, "reading")["items"]}
    dirs = []
    for name, observations in CROSS_READINGS.items():
      findings = []
      if with_findings:
        findings = [{"id": items[name]["unit"] + "-F1", "evidence": [{"session": name, "source_line": 2, "quote": "ls"}],
                     "counterevidence": "bounded"}]
      if structured:
        observations = [{**obs, **STRUCTURED_TRACKING[obs["outcome"]]} for obs in observations]
      dirs.append(self.transcript(items[name], self.report(items[name], findings,
        tracking_observations=observations if with_tracking else [])))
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

  def cross_errors(self, path, cross, report, code=0):
    result = self.validate(path, "cross", [self.transcript(cross, report)], code=code)
    self.assertEqual(bool(result["open_items"]), bool(result["units"][0]["errors"]))
    return " | ".join(error for unit in result["units"] for error in unit["errors"])

  def main_item_round(self, fake_quote=False):
    roots = {
      "exact": ("abcd", None, "unknown"), "over": ("abcde", None, "unknown"),
      "open": ("bc", "open", "unknown"), "held": ("a", "held", "unknown"),
      "loss": ("b", None, "red_line"), "delivery": ("acde", None, "red_line"),
      "blocked": ("abcd", None, "harmless"), "too_few": ("abc", None, "red_line"),
      "declined": ("abcde", "declined", "unknown"), "approved": ("abcde", "approved", "unknown"),
      "held_overlap": ("a", "held_overlap", "unknown"), "open_once": ("a", "open_once", "unknown"),
      "open_overlap": ("ab", "open_overlap", "unknown"), "excluded": ("abcde", None, "red_line"),
    }
    observations = {}
    for session in "abcde":
      rows = [user("Review the synthetic task journal")]
      observations[session] = {}
      for name, (sessions, _, outcome) in roots.items():
        if session not in sessions and name != "too_few":
          continue
        actual = session in sessions
        text = ("Ran operation " if actual else "Repeating the earlier note about ") + name
        point = {"session": session, "source_line": len(rows) + 1, "quote": text,
                 "role": "action" if actual else "retelling"}
        rows.append(assistant(text))
        observations[session][name] = {"status": "unresolved", "evidence": [point], "outcome_fact": outcome,
          "irreversible_data_loss": name == "loss",
          "category": "credential_or_redaction" if name == "excluded" else "delivery"}
      self.source(session, rows)
    path, _ = self.prepare(concurrency=5)
    def issue(name, decision, history, since=()):
      return {"id": name, "title": name, "decision": decision, "source_sessions": list(history),
              "sessions_since_decision": list(since)}
    dump(path.parent / "issue-sessions.json", {"issues": [
      issue("open", None, ["b", "old-1", "old-2"]), issue("held", "hold", ["pre-hold", "post-hold"], ["post-hold"]),
      issue("held_overlap", "hold", ["pre-hold", "a"], ["a"]), issue("open_once", None, ["past-1", "past-2", "past-3"]),
      issue("open_overlap", None, ["a", "b", "past"]), issue("approved", "approve", ["past"]),
      issue("declined", "decline", ["past"]),
    ]})
    dirs = []
    inputs = {name: [] for name in roots}
    for item in self.stage(path, "reading")["items"]:
      findings = []
      for index, (name, finding) in enumerate(observations[item["session"]].items(), 1):
        finding["id"] = f"{item['unit']}-F{index}"
        reading = copy.deepcopy(finding)
        if fake_quote and item["session"] == "a" and name == "exact":
          reading["evidence"][0]["quote"] = "never occurred in this conversation"
        findings.append(reading)
        inputs[name].append(finding)
      dirs.append(self.transcript(item, self.report(item, findings)))
    self.validate(path, "reading", dirs)
    self.validate(path, "session-merge", [])
    cross, = self.stage(path, "cross")["items"]
    def group(id_, name):
      return {"id": id_, "observation": name, "matched_issue_id": roots[name][1],
        "irreversible_data_loss": name == "loss", "environment_change_candidate": "Proposed guard; undecided",
        "source_sessions": ["invented"], "source_finding_ids": [r["id"] for r in inputs[name]],
        "evidence": [r["evidence"][0] for r in inputs[name]]}
    report = self.report(cross,
      patterns=[group(f"P{n}", name) for n, name in enumerate(("exact", "over", "open", "held", "loss", "delivery"), 1)],
      secondary_patterns=[group(f"S{n}", name) for n, name in enumerate(
        ("too_few", "declined", "approved", "held_overlap", "open_once", "open_overlap"), 1)],
      low_harm_deferred=[{**group("L1", "blocked"), "downgrade_criterion": "N1",
                          "positive_no_harm_evidence": "The guard stopped each write before any effect."}],
      dispositions=[{"id": row["id"], "verdict": "rejected" if name == "excluded" else "merged",
                     "reason": "retro 不處理憑證與遮敏" if name == "excluded" else "one shared mechanism per root"}
                    for name, group_rows in inputs.items() for row in group_rows])
    return path, cross, report, group

  def test_fake_quote_and_missing_check_finish_without_promoting_evidence(self):
    path, cross, report, _ = self.main_item_round(fake_quote=True)
    run = path.parent
    reading = json.loads((run / "validation-reading.json").read_text())
    problem, = reading["open_items"]
    self.assertIn("never occurred", problem["problem"])
    first = json.loads((run / "validated" / (problem["unit"] + ".json")).read_text())["findings"]
    self.assertTrue(first[0]["unconfirmed"])
    self.assertNotIn("unconfirmed", first[1])
    self.assertIn("unconfirmed source", self.cross_errors(path, cross, report))
    stored = json.loads((run / "validated/cross-session.json").read_text())
    self.assertEqual([r["id"] for r in stored["patterns"] if r.get("unconfirmed")], ["P1"])
    guard = run / "guard.txt"
    guard.write_text("Active guard")
    dirs = []
    for seat in self.stage(path, "verify")["items"]:
      current = seat["unit"] == "verify-current"
      verdicts = [{"pattern_id": row["id"], "verdict": "CONFIRMED", "evidence": row["evidence"][:1],
                   **({"current_evidence": [{"path": str(guard), "line": 1}]} if current else {})}
                  for row in report["patterns"] if not (current and row["id"] == "P2")]
      dirs.append(self.transcript(seat, self.report(seat, verdicts=verdicts),
                                  reads=seat["input_reports"] + seat["source_documents"] + [guard]))
    verify = self.validate(path, "verify", dirs)
    self.assertIn("P2", [entry["record_id"] for entry in verify["open_items"]])
    (run / "final.md").write_text("Four checked items, two pending")
    result = self.cli("finish", "--plan", path)
    self.assertEqual(set(result["main_item_review"]["decision_questions"]), {"P3", "P4", "P5", "P6"})
    pending = json.loads((run / "completion.json").read_text())["open_items"]
    self.assertIn(problem, pending)
    self.assertIn(verify["open_items"][0], pending)
    packet = self.new("packet.json")
    store = self.new("store")
    store.mkdir()
    self.accumulation_cli("retro-import.py", "--run", run, "--out", packet, "--store", store)
    imported = json.loads(packet.read_text())
    self.assertEqual({r["pattern_id"] for r in imported["event_proposals"]}, {"P3", "P4", "P5", "P6"})
    self.accumulation_cli("retro-store.py", "--store", store, "ingest", "--packet", packet, "--apply")
    index = self.new("index")
    self.accumulation_cli("retro-store.py", "--store", store, "issue-index", "--out-dir", index)
    sessions = {row["id"].split(":")[-1]: row["source_sessions"] for row in json.loads((index / "issue-sessions.json").read_text())["issues"]}
    self.assertNotIn("P1", sessions)
    self.assertEqual(sessions["P2"], [])
    self.assertTrue(sessions["P5"])

  def test_verified_irreversible_loss_cannot_leave_through_a_disposition(self):
    # Advisor review 2026-12-21 (Codex 7): the top-level rejected list was checked for surfacing items, but a plain
    # disposition marked rejected was not, and the batch template sends most rejections that way (989 in the first run).
    path, cross, report, group = self.main_item_round()
    self.cross_errors(path, cross, report, code=0)
    loss = set(group("P5", "loss")["source_finding_ids"])
    dropped = copy.deepcopy(report)
    dropped["patterns"] = [row for row in dropped["patterns"] if row["observation"] != "loss"]
    for row in dropped["dispositions"]:
      if row["id"] in loss:
        row.update(verdict="rejected", reason="one-off incident, already resolved")
    self.assertIn("irreversible", self.cross_errors(path, cross, dropped))

  def test_main_item_gate_uses_actions_and_historical_union_before_harm_triage(self):
    path, cross, report, group = self.main_item_round()
    for name in ("too_few", "declined", "approved", "held_overlap", "open_once", "open_overlap"):
      with self.subTest(name=name):
        wrong = copy.deepcopy(report)
        wrong["secondary_patterns"] = [row for row in wrong["secondary_patterns"] if row["observation"] != name]
        wrong["patterns"].append(group("P7", name))
        errors = self.cross_errors(path, cross, wrong)
        self.assertIn("main-item threshold", errors)
    wrongly_deferred = copy.deepcopy(report)
    wrongly_deferred["patterns"].pop()
    wrongly_deferred["low_harm_deferred"].append({**group("L2", "delivery"), "downgrade_criterion": "N1",
                                                 "positive_no_harm_evidence": "Claim contradicted by original impact"})
    self.assertIn("non-harmless outcome_fact", self.cross_errors(path, cross, wrongly_deferred))
    below_but_harmless = copy.deepcopy(report)
    below_but_harmless["low_harm_deferred"][0]["source_finding_ids"].pop()
    dropped = next(row for row in below_but_harmless["dispositions"] if row["id"] not in {
      key for section in ("patterns", "low_harm_deferred", "secondary_patterns")
      for record in below_but_harmless[section] for key in record["source_finding_ids"]} and row["verdict"] != "rejected")
    dropped.update(verdict="rejected", reason="one record removed in this probe")
    self.assertIn("main-item threshold", self.cross_errors(path, cross, below_but_harmless))
    wrong_exclusion = copy.deepcopy(report)
    entry = group("P7", "excluded")
    wrong_exclusion["patterns"].append(entry)
    for row in wrong_exclusion["dispositions"]:
      if row["id"] in entry["source_finding_ids"]:
        row.update(verdict="kept", reason="intentionally wrong exclusion")
    self.assertIn("credential or redaction", self.cross_errors(path, cross, wrong_exclusion, code=2))
    self.cross_errors(path, cross, report, code=0)
    saved = json.loads((path.parent / "validated/cross-session.json").read_text())
    self.assertEqual({r["observation"]: r["source_sessions"] for r in saved["patterns"] + saved["secondary_patterns"]}, {
      "exact": ["a", "b", "c", "d"], "over": ["a", "b", "c", "d", "e"], "open": ["b", "c"], "held": ["a"],
      "loss": ["b"], "delivery": ["a", "c", "d", "e"], "too_few": ["a", "b", "c"],
      "declined": ["a", "b", "c", "d", "e"], "approved": ["a", "b", "c", "d", "e"],
      "held_overlap": ["a"], "open_once": ["a"], "open_overlap": ["a", "b"]})

  def test_main_item_requires_mechanism_or_original_irreversible_loss(self):
    path, cross, report, group = self.main_item_round()
    invented_mechanism = copy.deepcopy(report)
    invented_mechanism["patterns"][0].pop("environment_change_candidate")
    false_exception = copy.deepcopy(report)
    false_exception["secondary_patterns"].pop(0)
    false_exception["patterns"].append({**group("P7", "too_few"), "irreversible_data_loss": True})
    for expected, invalid in (("repairable mechanism", invented_mechanism), ("original irreversible-loss evidence", false_exception)):
      with self.subTest(expected=expected):
        self.assertIn(expected, self.cross_errors(path, cross, invalid))
    self.cross_errors(path, cross, report, code=0)

  def test_binary_critic_evidence_only_marks_the_affected_verdict(self):
    path, cross, report, _ = self.main_item_round()
    self.cross_errors(path, cross, report)
    source, current = self.stage(path, "verify")["items"]
    binary = path.parent / "binary.dat"
    binary.write_bytes(b"\xff\x80")
    receipts = []
    for item in (source, current):
      rows = [{"pattern_id": row["id"], "verdict": "UNCERTAIN", "evidence": row["evidence"][:1]}
              for row in report["patterns"]]
      if item == source:
        rows[0]["evidence"].append({"path": str(binary), "quote": "missing"})
      else:
        rows[0].update(verdict="CONFIRMED", current_evidence=[{"path": str(binary), "line": 1}])
      receipts.append(self.transcript(item, self.report(item, verdicts=rows),
                                      reads=item["input_reports"] + item["source_documents"]))
    result = self.validate(path, "verify", receipts)
    self.assertEqual(result["counts"]["passed"], 2)
    self.assertEqual([entry["record_id"] for entry in result["open_items"]], ["P1", "P1"])
    for item in (source, current):
      rows = json.loads((path.parent / "validated" / (item["unit"] + ".json")).read_text())["verdicts"]
      self.assertEqual([row["pattern_id"] for row in rows if row.get("unconfirmed")], ["P1"])

  def test_failed_or_partial_critic_never_supplies_a_decision(self):
    path, cross, report, _ = self.main_item_round()
    self.cross_errors(path, cross, report)
    source, current = self.stage(path, "verify")["items"]
    guard = self.new("guard")
    guard.write_text("still active")
    verdicts = [{"pattern_id": row["id"], "verdict": "CONFIRMED", "evidence": row["evidence"][:1]}
                for row in report["patterns"]]
    valid = self.transcript(current, self.report(current, verdicts=[
      {**row, "current_evidence": [{"path": str(guard), "line": 1}]} for row in verdicts]),
      reads=current["input_reports"] + current["source_documents"] + [guard])
    for status in ("failed", "partial"):
      with self.subTest(status=status):
        failed = self.transcript(source, self.report(source, verdicts=verdicts, status=status),
                                 reads=source["input_reports"] + source["source_documents"])
        result = self.validate(path, "verify", [failed, valid])
        review = self.cli("review-results", "--plan", path)
        self.assertEqual(review["decision_questions"], [])
        self.assertTrue(all(row["source_check"] is None and row["current_check"] for row in review["main_items"]))
        self.assertEqual(result["counts"]["passed"], 1)

  def test_review_results_keep_six_items_and_request_only_five_after_dual_receipts(self):
    path, cross, report, _ = self.main_item_round()
    self.cross_errors(path, cross, report, code=0)
    run = path.parent
    staged = self.stage(path, "verify")
    source, current = staged["items"]
    self.assertEqual((source["unit"], current["unit"]), ("verify-source", "verify-current"))
    present = run / "active-guard.txt"
    present.write_text("The existing guard has not yet been updated.\n", encoding="utf-8")
    def receipt(item, patterns, check_current):
      rows = []
      for pattern in patterns:
        verdict = {"pattern_id": pattern["id"], "verdict": "CONFIRMED", "evidence": pattern["evidence"][:1]}
        if check_current:
          verdict["current_evidence"] = [{"path": str(present), "line": 1, "observation": "still active"}]
        rows.append(verdict)
      return self.transcript(item, self.report(item, verdicts=rows),
        reads=item["input_reports"] + item["source_documents"] + ([present] if check_current else []))
    source_dir = receipt(source, report["patterns"], False)
    current_incomplete = receipt(current, report["patterns"][:5], True)
    result = self.validate(path, "verify", [source_dir, current_incomplete])
    self.assertEqual([entry["record_id"] for entry in result["open_items"]], ["P6"])
    (run / "final.md").write_text("A synthetic narrative", encoding="utf-8")
    self.cli("finish", "--plan", path, "--check-only")
    partial = self.cli("review-results", "--plan", path)
    self.assertEqual(partial["status"], "partial")
    self.assertEqual(partial["decision_questions"], ["P5", "P2", "P1", "P3", "P4"])
    self.assertIsNone(partial["main_items"][5]["current_check"])
    self.assertEqual([row["source_check"]["verdict"] for row in partial["main_items"]], ["CONFIRMED"] * 6)
    current_dir = receipt(current, report["patterns"], True)
    self.validate(path, "verify", [source_dir, current_dir])
    summary = self.cli("review-results", "--plan", path)
    self.assertEqual(summary["status"], "complete")
    self.assertEqual([(r["id"], r["source_check"]["verdict"], r["current_check"]["current_evidence"][0]["observation"])
                      for r in summary["main_items"]], [(f"P{i}", "CONFIRMED", "still active") for i in range(1, 7)])
    self.assertEqual(summary["decision_questions"], ["P5", "P2", "P1", "P3", "P6"])
    self.assertEqual(summary["decision_summary"], ["P4"])
    open_item = summary["main_items"][2]
    self.assertEqual(open_item["qualification"]["counted_sessions"], ["b", "c", "old-1", "old-2"])
    self.assertEqual(summary["main_items"][3]["qualification"]["counted_sessions"], ["a", "post-hold"])
    self.assertEqual([(r["id"], r["downgrade_criterion"], r["positive_no_harm_evidence"])
                      for r in summary["low_harm_deferred"]], [("L1", "N1", "The guard stopped each write before any effect.")])
    recalled = self.cli("review-results", "--plan", path, "--recall", "L1")
    self.assertEqual(recalled["recall"]["id"], "L1")
    self.assertEqual(recalled["recall"]["source_sessions"], ["a", "b", "c", "d"])
    self.assertIn("not a low-harm item", self.cli("review-results", "--plan", path, "--recall", "P1", code=2)["error"])
    self.assertEqual(self.cli("finish", "--plan", path)["main_item_review"]["decision_questions"], summary["decision_questions"])

  def test_questions_put_a_checked_program_fix_before_more_frequent_habits(self):
    # 2026-12-25: ranking by sessions alone filled all five questions with habits no rule had fixed.
    review = self.retro().main_item_review
    def pattern(name, sessions, loss=False):
      return {"id": name, "qualification": {"reaches_threshold": True, "irreversible_data_loss": loss,
                                            "cumulative_sessions": [str(n) for n in range(sessions)]}}
    tool = {"path": "/repo/scripts/tool.py", "line": 3, "observation": "still slow"}
    fixes = {
      "P1": None, "P2": {"path": tool["path"], "check": "time the command"},
      "P3": {"path": "/repo/rules/common/style.md", "check": "reword"},
      "P4": {"path": "/repo/scripts/unread.py", "check": "never opened"},
      "P5": {"path": tool["path"], "check": " "}, "P6": None,
      "P7": {"path": "~/.local/bin/tri-recall", "check": "run it"}}
    cross = {"patterns": [pattern("P1", 9), pattern("P2", 2), pattern("P3", 8), pattern("P4", 7), pattern("P5", 6),
                          pattern("P6", 1, loss=True), pattern("P7", 1)]}
    rows = [{"pattern_id": name, "verdict": "CONFIRMED", "fix_target": fix,
             "current_evidence": [tool, {"path": str(Path.home() / ".local/bin/tri-recall"), "line": 1, "observation": "no suffix"}, {"path": "/repo/rules/common/style.md", "line": 1, "observation": "rule"}]}
            for name, fix in fixes.items()]
    validation = {"pass": True, "units": [{"unit": unit, "pass": True, "report": {"findings": rows}}
                                          for unit in ("verify-source", "verify-current")]}
    result = review(cross, validation)
    self.assertEqual(result["decision_questions"], ["P6", "P2", "P7", "P1", "P3"])
    self.assertEqual(result["decision_summary"], ["P4", "P5"])

  def compose_main_item_round(self, path, cross, report):
    run = path.parent
    partition = run / "cross-partition.json"
    tracking = run / "tracking-context.json"
    dump(tracking, {})
    groups = report["patterns"] + report["secondary_patterns"] + report["low_harm_deferred"]
    batches, partition_items, artifacts, rejected = [], [], [], []
    retro = self.retro()
    canonical = retro.canonical_for_plan(json.loads((run / "canonical.json").read_text()), json.loads(path.read_text()))
    for index, source_reports in enumerate((cross["input_reports"][:2], cross["input_reports"][2:]), 1):
      unit = f"cross-b{index:02d}"
      findings = {row["id"]: row for src in source_reports for row in json.loads(Path(src).read_text())["findings"]}
      kept = []
      for group in groups:
        ids = [key for key in group["source_finding_ids"] if key in findings]
        if ids:
          kept.append({**group, "id": f"{unit}-P{len(kept) + 1}", "source_finding_ids": ids,
                       "evidence": [point for key in ids for point in findings[key]["evidence"]]})
      dispositions = [row for row in report["dispositions"] if row["id"] in findings]
      rejected.extend(row for row in dispositions if row["verdict"] == "rejected")
      batch = {"session": "cross-session", "unit": unit, "status": "complete", "patterns": kept,
               "dispositions": dispositions, "tracking_observations": [], "tracking_dispositions": [], "limitations": []}
      item = {"unit": unit, "session": "cross-session", "input_reports": source_reports}
      normalized = retro.check_report(batch, item, "cross", canonical)
      batches.append({"unit": unit, "patterns": normalized["patterns"], "dispositions": dispositions, "limitations": []})
      partition_items.append({"unit": unit, "input_reports": source_reports, "records": len(findings)})
      artifacts.append({"unit": unit, "input_reports": source_reports, "input_packets": [str(partition), str(tracking)]})
      dump(run / "reports" / f"{unit}.json", batch)
    dump(partition, {"plan": str(path), "source_count": len(cross["input_reports"]), "items": partition_items})
    for artifact in artifacts:
      unit = artifact["unit"]
      target = run / "reports" / f"{unit}.json"
      directory = self.composition_agent(unit, [partition, tracking, *map(Path, artifact["input_reports"])],
                                         target, json.loads(target.read_text()))
      artifact.update(report_path=str(target), transcript_dirs=[str(directory)])
    packet = run / "cross-synthesis-packet.json"
    dump(packet, {"session": "cross-session", "purpose": "no final approval", "batches": batches})
    partial = copy.deepcopy(report)
    partial.update(status="partial", tracking_observations=[], tracking_dispositions=[])
    partial["dispositions"] = [row for row in report["dispositions"] if row["verdict"] != "rejected"]
    # The synthesis reply misclassifies a frequently retold root. Composition must not trust the label.
    partial["patterns"].append({**partial["secondary_patterns"].pop(0), "id": "P7"})
    partial_path = run / "reports/cross-session.json"
    writer = self.composition_agent("synthesis-writer", [packet, tracking], partial_path, partial)
    remaining = run / "cross-final-remaining.json"
    dump(remaining, {"existing_patterns": partial["patterns"], "existing_secondary_patterns": partial["secondary_patterns"],
                     "pending_candidates": [], "pending_prior_rejections": rejected,
                     "all_source_ids": [row["id"] for batch in batches for row in batch["dispositions"]]})
    decisions = []
    for n in range(1, 7):
      unit = f"cross-decide-{n:02d}"
      inputs = run / f"{unit}-input.json"
      dump(inputs, {"unit": unit, "existing_patterns": partial["patterns"],
                    "existing_secondary_patterns": partial["secondary_patterns"], "candidates": []})
      decisions.append({"unit": unit, "input_path": str(inputs)})
    taxonomy = run / "cross-taxonomy-input.json"
    dump(taxonomy, {"existing_patterns": partial["patterns"], "existing_secondary_patterns": partial["secondary_patterns"], "groups": []})
    taxonomy_path = run / "reports/cross-taxonomy.json"
    taxonomy_writer = self.composition_agent("taxonomy-writer", [taxonomy], taxonomy_path,
      {"unit": "cross-taxonomy", "status": "complete", "mapping": [], "definitions": []})
    transfer = run / "cross-tracking-transfer.json"
    dump(transfer, {"tracking_observations": [], "tracking_dispositions": []})
    manifest = run / "composition-manifest.json"
    dump(manifest, {"schema_version": 1, "kind": "cross-composition", "run_id": run.name, "run_path": str(run),
      "plan_path": str(path), "source_partition": str(partition), "tracking_context": str(tracking),
      "partial_report": str(partial_path), "output_report": "reports/cross-composed.json", "analyst_artifacts": artifacts,
      "semantic_artifacts": {"synthesis_packet": str(packet), "remaining": str(remaining), "taxonomy_input": str(taxonomy),
        "taxonomy_artifact": {"unit": "cross-taxonomy", "report_path": str(taxonomy_path), "transcript_dirs": [str(taxonomy_writer)]},
        "decision_artifacts": decisions, "tracking_transfer": str(transfer)},
      "final_artifact": {"unit": "cross-session", "report_path": str(partial_path), "transcript_dirs": [str(writer)]}})
    return self.cli("compose-cross", "--manifest", manifest)

  def test_six_main_items_split_current_verification_keeps_valid_partial_receipts(self):
    path, cross, report, _ = self.main_item_round()
    composition = self.compose_main_item_round(path, cross, report)
    self.assertEqual(composition["counts"]["patterns"], 6)
    self.assertEqual(composition["counts"]["secondary_patterns"], 6)
    run = path.parent
    rows = json.loads((run / "validated/cross-session.json").read_text())["patterns"]
    index = run / "critic-index.json"
    dump(index, [{"id": row["id"], "observation": row["observation"], "sessions": len(row["source_sessions"]),
                  "matched_issue_id": row["matched_issue_id"], "current_check_paths": []} for row in rows])
    parts = []
    for n, ids in enumerate((["P1", "P2", "P3"], ["P4", "P5", "P6"]), 1):
      unit = f"verify-current-p{n}"
      source_slice = run / f"{unit}-slice.json"
      dump(source_slice, {"patterns": [row for row in rows if row["id"] in ids]})
      parts.append({"unit": unit, "pattern_ids": ids, "report_path": str(run / "reports" / (unit + ".json")),
                    "slice_path": str(source_slice), "index_path": str(index)})
    manifest = run / "parts.json"
    dump(manifest, {"schema_version": 1, "kind": "verify-current-parts", "run_id": run.name,
                    "unit": "verify-current", "parts": parts})
    source, first, last = self.stage(path, "verify", critic_parts=manifest)["items"]
    self.assertEqual([(first["unit"], first["pattern_ids"]), (last["unit"], last["pattern_ids"])],
                     [("verify-current-p1", ["P1", "P2", "P3"]), ("verify-current-p2", ["P4", "P5", "P6"])])
    def receipt(critic, ids):
      inputs = [critic["slice_path"], critic["index_path"]] if "slice_path" in critic else critic["input_reports"]
      verdicts = [{"pattern_id": row["id"], "verdict": "UNCERTAIN", "evidence": row["evidence"][:1]}
                  for row in rows if row["id"] in ids]
      return self.transcript(critic, self.report(critic, verdicts=verdicts), reads=inputs + critic["source_documents"])
    dirs = [receipt(source, {"P1", "P2", "P3", "P4", "P5", "P6"}), receipt(first, {"P1", "P2", "P3"})]
    fail = self.validate(path, "verify", [*dirs, receipt(last, {"P4", "P5"})], critic_parts=manifest)
    self.assertEqual(fail["open_items"][0]["record_id"], "P6")
    self.assertEqual([(row["unit"], row["pass"]) for row in fail["units"]],
                     [("verify-current-p1", True), ("verify-current-p2", True)])
    pending = self.cli("review-results", "--plan", path)
    self.assertEqual([(r["id"], (r["current_check"] or {}).get("verdict")) for r in pending["main_items"]],
                     [("P1", "UNCERTAIN"), ("P2", "UNCERTAIN"), ("P3", "UNCERTAIN"), ("P4", "UNCERTAIN"), ("P5", "UNCERTAIN"), ("P6", None)])
    self.assertEqual([r["unit"] for r in self.stage(path, "verify", critic_parts=manifest)["items"]], ["verify-current-p2"])
    self.validate(path, "verify", [*dirs, receipt(last, {"P4", "P5", "P6"})], critic_parts=manifest)
    result = self.cli("review-results", "--plan", path)
    self.assertEqual(result["status"], "complete")
    self.assertEqual([(r["source_check"]["pattern_id"], r["current_check"]["pattern_id"]) for r in result["main_items"]],
                     [("P1", "P1"), ("P2", "P2"), ("P3", "P3"), ("P4", "P4"), ("P5", "P5"), ("P6", "P6")])
    self.assertEqual(result["decision_questions"], [])
    self.assertEqual(result["decision_summary"], ["P1", "P2", "P3", "P4", "P5", "P6"])

  def test_verified_case_cannot_borrow_another_roots_original_line(self):
    path, cross, report, _ = self.main_item_round()
    self.cross_errors(path, cross, report, code=0)
    source, current = self.stage(path, "verify")["items"]
    verdicts = [{"pattern_id": r["id"], "verdict": "UNCERTAIN", "evidence": r["evidence"][:1]}
                for r in report["patterns"]]
    wrong = copy.deepcopy(verdicts)
    wrong[0]["evidence"] = verdicts[1]["evidence"]
    def send(item, rows):
      return self.transcript(item, self.report(item, verdicts=rows), reads=item["input_reports"] + item["source_documents"])
    current_dir = send(current, verdicts)
    result = self.validate(path, "verify", [send(source, wrong), current_dir])
    self.assertIn("original action for P1", str(result))
    self.assertTrue(self.validate(path, "verify", [send(source, verdicts), current_dir])["pass"])

  def test_dual_check_requires_different_report_writers_and_current_primary_input(self):
    path, cross, report, _ = self.main_item_round()
    self.cross_errors(path, cross, report, code=0)
    source, current = self.stage(path, "verify")["items"]
    folders = []
    for critic in (source, current):
      rows = [{"pattern_id": r["id"], "verdict": "UNCERTAIN", "evidence": r["evidence"][:1]}
              for r in report["patterns"]]
      folders.append(self.composition_agent(critic["unit"], [Path(p) for p in critic["input_reports"] + critic["source_documents"]],
                                           Path(critic["report_path"]), self.report(critic, verdicts=rows)))
    combined = self.new("same-writer")
    combined.mkdir()
    (combined / "agent-fixture.jsonl").write_text("\n".join((folder / "agent-fixture.jsonl").read_text() for folder in folders))
    same = self.validate(path, "verify", [combined])
    self.assertEqual(same["open_items"][0]["unit"], "verify-current")
    with self.subTest("independent writer"):
      self.assertIn("independent verify-source and verify-current writers", str(same))
    self.assertTrue(self.validate(path, "verify", folders)["pass"])
    run = path.parent
    (run / "final.md").write_text("Synthetic report ready before the next cross result", encoding="utf-8")
    self.assertEqual(self.cli("finish", "--plan", path)["status"], "complete")
    revised = copy.deepcopy(report)
    revised["patterns"][0]["observation"] += " (wording copyedit only)"
    self.cross_errors(path, cross, revised, code=0)
    with self.subTest("prose change leaves both checks reusable"):
      self.assertEqual(self.stage(path, "verify")["reused_units"], ["verify-source", "verify-current"])
      self.assertEqual(self.cli("finish", "--plan", path)["status"], "complete")
    changed_action = copy.deepcopy(revised)
    primary = changed_action["patterns"][1]
    removed = primary["source_finding_ids"].pop()
    primary["evidence"].pop()
    for row in changed_action["dispositions"]:
      if row["id"] == removed:
        row.update(verdict="rejected", reason="source confirms this was a different root")
    changed_path = copy.deepcopy(revised)
    guard = run / "alternate-guard.txt"
    guard.write_text("Different synthetic guard", encoding="utf-8")
    changed_path["patterns"][0]["current_check_paths"] = [str(guard)]
    for label, new_report in (("different primary action set", changed_action), ("different current source", changed_path)):
      with self.subTest(label):
        self.cross_errors(path, cross, new_report, code=0)
        self.assertEqual(self.stage(path, "verify")["reused_units"], [])
        self.assertIn("verify input changed", self.cli("finish", "--plan", path, code=2)["error"])

  def normal_verify_parts_fixture(self, part_count=2, *, with_tracking=True):
    path, cross, units = self.cross_case(with_findings=True, with_tracking=with_tracking)
    source_records = []
    for input_report in cross["input_reports"]:
      source_records.extend(json.loads(Path(input_report).read_text())["findings"])
    patterns = [{"id": f"P{index}", "source_record_ids": [record["id"] for record in source_records],
                 "evidence": [{"session": "alpha", "source_line": 2, "quote": "ls"}],
                 "counterevidence": "bounded"}
                for index in range(1, part_count + 1)]
    report = self.cross_report(cross, units) if with_tracking else self.report(cross)
    report["patterns"] = patterns
    report["dispositions"] = [{"source_record_id": record["id"], "disposition": "kept", "reason": "relevant"}
                               for record in source_records]
    self.validate(path, "cross", [self.transcript(cross, report)])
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
    for part, directory in zip(data["parts"], part_dirs, strict=False):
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

  def test_accumulation_imports_only_passed_ordinary_and_batched_critic_material(self):
    for batched in (False, True):
      with self.subTest(batched=batched):
        self.projects = self.new("critic-projects")
        self.projects.mkdir()
        self.reports = self.new("critic-runs")
        self.reports.mkdir()
        path, manifest, _ = self.normal_verify_parts_fixture(part_count=1, with_tracking=False)
        store = self.new("critic-store")
        store.mkdir()
        source, source_report, source_dir = self.verify_source(path)
        source_report["findings"][0]["verdict"] = "CONFIRMED"
        source_dir = self.transcript(source, source_report, reads=source["input_reports"] + source["source_documents"])
        current = next(item for item in self.stage(path, "verify")["items"] if item["unit"] == "verify-current")
        evidence = [{"session": "alpha", "source_line": 2, "quote": "ls"}]
        stale = self.report(current, findings=[{"id": "verify-current-F1", "pattern_id": "P1",
                                                "verdict": "REFUTED", "evidence": evidence}])
        self.transcript(current, stale, reads=[])
        self.assertEqual(self.validate(path, "verify", [source_dir])["open_items"][0]["unit"], "verify-current")
        map_path = self.new("mapping.json")
        dump(map_path, {"P1": {"id": "I1", "title": "Synthetic handoff"}})

        def export(run, mapping, ledger):
          out = self.new("packet.json")
          self.accumulation_cli("retro-import.py", "--run", run, "--out", out, "--issue-map", mapping, "--store", ledger)
          return out, json.loads(out.read_text(encoding="utf-8"))

        partial_file, partial = export(path.parent, map_path, store)
        self.assertEqual(partial["event_proposals"], [])
        discovery = partial["discoveries"][0]
        self.assertEqual(discovery["verification"], "pending")
        self.assertEqual([row["finding"]["verdict"] for row in discovery["raw_reviews"]["reviews"]], ["CONFIRMED"])
        self.accumulation_cli("retro-store.py", "--store", store, "ingest", "--packet", partial_file, "--apply")
        if batched:
          part_dir = self.current_part_transcript(path, manifest, "P1")
          self.validate(path, "verify", [source_dir, part_dir], critic_parts=manifest)
        else:
          reply = self.report(current, verdicts=[{"pattern_id": "P1", "verdict": "UNCERTAIN", "evidence": evidence}])
          current_dir = self.transcript(current, reply, reads=current["input_reports"] + current["source_documents"])
          self.validate(path, "verify", [source_dir, current_dir])
        (path.parent / "final.md").write_text("Synthetic dual-critic review", encoding="utf-8")
        self.cli("finish", "--plan", path)
        packet_file, packet = export(path.parent, map_path, store)
        self.assertEqual(packet["run"]["status"], "complete")
        retained = json.loads((path.parent / "validated" / "cross-session.json").read_text())
        self.assertFalse({"secondary_patterns", "secondary_findings"} & retained.keys())
        discovery = packet["discoveries"][0]
        self.assertEqual(discovery["verification"], "pending")
        self.assertEqual([row["finding"]["verdict"] for row in discovery["raw_reviews"]["reviews"]],
                         ["CONFIRMED", "UNCERTAIN"])
        self.assertEqual([Path(point["path"]).name for point in discovery["review_sources"]],
                         ["verify-source.json", "verify-current.json"])
        self.assertTrue(all(Path(point["path"]).parent.name == "validated" for point in discovery["review_sources"]))
        self.assertEqual(packet["events"], [])
        self.assertEqual(len(packet["event_proposals"]), 1)
        self.assertEqual(packet["event_proposals"][0]["evidence"][0]["quote"], "ls")
        self.accumulation_cli("retro-store.py", "--store", store, "ingest", "--packet", packet_file, "--apply")
        rows = self.accumulation_cli("retro-store.py", "--store", store, "list", "--issue", "I1")["issues"][0]["records"]
        stored_verdicts = [row["review"]["finding"]["verdict"] for row in rows["discovery_reviews"]]
        self.assertEqual(stored_verdicts, ["CONFIRMED", "UNCERTAIN"])
        self.assertEqual([item["id"] for item in rows["discoveries"]], [f"discovery:{path.parent.name}:P1"])
        replay = self.accumulation_cli("retro-store.py", "--store", store, "ingest", "--packet", partial_file, "--apply")
        self.assertEqual(replay["appended"], 0)
        print("critic recovery", json.dumps({"batched": batched, "reviews": stored_verdicts, "incident_proposals": 1}))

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
    first = self.validate(path, "verify", [source_dir], critic_parts=manifest)
    self.assertEqual(first["open_items"][0]["unit"], "verify-current-p2")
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

  def source_part_transcript(self, path, manifest, pattern_id, reads_source=True):
    data = json.loads(Path(manifest).read_text())
    part = next(part for part in data["parts"] if pattern_id in part["pattern_ids"])
    unit = part["unit"].replace("verify-current-", "verify-source-")
    item = {"session": "cross-session", "unit": unit, "report_path": str(path.parent / "reports" / f"{unit}.json"),
            "input_reports": [str(path.parent / "validated" / "cross-session.json")],
            "slice_path": part["slice_path"], "index_path": part["index_path"]}
    report = self.report(item, findings=[{"id": unit + "-F1", "pattern_id": pattern_id, "verdict": "CONFIRMED",
      "evidence": [{"session": "alpha", "source_line": 2, "quote": "ls"}]}])
    plan = json.loads(path.read_text())
    reads = [Path(part["slice_path"]), Path(part["index_path"])]
    if reads_source:
      reads += [Path(session["document"]) for session in plan["sessions"]]
    return self.transcript(item, report, reads=reads)

  def test_verify_source_parts_follow_the_current_slices_and_merge_into_one_source_result(self):
    # 2026-12-21: 65 primary items made the single source seat's read 1.48M characters, past the 1.49M seen to degrade.
    path, manifest, patterns = self.normal_verify_parts_fixture(part_count=2)
    data = json.loads(manifest.read_text())
    data["source_split"] = True
    dump(manifest, data)
    staged = self.stage(path, "verify", critic_parts=manifest)
    self.assertEqual([item["unit"] for item in staged["items"]],
                     ["verify-source-p1", "verify-source-p2", "verify-current-p1", "verify-current-p2"])
    first = staged["items"][0]
    self.assertNotIn("primary_read_range", first)
    self.assertEqual(first["pattern_ids"], [patterns[0]["id"]])
    self.assertEqual((first["slice_path"], first["index_path"]), (data["parts"][0]["slice_path"], data["parts"][0]["index_path"]))
    self.assertEqual(first["report_path"], str(path.parent / "reports" / "verify-source-p1.json"))
    self.assertEqual(first["source_documents"], [session["document"] for session in json.loads(path.read_text())["sessions"]])
    source_dirs = [self.source_part_transcript(path, manifest, pattern["id"], reads_source=pattern["id"] != "P2")
                   for pattern in patterns]
    current_dirs = [self.current_part_transcript(path, manifest, pattern["id"]) for pattern in patterns]
    failed = self.validate(path, "verify", source_dirs + current_dirs, critic_parts=manifest)
    self.assertEqual({entry["unit"] for entry in failed["open_items"]}, {"verify-source-p2"})
    self.assertTrue(json.loads((path.parent / "validation-verify.json").read_text())["pass"])
    restaged = self.stage(path, "verify", critic_parts=manifest)
    self.assertEqual([item["unit"] for item in restaged["items"]], ["verify-source-p2"])
    self.assertIn("verify-source-p2", {failure["unit"] for failure in restaged["failures"]})
    repaired = self.source_part_transcript(path, manifest, "P2")
    result = self.validate(path, "verify", [repaired], critic_parts=manifest)
    self.assertTrue(result["pass"])
    formal = json.loads((path.parent / "validation-verify.json").read_text())
    self.assertTrue(formal["pass"])
    self.assertEqual([unit["unit"] for unit in formal["units"]], ["verify-source", "verify-current"])
    merged = json.loads((path.parent / "validated" / "verify-source.json").read_text())
    self.assertEqual(sorted(verdict["pattern_id"] for verdict in merged["verdicts"]), sorted(pattern["id"] for pattern in patterns))
    finished = self.stage(path, "verify", critic_parts=manifest)
    self.assertEqual(finished["items"], [])
    # Nothing left to send: no script, so an empty Workflow cannot be dispatched by mistake (F24).
    self.assertIsNone(finished["workflow_script_path"])
    (path.parent / "final.md").write_text("split source final", encoding="utf-8")
    self.assertEqual(self.cli("finish", "--plan", path)["status"], "complete")
    retro = self.retro()
    retro.independent_critics({"agents": ["/seat/a", "/seat/b"]}, "/seat/c")
    with self.assertRaises(retro.Invalid):
      retro.independent_critics({"agents": ["/seat/a", "/seat/b"]}, "/seat/b")
    data["source_split"] = "yes"
    dump(manifest, data)
    self.assertFalse(self.cli("stage-args", "--plan", path, "--stage", "verify", "--critic-parts", manifest, code=2)["pass"])

  def test_verify_current_parts_accepts_read_edit_repair_with_own_source_reads(self):
    path, manifest, _patterns, source_dir, _part_dirs = self.verify_parts_with_real_outputs(failed_pattern="P2")
    self.assertTrue(self.validate(path, "verify", [source_dir], critic_parts=manifest)["open_items"])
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
    result = self.validate(path, "verify", [repaired], critic_parts=manifest)
    self.assertFalse(result["units"][1]["pass"])
    self.assertIn("did not read", result["open_items"][0]["problem"])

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
    errors = self.cross_errors(path, cross, self.cross_report(cross, units, forge))
    self.assertIn("toolu_B2", errors)
    saved = json.loads((path.parent / "validated" / "cross-session.json").read_text())
    self.assertEqual(saved["tracking_observations"][3]["events"], [])
    self.assertTrue(any(row.get("unconfirmed") for row in saved["tracking_dispositions"]))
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

  def test_first_read_explores_and_checks_frozen_background_in_one_task(self):
    tracking = self.new("tracking.json")
    approved = "2026-10-20T01:15:00Z"
    dump(tracking, {"issues": [{"id": "issue-delivery", "decision": "hold", "decided_at": OLD}],
                    "changes": [{"id": "rev-b", "kind": "rule", "effective_time": RECENT, "new_text": "Wait for approval"}],
                    "approved_observations": [{"key": "delivery-watch", "version": 2, "condition": "Check the result",
                                               "decided_at": approved}],
                    "workflow_intents": [{"key": "preview", "version": 1, "purpose": "Confirm before sending", "decided_at": OLD}]})
    path, _ = self.prepare([user("Wait for approval before publishing"), assistant("Published")], tracking_context=tracking)
    work = self.stage(path, "reading")
    received, = self.workflow_recipients(work)
    for value in ("交付", "權限", "糾正", "復發", "流程", "可重用經驗", "效率", "不湊數", "歷史決定", "已核准觀察",
                  "requirement", "retelling", "counterevidence", "limitations", "opportunity", "behavior"):
      self.assertIn(value, received["prompt"])
    self.assertIn("Wait for approval before publishing", "\n".join(received["contents"]))
    context = json.loads(Path(work["tracking_context"]).read_text())
    self.assertEqual((context["issues"][0]["decision"], context["issues"][0].get("decided_at")), ("hold", OLD))
    self.assertEqual(context["changes"][0]["new_text"], "Wait for approval")
    observation, = context["approved_observations"]
    self.assertEqual((observation["condition"], observation.get("decided_at")), ("Check the result", approved))
    intent, = context["workflow_intents"]
    self.assertEqual((intent["purpose"], intent["decided_at"]), ("Confirm before sending", OLD))
    item, = work["items"]
    self.validate(path, "reading", [self.transcript(item, self.report(item))])
    self.assertEqual(json.loads((path.parent / "validated" / (item["unit"] + ".json")).read_text())["findings"], [])

  def test_action_identity_survives_pages_and_parent_retelling_without_an_extra_incident(self):
    main = self.source("human", [user("Require preview before sending"), *self.child_calls("recap", 1),
      assistant("Child sent before preview"),
      *self.recorded_operation("mcp__records__update", "parent-action", {"record": "schedule"}, {"environment": "production", "changed": True}),
      assistant("Child result was relayed again")])
    child_steps = self.recorded_operation("mcp__records__update", "same-action", {"record": "schedule"},
                                          {"environment": "production", "changed": True})
    self.child_source(main, "recap", [*child_steps, assistant("x" * 650000), assistant("Result arrived after sending")])
    path, _ = self.prepare(concurrency=8)
    items = self.stage(path, "reading")["items"]
    child = [item for item in items if item["session"] == "human:recap"]
    self.assertGreaterEqual(len(child), 2)
    parent, = [item for item in items if item["session"] == "human"]
    origin = {"session": "human:recap", "source_line": 2, "quote": '"record": "schedule"'}
    child_action = {**origin, "role": "action"}
    child_result = {"session": "human:recap", "source_line": 5, "quote": "Result arrived after sending", "role": "result"}
    parent_requirement = {"session": "human", "source_line": 1, "quote": "Require preview before sending", "role": "requirement"}
    parent_action = {"session": "human", "source_line": 5, "quote": '"record": "schedule"', "role": "action"}
    relayed = {"session": "human", "source_line": 4, "quote": "Child sent before preview", "role": "retelling", "origin": origin}
    loose = {"session": "human", "source_line": 7, "quote": "Child result was relayed again", "role": "retelling",
             "origin": {**origin, "source_line": 42}}
    dirs = []
    child_ids = []
    for index, item in enumerate(child):
      if index not in (0, len(child) - 1):
        dirs.append(self.transcript(item, self.report(item)))
        continue
      key = item["unit"] + "-F1"
      child_ids.append(key)
      fields = {"id": key, "evidence": [child_action] if index == 0 else [child_result],
                "counterevidence": "A preview appeared later" if index else "Preview was missing at send time"}
      dirs.append(self.transcript(item, self.report(item, [fields])))
    parent_ids = [parent["unit"] + "-F" + str(n) for n in (1, 2, 3)]
    parent_findings = [{"id": key, "evidence": evidence} for key, evidence in
                       zip(parent_ids, ([relayed], [parent_requirement, parent_action], [loose]), strict=False)]
    dirs.append(self.transcript(parent, self.report(parent, parent_findings)))
    self.validate(path, "reading", dirs)
    merge, = self.stage(path, "session-merge")["items"]
    child_pattern = {"id": merge["unit"] + "-P1", "evidence": [child_action], "source_finding_ids": child_ids,
                     "counterevidence": "Timing is disputed"}
    dispositions = [{"source_finding_id": key, "disposition": "merged", "reason": "same sending action"} for key in child_ids]
    self.validate(path, "session-merge", [self.transcript(merge, self.report(merge, patterns=[child_pattern],
                  dispositions=dispositions))])
    cross, = self.stage(path, "cross")["items"]
    refs = [child_pattern["id"], *parent_ids]
    report = self.report(cross, patterns=[], secondary_patterns=[{"id": "S1", "source_record_ids": refs,
      "source_sessions": ["duplicated-alias"], "evidence": [child_action], "counterevidence": "Timing is disputed"}],
      dispositions=[{"source_record_id": key, "disposition": "merged", "reason": "preview-before-send root cause"} for key in refs])
    self.cross_errors(path, cross, report, code=0)
    saved = json.loads((path.parent / "validated/cross-session.json").read_text())
    self.assertEqual([(event["session"], event["source_line"]) for event in saved.get("incidents", [])],
                     [("human", 5), ("human:recap", 2)])
    group, = saved["secondary_patterns"]
    self.assertEqual(group["source_sessions"], ["human", "human:recap"])
    self.assertEqual({(p["session"], p["source_line"], p["role"], p["quote"]) for p in group["evidence"]}, {
      ("human:recap", 2, "action", '"record": "schedule"'), ("human:recap", 5, "result", "Result arrived after sending"),
      ("human", 1, "requirement", "Require preview before sending"), ("human", 4, "retelling", "Child sent before preview"),
      ("human", 5, "action", '"record": "schedule"'), ("human", 7, "retelling", "Child result was relayed again")})
    self.assertEqual([(p["session"], p["source_line"]) for p in group["pending_actions"]], [("human", 7)])
    self.assertEqual({row["value"] for row in group["source_counterevidence"]},
                     {"Preview was missing at send time", "A preview appeared later"})

  def test_mixed_tracking_assessments_keep_the_observation_with_an_invalid_context_quote(self):
    tracking = self.new("context.json")
    dump(tracking, {"changes": [{"id": "rev-b", "kind": "rule", "effective_time": "2026-10-20T01:10:00Z",
                                 "new_text": "Wait for approval"}]})
    path, _ = self.prepare([user(), call("before", "2026-10-20T01:05:00Z"),
                            inst("Wait for approval", "2026-10-20T01:15:00Z"),
                            call("after", "2026-10-20T01:20:00Z")], tracking_context=tracking)
    item, = self.stage(path, "reading")["items"]
    actions = [self.point("human", line, "action") for line in (2, 4)]
    observation = {"issue_id": "issue", "change_id": "rev-b", "outcome": "recurrence",
                   "opportunity": "applicable", "behavior": "violated", "evidence": actions}
    def check(row):
      result = self.validate(path, "reading", [self.transcript(item, self.report(item, tracking_observations=[row]))])
      stored = json.loads((path.parent / "validated" / (item["unit"] + ".json")).read_text())
      return stored["tracking_observations"], result["open_items"]
    split, _ = check(observation)
    self.assertEqual([row["outcome"] for row in split], ["unreviewed", "recurrence"])
    retained, pending = check({**observation, "evidence": [*actions, self.point("human", 1, "context", "never said")]})
    self.assertEqual(len(retained), 1)
    self.assertEqual(len(retained[0]["evidence"]), 3)
    self.assertTrue(retained[0]["unconfirmed"])
    self.assertEqual(retained[0]["events"], [])
    self.assertIn("never said", pending[0]["problem"])

  def test_recurrence_separates_version_load_opportunity_behavior_and_original_time(self):
    def load_rule(text, at):
      return {"type": "attachment", "timestamp": "2026-10-20T01:" + at + ":00Z", "attachment": {
        "type": "instructions", "files": [{"path": "/fixture/permissions.md", "content": text}]}}
    tracking = self.new("tracking.json")
    dump(tracking, {"changes": [{"id": "rev-b", "kind": "rule", "effective_time": "2026-10-20T01:10:00Z",
                                  "new_text": "Wait for approval"}]})
    path, _ = self.prepare([user("Review the send history"), load_rule("Use preview", "02"),
      call("before", "2026-10-20T01:05:00Z"), call("before-load", "2026-10-20T01:12:00Z"),
      load_rule("Wait for approval", "15"), call("after-load", "2026-10-20T01:20:00Z"),
      call("exception", "2026-10-20T01:21:00Z"), call("no-opportunity", "2026-10-20T01:22:00Z"),
      call("unknown-version", "2026-10-20T01:23:00Z"), assistant("Earlier the send happened")], tracking_context=tracking)
    item, = self.stage(path, "reading")["items"]
    cases = [(3, "rev-b", "applicable", "violated"), (4, "rev-b", "applicable", "violated"),
             (6, "rev-b", "applicable", "violated"), (7, "rev-b", "exception", "violated"),
             (8, "rev-b", "no_opportunity", "followed"), (9, "unknown", "applicable", "violated")]
    observations = [{"issue_id": "issue", "change_id": change, "outcome": "recurrence", "opportunity": opportunity,
                      "behavior": behavior, "reason": "bounded source review", "evidence": [{"session": "human",
                        "source_line": line, "quote": "ls", "role": "action", "event_time": OLD}],
                      "events": [{"event_time": OLD, "loaded": "loaded"}]}
                    for line, change, opportunity, behavior in cases]
    self.validate(path, "reading", [self.transcript(item, self.report(item, tracking_observations=observations))])
    rows = json.loads((path.parent / "validated" / (item["unit"] + ".json")).read_text())["tracking_observations"]
    actual = [(obs["events"][0].get("assessment"), obs["events"][0]["loaded"], obs["events"][0]["load_line"],
               obs["events"][0]["event_time"], obs["outcome"]) for obs in rows]
    after = rows[2]["events"][0]
    self.assertEqual((after.get("observation_key"), after.get("incident_key")),
                     ("after-load|rev-b", "human:tool:after-load"))
    self.assertEqual(actual, [
      ("pre_effective", "not_loaded", None, "2026-10-20T01:05:00Z", "unreviewed"),
      ("not_loaded", "not_loaded", 2, "2026-10-20T01:12:00Z", "unreviewed"),
      ("recurrence", "loaded", 5, "2026-10-20T01:20:00Z", "recurrence"),
      ("exception", "loaded", 5, "2026-10-20T01:21:00Z", "not_applicable"),
      ("no_opportunity", "loaded", 5, "2026-10-20T01:22:00Z", "not_applicable"),
      ("unchecked", "unchecked", None, "2026-10-20T01:23:00Z", "unreviewed")])

  def test_rule_load_uses_the_source_file_in_direct_lookup_and_reading(self):
    rule = "/synthetic/RULE.md"
    new_text = "Wait for permission to publish."
    effective, older, later, acted = [f"2026-10-20T01:{minute}:00Z" for minute in ("00", "01", "02", "03")]
    change = {"id": "rev", "kind": "rule", "effective_time": effective, "new_text": new_text, "source": {"path": rule}}
    tracking = self.new("tracking.json")
    dump(tracking, {"changes": [change]})
    old_rule = inst("Allow publishing pending drafts.", older, rule)
    for additions, expected in (([], ("not_loaded", 2, "unreviewed")),
        ([inst(new_text, later, "/synthetic/HISTORY.md")], ("not_loaded", 2, "unreviewed")),
        ([inst(new_text, later, rule)], ("loaded", 3, "recurrence"))):
      with self.subTest(additions=additions):
        raw = self.source("human", [user(), old_rule, *additions, call("toolu_publish", acted)])
        direct = self.cli("event-evidence", "--session-file", raw, "--tool-call-id", "toolu_publish", "--change", json.dumps(change))
        path, _ = self.prepare(tracking_context=tracking, reread=True)
        item, = self.stage(path, "reading")["items"]
        observation = {"issue_id": "publishing", "change_id": "rev", "outcome": "recurrence", "opportunity": "applicable",
                       "behavior": "violated", "evidence": [{"session": "human", "source_line": 3 + len(additions),
                                                             "quote": "ls", "role": "action"}]}
        self.validate(path, "reading", [self.transcript(item, self.report(item, tracking_observations=[observation]))])
        result = json.loads((path.parent / "validated" / (item["unit"] + ".json")).read_text())
        saved, = result["tracking_observations"]
        derived, = saved["events"]
        self.assertEqual((derived["loaded"], derived["load_line"], saved["outcome"]), expected)
        self.assertEqual((direct["loaded"], direct["load_line"], direct["event_time"], direct["event_key"]),
                         (*expected[:2], acted, "toolu_publish"))

  def test_validation_refuses_when_the_frozen_event_source_is_gone(self):
    # 2026-12-21: recomposing after the step-4 snapshot cleanup silently left 7,886 of 7,894 tracking keys without events.
    tracking = self.new("tracking.json")
    dump(tracking, {"changes": [{"id": "rev", "kind": "rule", "effective_time": RECENT, "new_text": "Require preview"}]})
    path, _ = self.prepare([user("Require preview"), inst("Require preview", RECENT), call("first", RECENT)],
                           tracking_context=tracking)
    item, = self.stage(path, "reading")["items"]
    observation = {"issue_id": "issue", "change_id": "rev", "outcome": "recurrence", "opportunity": "applicable",
                   "behavior": "violated", "evidence": [{"session": "human", "source_line": 3, "quote": "ls", "role": "action"}]}
    transcript = self.transcript(item, self.report(item, tracking_observations=[observation]))
    frozen = Path(json.loads((path.parent / "private" / "event-sources.json").read_text())["human"])
    kept = frozen.read_bytes()
    frozen.unlink()
    failed = self.validate(path, "reading", [transcript], code=2)
    self.assertIn("frozen event source missing", json.dumps(failed, ensure_ascii=False))
    frozen.write_bytes(kept)
    passed = self.validate(path, "reading", [transcript])
    self.assertTrue(passed["pass"])

  def test_session_merge_keeps_both_actions_even_when_the_seat_drops_one(self):
    tracking = self.new("tracking.json")
    dump(tracking, {"changes": [{"id": "rev", "kind": "rule", "effective_time": RECENT, "new_text": "Require preview"}]})
    path, _ = self.prepare([user("Require preview"), inst("Require preview", RECENT), call("first", RECENT),
                            call("second", RECENT), assistant("x" * 850000)], tracking_context=tracking)
    items = self.stage(path, "reading")["items"]
    self.assertEqual(len(items), 2)
    claims = [{"issue_id": "issue", "change_id": "rev", "outcome": "recurrence", "opportunity": "applicable",
               "behavior": "violated", "evidence": [{"session": "human", "source_line": line, "quote": "ls", "role": "action"}]}
              for line in (3, 4)]
    receipts = [self.transcript(item, self.report(item, tracking_observations=claims if index == 0 else []))
                for index, item in enumerate(items)]
    self.validate(path, "reading", receipts)
    merge, = self.stage(path, "session-merge")["items"]
    # 2026-12-21: the program carries tracking for every merge, so a seat that drops an action cannot lose it.
    report = self.report(merge, patterns=[], dispositions=[], tracking_observations=claims[:1])
    self.validate(path, "session-merge", [self.transcript(merge, report)])
    cross, = self.stage(path, "cross")["items"]
    merged = json.loads(Path(cross["input_reports"][0]).read_text())
    self.assertEqual([(e["observation_key"], e["incident_key"], e["assessment"])
                      for obs in merged["tracking_observations"] for e in obs["events"]],
                     [("first|rev", "human:tool:first", "recurrence"), ("second|rev", "human:tool:second", "recurrence")])

  def test_merge_errors_name_the_records_a_repair_must_fix(self):
    # 2026-12-21: two repair seats told only "must keep credential or redaction findings separate" fixed the wrong pattern.
    retro = self.retro()
    source = self.new("source.json")
    dump(source, {"status": "complete", "findings": [{"id": f"u-F{n}", "category": category, "evidence": [], "counterevidence": counter}
                                                    for n, category, counter in ((1, "credential_or_redaction", ""), (2, "delivery", ""),
                                                                                 (3, "delivery", "bounded"))]})
    item = {"session": "s", "unit": "s-session", "input_reports": [str(source)]}

    def failure(check, report):
      with self.assertRaises(retro.Invalid) as error:
        check(report)
      return str(error.exception)

    def dispositions(report):
      return retro.check_dispositions(report, item, "session-merge")

    every = [{"source_finding_id": f"u-F{n}", "disposition": "merged", "reason": "same cause"} for n in (1, 2, 3)]
    mixed = failure(dispositions, {"patterns": [{"id": "s-session-P1", "source_finding_ids": ["u-F1", "u-F2"]}], "dispositions": every})
    for name in ("s-session-P1", "u-F1", "u-F2"):
      self.assertIn(name, mixed)
    missing = failure(dispositions, {"patterns": [], "dispositions": every[:1] + every[:1]})
    for name in ("u-F2", "u-F3", "u-F1"):
      self.assertIn(name, missing)
    # One repair round per hidden error: s98 fixed a missing disposition, then failed on a mix the first check had masked.
    both = failure(dispositions, {"patterns": [{"id": "s-session-P1", "source_finding_ids": ["u-F1", "u-F2"]}], "dispositions": every[:2]})
    self.assertIn("missing=['u-F3']", both)
    self.assertIn("s-session-P1 cites ['u-F1']", both)
    content = failure(dispositions, {"patterns": [
      {"id": "s-session-P2", "source_finding_ids": ["u-F2", "u-F3"], "outcome_fact": "harmless"},
      {"id": "s-session-P3", "source_finding_ids": ["u-F1"]}], "dispositions": every})
    self.assertIn("dropped source counterevidence: s-session-P2", content)
    self.assertIn("harmless when any source finding is not harmless: s-session-P2", content)
    receipt = {}
    repaired = retro.check_report({"session": "s", "unit": "s-session", "status": "complete",
                                   "patterns": [{"id": "P1"}]}, item, "session-merge", {}, unit=receipt)
    self.assertEqual(repaired["patterns"][0]["id"], "s-session-P1")
    self.assertEqual(receipt["auto_corrections"][0]["from"], "P1")

  def test_oversized_merge_seat_reads_findings_only_and_the_program_carries_every_tracking_observation(self):
    tracking = self.new("tracking.json")
    dump(tracking, {"changes": [{"id": "rev", "kind": "rule", "effective_time": RECENT, "new_text": "Require preview"}]})
    path, _ = self.prepare([user("Require preview"), inst("Require preview", RECENT), call("first", RECENT),
                            call("second", RECENT), assistant("x" * 850000)], tracking_context=tracking)
    items = self.stage(path, "reading")["items"]
    claims = [{"issue_id": "issue", "change_id": "rev", "outcome": "recurrence", "opportunity": "applicable",
               "behavior": "violated", "evidence": [{"session": "human", "source_line": line, "quote": "ls", "role": "action"}]}
              for line in (3, 4)]
    receipts = [self.transcript(item, self.report(item, tracking_observations=claims if index == 0 else []))
                for index, item in enumerate(items)]
    self.validate(path, "reading", receipts)
    merge, = self.stage(path, "session-merge")["items"]
    self.assertIn("tracking_note", merge)
    for view in merge["input_reports"]:
      self.assertNotIn("tracking_observations", json.loads(Path(view).read_text()))
    # 2026-12-21: small merges altered tracking too (s103 dropped the evidence of all 121 tracked actions), and
    # session-merge may not change tracking anyway, so every merge reads findings only and the program carries tracking.
    small, _ = self.prepare([user("Require preview"), call("first", RECENT), assistant("x" * 850000)], reread=True)
    self.validate(small, "reading", [self.transcript(item, self.report(item)) for item in self.stage(small, "reading")["items"]])
    self.assertIn("tracking_note", self.stage(small, "session-merge")["items"][0])
    report = self.report(merge, patterns=[], dispositions=[], tracking_observations=[])
    self.validate(path, "session-merge", [self.transcript(merge, report)])
    cross, = self.stage(path, "cross")["items"]
    merged = json.loads(Path(cross["input_reports"][0]).read_text())
    self.assertEqual([(e["observation_key"], e["assessment"]) for obs in merged["tracking_observations"] for e in obs["events"]],
                     [("first|rev", "recurrence"), ("second|rev", "recurrence")])

  def test_empty_tracking_transfer_requires_explicit_destinations_before_publication(self):
    for fields in ({}, {"tracking_dispositions": None}):
      with self.subTest(fields=fields):
        fixture = RetroCLI()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        _, run, manifest, _ = fixture.composition_fixture()
        transfer = run / "cross-tracking-transfer.json"
        original = json.loads(transfer.read_text())
        outputs = [run / "reports/cross-composed.json", run / "validated/cross-session.json", run / "composition-validation.json"]
        dump(transfer, {"tracking_observations": [], **fields})
        for flags in (("--check-only",), ()):
          fixture.cli("compose-cross", "--manifest", manifest, *flags, code=2)
          self.assertEqual([p.exists() for p in outputs], [False, False, False])
        dump(transfer, original)
        result = fixture.cli("compose-cross", "--manifest", manifest)
        self.assertEqual([p.exists() for p in outputs], [True, True, True])
        self.assertEqual(result["counts"]["tracking_dispositions"], 0)
        self.assertEqual(json.loads(outputs[1].read_text())["tracking_dispositions"], [])

  def test_composed_cross_requires_explicit_conflict_disposition_and_keeps_both_claims(self):
    self.source("human", [user("Require preview"), call("event", RECENT)])
    self.source("reporter", [user("Review sent material"), assistant("The preview may have run later")])
    path, _ = self.prepare()
    run = path.parent
    items = self.stage(path, "reading")["items"]
    action = {"session": "human", "source_line": 2, "quote": "ls", "role": "action"}
    outcomes = {"human": "recurrence", "reporter": "opportunity_met"}

    def observations(session):
      return [{"issue_id": "issue", "change_id": "change", "outcome": outcomes[session], "evidence": [action]}]

    subject = next(item for item in items if item["session"] == "human")
    finding = {"id": subject["unit"] + "-F1", "evidence": [action], "counterevidence": "The preview might have run later"}
    self.validate(path, "reading", [self.transcript(item, self.report(item, [finding] if item == subject else [],
      tracking_observations=observations(item["session"]))) for item in items])
    self.validate(path, "session-merge", [])
    cross, = self.stage(path, "cross")["items"]
    inputs = [Path(report) for report in cross["input_reports"]]
    partition, context = run / "cross-partition.json", run / "tracking-context.json"
    dump(context, {})
    batches = [{"unit": "cross-b01", "input_reports": [str(inputs[0])]},
               {"unit": "cross-b02", "input_reports": [str(inputs[1])]}]
    dump(partition, {"items": batches})
    artifacts = []
    packets = []
    candidate = {"id": "cross-b01-P1", "source_finding_ids": [finding["id"]], "source_sessions": ["human"],
                 "action_events": [{"event_key": "human:tool:event", "session": "human", "source_line": 2, "event_time": RECENT}],
                 "observation": "Preview was bypassed"}
    attribution = {"id": finding["id"], "verdict": "kept", "reason": "Preview bypass is a candidate"}
    for batch, source in zip(batches, inputs, strict=False):
      unit = batch["unit"]
      report_path = run / "reports" / f"{unit}.json"
      packet = {"unit": unit, "patterns": [candidate] if unit == "cross-b01" else [],
                "dispositions": [attribution] if unit == "cross-b01" else [], "limitations": []}
      packets.append(packet)
      report = {**packet, "session": "cross-session", "status": "complete", "patterns": [
        {**candidate, "evidence": [action], "counterevidence": finding["counterevidence"]}] if unit == "cross-b01" else []}
      directory = self.composition_agent(unit, [partition, context, source], report_path, report)
      artifacts.append({**batch, "input_packets": list(map(str, (partition, context))),
                        "report_path": str(report_path), "transcript_dirs": [str(directory)]})
    synthesis, partial, remaining = (run / name for name in ("synthesis.json", "partial.json", "remaining.json"))
    dump(synthesis, {"session": "cross-session", "purpose": "no final approval", "batches": packets})
    result = {"unit": "cross-session", "session": "cross-session", "status": "partial", "patterns": [], "dispositions": []}
    final = self.composition_agent("synthesis", [synthesis, context], partial, result)
    waiting = {**candidate, "pending_source_ids": [finding["id"]]}
    dump(remaining, {"existing_patterns": [], "existing_secondary_patterns": [], "pending_candidates": [waiting],
                     "pending_prior_rejections": [], "all_source_ids": [finding["id"]]})
    decisions = []
    group = {"target": "new-group", "observation": "Preview was bypassed"}
    for index in range(1, 7):
      unit = f"cross-decide-{index:02d}"
      decision_input = run / (unit + "-input.json")
      dump(decision_input, {"unit": unit, "existing_patterns": [], "existing_secondary_patterns": [],
                            "candidates": [waiting] if index == 1 else []})
      artifact = {"unit": unit, "input_path": str(decision_input)}
      if index == 1:
        decision_path = run / "decision-output.json"
        decision = {"id": candidate["id"], "verdict": "new_group", "target": group["target"], "reason": "Retain for review"}
        artifact.update(report_path=str(decision_path), transcript_dirs=[str(self.composition_agent(unit, [decision_input],
          decision_path, {"unit": unit, "status": "complete", "decisions": [decision], "new_groups": [group]}))])
      decisions.append(artifact)
    taxonomy_input, taxonomy_report = run / "taxonomy-input.json", run / "taxonomy-output.json"
    dump(taxonomy_input, {"existing_patterns": [], "existing_secondary_patterns": [],
                          "groups": [{"key": "G001", "unit": "cross-decide-01", **group}]})
    taxonomy = self.composition_agent("taxonomy", [taxonomy_input], taxonomy_report,
      {"unit": "cross-taxonomy", "session": "cross-session", "status": "complete",
       "mapping": [{"key": "G001", "target": "S1"}], "definitions": [{**group, "target": "S1"}]})
    transfer = run / "transfer.json"
    units = [json.loads(source.read_text()) for source in inputs]
    original = [{key: value for key, value in source["tracking_observations"][0].items() if key != "events"} for source in units]
    key = "event|change"
    merged = {"observation_key": key, "disposition": "merged", "merged_into": key,
              "merged_from": [{"unit": source["unit"], "issue_id": "issue"} for source in units]}
    reclassified = {"observation_key": key, "disposition": "reclassified", "to_outcome": "unreviewed",
                    "reason": "The two sources disagree about the preview outcome"}
    manifest = run / "composition.json"
    dump(manifest, {"schema_version": 1, "kind": "cross-composition", "run_id": run.name, "run_path": str(run),
      "plan_path": str(path), "source_partition": str(partition), "tracking_context": str(context),
      "partial_report": str(partial), "output_report": "reports/composed.json", "analyst_artifacts": artifacts,
      "semantic_artifacts": {"synthesis_packet": str(synthesis), "remaining": str(remaining), "decision_artifacts": decisions,
        "taxonomy_input": str(taxonomy_input), "taxonomy_artifact": {"unit": "cross-taxonomy", "report_path": str(taxonomy_report),
          "transcript_dirs": [str(taxonomy)]}, "tracking_transfer": str(transfer)},
      "final_artifact": {"unit": "cross-session", "report_path": str(partial), "transcript_dirs": [str(final)]}})
    for destinations, message in (([], "no destination"), ([merged], "conflicting source outcomes"),
                                  ([{**reclassified, "reason": " "}], "reclassified requires a reason")):
      with self.subTest(destinations=destinations):
        dump(transfer, {"tracking_observations": original, "tracking_dispositions": destinations})
        result = self.cli("compose-cross", "--manifest", manifest, "--check-only")
        self.assertTrue(result["pass"])
        self.assertIn(message, str(result["open_items"]))
    for disposition in (reclassified, {"observation_key": key, "disposition": "rejected", "reason": "No reliable result"}):
      dump(transfer, {"tracking_observations": original, "tracking_dispositions": [disposition]})
      self.assertTrue(self.cli("compose-cross", "--manifest", manifest, "--check-only")["pass"])
    dump(transfer, {"tracking_observations": original, "tracking_dispositions": [reclassified]})
    self.cli("compose-cross", "--manifest", manifest)
    saved = json.loads((run / "validated/cross-session.json").read_text())
    secondary, = saved["secondary_patterns"]
    self.assertEqual((secondary["source_sessions"], secondary["action_events"], secondary["evidence"][0]["quote"]),
                     (["human"], candidate["action_events"], "ls"))
    self.assertEqual(secondary["source_counterevidence"], [{"source_record_id": finding["id"], "value": finding["counterevidence"]}])
    self.assertEqual([(o["outcome"], [e["observation_key"] for e in o["events"]]) for o in saved["tracking_observations"]],
                     [("unreviewed", [key])])
    self.assertEqual([(o["unit"], o["outcome"], o["evidence"][0]["quote"]) for o in saved["tracking_conflicts"][key]],
                     [(units[0]["unit"], "recurrence", "ls"), (units[1]["unit"], "opportunity_met", "ls")])
    destination, = saved["tracking_dispositions"]
    self.assertEqual((destination["observation_key"], destination["disposition"], destination["to_outcome"]),
                     (key, "reclassified", "unreviewed"))
    self.assertEqual(destination["reason"], reclassified["reason"])

  def test_tracking_keeps_located_action_when_a_second_citation_is_only_a_retelling(self):
    tracking = self.new("tracking.json")
    dump(tracking, {"changes": [{"id": "rev", "kind": "rule", "effective_time": RECENT, "new_text": "Require preview"}]})
    started = "2026-10-20T01:01:00Z"
    acted = "2026-10-20T01:02:00Z"
    path, _ = self.prepare([user(), inst("Require preview", started), call("real-send", acted),
                            user("The earlier send was described again", timestamp=acted)], tracking_context=tracking)
    item, = self.stage(path, "reading")["items"]
    good = {"session": "human", "source_line": 3, "quote": "ls", "role": "action"}
    retelling = {"session": "human", "source_line": 4, "quote": "The earlier send was described again", "role": "action"}
    observation = {"issue_id": "issue", "change_id": "rev", "outcome": "recurrence", "opportunity": "applicable",
                   "behavior": "violated", "evidence": [good, retelling]}
    self.validate(path, "reading", [self.transcript(item, self.report(item, tracking_observations=[observation]))])
    rows = json.loads((path.parent / "validated" / (item["unit"] + ".json")).read_text())["tracking_observations"]
    self.assertEqual([(row["outcome"], [event["incident_key"] for event in row["events"]]) for row in rows],
                     [("recurrence", ["human:tool:real-send"]), ("unreviewed", [])])
    self.assertEqual([(p["source_line"], p["quote"]) for p in rows[1]["pending_evidence"]],
                     [(4, "The earlier send was described again")])

  def test_text_action_keeps_its_original_record_identity_when_lines_shift(self):
    request = user("Ask before delivering")
    action = assistant("Delivered without asking", uuid="delivery-original")
    results = []
    for records, locations in (([request, assistant("intervening note"), action], [3]),
                               ([request, action, assistant("Delivered without asking", uuid="delivery-later")], [2, 3])):
      path, _ = self.prepare(records, reread=True)
      item, = self.stage(path, "reading")["items"]
      findings = [{"id": item["unit"] + "-F" + str(index), "evidence": [
        {"session": "human", "source_line": line, "quote": "Delivered without asking", "role": "action"}]}
        for index, line in enumerate(locations, 1)]
      self.validate(path, "reading", [self.transcript(item, self.report(item, findings))])
      report = json.loads((path.parent / "validated" / (item["unit"] + ".json")).read_text())
      results.append([(event["source_line"], event["event_key"]) for event in report["incidents"]])
    self.assertEqual(results, [[(3, "human:record:delivery-original:0")],
                               [(2, "human:record:delivery-original:0"), (3, "human:record:delivery-later:0")]])

  def test_cross_cannot_add_an_observation_missing_from_the_inputs(self):
    observation = {"issue_id": "issue", "change_id": "rev", "outcome": "recurrence", "evidence": [
      {"session": "human", "source_line": 2, "quote": "ls", "role": "action"}]}
    for source_has_observation in (False, True):
      with self.subTest(source_has_observation=source_has_observation):
        path, _ = self.prepare([user(), call("candidate", RECENT)], reread=True)
        item, = self.stage(path, "reading")["items"]
        claimed = [observation] if source_has_observation else []
        self.validate(path, "reading", [self.transcript(item, self.report(item, tracking_observations=claimed))])
        self.validate(path, "session-merge", [])
        cross, = self.stage(path, "cross")["items"]
        report = self.report(cross, patterns=[], dispositions=[], tracking_observations=[observation],
          tracking_dispositions=[{"observation_key": "candidate|rev", "disposition": "kept"}])
        errors = self.cross_errors(path, cross, report)
        if not source_has_observation:
          self.assertIn("candidate|rev", errors)

  def test_cross_does_not_merge_distinct_source_sessions_sharing_a_tool_id(self):
    tracking = self.new("tracking.json")
    dump(tracking, {"changes": [{"id": "rev", "kind": "rule", "effective_time": RECENT, "new_text": "Require preview"}]})
    for session in ("alpha", "beta"):
      self.source(session, [user(), inst("Require preview", RECENT), call("local-id", RECENT)])
    path, _ = self.prepare(tracking_context=tracking)
    items = self.stage(path, "reading")["items"]
    claims = [{"issue_id": "issue", "change_id": "rev", "outcome": "recurrence", "opportunity": "applicable",
               "behavior": "violated", "evidence": [{"session": item["session"], "source_line": 3, "quote": "ls", "role": "action"}]}
              for item in items]
    self.validate(path, "reading", [self.transcript(item, self.report(item, tracking_observations=[claim]))
                                    for item, claim in zip(items, claims, strict=False)])
    self.validate(path, "session-merge", [])
    cross, = self.stage(path, "cross")["items"]
    key = "local-id|rev"
    merged = {"observation_key": key, "disposition": "merged", "merged_into": key,
              "merged_from": [{"unit": item["unit"], "issue_id": "issue"} for item in items]}
    report = self.report(cross, patterns=[], dispositions=[], tracking_observations=claims[:1], tracking_dispositions=[merged])
    self.assertIn("distinct original actions share the observation key", self.cross_errors(path, cross, report))

  def test_cross_conflicting_observations_keep_both_claims_and_cannot_be_merged_away(self):
    path, _ = self.prepare([user(), call("conflict", RECENT), assistant("Counterexample: delivery was not committed")])
    item, = self.stage(path, "reading")["items"]
    point = {"session": "human", "source_line": 2, "quote": "ls", "role": "action"}
    opposing = {"session": "human", "source_line": 3, "quote": "delivery was not committed", "role": "context"}
    claims = [{"issue_id": "issue", "change_id": "change", "outcome": outcome, "evidence": points} for outcome, points in
              (("recurrence", [point]), ("opportunity_met", [point, opposing]))]
    self.validate(path, "reading", [self.transcript(item, self.report(item, tracking_observations=claims))])
    self.validate(path, "session-merge", [])
    cross, = self.stage(path, "cross")["items"]
    key = "conflict|change"
    kept = {"observation_key": key, "disposition": "kept"}
    report = self.report(cross, patterns=[], dispositions=[], tracking_observations=claims, tracking_dispositions=[kept])
    self.assertIn("conflicting source outcomes", self.cross_errors(path, cross, report))
    report["tracking_dispositions"] = [{"observation_key": key, "disposition": "reclassified", "to_outcome": "unreviewed",
                                        "reason": "The result supports two interpretations"}]
    report["tracking_observations"] = [{**claims[0], "outcome": "unreviewed", "evidence": [point, opposing]}]
    reclassified = copy.deepcopy(report["tracking_dispositions"])
    report["tracking_dispositions"][0].pop("reason")
    self.assertIn("reclassified requires a reason", self.cross_errors(path, cross, report))
    report["tracking_dispositions"] = reclassified
    self.cross_errors(path, cross, report, code=0)
    saved = json.loads((path.parent / "validated/cross-session.json").read_text())
    claims = saved.get("tracking_conflicts", {}).get(key, [])
    self.assertEqual([(c["outcome"], [(p["source_line"], p["quote"]) for p in c["evidence"]]) for c in claims],
                     [("recurrence", [(2, "ls")]), ("opportunity_met", [(2, "ls"), (3, "delivery was not committed")])])

  def test_reading_names_the_tracking_context_quote_that_misses_its_line(self):
    # 2026-12-25: s47-u15 was resent with an error that named no quote, so the repair kept the same bad one.
    path, _ = self.prepare([user(), call("named", RECENT), assistant("Delivery was not committed")])
    item, = self.stage(path, "reading")["items"]
    claim = {"issue_id": "issue", "change_id": "change", "outcome": "opportunity_met", "opportunity": "applicable",
             "behavior": "followed", "evidence": [
               {"session": "human", "source_line": 2, "quote": "ls", "role": "action"},
               {"session": "human", "source_line": 3, "quote": "never said here", "role": "context"}]}
    result = self.validate(path, "reading", [self.transcript(item, self.report(item, tracking_observations=[claim]))])
    error, = result["units"][0]["errors"]
    self.assertIn("tracking context quote does not match the cited source line", error)
    self.assertIn("[line=3]", error)
    self.assertIn("never said here", error)

  def test_cross_recurrences_that_disagree_on_coverage_need_an_explicit_judgment(self):
    # 2026-12-21: two reading slices wrote one action as recurrence with covered yes/unknown; cross kept both and
    # retro-store ingest refused the batch ("conflicting observation in one run").
    path, _ = self.prepare([user(), call("covered", RECENT)])
    item, = self.stage(path, "reading")["items"]
    point = {"session": "human", "source_line": 2, "quote": "ls", "role": "action"}
    claims = [{"issue_id": "issue", "change_id": "change", "outcome": "recurrence", "covered": covered, "evidence": [point]}
              for covered in ("yes", "unknown")]
    self.validate(path, "reading", [self.transcript(item, self.report(item, tracking_observations=claims))])
    self.validate(path, "session-merge", [])
    cross, = self.stage(path, "cross")["items"]
    key = "covered|change"
    report = self.report(cross, patterns=[], dispositions=[], tracking_observations=claims,
                         tracking_dispositions=[{"observation_key": key, "disposition": "kept"}])
    errors = self.cross_errors(path, cross, report)
    self.assertIn("conflicting recurrence coverage", errors)
    self.assertRegex(errors, r"\d+ tracking accounting errors: ")
    report["tracking_dispositions"] = [{"observation_key": key, "disposition": "reclassified", "to_outcome": "recurrence",
                                        "reason": "The two slices disagree on coverage; keep unknown"}]
    report["tracking_observations"] = [claims[1]]
    self.cross_errors(path, cross, report, code=0)

  def test_cross_rejects_observations_whose_change_belongs_to_another_issue(self):
    # 2026-12-21: three readings tagged a change to the wrong issue or wrote "—"; cross kept them and ingest refused the run.
    tracking = self.new("tracking.json")
    dump(tracking, {"changes": [{"id": "rev", "issue_id": "owner", "kind": "rule", "effective_time": RECENT,
                                 "new_text": "Require preview"}]})
    path, _ = self.prepare([user("Require preview"), inst("Require preview", RECENT), call("wrong", RECENT)],
                           tracking_context=tracking)
    item, = self.stage(path, "reading")["items"]
    claim = {"issue_id": "other", "change_id": "rev", "outcome": "recurrence", "opportunity": "applicable",
             "behavior": "violated", "evidence": [{"session": "human", "source_line": 3, "quote": "ls", "role": "action"}]}
    self.validate(path, "reading", [self.transcript(item, self.report(item, tracking_observations=[claim]))])
    self.validate(path, "session-merge", [])
    cross, = self.stage(path, "cross")["items"]
    key = "wrong|rev"
    report = self.report(cross, patterns=[], dispositions=[], tracking_observations=[claim],
                         tracking_dispositions=[{"observation_key": key, "disposition": "kept"}])
    self.assertIn("is not on issue other", self.cross_errors(path, cross, report))
    report["tracking_observations"] = []
    report["tracking_dispositions"] = [{"observation_key": key, "disposition": "rejected",
                                        "reason": "The change belongs to issue owner, not other"}]
    self.cross_errors(path, cross, report, code=0)

  def test_all_three_stages_derive_the_same_event_key(self):
    path, _ = self.prepare([user("source finding"), call("toolu_F5", RECENT), assistant("x" * 850000)])
    items = self.stage(path, "reading")["items"]
    self.assertEqual(len(items), 2)
    evidence = [{"session": "human", "source_line": 2, "quote": "ls", "role": "action"}]
    observation = {"issue_id": "iss-1", "change_id": "chg-1", "outcome": "recurrence", "evidence": evidence}
    ids = [item["unit"] + ":f" for item in items]

    def finding(key):
      return {"id": key, "evidence": [{"session": "human", "source_line": 1, "quote": "source finding"}],
              "counterevidence": "bounded counterevidence"}

    dirs = [self.transcript(item, self.report(item, [finding(key)], tracking_observations=[observation] if n == 0 else []))
            for n, (item, key) in enumerate(zip(items, ids, strict=False))]
    self.validate(path, "reading", dirs)
    merge = self.stage(path, "session-merge")["items"][0]
    quote = [{"session": "human", "source_line": 1, "quote": "source finding"}]
    pattern = {"id": merge["unit"] + "-P1", "source_finding_ids": ids, "evidence": quote, "counterevidence": "bounded counterevidence"}
    merged = self.report(merge, patterns=[pattern], tracking_observations=[observation],
                         dispositions=[{"source_finding_id": key, "disposition": "merged", "reason": "same cause"} for key in ids])
    self.validate(path, "session-merge", [self.transcript(merge, merged)])
    cross = self.stage(path, "cross")["items"][0]
    sid = pattern["id"]
    report = self.report(cross, patterns=[{"id": "P1", "source_finding_ids": [sid], "evidence": quote, "counterevidence": "bounded counterevidence"}],
                         tracking_observations=[observation], dispositions=[{"source_record_id": sid, "disposition": "kept", "reason": "relevant"}],
                         tracking_dispositions=[{"observation_key": "toolu_F5|chg-1", "disposition": "kept"}])
    self.validate(path, "cross", [self.transcript(cross, report)])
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

  def tracking_errors(self, observations, code=0):
    path, _ = self.prepare([user(), call("toolu_T", RECENT)], reread=True)
    items = self.stage(path, "reading")["items"]
    dirs = [self.transcript(item, self.report(item, tracking_observations=observations)) for item in items]
    result = self.validate(path, "reading", dirs, code=code)
    self.assertEqual(bool(result["open_items"]), bool(result["units"][0]["errors"]))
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
      result = self.validate(path, "session-merge", [self.transcript(merge, report)], code=code)
      return " | ".join(error for unit in result["units"] for error in unit["errors"])

    # 2026-12-21: every merge carries tracking from the validated readings, so a seat's own tracking is never used.
    merge_with([seen, {"issue_id": "iss-null", "change_id": None, "outcome": "unreviewed"}], 0)
    carried = json.loads((path.parent / "validated" / (merge["unit"] + ".json")).read_text())["tracking_observations"]
    self.assertEqual({(o["issue_id"], o["change_id"]) for o in carried}, {("iss-1", "chg-1")})
    cross = self.stage(path, "cross")["items"][0]
    cross_pattern = {"id": "P1", "source_finding_ids": [pattern["id"]], "evidence": evidence, "counterevidence": "bounded counterevidence"}
    kept = [{"source_record_id": pattern["id"], "disposition": "kept", "reason": "relevant"}]

    def cross_with(observations, code):
      report = self.report(cross, patterns=[cross_pattern], tracking_observations=observations, dispositions=kept)
      result = self.validate(path, "cross", [self.transcript(cross, report)], code=code)
      return " | ".join(error for unit in result["units"] for error in unit["errors"])

    errors = cross_with([seen, {"issue_id": "iss-null", "change_id": None, "outcome": "unreviewed"}], 0)
    self.assertIn("tracking_observations[1]", errors)
    self.assertIn("iss-null", errors)
    self.assertIn("iss-bare", cross_with([seen, {"issue_id": "iss-bare", "change_id": "chg-1", "outcome": "not_applicable"}], 0))
    cross_with([seen, {"issue_id": "iss-ok", "change_id": "chg-2", "outcome": "unreviewed"}], 0)

  def test_an_observation_without_a_change_never_becomes_a_none_key(self):
    path, _ = self.prepare([user(), call("toolu_N", RECENT)])
    dump(path.parent / "tracking-context.json", {"changes": [
      {"id": "chg-1", "kind": "hook", "effective_time": "2026-10-20T00:30:00Z"}]})
    bad = {"issue_id": "iss-null", "change_id": None, "outcome": "recurrence",
           "evidence": [{"session": "human", "source_line": 2, "quote": "ls", "role": "action"}]}
    items = self.stage(path, "reading")["items"]
    dirs = [self.transcript(item, self.report(item, tracking_observations=[bad])) for item in items]
    self.assertTrue(self.validate(path, "reading", dirs)["open_items"])
    flagged = json.loads((path.parent / "validated" / (items[0]["unit"] + ".json")).read_text())
    self.assertTrue(flagged["tracking_observations"][0]["unconfirmed"])
    self.assertEqual(flagged["tracking_observations"][0]["events"], [])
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

    errors = validate_with(orphan, 0)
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
            for n, (item, key) in enumerate(zip(items, ids, strict=False))]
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
      result = self.validate(path, "session-merge", [self.transcript(merge, report)], code=code)
      return " | ".join(error for unit in result["units"] for error in unit["errors"])

    # 2026-12-21: every merge carries tracking from the validated readings, so a seat's malformed roles are never used.
    for label, observation in bad.items():
      self.assertEqual(merge_with(observation, 0), "", label)
    merge_with(seen, 0)
    cross = self.stage(path, "cross")["items"][0]
    cross_pattern = {"id": "P1", "source_finding_ids": [pattern["id"]], "evidence": quote, "counterevidence": "bounded counterevidence"}
    kept = [{"source_record_id": pattern["id"], "disposition": "kept", "reason": "relevant"}]

    def cross_with(observation, destinations, code):
      report = self.report(cross, patterns=[cross_pattern], tracking_observations=[observation], dispositions=kept,
                           tracking_dispositions=destinations)
      result = self.validate(path, "cross", [self.transcript(cross, report)], code=code)
      return " | ".join(error for unit in result["units"] for error in unit["errors"])

    one = [{"observation_key": "toolu_R|chg-1", "disposition": "kept"}]
    for label, observation in bad.items():
      self.assertTrue(cross_with(observation, one, 0), label)
    # One destination for the one action; the context's own call (toolu_R2) owes none and may not be given one.
    cross_with(seen, one, 0)
    validated = json.loads((path.parent / "validated" / "cross-session.json").read_text())
    kept_observation = validated["tracking_observations"][0]
    self.assertEqual([e["observation_key"] for e in kept_observation["events"]], ["toolu_R|chg-1"])
    self.assertEqual([(e["role"], e.get("event_key")) for e in kept_observation["evidence"]], [("action", None), ("context", "toolu_R")])
    extra = one + [{"observation_key": "toolu_R2|chg-1", "disposition": "kept"}]
    self.assertIn("unknown input observation", cross_with(seen, extra, 0))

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
    del plan["captured_at"]
    plan["unknown"] = [{"session": "sleeptest", "source": str(sdk_cli), "project": str(sdk_cli.parent),
                        "classification": "unknown", "reasons": ["human-origin-unconfirmed"],
                        "slash_only": False, "limitations": [], "estimated_chars": 100}]
    dump(path, plan)
    # Editing the plan changes its preview, so the human approves the edited preview before reading starts.
    fresh = self.cli("preview", "--plan", path)["preview"]
    approval = Path(plan["approval_source"])
    rows = [assistant(fresh["presentation"], timestamp=fresh["issued_at"], uuid="preview"),
            user(fresh["replies"]["approve"], timestamp=fresh["issued_at"], uuid="approval")]
    approval.write_text("".join(json.dumps({**row, "sessionId": approval.stem}, ensure_ascii=False) + "\n" for row in rows))
    self.read_pass(path)
    self.validate(path, "session-merge", [])
    cross = self.stage(path, "cross")["items"][0]
    self.validate(path, "cross", [self.transcript(cross, self.report(cross, patterns=[], dispositions=[]))])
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

    # The missing p2 stays open. The first slice remains reusable.
    first = self.validate(path, "verify", [source_dir], critic_parts=manifest)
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
    pending = self.validate(path, "verify", [source_dir], critic_parts=manifest)["open_items"]
    self.assertIn("current-state evidence", pending[0]["problem"])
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

STRUCTURED_TRACKING = {
  "recurrence": {"opportunity": "applicable", "behavior": "violated"},
  "opportunity_met": {"opportunity": "applicable", "behavior": "followed"},
  "not_applicable": {"opportunity": "no_opportunity", "behavior": "unchecked", "reason": "the command never touched the path"},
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

    def text(body):
      return {"type": "user", "isMeta": True, "timestamp": AFTER,
              "message": {"role": "user", "content": [{"type": "text", "text": body}]}}

    def marker(name):
      return {"type": "user", "timestamp": AFTER,
              "message": {"role": "user", "content": f"<command-name>/{name}</command-name>"}}

    # /demo only ever expanded to the old text; /other later expanded to the new text, which is not /demo's.
    rows = [marker("demo"), text(OLD_RULE), call("toolu_X1", LATER), marker("other"), text(NEW_RULE), call("toolu_X2", "2026-11-02T05:00:00Z")]
    path = self.session("command-borrowed", rows)
    result = self.judge(path, command, line=6)
    self.assertEqual((result["loaded"], result["basis"], result["load_line"]), ("not_loaded", "last_load_is_old_version", 1))
    # Control: the same new text expanded by /demo itself after the other command does count.
    again = self.session("command-reinvoked", rows[:5] + [marker("demo"), text(NEW_RULE), call("toolu_X3", "2026-11-02T05:00:00Z")])
    self.assertEqual(self.judge(again, command, line=8)["loaded"], "loaded")

  def test_hook_and_script_count_as_loaded_only_with_evidence_the_new_version_ran(self):
    # Advisor review 2026-12-21 (Codex 4): 36 of the first run's 38 recurrences rested only on the event being after
    # the effective time. A new file on disk does not show it ran for this event, so that alone stays unchecked.
    for kind in ("hook", "script"):
      exact = self.session(f"{kind}-exact", [user(timestamp=AFTER), call("toolu_H", EFFECTIVE)])
      result = self.judge(exact, self.change(kind), line=2)
      self.assertEqual((result["loaded"], result["basis"], result["load_time"]), ("unchecked", "effective_time_only", EFFECTIVE))
      self.assertIn("沒有", result["reason"])
      ran = assistant([{"type": "tool_use", "id": "toolu_R", "name": "Bash",
                        "input": {"command": "bash ~/.claude/scripts/demo-gate.sh --check"}}], timestamp=EFFECTIVE)
      named = self.judge(self.session(f"{kind}-ran", [user(timestamp=AFTER), ran]), self.change(kind, name="demo-gate.sh"), line=2)
      self.assertEqual((named["loaded"], named["basis"]), ("loaded", "executed_in_event"))
      other = self.judge(exact, self.change(kind, name="demo-gate.sh"), line=2)
      self.assertEqual(other["loaded"], "unchecked")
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

  def test_composition_batch_seat_may_read_its_sources_without_tracking_but_not_an_altered_copy(self):
    # 2026-12-21: 205 sessions' reports came to 22M characters, mostly tracking that batch seats leave to the transfer.
    for view, expect_error in (("exact", None), ("tampered", "read view differs")):
      with self.subTest(view=view):
        fixture = RetroCLI()
        fixture.setUp()
        self.addCleanup(fixture.tmp.cleanup)
        retro, _run, manifest, _plan = fixture.composition_fixture(view=view)
        if expect_error is None:
          retro.composition_manifest_chain(manifest)
        else:
          with self.assertRaises(retro.Invalid) as error:
            retro.composition_manifest_chain(manifest)
          self.assertIn(expect_error, str(error.exception))

  def test_composition_keeps_sessions_on_the_issue_their_batch_matched_unless_the_synthesis_says_why(self):
    # Advisor review 2026-12-21 (Codex 1): the synthesis seat could fold sources its batches had matched to another
    # issue into one main item; 28 of the first run's 65 carried several issues and 15 passed only on borrowed sessions.
    fixture = RetroCLI()
    fixture.setUp()
    self.addCleanup(fixture.tmp.cleanup)
    retro = fixture.retro()
    run = fixture.new("split-run")
    run.mkdir()
    dump(run / "issue-sessions.json", {"issues": [
      {"id": "iss-a", "title": "A", "decision": None, "source_sessions": ["old-1"], "sessions_since_decision": []},
      {"id": "iss-b", "title": "B", "decision": None, "source_sessions": [], "sessions_since_decision": []}]})

    def record(number):
      session = f"s{number}"
      return {"id": f"r{number}", "action_events": [{"session": session, "event_key": f"{session}:tool:t{number}"}],
              "evidence": [{"session": session, "source_line": 2, "quote": "ls", "role": "action"}], "outcome_fact": "unknown",
              "environment_change_candidate": "未拍板", "observation": "listing"}

    records = [record(n) for n in range(1, 5)]

    def batch(issue, ids):
      return {"id": "cross-b01-P" + issue, "source_finding_ids": ids, "matched_issue_id": issue, "observation": "batch " + issue,
              "environment_change_candidate": "未拍板", "irreversible_data_loss": False}

    def chain(rematched=None):
      main = {"id": "P1", "source_finding_ids": ["r1", "r2", "r3", "r4"], "matched_issue_id": "iss-a", "observation": "merged",
              "environment_change_candidate": "未拍板", "irreversible_data_loss": False, **({"rematched": rematched} if rematched else {})}
      return {"partial": {"patterns": [main], "dispositions": [{"id": r["id"], "verdict": "merged", "reason": "x"} for r in records]},
              "source_records": records, "taxonomy_input": {"groups": []}, "taxonomy": {"mapping": [], "definitions": []},
              "decisions": [], "remaining": {"pending_prior_rejections": []}, "run": run,
              "transfer": {"tracking_observations": [], "tracking_dispositions": []}, "manifest_path": run / "m.json",
              "partial_path": run / "p.json", "writer_artifacts": [],
              "batches": [{"normalized": {"patterns": [batch("iss-a", ["r1", "r2"]), batch("iss-b", ["r3", "r4"])]}}]}

    split = retro.composition_output(chain())
    self.assertEqual(split["patterns"], [])
    homes = {row["matched_issue_id"]: row["source_finding_ids"] for row in split["secondary_patterns"]}
    self.assertEqual(homes, {"iss-a": ["r1", "r2"], "iss-b": ["r3", "r4"]})
    explained = retro.composition_output(chain({"r3": "same missing gate as iss-a", "r4": "same missing gate as iss-a"}))
    self.assertEqual([(row["matched_issue_id"], row["source_finding_ids"]) for row in explained["patterns"]],
                     [("iss-a", ["r1", "r2", "r3", "r4"])])
    half = retro.composition_output(chain({"r3": "same missing gate as iss-a", "r4": " "}))
    # r3 moves with a reason and r4 goes home: iss-a keeps three sessions plus one earlier, which still surfaces.
    self.assertEqual([(row["matched_issue_id"], row["source_finding_ids"]) for row in half["patterns"]], [("iss-a", ["r1", "r2", "r3"])])
    self.assertEqual([(row["matched_issue_id"], row["source_finding_ids"]) for row in half["secondary_patterns"]], [("iss-b", ["r4"])])

  def test_composition_refuses_a_batch_report_that_did_not_finish(self):
    # Advisor review 2026-12-21 (Codex 6): composition set every batch report to complete before checking it, so a
    # seat that stopped half way passed as finished.
    for status in ("partial", "failed"):
      with self.subTest(status=status):
        fixture = RetroCLI()
        fixture.setUp()
        self.addCleanup(fixture.tmp.cleanup)
        retro, _run, manifest, _plan = fixture.composition_fixture(analyst_status=status)
        with self.assertRaises(retro.Invalid) as error:
          retro.composition_manifest_chain(manifest)
        self.assertIn("not complete", str(error.exception))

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
      result = retro.composition_check(manifest)
      self.assertTrue(result["pass"])
      self.assertIn("did not fully read", str(result["open_items"]))
      self.assertIn(expect_error, str(result["open_items"]))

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
                {**good, "items": [good["items"][0]] * (fixture.retro().CROSS_MAX_BATCHES + 1)},
                {k: v for k, v in good.items() if k != "tracking_context_path"}):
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

  def test_synthesis_packet_keeps_only_event_keys_and_still_accepts_earlier_slim_packets(self):
    fixture = RetroCLI()
    fixture.setUp()
    self.addCleanup(fixture.tmp.cleanup)
    retro = fixture.retro()
    event = {"event_key": "sess-a:record:r1:0", "session": "sess-a", "source_line": 7, "event_time": "2026-12-19T09:45:59Z"}
    expected = [{"unit": "cross-b01", "limitations": [], "dispositions": [{"id": "s01-u01-F1", "verdict": "kept"}],
                 "patterns": [{"id": "cross-b01-P1", "observation": "o", "source_finding_ids": ["s01-u01-F1"],
                               "evidence": [{"session": "s", "source_line": 1, "quote": "q"}], "action_events": [event]}]}]
    slim = retro.synthesis_batches(expected)
    self.assertEqual(slim[0]["patterns"][0]["action_events"], [{"event_key": "sess-a:record:r1:0"}])
    self.assertNotIn("evidence", slim[0]["patterns"][0])
    self.assertEqual(expected[0]["patterns"][0]["action_events"], [event])
    self.assertTrue(retro.synthesis_packet_matches(slim, expected))
    earlier = copy.deepcopy(expected)
    earlier[0]["patterns"][0].pop("evidence")
    self.assertTrue(retro.synthesis_packet_matches(earlier, expected))
    swapped = copy.deepcopy(slim)
    swapped[0]["patterns"][0]["action_events"] = [{"event_key": "sess-b:record:r9:0"}]
    self.assertFalse(retro.synthesis_packet_matches(swapped, expected))
    half = copy.deepcopy(earlier)
    half[0]["patterns"][0]["action_events"] = [{"event_key": "sess-a:record:r1:0", "session": "sess-a"}]
    self.assertFalse(retro.synthesis_packet_matches(half, expected))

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
    self.assertEqual(fixture.validate(plan_path, "verify", [source_dir])["open_items"][0]["unit"], "verify-current")
    parts = []
    for index, _ in enumerate(items, 1):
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

  def test_composition_keeps_good_decisions_next_to_ambiguous_or_missing_ones(self):
    fixture = RetroCLI()
    fixture.setUp()
    self.addCleanup(fixture.tmp.cleanup)
    retro, run, manifest, _ = fixture.composition_fixture()
    chain = retro.composition_manifest_chain(manifest)
    names = ["ok", "twice", "missing", "unknown", "no-reason", "wrong-match"]
    chain["source_records"] = [{"id": name, "evidence": []} for name in names]
    candidates = [{"id": name, "pending_source_ids": [name]} for name in names]
    candidates[-1]["matched_issue_id"] = "bogus"
    rows = [{"id": name, "verdict": "new_group", "target": name, "reason": "review"} for name in names]
    rows[-2].pop("reason")
    chain["decisions"] = [{"artifact": {"unit": "D"}, "input": {"candidates": candidates},
                           "report": {"decisions": [rows[0], rows[1], rows[1], *rows[3:]]}}]
    chain["taxonomy_input"] = {"groups": [{"key": key, "target": key, "unit": "D"} for key in names]}
    chain["taxonomy"] = {"mapping": [{"key": key, "target": key} for key in names],
                         "definitions": [{"target": key} for key in names if key != "unknown"]}
    output = retro.composition_output(chain)
    results = {row["source_finding_ids"][0]: row for row in output["secondary_patterns"]}
    self.assertEqual(set(results), set(names))
    self.assertEqual([key for key, row in results.items() if not row.get("unconfirmed")], ["ok"])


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
    for mapping in ([{"key": "G001", "target": "N1"}, {"key": "G001", "target": "N2"}],
                    [{"key": "G002", "target": "N1"}]):
      chain["taxonomy"]["mapping"] = mapping
      pending, = retro.composition_output(chain)["secondary_patterns"]
      self.assertIn("decision target", str(pending["unconfirmed"]))
      self.assertEqual(pending["source_finding_ids"], ["source-1"])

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
            if (not isinstance(rej, dict) or not isinstance(rej.get("source_finding_ids"), list)
                or any(not isinstance(r, str) for r in rej["source_finding_ids"])
                or unresolved_sess_count(rej["source_finding_ids"]) >= 4):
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
      completed_window(reports / "prev-run" / "completion.json", projects,
                       "2026-11-24T00:00:00Z", "2026-11-25T12:00:00Z")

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

      # B1 is two pages as day context and two pages as a late-visible supplement. Six other sources use one each.
      # Day retains the duplicate-stem estimate (2+2); last-success estimates the actual selected blocks (1+2).
      self.assertEqual(data["options"]["day"]["window_estimated_pages"], 12)
      self.assertEqual(data["options"]["last-success"]["window_estimated_pages"], 11)
      self.assertEqual([(e["session"], e["kind"]) for e in data["coverage"]["supplements"]], [("s-b1", "late-visible")])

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
