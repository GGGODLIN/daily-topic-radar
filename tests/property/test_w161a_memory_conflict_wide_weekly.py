"""Weekly scan, publication and recovery. Replace only the external model and Git inputs."""

import importlib.util
import json
import sys
from contextlib import contextmanager, redirect_stdout
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from hypothesis import given, settings
from hypothesis import strategies as st

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts/local-analysis"

spec = importlib.util.spec_from_file_location("w161_wide_week", SCRIPTS / "memory-conflict-wide.py")
wide_week = importlib.util.module_from_spec(spec)
with (
    patch.dict(sys.modules, {spec.name: wide_week}),
    patch.object(sys, "path", [str(SCRIPTS), *sys.path]),
    patch.object(sys, "dont_write_bytecode", True),
):
    spec.loader.exec_module(wide_week)


class RunTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 8, 12, tzinfo=UTC).astimezone(tz)


@contextmanager
def week(n):
    with TemporaryDirectory() as tmp, redirect_stdout(StringIO()):
        root = Path(tmp).resolve()
        memory = root / "memory"
        memory.mkdir()
        paths = [memory / f"note-{i}.md" for i in range(n)]
        for i, path in enumerate(paths):
            path.write_text(f"the recorded claim in note {i}", encoding="utf-8")
        run = root / "runs" / "first"
        cursor = root / "cursor.json"
        cursor.write_text(json.dumps(dict(window_end="2026-12-01T00:00:00Z")), encoding="utf-8")
        args = SimpleNamespace(
            run_dir=run,
            cursor=cursor,
            days=7,
            cap=80,
            limit=0,
            effort="high",
            retry_effort=None,
            budget=5.0,
            min_cache_hit=0.9,
            gap=0,
            date="2026-12-08",
            out=run / "report.md",
            model="fixture",
        )
        reply = dict(
            finish="stop", text='{"findings":[]}', error=None, usage=None, effort="high", seconds=1
        )
        dated = [(p, datetime(2026, 12, 2, 0, i, tzinfo=UTC)) for i, p in enumerate(paths)]
        with patch.multiple(
            wide_week,
            dt=SimpleNamespace(datetime=RunTime),
            MEMORY=memory,
            current_notes=lambda: paths,
            new_notes=lambda *_: dated,
            rules_text=lambda: "test rule",
            relay_key=lambda: None,
            ask_subq=lambda *_: reply,
            call_relay=lambda *_: ({"verdict": "not"}, None),
        ):
            wide_week.cmd_select(args)
            yield args, paths


def publish(args):
    wide_week.cmd_judge(args)
    wide_week.cmd_report(args)


@settings(max_examples=8, deadline=None)
@given(st.integers(1, 5))
def test_resume_after_partial_report_cannot_lose_unpublished_answers(prefix):
    """memory-conflict-wide.py:80-83. Exclude only notes both answered and reported."""
    with week(prefix + 1) as (args, paths):
        args.limit = prefix
        wide_week.cmd_scan(args)
        publish(args)
        wide_week.cmd_commit_cursor(args)
        args.limit = 0
        wide_week.cmd_scan(args)
        # Interrupted between scan and judge. There is still only the first partial report.
        assert wide_week.succeeded(wide_week.load_record(args.run_dir, str(paths[-1])))
        args.run_dir = args.run_dir.parent / "second"
        wide_week.cmd_select(args)
        selected = json.loads((args.run_dir / "focus.json").read_text(encoding="utf-8"))
        assert str(paths[-1]) in selected
