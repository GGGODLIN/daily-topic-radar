"""session-retro.py：盤點、凍結閱讀材料、分頁切片與跨批接續涵蓋的契約。"""
import importlib.util
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hypothesis import given, settings
from hypothesis import strategies as st

HERE = Path(__file__).resolve().parents[2] / "scripts/local-analysis"
if str(HERE) not in sys.path:
    sys.path.append(str(HERE))
SPEC = importlib.util.spec_from_file_location("w161_session_retro_inventory", HERE / "session-retro.py")
retro = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(retro)

NOW = datetime(2026, 10, 20, 4, 0, tzinfo=UTC)
SETTINGS = settings(max_examples=40, deadline=None)


def _user(text, at, uuid):
    return {"type": "user", "timestamp": retro.iso(at), "uuid": uuid, "promptSource": "typed", "origin": {"kind": "human"},
            "message": {"role": "user", "content": text}}


def _assistant(text, at, uuid):
    return {"type": "assistant", "timestamp": retro.iso(at), "uuid": uuid,
            "message": {"role": "assistant", "id": "m-" + uuid, "content": [{"type": "text", "text": text}]}}


class World:
    """一台假機器：projects/ 放對話檔，reports/ 放各批回顧；不碰家目錄、ccsi 與規則 repo。"""

    def __init__(self, tmp):
        self.root = Path(tmp).resolve()
        self.projects = self.root / "projects"
        (self.projects / "work").mkdir(parents=True)
        self.reports = self.root / "reports"
        self.reports.mkdir()
        self.count = 0

    def write(self, name, rows, project="work"):
        path = self.projects / project / f"{name}.jsonl"
        path.parent.mkdir(exist_ok=True)
        path.write_text("".join(json.dumps({"sessionId": name, **row}) + "\n" for row in rows), encoding="utf-8")

    def prepare(self, now, window, *extra):
        self.count += 1
        parser = retro.parser()
        with (patch.object(retro, "list_transcripts", lambda **_k: [str(p) for p in sorted(self.projects.rglob("*.jsonl"))]),
              patch.object(retro, "check_transcript_sources", lambda **_k: None),
              patch.object(retro, "prepare_rule_basis", lambda *_a: {"reason": "fixture"}),
              patch.dict(os.environ, {"HOME": str(self.root / "home")})):
            found = retro.inventory(parser.parse_args(
                ["inventory", "--projects-root", str(self.projects), "--reports-root", str(self.reports),
                 "--out", str(self.root / f"inventory-{self.count}"), "--now", retro.iso(now)]))
            made = retro.prepare(parser.parse_args(
                ["prepare", "--inventory", found["inventory_path"], "--out", str(self.reports / f"run-{self.count}"),
                 "--window", window, *extra]))
        plan, run = retro.plan_context(Path(made["plan_path"]))
        return found, plan, run

    def complete(self, plan, run):
        retro.publish_completion(plan, run, {
            "schema_version": 1, "run_id": run.name, "status": "complete", "validation_pass": True,
            "window_start": plan["window_start"], "cutoff": plan["cutoff"]})


@SETTINGS
@given(st.lists(st.sampled_from(["甲", "b", "\r", "\r\n", "\n", " ", "\t", " ", "\x0b"]), min_size=1, max_size=10).map("".join))
def test_frozen_reading_material_matches_its_own_source(text):
    """session-retro.py:3054-3073、3109-3119 | 剛凍結的閱讀材料一定要和來源逐字相同，貼上的 CR／CRLF 不能讓整批派不出去。"""
    with TemporaryDirectory() as tmp:
        world = World(tmp)
        world.write("s1", [_user("甲" + text + "乙", NOW - timedelta(hours=1), "u0"), _assistant("好", NOW - timedelta(minutes=59), "a0")])
        _, plan, run = world.prepare(NOW, "day")
        canonical = retro.reading_canonical(plan, run)
        layout = retro.reading_layout(plan, canonical)
        for session in plan["sessions"]:
            events = canonical[session["session"]]
            index = retro.allocation_text(events, retro.full_spans(events, range(len(events))), index=True)
            for unit in session["shards"]:
                body = retro.allocation_text(events, layout[unit["id"]], view=retro.unit_views(plan)[unit["id"]])
                retro.check_allocated_pages(retro.load(unit["packet"]), body, index)


@settings(max_examples=25, deadline=None)
@given(st.integers(1, 3), st.integers(1, 3), st.booleans())
def test_session_kept_in_two_project_folders_stays_readable(first, second, copied):
    """session-retro.py:1527-1552、3054-3073 | 盤點明文支援同名對話分在兩個專案資料夾；準備好的閱讀材料要能通過自己的派工前檢查。"""
    with TemporaryDirectory() as tmp:
        world = World(tmp)
        for project, count in (("work", first), ("other", second)):
            mark = "e" if copied else project
            world.write("s1", [_user(f"第 {n} 句", NOW - timedelta(minutes=50 - n), f"{mark}{n}") for n in range(count)], project)
        _, plan, run = world.prepare(NOW, "day")
        assert plan["sessions"]
        retro.reading_layout(plan, retro.reading_canonical(plan, run))
