"""distill-evidence.py：同一天讀兩次時，整段總數只算通過驗收的閱讀；兩次讀到的內容互相矛盾就回報不明。"""
import argparse
import json
from tempfile import TemporaryDirectory

import pytest
import test_w161b_session_retro_pipeline as pipeline


class Rereading(pipeline.Machine):
    """第二輪重讀同一天，而不是接著上次讀完的地方。"""

    def run(self, handler, *words):
        if self.round and handler is pipeline.retro.prepare:
            words = [*("day" if word == "last-success" else word for word in words), "--reread"]
        return super().run(handler, *words)

    def edit_last_tool_call(self, session, change):
        """改寫一場的最後一個工具動作，紀錄編號不變。"""
        path = self.root / f"projects/work/{session}.jsonl"
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        change(rows[-1])
        path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")

    def rejected_reading(self):
        self.run(pipeline.retro.stage_args, "stage-args", "--plan", self.plan, "--stage", "reading", "--approval-line", 2)
        self.run(pipeline.retro.validate, "validate", "--plan", self.plan, "--stage", "reading", *self.seats("reading"))

    def weekly(self):
        plan = pipeline._read(self.plan)
        return pipeline.evidence.projection(argparse.Namespace(
            start=plan["window_start"], end=plan["cutoff"], projects_root=str(self.root / "projects"), reports_root=str(self.root / "reports"),
            ledger=str(self.root / "ledger.jsonl"), store=self.store, plan=[]))


@pytest.fixture
def machine():
    with TemporaryDirectory() as tmp, Rereading(tmp, pipeline.Steady(1)) as made:
        yield made


def test_a_rejected_reread_leaves_the_reviewed_totals_alone(machine):
    machine.talk()
    machine.prepare()
    machine.reading()
    before = machine.weekly()
    assert before["coverage"]["status"] == "reviewed" and before["denominators"]["tool_attempts"]

    machine.edit_last_tool_call("s1", lambda row: row["message"].update(content=[{"type": "text", "text": "改成一段文字"}]))
    machine.round = 1
    machine.prepare()
    machine.rejected_reading()
    after = machine.weekly()
    assert after["coverage"]["status"] == "reviewed"
    assert after["denominators"] == before["denominators"]


def test_accepted_readings_that_disagree_on_the_day_leave_the_day_total_unknown(machine, monkeypatch):
    def lengthen(row):
        # 夠長的輸入只讀濃縮頁，不會進入逐字已核的子集，原有的矛盾檢查因此看不到它。
        row["message"]["content"][0]["input"]["command"] += "長" * 2500

    machine.talk()
    # 全文抽查會抽走一段長輸入；固定抽第一場，s1 的那段才留在濃縮頁。
    monkeypatch.setattr(pipeline.retro.random.Random, "sample", lambda _, rows, count: rows[:count])
    machine.edit_last_tool_call("s0", lengthen)
    machine.edit_last_tool_call("s1", lambda row: row.update(timestamp="2026-10-20T00:00:00Z"))
    machine.prepare()
    machine.reading()
    machine.edit_last_tool_call("s1", lambda row: (lengthen(row), row.update(timestamp="2026-10-19T23:59:59Z")))
    machine.round = 1
    machine.prepare()
    machine.reading()
    result = machine.weekly()
    assert result["coverage"]["status"] == "reviewed"
    assert result["denominators"]["days"] is None
    # 兩次閱讀對場數與工具動作沒有歧見，這兩個總數仍然已知。
    for key in ("sessions", "tool_attempts"):
        assert result["denominators"][key] >= result["verified_subset_denominators"][key] > 0


def test_one_half_read_report_does_not_hide_the_rest_of_the_batch(machine, monkeypatch):
    """一份報告漏讀索引、一筆發現缺證據時，同一批的其他閱讀仍要算進來，整段不能說已讀完。"""
    machine.talk()
    machine.prepare()
    write = machine.seat
    seen = []

    def sloppy(stage, unit, reads, target, report):
        if not seen:
            seen.append(unit)
            reads = reads[:1]
            report = {**report, "findings": [*report["findings"], {"id": f"{unit}-F99", "observation": "o", "evidence": None}]}
        return write(stage, unit, reads, target, report)

    monkeypatch.setattr(machine, "seat", sloppy)
    machine.reading()
    result = machine.weekly()
    assert result["coverage"]["unavailable"] == []
    assert result["coverage"]["status"] == "partial"
    assert result["verified_subset_denominators"]["sessions"] == 1
