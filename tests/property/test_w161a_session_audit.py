"""Resume a split transcript and reconcile the two sources of rule evidence."""

import importlib.util
import json
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hypothesis import given, settings
from hypothesis import strategies as st

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/local-analysis/session-audit.py"
spec = importlib.util.spec_from_file_location("w161_session_audit", SCRIPT)
audit = importlib.util.module_from_spec(spec)
with (
    patch.dict(sys.modules, {spec.name: audit}),
    patch.object(sys, "dont_write_bytecode", True),
    patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]),
):
    spec.loader.exec_module(audit)


@settings(max_examples=8, deadline=None)
@given(st.integers(1, 12))
def test_serial_to_parallel_checkpoint_can_be_reopened(padding):
    """session-audit-blocks.test.py:105-122. Keep the serial prefix after switching to blocks."""
    with TemporaryDirectory() as directory, closing(audit.connect(Path(directory), True)) as db:
        path = Path(directory) / "s.jsonl"
        first = "字" * (audit.instruction_budget() // 3 + 400 + padding)
        path.write_text(
            "".join(
                json.dumps(
                    dict(
                        type="user",
                        sessionId="s",
                        promptSource="typed",
                        message=dict(role="user", content=body),
                    ),
                    ensure_ascii=False,
                )
                + "\n"
                for body in (first, "next", "last")
            ),
            encoding="utf-8",
        )
        audit.upsert(
            db,
            dict(
                inode="1",
                path=str(path),
                name=path.name,
                classification="human-main",
                session_id="s",
                included=True,
                mtime=path.stat().st_mtime,
            ),
        )

        def reopen():
            row = db.execute("SELECT * FROM sources").fetchone()
            raw, error = audit.read_source(path)
            assert not error
            with patch.object(audit, "session_rules", return_value=None):
                return row, audit.prepare_source(db, row, raw, directory)

        _, initial = reopen()
        raw, doc = initial["raw"], initial["doc_bytes"]
        _, sent = audit.fragment_window(doc, 0, len(doc))
        cursor = len(sent)
        assert 0 < cursor < initial["parts"][1]["doc_start"]
        audit.mark(
            db,
            "1",
            "pending",
            False,
            [],
            0,
            doc_offset=cursor,
            doc_tail=audit.prefix_tail(doc, cursor),
            file_size=len(raw),
            file_tail=audit.prefix_tail(raw, len(raw)),
            file_mtime_ns=raw.mtime_ns,
        )
        db.commit()
        row, resumed = reopen()
        assert resumed["start"] == cursor
        blocks = audit.unfinished_blocks(db, row, resumed, 1000)
        assert len(blocks) > 1
        # Stop immediately after the new block plan commits. No source bytes changed.
        _, again = reopen()
        assert again["start"] == cursor, (cursor, again["generation"])


@settings(max_examples=12, deadline=None)
@given(st.integers(1, 8))
def test_excluded_synthetic_fragment_cannot_block_rule_query(count):
    """session-audit.py:5073-5076,5577-5578,5722-5726. Synthetic sessions are out of scope."""
    with TemporaryDirectory() as directory, closing(audit.connect(Path(directory), True)) as db:
        rows = []
        for i in range(count):
            sid = f"synthetic-{i}"
            audit.upsert(
                db,
                dict(
                    inode=str(i),
                    path=str(Path(directory) / (sid + ".jsonl")),
                    name=sid,
                    classification="synthetic",
                    included=False,
                    session_id=sid,
                    mtime=1.0,
                ),
            )
            rows.append(
                dict(session=sid, observation_id=f"o{i}", event_time="2026-12-02T12:00:00Z")
            )

        def ask(unmatched):
            with patch.object(audit, "resolve_rule", return_value=({"id": "rule"}, None)):
                return audit.rule_query(
                    db,
                    directory,
                    "CLAUDE.md",
                    "rule",
                    datetime(2026, 12, 1, tzinfo=UTC),
                    retro=({}, [], unmatched),
                )["status"]

        baseline = ask({})
        assert ask({"rule": rows}) == baseline
