"""habits-extract.py：增量快照的凍結核對、沿用、分批與引文時間校正。"""
import contextlib
import importlib.util
import io
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hypothesis import given, settings
from hypothesis import strategies as st

HERE = Path(__file__).resolve().parents[2] / "scripts/local-analysis"
SPEC = importlib.util.spec_from_file_location("w161_habits_extract", HERE / "habits-extract.py")
habits = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(habits)

SETTINGS = settings(max_examples=40, deadline=None)
DATE = "2026-12-21"
LAST = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
PATH = "/Users/linhancheng/.claude/projects/-Users-linhancheng-demo/s.jsonl"
PASTED = st.lists(st.sampled_from(["甲乙丙丁", "abc", "\n", "\r", "\r\n", " "]), min_size=3, max_size=8).map("".join).filter(lambda s: s.strip())


def _messages(text):
    return st.lists(st.tuples(st.integers(0, 20 * 1440), st.sampled_from(["s1", "s2"]), text), min_size=1, max_size=8,
                    unique_by=lambda m: m[0])


def _events(rows):
    return "".join(json.dumps({"role": "user", "path": PATH, "session": session, "text": text,
                               "ts": (LAST - timedelta(minutes=ago)).strftime("%Y-%m-%dT%H:%M:%S.000Z")}) + "\n"
                   for ago, session, text in rows)


def _run(root, rows, *extra):
    source = Path(root) / "events.ndjson"
    source.write_text(_events(rows), encoding="utf-8")
    out, err = io.StringIO(), io.StringIO()
    with (contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
          patch.object(habits, "reading_overlap", lambda _h, slices, _r: ([
              {"start": s["start"], "end": s["end"], "previous_body_messages": 0, "matched_body_messages": 0,
               "previous_body_reads": 0, "matched_body_reads": 0, "status": "partial", "references": []} for s in slices], []))):
        code = habits.main(["--date", DATE, "--out-dir", str(Path(root) / "habits"), "--events-file", str(source), *extra])
    assert code == 0, err.getvalue()
    return json.loads(out.getvalue())


def _save(root, packet, miners):
    fresh = [state != "reused" for state in packet["incremental"]["states"]]
    receipt = {"version": habits.CACHE_VERSION, "miners": [m if f else None for m, f in zip(miners, fresh, strict=True)], "fresh": fresh}
    out, err = io.StringIO(), io.StringIO()
    with (contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
          patch.object(sys, "stdin", io.StringIO(json.dumps(receipt, ensure_ascii=False)))):
        code = habits.main(["--out-dir", str(Path(root) / "habits"), "--save-run", packet["incremental"]["run"]])
    return code, err.getvalue(), out.getvalue()


def _empty_miners(packet):
    return [{"segment": s["index"], "part_count": len(s["parts"]), "parts": [{"part": p["part"], "habits": []} for p in s["parts"]]}
            if s.get("parts") else {"segment": s["index"], "habits": []} for s in packet["slices"]]


@SETTINGS
@given(_messages(PASTED))
def test_untouched_slices_pass_the_frozen_material_check(rows):
    """habits-extract.py:444-462 | 沒有人動過的切段檔一定要通過凍結核對；訊息裡貼上的 CR／CRLF 不能讓回件存不進去。"""
    with TemporaryDirectory() as tmp:
        packet = _run(tmp, rows, "--incremental")
        code, error, _ = _save(tmp, packet, _empty_miners(packet))
    assert code == 0, error
