"""Coverage receipts, reader evidence, and the hold decision across rereads."""

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hypothesis import given
from hypothesis import strategies as st

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts/local-analysis"
# None of these checks needs transcript discovery outside the fixture.
ccsi = SimpleNamespace(
    CcsiError=RuntimeError,
    TranscriptSourcesUnavailable=OSError,
    check_transcript_sources=None,
    list_transcripts=None,
    dedupe_codex_rollouts=None,
)
spec = importlib.util.spec_from_file_location("w161_retro", SCRIPTS / "session-retro.py")
retro = importlib.util.module_from_spec(spec)
with (
    patch.dict(sys.modules, ccsi_transcripts=ccsi),
    patch.object(sys, "path", [str(SCRIPTS), *sys.path]),
    patch.object(sys, "dont_write_bytecode", True),
):
    spec.loader.exec_module(retro)


@given(st.lists(st.integers(0, 1000), min_size=2, max_size=8, unique=True))
def test_rereading_pre_hold_sessions_does_not_reopen_an_issue(ids):
    """session-retro.py:4967-4972. Only sessions first seen after the hold count."""
    sessions = [f"s{i}" for i in ids]
    issue = {
        "id": "I",
        "decision": "hold",
        "source_sessions": sessions,
        "sessions_since_decision": [],
    }
    records = {
        f"F{i}": {"status": "unresolved", "action_events": [{"session": sid}]}
        for i, sid in enumerate(sessions)
    }
    result = retro.cross_qualification(
        {"matched_issue_id": "I"}, list(records), records, {"I": issue}, "pattern"
    )
    assert not result["reaches_threshold"], result["counted_sessions"]
