"""End-to-end incremental plan, immutable material and miner validation."""

import importlib.util
import json
import sys
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hypothesis import given, settings
from hypothesis import strategies as st

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/local-analysis/habits-extract.py"
spec = importlib.util.spec_from_file_location("w161_habits_extract", SCRIPT)
habits = importlib.util.module_from_spec(spec)
with (
    patch.dict(sys.modules, {spec.name: habits}),
    patch.object(sys, "dont_write_bytecode", True),
    patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]),
):
    spec.loader.exec_module(habits)


def plan(root, texts):
    events = root / "input.jsonl"
    messages = [
        dict(
            role="user",
            path=habits.PROJECT_MARK + "test/session.jsonl",
            ts=f"2026-11-01T00:{i:02d}:00Z",
            session="session",
            text=text,
            kind="text",
        )
        for i, text in enumerate(texts)
    ]
    events.write_text("".join(json.dumps(m) + "\n" for m in messages), encoding="utf-8")
    with redirect_stdout(StringIO()) as out:
        assert (
            habits.main(
                [
                    "--date",
                    "2026-11-16",
                    "--events-file",
                    str(events),
                    "--incremental",
                    "--out-dir",
                    str(root / "output"),
                    "--reports-root",
                    str(root / "reports"),
                ]
            )
            == 0
        )
    return json.loads(out.getvalue())["incremental"]


def save(root, packet, first=1):
    fresh = [p is None for p in packet["reused"]]
    miners = [
        {"segment": i, "habits": []} if new else None
        for i, new in zip((first, 2, 3), fresh, strict=True)
    ]
    data = dict(version=1, miners=miners, fresh=fresh)
    with (
        patch.object(sys, "stdin", StringIO(json.dumps(data))),
        redirect_stdout(StringIO()),
        redirect_stderr(StringIO()),
    ):
        return habits.main(["--out-dir", str(root / "output"), "--save-run", packet["run"]])


@settings(max_examples=12, deadline=None)
@given(st.text("abc文", min_size=4, max_size=16))
def test_untouched_multiline_material_round_trips(word):
    """habits-extract.py:453-461. A freshly emitted frozen slice must pass its own validation."""
    with TemporaryDirectory() as directory:
        root = Path(directory)
        packet = plan(root, [word + "\r\n" + word])
        assert save(root, packet) == 0
