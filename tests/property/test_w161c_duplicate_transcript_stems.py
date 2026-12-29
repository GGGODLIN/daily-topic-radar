"""session-retro.py：同名對話分在兩個資料夾又各自往下長時，另一份的代號不能撞到真的對話，也不能讓累積庫多算一場。"""
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import test_w161b_session_retro_pipeline as pipeline
from test_w161b_session_retro_inventory import NOW, World, _user, retro


def test_the_second_recording_never_takes_a_real_sessions_name():
    with TemporaryDirectory() as tmp:
        world = World(tmp)
        said = {"甲": ("s1", "work"), "乙": ("s1", "other"), "丙": ("s1--2", "third")}
        for text, (name, project) in said.items():
            world.write(name, [_user(text, NOW - timedelta(minutes=50), text)], project)
        _, plan, run = world.prepare(NOW, "day")
        canonical = retro.reading_canonical(plan, run)
        retro.reading_layout(plan, canonical)
        sources = {session["session"]: session["source"] for session in plan["sessions"]}
        assert len(sources) == 3 and Path(sources["s1--2"]).parent.name == "third"
        assert sorted(event["text"] for events in canonical.values() for event in events) == sorted(said)


class TwoFolders(pipeline.Machine):
    """同一場對話留在兩個資料夾：開頭是同一句，後面的動作各自不同。"""

    def talk(self):
        super().talk()
        path, other = self.root / "projects/work/s0.jsonl", self.root / "projects/other/s0.jsonl"
        opening = path.read_text(encoding="utf-8").splitlines(keepends=True)[0]
        other.parent.mkdir()
        path.rename(other)
        super().talk()
        path.write_text("".join([opening, *path.read_text(encoding="utf-8").splitlines(keepends=True)[1:]]), encoding="utf-8")


def test_two_recordings_of_one_session_enter_the_store_as_one_session():
    with TemporaryDirectory() as tmp, TwoFolders(tmp, pipeline.Steady(0)) as machine:
        files = [str(machine.root / f"projects/{folder}/s0.jsonl") for folder in ("other", "work")]
        with patch.object(pipeline.retro, "list_transcripts", lambda **_k: files):
            machine.talk()
            machine.prepare()
        machine.reading()
        machine.merge()
        machine.batches(500_000)
        machine.synthesis()
        machine.taxonomy(machine.decide())
        found = machine.compose()
        cited = {point["session"] for key in ("patterns", "secondary_patterns") for row in found[key] for point in row["evidence"]}
        assert len(cited) == 2
        machine.ingest("partial")
        pipeline.store.issue_index(machine.store, str(machine.dir))
        issues = pipeline._read(machine.dir / "issue-sessions.json")["issues"]
    assert [row["source_sessions"] for row in issues if row["id"].startswith("imported:")] == [["s0"]]
