"""Carry a validated reader's observation through cross validation and store projection."""

import importlib.util
import json
import sys
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from hypothesis import given, settings
from hypothesis import strategies as st

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts/local-analysis"
listing = SimpleNamespace(
    CcsiError=RuntimeError,
    TranscriptSourcesUnavailable=OSError,
    check_transcript_sources=None,
    list_transcripts=None,
    dedupe_codex_rollouts=None,
)
spec = importlib.util.spec_from_file_location("w161_retro", SCRIPTS / "session-retro.py")
retro = importlib.util.module_from_spec(spec)
with (
    patch.dict(sys.modules, {spec.name: retro, "ccsi_transcripts": listing}),
    patch.object(sys, "path", [str(SCRIPTS), *sys.path]),
    patch.object(sys, "dont_write_bytecode", True),
    TemporaryDirectory() as fake_home,
    patch.object(Path, "home", return_value=Path(fake_home)),
):
    spec.loader.exec_module(retro)

spec = importlib.util.spec_from_file_location("w161_tracking_store", SCRIPTS / "retro-store.py")
ledger = importlib.util.module_from_spec(spec)
with patch.object(sys, "dont_write_bytecode", True):
    spec.loader.exec_module(ledger)

CHANGE = dict(
    type="change",
    id="change:rev",
    change_id="rev",
    issue_id="owner",
    effective_at="2026-12-01T00:00:00Z",
)


def reader(path, number, coverage):
    call = f"call{number}"
    event = dict(
        observation_key=call + "|rev",
        event_key=call,
        change_id="rev",
        incident_key="s:tool:" + call,
        source_line=3,
        assessment="recurrence",
        loaded="loaded",
        basis="instructions_attachment",
        event_time="2026-12-02T00:00:00Z",
    )
    point = dict(session="s", source_line=3, quote="checked", role="action")
    action = dict(
        issue_id="owner",
        change_id="rev",
        opportunity="applicable",
        behavior="violated",
        outcome="recurrence",
        covered=coverage,
        evidence=[point],
        events=[event],
    )
    path.write_text(
        json.dumps(dict(unit="reader", tracking_observations=[action])), encoding="utf-8"
    )
    item = dict(input_reports=[str(path)])
    inputs, problems = retro.accounting_inputs(item)
    assert not problems
    report = dict(
        tracking_observations=[deepcopy(action)],
        tracking_dispositions=retro.tracking_transfer_rows(inputs, {"rev": "owner"}),
    )
    return report, item


def project(report, item):
    retro.check_tracking_shape(report)
    retro.check_tracking_accounting(report, item, {"rev": "owner"})
    proposals, _, _ = ledger.packet_observations(
        dict(
            observation_proposals=report["tracking_observations"],
            tracking_dispositions=report["tracking_dispositions"],
        )
    )
    built = ledger.observation_bodies([CHANGE], "run", proposals)
    ledger.plan_observations([CHANGE], built)
    return [v["body"] for v in built]


@settings(max_examples=14, deadline=None)
@given(st.integers(1, 99), st.text("abc", min_size=1, max_size=9))
def test_cross_output_owner_must_match_the_validated_change(number, other):
    """session-retro.py:5381-5388. Detect an issue mismatch before ingest rejects the whole run."""
    with TemporaryDirectory() as tmp:
        report, item = reader(Path(tmp) / "input.json", number, "yes")
        assert project(report, item)[0]["issue_id"] == "owner"
        report["tracking_observations"][0]["issue_id"] = other
        try:
            projected = project(report, item)
        except retro.Invalid:
            return
        assert [r["issue_id"] for r in projected] == ["owner"]


@settings(max_examples=14, deadline=None)
@given(st.integers(1, 99), st.sampled_from(["yes", "no", "unknown"]))
def test_kept_recurrence_does_not_change_coverage_without_a_reason(number, coverage):
    """session-retro.py:5303-5308. Changed observations require a reason even if outcome is unchanged."""
    with TemporaryDirectory() as tmp:
        report, item = reader(Path(tmp) / "input.json", number, coverage)
        assert project(report, item)[0]["covered"] == coverage
        report["tracking_observations"][0]["covered"] = "no" if coverage == "yes" else "yes"
        try:
            projected = project(report, item)
        except retro.Invalid:
            return
        assert [r["covered"] for r in projected] == [coverage]


@settings(max_examples=12, deadline=None)
@given(st.integers(1, 99), st.booleans())
def test_contradictory_output_coverage_cannot_pass_as_one_kept_observation(number, reverse):
    """session-retro.test.py:4954-4974. Conflicting recurrence coverage cannot pass through to ingest."""
    with TemporaryDirectory() as tmp:
        report, item = reader(Path(tmp) / "input.json", number, "yes")
        original = report["tracking_observations"][0]
        report["tracking_observations"].append(dict(original, covered="unknown"))
        if reverse:
            report["tracking_observations"].reverse()
        try:
            projected = project(report, item)
        except retro.Invalid:
            return
        assert {r["covered"] for r in projected} == {"yes"}
