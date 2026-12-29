"""Local background readback only. No request submission or credential lookup."""

import importlib.util
import json
import sys
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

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

spec = importlib.util.spec_from_file_location("w161_background", SCRIPTS / "retro-bg-read.py")
bg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bg)


def finish(root, **fields):
    unit = "s01-u01"
    item = {"unit": unit, "session": "s", "report_path": str(root / "report.json")}
    report = dict(unit=unit, session="s", findings=[], status="complete")
    report.update(fields)
    reply = json.dumps(report)
    response = dict(
        id="response",
        status="completed",
        output=[dict(type="message", content=[dict(type="output_text", text=reply)])],
    )
    request = root / "requests" / "read.json"
    bg.save(request, bg.request_body("gpt-6.3-astra", "shared", "prompt", [], "high", "8h"))
    state = {unit: {"status": "queued", "request_path": str(request)}}
    with redirect_stdout(StringIO()):
        bg.finish(root, retro, item, response, [], state)
    return state[unit]["status"]


@settings(max_examples=12, deadline=None)
@given(st.lists(st.text("abc", max_size=6), max_size=4))
def test_non_scalar_outcome_is_held_for_inspection(status):
    """retro-bg-read.py:152-159. Missing or invalid outcomes are held locally."""
    with TemporaryDirectory() as folder:
        root = Path(folder)
        assert finish(root, status=status) == "receipt-needs-inspection"
        assert not (root / "report.json").exists()


@settings(max_examples=12, deadline=None)
@given(st.integers(1, 30), st.sampled_from(["findings", "tracking_observations"]))
def test_bad_list_field_does_not_abort_receipt_logging(count, field):
    """retro-bg-read.py:150-151,168-173. A bad model report must leave a recoverable state."""
    with TemporaryDirectory() as folder:
        root = Path(folder)
        status = finish(root, **{field: count})
        assert status in {"completed", "receipt-needs-inspection"}
        if status == "completed":
            assert (root / "bg-receipt-s01-u01.json").is_file()
