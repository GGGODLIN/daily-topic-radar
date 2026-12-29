"""部分批先入庫、補讀後再匯入完成版：只能修訂部分批自己寫入的發現，每題的場次以最新版為準。"""
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

SPEC = importlib.util.spec_from_file_location("w161c_flow", Path(__file__).with_name("test_w161b_session_retro_pipeline.py"))
flow = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(flow)
store = flow.store


class Round(flow.Supplemented):
    """補讀前後各整合、匯入一次；第一次整合把所有場次的發現併成一項，補讀後才拆開。"""

    def seat(self, stage, name, reads, report_path, report):
        if stage == "cross-first" and report["secondary_patterns"]:
            first, *rest = report["secondary_patterns"]
            for row in rest:
                first["source_record_ids"] += row["source_record_ids"]
                first["evidence"] += row["evidence"]
            report["secondary_patterns"] = [first]
        super().seat(stage, name, reads, report_path, report)

    def partial(self):
        self.talk()
        self.prepare()
        self.reading()
        self.merge()
        self.direct_cross("cross-first")
        self.ingest("partial")

    def complete(self):
        self.supplement()
        self.merge()
        self.direct_cross("cross-second")
        self.verify(False)
        (self.dir / "final.md").write_text("報告\n", encoding="utf-8")
        self.run(flow.retro.finish, "finish", "--plan", self.plan)
        self.ingest("complete")

    def write(self, *rows):
        with (self.root / "store/records.jsonl").open("a", encoding="utf-8") as handle:
            handle.writelines(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)

    def discoveries(self):
        return [row for row in map(json.loads, (self.root / "store/records.jsonl").read_text(encoding="utf-8").splitlines()) if row["type"] == "discovery"]

    def sessions(self):
        store.issue_index(self.store, str(self.root / "index"))
        return {row["id"]: row for row in flow._read(self.root / "index/issue-sessions.json")["issues"]}


@pytest.mark.parametrize("lean", [1, 5])
def test_a_completion_cannot_replace_a_discovery_its_partial_batch_did_not_write(lean):
    """完成版新增的發現若撞上別輪已有的編號，照舊拒收，那一題的場次還在。"""
    with TemporaryDirectory() as tmp, Round(tmp, flow.Steady(lean)) as machine:
        machine.partial()
        written = machine.discoveries()
        assert len(written) == (lean == 1)
        # 發現照 S1、S2… 編號；別輪佔住的是部分批沒用到的下一號。
        taken = f"discovery:{machine.dir.name}:S{len(written) + 1}"
        machine.write({"id": "issue:previous", "type": "issue", "issue_id": "previous", "title": "別輪的題", "related_to": []},
                      {"id": taken, "type": "discovery", "issue_id": "previous", "source": {"path": "/x", "line": 1, "quote": "q"},
                       "verification": "pending", "review_sources": [], "scope": "s", "raw": {"source_sessions": ["old"]}})
        with pytest.raises(store.Invalid, match="conflicting entry id: " + taken):
            machine.complete()
        shown, = store.list_issues(machine.store, "previous")["issues"]
        assert shown["source_sessions"] == ["old"]


@pytest.mark.parametrize("field", ["source", "cutoff"])
def test_a_round_that_reuses_the_folder_name_cannot_replace_the_earlier_rounds_discovery(field):
    """輪次編號只是資料夾名稱；來源或截止時間不同就是另一輪，照舊拒收，原題不動。"""
    with TemporaryDirectory() as tmp, Round(tmp, flow.Steady(1)) as machine:
        machine.partial()
        path = machine.root / "store/records.jsonl"
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        batch, = (row for row in rows if row["id"].startswith("run-batch:"))
        batch[field] = {"source": "/elsewhere/cross-session.json", "cutoff": "2026-01-01T00:00:00+00:00"}[field]
        path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
        before = machine.discoveries()
        with pytest.raises(store.Invalid, match="conflicting entry id: discovery:"):
            machine.complete()
        assert machine.discoveries() == before


def test_a_split_finding_no_longer_counts_the_sessions_moved_out_of_it():
    """原題只算仍引用的場次；兩次匯入之間擱置過，擱置前看過的場次也不算新的。"""
    with TemporaryDirectory() as tmp, Round(tmp, flow.Steady(1)) as machine:
        machine.partial()
        first, = machine.discoveries()
        issue, before = first["issue_id"], machine.sessions()[first["issue_id"]]["source_sessions"]
        assert len(before) > 1
        machine.write({"id": "u:hold", "type": "decision", "issue_id": issue, "action": "hold", "source": {"path": "/x", "line": 1, "quote": "q"}, "event_uuid": "u"})
        machine.complete()
        latest = [row for row in machine.discoveries() if row["issue_id"] == issue][-1]
        cited = {point["session"] for point in latest["raw"]["evidence"]}
        assert set(before) - cited and cited - set(before)
        counted = machine.sessions()[issue]
        assert set(counted["source_sessions"]) == cited
        assert set(counted["sessions_since_decision"]) == cited - set(before)
