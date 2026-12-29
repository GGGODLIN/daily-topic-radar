"""The Python caller of the capture-only workflow, with both external commands replaced."""

import importlib.util
import json
import sys
from contextlib import contextmanager, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from hypothesis import given, settings
from hypothesis import strategies as st

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts/local-analysis"

spec = importlib.util.spec_from_file_location("w161_background", SCRIPTS / "retro-bg-read.py")
background = importlib.util.module_from_spec(spec)
with (
    patch.dict(sys.modules, {spec.name: background}),
    patch.object(sys, "path", [str(SCRIPTS), *sys.path]),
    patch.object(sys, "dont_write_bytecode", True),
):
    spec.loader.exec_module(background)


@contextmanager
def reading(run, items, dispatched, gaps, prompt, count):
    args = SimpleNamespace(
        approval_line=1,
        window="2h",
        units=None,
        count_only=True,
        repair=False,
        out=None,
        allow_long_context=False,
        deadline_hours=1,
        max_inflight=2,
        no_warm_first=True,
    )
    prepared = dict(
        items=items,
        reading_dispatch=dispatched,
        reading_gaps=gaps,
        effort="high",
        references=[],
        workflow_script_path=str(run / "capture.js") if items else None,
    )
    calls = []

    def command(argv, **kwargs):
        if "stage-args" in argv:
            return SimpleNamespace(returncode=0, stdout=json.dumps(prepared))
        assert prepared["workflow_script_path"] is not None, (
            "no workflow exists for an empty dispatch"
        )
        return SimpleNamespace(returncode=0, stdout=json.dumps(prompt))

    def request(method, url, unused, body=None):
        if url.endswith("/input_tokens"):
            return 200, dict(input_tokens=count(body))
        calls.append(method)
        return 400, dict(error="offline")

    def save(path, data):
        background.save(path, data)

    retro = SimpleNamespace(
        verify_reading_confirmation=lambda *_: None,
        atomic_json=save,
        load=lambda path: json.loads(path.read_bytes()),
    )

    def invoke():
        with redirect_stdout(StringIO()) as out:
            background.run_reading(args, retro, run / "plan.json", {}, run)
        return json.loads(out.getvalue().splitlines()[-1])

    reference = run / "reference.md"
    reference.write_text("method", encoding="utf-8")
    with (
        patch.object(background.subprocess, "run", side_effect=command),
        patch.object(background, "MATERIALITY", reference),
        patch.object(background, "api_key", return_value=object()),
        patch.object(background, "call", side_effect=request),
        patch.object(background.time, "sleep", return_value=None),
    ):
        yield args, invoke, calls


@settings(max_examples=10, deadline=None)
@given(st.integers(0, 5))
def test_empty_dispatch_never_calls_capture_without_a_script(n):
    """session-retro.py:3559-3564 and retro-bg-read.py:246-248. No items means no workflow."""
    with TemporaryDirectory() as folder:
        gaps = [dict(unit=f"u{i}", reason="waiting") for i in range(n)]
        with reading(Path(folder), [], [], gaps, {}, lambda _: 0) as (_, invoke, calls):
            result = invoke()
            assert result["units"] == 0 and result["reading_gaps"] == gaps and not calls
