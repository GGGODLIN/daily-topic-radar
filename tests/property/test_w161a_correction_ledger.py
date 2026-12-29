"""Corrections must refer to the effective instructions and latest revision."""

import importlib.util
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from hypothesis import given, settings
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

spec = importlib.util.spec_from_file_location("w161_corrections", SCRIPTS / "correction_ledger.py")
ledger = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ledger)


@settings(max_examples=20, deadline=None)
@given(st.text("abc", min_size=1, max_size=12))
def test_switching_output_style_supersedes_previous_style(name):
    """correction_ledger.py:260-269. The active style at action time supplies the rule."""

    def row(kind, minute, **data):
        return dict(type=kind, sessionId="s", timestamp=f"2026-01-01T00:{minute:02}:00Z", **data)

    def style(minute, label, prompt):
        return row(
            "attachment",
            minute,
            attachment=dict(
                type="output_style_instructions", style=dict(name=label, prompt=prompt)
            ),
        )

    rows = [
        style(0, name, "use prose"),
        style(1, "Other", "use tables"),
        row("assistant", 2, message=dict(role="assistant", content="table")),
        row("user", 3, promptSource="typed", message=dict(role="user", content="change it")),
    ]
    with TemporaryDirectory() as directory:
        path = Path(directory) / "s.jsonl"
        path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        candidate = dict(
            source=str(path),
            line=4,
            quote="change it",
            timestamp=rows[-1]["timestamp"],
            requirements=[],
            actions=[dict(source_line=3, quote="table", timestamp=rows[2]["timestamp"])],
        )
        args = SimpleNamespace(
            requirement_line=1,
            requirement_quote="use prose",
            verdict="verified",
            rule_source=str(path.parent / "output-styles" / (name + ".md")),
            reason="check style",
        )
        # These plain fixture messages have no redaction needs.
        audit = SimpleNamespace(redact_text=lambda text: text)
        with patch.object(retro, "sanitizer", return_value=audit), pytest.raises(ValueError):
            ledger.original_evidence(retro, candidate, args)
