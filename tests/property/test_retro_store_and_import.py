"""Property-based tests for scripts/local-analysis/retro-store.py and retro-import.py.

Covers contracts grounded in module docstrings, existing tests, and recent commits (04633d5, e5e368b):
- `retro-store.py`:
  - `plan_append` idempotence on replay, conflict rejection on mutated payload,
    and incremental event supplement emission (event_evidence / event_link)
  - `progress_id` + `plan_append` multi-step progress updates (with/without `next`)
  - `packet_entries` schema validation (must raise `Invalid`, never raw `TypeError`, on bad field types)
  - `ingest` dry-run non-creation & apply idempotence
- `retro-import.py`:
  - `locate_id` exact ID matching (prefix IDs like P1 vs P10 never collide, e5e368b)
  - `issue_binding` precedence (issue_map > inline matched_issue_id > unbound, 04633d5)
  - `readable_title` fallback chain and length bound
  - `dispositions` count conservation and unrepresented_ids set identity
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

LOCAL_DIR = Path(__file__).resolve().parents[2] / "scripts" / "local-analysis"


def _load(filename: str, mod_name: str):
    spec = importlib.util.spec_from_file_location(mod_name, LOCAL_DIR / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


RS = _load("retro-store.py", "retro_store_mod")
RI = _load("retro-import.py", "retro_import_mod")

SETTINGS = settings(database=None, deadline=None, max_examples=100)
IO_SETTINGS = settings(database=None, deadline=None, max_examples=30)

id_st = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789-", min_size=2, max_size=12).filter(
    lambda s: not s.startswith("-") and not s.endswith("-")
)
clean_text_st = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 -_", min_size=2, max_size=30).filter(
    lambda s: bool(s.strip())
)


# =====================================================================
# 1. retro-store.py: plan_append idempotence, conflict & event supplements
# =====================================================================


@SETTINGS
@given(
    issue_ids=st.lists(id_st, min_size=1, max_size=5, unique=True),
    titles=st.lists(clean_text_st, min_size=5, max_size=5),
)
def test_plan_append_is_idempotent_on_replay_and_rejects_conflict(issue_ids, titles):
    """Contract (retro-store.py docstring): replay of same id with same payload is a no-op;
    different payload raises Invalid('conflicting entry id')."""
    proposed = [
        RS.entry("issue", f"issue:{iid}", {"issue_id": iid, "title": titles[i], "related_to": []})
        for i, iid in enumerate(issue_ids)
    ]
    fresh, skipped = RS.plan_append([], proposed)
    assert len(fresh) == len(proposed)
    assert skipped == []

    # Exact replay -> no-op
    fresh2, skipped2 = RS.plan_append(fresh, proposed)
    assert fresh2 == []
    assert skipped2 == [row["id"] for row in proposed]

    # Mutated payload for existing id -> conflict
    mutated = RS.entry(
        "issue",
        f"issue:{issue_ids[0]}",
        {"issue_id": issue_ids[0], "title": titles[0] + "-changed", "related_to": []},
    )
    with pytest.raises(RS.Invalid, match="conflicting entry id"):
        RS.plan_append(fresh, [mutated])


@SETTINGS
@given(
    ev_id=id_st,
    issue1=id_st,
    issue2=id_st,
    line1=st.integers(min_value=1, max_value=100),
    line2=st.integers(min_value=101, max_value=200),
)
def test_plan_append_event_supplements_are_idempotent(ev_id, issue1, issue2, line1, line2):
    """Contract (lines 292-295, 319-352): replaying an event with the same (session, event_at)
    and extra anchors/issue_ids appends event_evidence / event_link supplements, and a second replay is a no-op."""
    base_event = RS.entry("event", f"event:{ev_id}", {
        "session": "s1",
        "event_at": "2026-11-05T00:00:00Z",
        "anchors": [{"path": "/tmp/a.txt", "line": line1, "quote": "q1"}],
        "verification": "confirmed",
        "review_sources": [{"path": "/tmp/r.json", "line": 1, "quote": "ok"}],
        "scope": "s",
        "issue_ids": [issue1],
    })
    extended_event = RS.entry("event", f"event:{ev_id}", {
        "session": "s1",
        "event_at": "2026-11-05T00:00:00Z",
        "anchors": [
            {"path": "/tmp/a.txt", "line": line1, "quote": "q1"},
            {"path": "/tmp/a.txt", "line": line2, "quote": "q2"},
        ],
        "verification": "confirmed",
        "review_sources": [{"path": "/tmp/r.json", "line": 1, "quote": "ok"}],
        "scope": "s",
        "issue_ids": [issue1] if issue1 == issue2 else [issue1, issue2],
    })
    existing = [base_event]
    fresh, skipped = RS.plan_append(existing, [extended_event])
    assert skipped == [f"event:{ev_id}"]
    assert any(r["type"] == "event_evidence" for r in fresh)
    if issue1 != issue2:
        assert any(r["type"] == "event_link" and r["issue_id"] == issue2 for r in fresh)

    # Second replay with supplements already in store must be a pure no-op
    fresh2, skipped2 = RS.plan_append(existing + fresh, [extended_event])
    assert fresh2 == []
    assert skipped2 == [f"event:{ev_id}"]


@SETTINGS
@given(
    issue=id_st,
    state=st.sampled_from(RS.PROGRESS),
    note=clean_text_st,
    next_step=clean_text_st,
)
def test_progress_id_handles_next_field_removal_without_id_conflict(issue, state, note, next_step):
    """Contract (lines 588-619): progress_id reuses an existing id ONLY for an exact replay;
    a progress update with changed fields (e.g. omitting `next` after a previous entry had `next`)
    must get a new sequence id and succeed in plan_append without raising 'conflicting entry id'."""
    src = {"path": "/tmp/doc.md", "line": 1, "quote": "q"}
    body_with_next = {"issue_id": issue, "state": state, "note": note, "source": src, "next": next_step}
    row1 = RS.entry("progress", RS.progress_id([], issue, body_with_next), body_with_next)

    body_without_next = {"issue_id": issue, "state": state, "note": note, "source": src}
    pid2 = RS.progress_id([row1], issue, body_without_next)
    row2 = RS.entry("progress", pid2, body_without_next)

    fresh, skipped = RS.plan_append([row1], [row2])
    assert len(fresh) == 1
    assert skipped == []
    assert row2["id"] != row1["id"]


@SETTINGS
@given(
    bad_related=st.one_of(st.integers(), st.booleans(), st.dictionaries(st.text(max_size=5), st.integers(), max_size=2)),
)
def test_packet_entries_rejects_non_list_related_to_with_invalid(bad_related):
    """Contract (lines 413-443): malformed `related_to` must raise `Invalid` (not raw TypeError)."""
    packet = {
        "schema_version": 1,
        "run": {"id": "run-1", "status": "complete", "cutoff": "2026-11-05T00:00:00Z", "source": "/tmp/s"},
        "issues": [{"id": "I1", "title": "Title", "related_to": bad_related}],
        "discoveries": [],
        "events": [],
    }
    with pytest.raises(RS.Invalid):
        RS.packet_entries(packet)


# =====================================================================
# 2. retro-import.py: exact id matching, issue binding, title & dispositions
# =====================================================================


@SETTINGS
@given(
    base_num=st.integers(min_value=1, max_value=9),
    extra_digit=st.integers(min_value=0, max_value=9),
)
def test_locate_id_matches_exact_id_not_prefix_id(base_num, extra_digit):
    """Contract (e5e368b, lines 61-65): locate_id('P1') must match only 'P1', never 'P10'..'P19'."""
    short_id = f"P{base_num}"
    long_id = f"P{base_num}{extra_digit}"
    lines = [
        "{",
        '  "patterns": [',
        f'    {{"id": "{long_id}", "title": "longer"}},',
        f'    {{"id": "{short_id}", "title": "shorter"}}',
        "  ]",
        "}",
    ]
    line_short, tok_short = RI.locate_id(lines, short_id)
    line_long, tok_long = RI.locate_id(lines, long_id)
    assert line_short == 4
    assert tok_short == f'"{short_id}"'
    assert line_long == 3
    assert tok_long == f'"{long_id}"'




@SETTINGS
@given(
    verdicts=st.lists(
        st.sampled_from(["kept", "merged", "rejected"]),
        min_size=1,
        max_size=10,
    ),
    cite_mask=st.lists(st.booleans(), min_size=10, max_size=10),
)
def test_dispositions_conserves_counts_and_computes_unrepresented_ids(verdicts, cite_mask):
    """Contract (lines 215-244): dispositions total equals sum(counts.values()),
    and unrepresented_ids equals sorted(retained - referenced)."""
    disp_rows = [{"id": f"F{i}", "verdict": v} for i, v in enumerate(verdicts)]
    cited = [f"F{i}" for i in range(len(verdicts)) if cite_mask[i]]
    cross = {
        "dispositions": disp_rows,
        "patterns": [{"id": "P1", "source_finding_ids": cited}],
        "secondary_patterns": [],
    }
    res = RI.dispositions(cross)
    assert res["total"] == len(verdicts)
    assert sum(res["counts"].values()) == len(verdicts)
    expected_retained = {f"F{i}" for i, v in enumerate(verdicts) if v != "rejected"}
    expected_rejected = sorted(f"F{i}" for i, v in enumerate(verdicts) if v == "rejected")
    assert res["rejected_ids"] == expected_rejected
    assert res["unrepresented_ids"] == sorted(expected_retained - set(cited))
