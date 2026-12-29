"""整條回顧流程多輪走完：閱讀、整合、分批、合成、裁決、分類、組裝、查核、收尾、匯入累積庫；每席都照規則交件時不得卡住。"""
import argparse
import importlib.util
import itertools
import json
import os
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID

from hypothesis import given, settings
from hypothesis import strategies as st

HERE = Path(__file__).resolve().parents[2] / "scripts/local-analysis"
if str(HERE) not in sys.path:
    sys.path.append(str(HERE))


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


retro = _load("w161_session_retro_pipeline", "session-retro.py")
importer = _load("w161_retro_import_pipeline", "retro-import.py")
store = _load("w161_retro_store_pipeline", "retro-store.py")
evidence = _load("w161_distill_evidence_pipeline", "distill-evidence.py")
NOW = datetime(2026, 10, 20, 4, 0, tzinfo=UTC)
ACTION = re.compile(r"\[line=(\d+) timestamp=\S+ window assistant-tool_use\]\n[^\n]*?(run-\w+) ")


def _read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


class Machine:
    """一台假機器與照規則做事的各席位；rng 決定對話內容與各席的合法選擇。"""

    def __init__(self, tmp, rng):
        self.root, self.rng, self.now, self.round, self.serial = Path(tmp).resolve(), rng, NOW, 0, 0
        for folder in ("projects/work", "reports", "store", "config/projects/control"):
            (self.root / folder).mkdir(parents=True)
        self.store = str(self.root / "store")
        template = self.root / "template.js"
        template.write_text("const preset = null\n", encoding="utf-8")
        self.code = self.root / "current.py"
        self.code.write_text("def now():\n  pass\n", encoding="utf-8")
        rows = [{"id": f"issue:{key}", "type": "issue", "issue_id": key, "title": title, "related_to": []} for key, title in (("I1", "舊題一"), ("I2", "舊題二"))]
        rows += [{"id": f"event:h{n}", "type": "event", "session": f"h{n}", "event_at": "2026-10-01T00:00:00Z", "anchors": [], "verification": "uncertain",
                  "review_sources": [], "scope": "s", "issue_ids": ["I1", "I2"][:n % 2 + 1]} for n in range(3)]
        rows.append({"id": "change:c1", "type": "change", "issue_id": "I1", "change_id": "c1", "effective_at": "2026-10-18T00:00:00Z",
                     "source": {"path": "/x", "line": 1, "quote": "q"}, "condition": "觀察條件"})
        (self.root / "store/records.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        # 抽樣用的識別碼改成流水號，抽到哪些單位才會只由 Hypothesis 決定。
        serials = itertools.count(1)
        self.patches = [patch.object(retro, "uuid4", lambda: UUID(int=next(serials))), patch.object(retro, "REFERENCES", []), patch.object(retro, "WORKFLOW_TEMPLATE", template),
                        patch.dict(retro.CROSS_TEMPLATES, dict.fromkeys(retro.CROSS_TEMPLATES, template)),
                        patch.object(retro, "list_transcripts", lambda **_k: [str(p) for p in sorted((self.root / "projects/work").glob("*.jsonl"))]),
                        patch.object(retro, "check_transcript_sources", lambda **_k: None),
                        patch.object(retro, "prepare_rule_basis", lambda *_a: {"reason": "fixture"}),
                        patch.dict(os.environ, {"HOME": str(self.root / "home"), "CLAUDE_CONFIG_DIR": str(self.root / "config")})]

    def __enter__(self):
        for item in self.patches:
            item.start()
        return self

    def __exit__(self, *_):
        for item in self.patches:
            item.stop()

    def run(self, handler, *words):
        return handler(retro.parser().parse_args([str(word) for word in words]))

    def talk(self):
        """這一輪每場新增一則真人訊息與數個工具動作；偶爾有一筆超長輸入（會走濃縮與全文抽查）。"""
        for number in range(self.rng.randint(1, 6)):
            session = f"s{self.rng.randint(0, 7)}" if self.round else f"s{number}"
            path = self.root / f"projects/work/{session}.jsonl"
            lines = path.read_text(encoding="utf-8") if path.exists() else ""
            for step in range(self.rng.randint(1, 3) + 1):
                self.serial += 1
                base = {"sessionId": session, "timestamp": retro.iso(self.now - timedelta(minutes=50 - step)), "uuid": f"e{self.serial}"}
                command = f"run-e{self.serial} " + ("長" * 2500 if self.rng.random() < 0.1 else "")
                row = ({**base, "type": "assistant", "message": {"role": "assistant", "id": f"m{self.serial}", "content": [
                    {"type": "tool_use", "id": f"t{self.serial}", "name": "Bash", "input": {"command": command}}]}} if step else
                    {**base, "type": "user", "promptSource": "typed", "origin": {"kind": "human"}, "message": {"role": "user", "content": "開工"}})
                lines += json.dumps(row, ensure_ascii=False) + "\n"
            path.write_text(lines, encoding="utf-8")

    def seat(self, stage, name, reads, report_path, report):
        """一個席位的逐字紀錄：讀完指定檔案、寫出報告。"""
        folder = self.root / f"seats-{self.round}-{stage}"
        folder.mkdir(exist_ok=True)
        body = json.dumps(report, ensure_ascii=False)
        Path(report_path).parent.mkdir(parents=True, exist_ok=True)
        Path(report_path).write_text(body, encoding="utf-8")
        calls = [("Read", {"file_path": str(p)}, "\n".join(f"{n}\t{text}" for n, text in enumerate(Path(p).read_text(encoding="utf-8").split("\n"), 1)))
                 for p in reads] + [("Write", {"file_path": str(report_path), "content": body}, "ok")]
        rows = [{"type": "user", "message": {"role": "user", "content": "工作單"}}]
        for number, (tool, inputs, output) in enumerate(calls):
            rows += [{"type": "assistant", "message": {"id": f"m{number}", "content": [{"type": "tool_use", "id": f"c{number}", "name": tool, "input": inputs}]}},
                     {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": f"c{number}", "content": output}]}}]
        (folder / f"agent-{name.replace(':', '_')}.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")

    def seats(self, stage):
        folder = self.root / f"seats-{self.round}-{stage}"
        folder.mkdir(exist_ok=True)
        return "--transcript-dir", folder

    def passed(self, result):
        assert result["pass"], [unit for unit in result["units"] if not unit["pass"]]

    def prepare(self):
        context = self.root / f"context-{self.round}.json"
        context.write_text(json.dumps({k: v for k, v in store.tracking_context(self.store, None).items() if k not in ("ok", "command")}, ensure_ascii=False), encoding="utf-8")
        control = self.root / f"config/projects/control/main{self.round}.jsonl"
        control.touch()
        found = self.run(retro.inventory, "inventory", "--projects-root", self.root / "projects", "--reports-root", self.root / "reports",
                         "--out", self.root / f"inventory-{self.round}", "--now", retro.iso(self.now))
        made = self.run(retro.prepare, "prepare", "--inventory", found["inventory_path"], "--out", self.root / f"reports/run{self.round}",
                        "--window", "last-success" if self.round else "day", "--approval-source", control, "--tracking-context", context)
        preview, stamp = made["preview"], made["preview"]["issued_at"]
        control.write_text("".join(json.dumps({"sessionId": control.stem, "timestamp": stamp, **r}, ensure_ascii=False) + "\n" for r in (
            {"type": "assistant", "uuid": "p", "message": {"role": "assistant", "content": [{"type": "text", "text": preview["presentation"]}]}},
            {"type": "user", "uuid": "q", "promptSource": "typed", "origin": {"kind": "human"}, "message": {"role": "user", "content": preview["replies"]["approve"]}})),
            encoding="utf-8")
        self.plan, self.dir = made["plan_path"], Path(made["plan_path"]).parent
        store.issue_index(self.store, str(self.dir))

    def reading(self):
        actions = 0
        for item in self.run(retro.stage_args, "stage-args", "--plan", self.plan, "--stage", "reading", "--approval-line", 2)["items"]:
            packet = _read(item["packet_path"])
            pages = [page["path"] for page in packet["pages"]]
            findings, tracking = [], []
            for line, quote in ACTION.findall("".join(Path(p).read_text(encoding="utf-8") for p in pages)):
                point = {"session": item["session"], "source_line": int(line), "quote": quote, "role": "action"}
                actions += 1
                if self.rng.random() < 0.7:
                    findings.append({"id": f"{item['unit']}-F{len(findings) + 1}", "observation": "o", "outcome_fact": self.rng.choice(["needs_fix", "harmless"]),
                                     "environment_change_candidate": "改流程", "evidence": [dict(point)]})
                if self.rng.random() < 0.4:
                    tracking.append({"issue_id": self.rng.choice(["I1", "I1", "I2"]), "change_id": "c1", "outcome": "unreviewed", "reason": "r",
                                     "opportunity": self.rng.choice(["applicable", "no_opportunity"]), "behavior": self.rng.choice(["followed", "violated"]),
                                     "evidence": [dict(point)]})
            self.seat("reading", item["unit"], pages + packet["request_index_pages"], item["report_path"], {
                "unit": item["unit"], "session": item["session"], "status": "complete", "findings": findings, "tracking_observations": tracking})
        self.passed(self.run(retro.validate, "validate", "--plan", self.plan, "--stage", "reading", *self.seats("reading")))

    def merge(self):
        for item in self.run(retro.stage_args, "stage-args", "--plan", self.plan, "--stage", "session-merge")["items"]:
            found = [row for path in item["input_reports"] for row in _read(path)["findings"]]
            self.seat("merge", item["unit"], item["input_reports"], item["report_path"], {
                "unit": item["unit"], "session": item["session"], "status": "complete", "tracking_observations": [],
                "patterns": [{**{k: row[k] for k in ("observation", "outcome_fact", "environment_change_candidate", "evidence")},
                              "id": f"{item['unit']}-P{n}", "source_finding_ids": [row["id"]]} for n, row in enumerate(found, 1)],
                "dispositions": [{"source_finding_id": row["id"], "disposition": "kept", "reason": "r"} for row in found]})
        self.passed(self.run(retro.validate, "validate", "--plan", self.plan, "--stage", "session-merge", *self.seats("merge")))

    def prep(self, step, seats=None):
        return self.run(retro.cross_prep, "cross-prep", "--plan", self.plan, "--step", step, *(self.seats(seats) if seats else ()))

    def batches(self, limit):
        with patch.object(retro, "CROSS_BATCH_VIEW_CHARS", limit):
            self.prep("batches")
        preset = _read(self.dir / "cross-batches-preset.json")
        index = self.dir / "issue-index.jsonl"
        known = [json.loads(line)["id"] for line in index.read_text(encoding="utf-8").splitlines()]
        for item in preset["items"]:
            source = {row["id"]: row for path in item["input_reports"] for row in retro.report_records(_read(path))}
            groups, rows = {}, []
            for key in item["expected_source_ids"]:
                rejected = self.rng.random() < 0.15
                rows.append({"id": key, "verdict": "rejected" if rejected else "merged", "reason": "r"})
                if not rejected:
                    groups.setdefault(self.rng.randint(1, 3), []).append(key)
            self.seat("batches", item["unit"], [preset["partition_path"], preset["tracking_context_path"], index, *item["input_reports"]], item["report_path"], {
                "unit": item["unit"], "session": "cross-session", "status": "complete", "dispositions": rows, "tracking_observations": [], "patterns": [
                    {"id": f"{item['unit']}-C{n}", "observation": "o", "matched_issue_id": self.rng.choice([None, None, *known]), "source_finding_ids": keys,
                     "environment_change_candidate": "改流程", "evidence": [e for key in keys for e in source[key]["evidence"]]}
                    for n, keys in enumerate(groups.values(), 1)]})

    def synthesis(self):
        self.prep("synthesis", "batches")
        preset = _read(self.dir / "cross-synthesis-preset.json")
        groups = []
        for row in (p for batch in _read(preset["synthesis_packet_path"])["batches"] for p in batch["patterns"]):
            if self.rng.random() < 0.5:
                continue
            same = [g for g in groups if g["matched_issue_id"] == row["matched_issue_id"]]
            if same and self.rng.random() < 0.5:
                same[0]["source_finding_ids"] += row["source_finding_ids"]
            else:
                groups.append({"id": f"P{len(groups) + 1}", "observation": "o", "matched_issue_id": row["matched_issue_id"],
                               "source_finding_ids": list(row["source_finding_ids"]), "irreversible_data_loss": False})
        self.seat("synthesis", "synthesis", [preset["synthesis_packet_path"], preset["tracking_context_path"], self.dir / "issue-index-synthesis.jsonl"],
                  preset["report_path"], {"unit": "cross-session", "session": "cross-session", "status": "partial", "patterns": groups, "dispositions": [
                      {"id": key, "verdict": "merged", "reason": "r"} for g in groups for key in g["source_finding_ids"]]})

    def decide(self):
        self.prep("decide", "synthesis")
        states = retro.run_issue_states(self.dir)
        orders = _read(self.dir / "cross-decide-preset.json")["orders"]
        for order in orders:
            given, rows, new = _read(order["input_path"]), [], []
            for candidate in given["candidates"]:
                matched = candidate["matched_issue_id"]
                fits = [g["id"] for g in given["existing_patterns"] if matched in (None, g["matched_issue_id"])]
                choices = ["new_group"] + (["merge_existing"] if fits else [])
                # 達到門檻的根因不得駁回，照規則做的裁決席不會這樣交件。
                if not retro.surfaces(states.get(matched), {e["session"] for e in candidate.get("action_events", [])}):
                    choices.append("rejected")
                row = {"id": candidate["id"], "verdict": self.rng.choice(choices), "reason": "r"}
                if row["verdict"] == "merge_existing":
                    row["target"] = self.rng.choice(fits)
                elif row["verdict"] == "new_group":
                    row["target"] = f"N{len(new) + 1:02d}"
                    new.append({"target": row["target"], "matched_issue_id": matched, "observation": "o", "environment_change_candidate": "改流程"})
                rows.append(row)
            self.seat("decide", order["unit"], [order["input_path"]], order["report_path"], {"unit": order["unit"], "status": "complete", "decisions": rows, "new_groups": new})
        return bool(orders)

    def taxonomy(self, decided):
        self.prep("taxonomy", "decide" if decided else None)
        order, = _read(self.dir / "cross-taxonomy-preset.json")["orders"]
        mapping, definitions = [], {}
        for group in _read(order["input_path"])["groups"]:
            same = [key for key, row in definitions.items() if row["matched_issue_id"] == group["matched_issue_id"]]
            target = self.rng.choice(same) if same and self.rng.random() < 0.5 else f"S{len(definitions) + 1}"
            definitions.setdefault(target, {"target": target, "matched_issue_id": group["matched_issue_id"], "observation": "o", "environment_change_candidate": "改流程"})
            mapping.append({"key": group["key"], "target": target, "reason": "r"})
        self.seat("taxonomy", "taxonomy", [order["input_path"]], order["report_path"], {
            "unit": "cross-taxonomy", "status": "complete", "mapping": mapping, "definitions": list(definitions.values())})

    def compose(self):
        manifest = self.prep("manifest", "taxonomy")["manifest_path"]
        self.run(retro.compose_cross, "compose-cross", "--manifest", manifest, "--check-only")
        self.run(retro.compose_cross, "compose-cross", "--manifest", manifest)
        return _read(self.dir / "validated/cross-session.json")

    def verify(self, primary):
        parts = ()
        if primary:
            split = ("--source-split",) if self.rng.random() < 0.5 else ()
            made = self.run(retro.cross_prep, "cross-prep", "--plan", self.plan, "--step", "verify-parts", "--part-size", self.rng.randint(1, 3), *split)
            parts = ("--critic-parts", made["critic_parts"])
        documents = {s["session"]: s["document"] for s in _read(self.plan)["sessions"]}
        for item in self.run(retro.stage_args, "stage-args", "--plan", self.plan, "--stage", "verify", *parts)["items"]:
            current = item["unit"].startswith("verify-current")
            inputs = [item["slice_path"], item["index_path"]] if item.get("slice_path") else item["input_reports"]
            verdicts = [{"pattern_id": row["id"], "verdict": "CONFIRMED", "evidence": [{k: row["evidence"][0][k] for k in ("session", "source_line", "quote")}],
                         **({"current_evidence": [{"path": str(self.code), "line": 1}]} if current else {})} for row in _read(inputs[0])["patterns"]]
            sources = sorted({documents[v["evidence"][0]["session"]] for v in verdicts})
            self.seat("verify", item["unit"], [*inputs, *sources, *([self.code] if current else [])], item["report_path"], {
                "unit": item["unit"], "session": "cross-session", "status": "complete", "verdicts": verdicts})
        self.passed(self.run(retro.validate, "validate", "--plan", self.plan, "--stage", "verify", *parts, *self.seats("verify")))

    def ingest(self, name):
        packet = importer.build_packet(str(self.dir), {}, store_issues=importer.load_store_issues(self.store))
        path = self.root / f"packet-{self.round}-{name}.json"
        importer.write_packet(packet, str(path))
        assert not packet["import_report"]["dispositions"]["unrepresented_ids"]
        planned = store.ingest(self.store, str(path), False)["appended"]
        assert store.ingest(self.store, str(path), True)["appended"] == planned
        assert store.ingest(self.store, str(path), True)["appended"] == 0
        assert packet["run"]["status"] == name


class Supplemented(Machine):
    """同一台假機器，但有一場把工作交給子代理，真人看過結果才批准；閱讀席因此點名要補讀那個子代理。"""

    adopted = None

    def talk(self):
        super().talk()
        path = min((self.root / "projects/work").glob("*.jsonl"))
        name, count = "out-a1.md", len(path.read_text(encoding="utf-8").splitlines())
        self.adopted = {"session": path.stem, "claim": {"result": name, "parent_line": count + 3}}

        def row(second, uuid, role, content, **extra):
            return {"sessionId": path.stem, "type": role, "uuid": uuid, "timestamp": retro.iso(self.now - timedelta(minutes=30) + timedelta(seconds=second)),
                    "message": {"role": role, "content": content, **({"id": "m" + uuid} if role == "assistant" else {})}, **extra}

        parent = [row(0, "p1", "assistant", [{"type": "tool_use", "id": "call", "name": "Agent", "input": {"prompt": "x"}}]),
                  row(100, "p2", "user", [{"type": "tool_result", "tool_use_id": "call", "content": name}], toolUseResult={"agentId": "a1", "status": "completed"}),
                  row(200, "p3", "user", f"我批准部署 {name}", promptSource="typed", origin={"kind": "human"})]
        side = {"agentId": "a1", "isSidechain": True}
        child = [row(1, "c1", "user", "去", **side), row(2, "c2", "assistant", [{"type": "tool_use", "id": "look", "name": "Bash", "input": {"command": "run-child "}}], **side),
                 row(3, "c3", "user", [{"type": "tool_result", "tool_use_id": "look", "content": "好"}], **side),
                 row(50, "c4", "assistant", [{"type": "text", "text": name}], **side)]
        child[-1]["message"]["stop_reason"] = "end_turn"
        folder = path.with_suffix("") / "subagents"
        folder.mkdir(parents=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in parent)
        (folder / "agent-a1.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in child), encoding="utf-8")

    def seat(self, stage, name, reads, report_path, report):
        if stage == "reading" and report["session"] == self.adopted["session"]:
            report["subagent_adoptions"] = [self.adopted["claim"]]
        super().seat(stage, name, reads, report_path, report)

    def supplement(self):
        """開補讀預覽、真人批准、補讀席交件；之後各階段都用補讀計畫。"""
        made = self.run(retro.supplement_run, "supplement", "--plan", self.plan)
        self.plan, preview = made["plan_path"], made["preview"]
        control = self.root / f"config/projects/control/main{self.round}.jsonl"
        with control.open("a", encoding="utf-8") as handle:
            handle.writelines(json.dumps({"sessionId": control.stem, "timestamp": preview["issued_at"], **r}, ensure_ascii=False) + "\n" for r in (
                {"type": "assistant", "uuid": "sp", "message": {"role": "assistant", "content": [{"type": "text", "text": preview["presentation"]}]}},
                {"type": "user", "uuid": "sq", "promptSource": "typed", "origin": {"kind": "human"}, "message": {"role": "user", "content": preview["replies"]["approve"]}}))
        for item in self.run(retro.stage_args, "stage-args", "--plan", self.plan, "--stage", "reading", "--approval-line", 4)["items"]:
            packet = _read(item["packet_path"])
            pages = [page["path"] for page in packet["pages"]]
            line, quote = ACTION.findall("".join(Path(p).read_text(encoding="utf-8") for p in pages))[0]
            self.seat("supplement", item["unit"], pages + packet["request_index_pages"], item["report_path"], {
                "unit": item["unit"], "session": item["session"], "status": "complete", "tracking_observations": [], "findings": [
                    {"id": f"{item['unit']}-F1", "observation": "o", "outcome_fact": "needs_fix", "environment_change_candidate": "改流程",
                     "evidence": [{"session": item["session"], "source_line": int(line), "quote": quote, "role": "action"}]}]})
        self.passed(self.run(retro.validate, "validate", "--plan", self.plan, "--stage", "reading", *self.seats("supplement")))


    def direct_cross(self, name):
        """人少時的單席整合：每筆來源各成一項，子代理那筆和母場第一筆同根因，併進同一項。"""
        item, = self.run(retro.stage_args, "stage-args", "--plan", self.plan, "--stage", "cross")["items"]
        reports = [_read(path) for path in item["input_reports"]]
        groups = []
        for row in (row for report in reports for row in retro.report_records(report)):
            if groups and ":" in row["evidence"][0]["session"]:
                groups[0].append(row)
            else:
                groups.append([row])
        inputs, _ = retro.accounting_inputs({"input_reports": item["input_reports"]})
        self.seat(name, "cross", item["input_reports"], item["report_path"], {
            "unit": "cross-session", "session": "cross-session", "status": "complete", "patterns": [], "secondary_patterns": [
                {"id": f"S{n}", "observation": "o", "matched_issue_id": None, "environment_change_candidate": "改流程",
                 "source_record_ids": [row["id"] for row in rows], "evidence": [point for row in rows for point in row["evidence"]]} for n, rows in enumerate(groups, 1)],
            "dispositions": [{"source_record_id": row["id"], "disposition": "kept", "reason": "r"} for rows in groups for row in rows],
            "tracking_observations": [{key: value for key, value in row.items() if key != "events"} for report in reports for row in report.get("tracking_observations") or []],
            "tracking_dispositions": retro.tracking_transfer_rows(inputs, retro.tracking_change_owners(self.dir))})
        self.passed(self.run(retro.validate, "validate", "--plan", self.plan, "--stage", "cross", *self.seats(name)))


class Steady:
    """固定作風的席位：每次選擇都用同一個傾向，整條流程只由一個小數字決定，反例好縮小。"""

    def __init__(self, lean):
        self.lean = lean

    def random(self):
        return 0.3 + self.lean / 10

    def choice(self, options):
        return options[self.lean % len(options)]

    def randint(self, low, high):
        return low + self.lean % (high - low + 1)


@settings(max_examples=10, deadline=None)
@given(st.integers(0, 5), st.booleans())
def test_supplemented_round_can_be_composed_like_any_other(lean, supplement):
    """session-retro.py:7509-7530、4695-4696、2798-2812；retro-import.py:386-395 | cross-prep 收下補讀計畫、每一席也都照規則交件，
    它產生的 manifest 就必須能組成跨場報告；有沒有補讀子代理都一樣。"""
    with TemporaryDirectory() as tmp, Supplemented(tmp, Steady(lean)) as machine:
        machine.talk()
        machine.prepare()
        machine.reading()
        if supplement:
            machine.supplement()
        machine.merge()
        machine.batches(500_000)
        machine.synthesis()
        machine.taxonomy(machine.decide())
        assert machine.compose()["status"] == "complete"


class Lengthy(Steady):
    """固定作風之外，由 Hypothesis 決定哪些工具輸入特別長（長的會走濃縮頁）。"""

    def __init__(self, lean, long):
        super().__init__(lean)
        self.long = itertools.cycle(long)

    def random(self):
        return 0.05 if next(self.long) else 0.5


@settings(max_examples=10, deadline=None)
@given(st.integers(0, 5), st.lists(st.booleans(), min_size=1, max_size=3))
def test_a_fully_read_day_reports_its_true_denominators(lean, long):
    """distill-evidence.py:93-117；distill-weekly.sh:66 | denominators 是整段時間的日數、場數與工具嘗試數，不明才給 null；
    只算到一部分的數字屬於 verified_subset_denominators。長輸入走濃縮頁不能讓分母變少。"""
    with TemporaryDirectory() as tmp, Machine(tmp, Lengthy(lean, long)) as machine:
        machine.talk()
        machine.prepare()
        machine.reading()
        plan, ledger = _read(machine.plan), machine.root / "ledger.jsonl"
        ledger.touch()
        result = evidence.projection(argparse.Namespace(
            start=plan["window_start"], end=plan["cutoff"], reports_root=str(machine.root / "reports"), projects_root=str(machine.root / "projects"),
            ledger=str(ledger), store=machine.store, plan=[]))
        window = [event for rows in _read(machine.dir / "canonical.json").values() for event in rows if event["scope"] == "window"]
    assert result["coverage"]["status"] == "reviewed"
    assert result["denominators"] in ({"days": None, "sessions": None, "tool_attempts": None}, {
        "days": len({event["event_time"][:10] for event in window}), "sessions": len({event["session"] for event in window}),
        "tool_attempts": sum(event["label"] == "assistant-tool_use" for event in window)})


@settings(max_examples=6, deadline=None)
@given(st.integers(0, 5), st.booleans())
def test_importing_the_partial_batch_does_not_lock_out_the_completed_one(lean, early):
    """retro-store.py:586-587、2159-2181；session-retro.py:2798-2812 | 進度清單把部分批列為待匯入，部分批與完成批共用同一份發現；
    之後補讀子代理、重做整合並走完收尾，完成批仍要能匯入。"""
    with TemporaryDirectory() as tmp, Supplemented(tmp, Steady(lean)) as machine:
        machine.talk()
        machine.prepare()
        machine.reading()
        machine.merge()
        machine.direct_cross("cross-first")
        reports = str(machine.root / "reports")
        waiting = store.list_issues(machine.store, None, summary=True, reports_root=reports)["retro_progress"]["pending_imports"]
        assert [row["status"] for row in waiting] == ["partial"]
        if early:
            machine.ingest("partial")
        machine.supplement()
        machine.merge()
        machine.direct_cross("cross-second")
        machine.verify(False)
        (machine.dir / "final.md").write_text("報告\n", encoding="utf-8")
        machine.run(retro.finish, "finish", "--plan", machine.plan)
        machine.ingest("complete")
