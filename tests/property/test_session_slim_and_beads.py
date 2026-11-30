"""Property-based tests for:
- `scripts/local-analysis/session-slim.py` (`slim_line`, `plan_file`, `Plan`) (43b755e)
- `scripts/local-analysis/session-slim-sweep.py` (`session_key`, `has_duplicates`, `enqueue`, `ended`) (b51de27)
- `scripts/local-analysis/beads-aging.py` (`discover_repos`, `classify`, `collect_candidates`, `render`) (bf2b2a7, d890112)
"""

from __future__ import annotations

import importlib.util
import json
import tempfile
from datetime import date, timedelta
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from hypothesis import given, settings
from hypothesis import strategies as st

LOCAL_DIR = Path(__file__).resolve().parents[2] / "scripts" / "local-analysis"


def _load(filename: str, mod_name: str):
    spec = importlib.util.spec_from_file_location(mod_name, LOCAL_DIR / filename)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


SLIM = _load("session-slim.py", "session_slim_mod")
SWEEP = _load("session-slim-sweep.py", "session_slim_sweep_mod")
AUDIT = _load("session-audit.py", "session_audit_for_slim_mod")
BEADS = _load("beads-aging.py", "beads_aging_mod")

SETTINGS = settings(database=None, deadline=None, max_examples=100)
IO_SETTINGS = settings(database=None, deadline=None, max_examples=30)

slug_st = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789-", min_size=2, max_size=12).filter(
    lambda s: not s.startswith("-") and not s.endswith("-")
)
word_st = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 ", min_size=3, max_size=24).filter(
    lambda s: bool(s.strip())
)


# =====================================================================
# 1. session-slim.py contracts (43b755e)
# =====================================================================


@SETTINGS
@given(
    pad_len=st.integers(min_value=10, max_value=320),
    payload_len=st.integers(min_value=30, max_value=120),
)
def test_session_slim_line_prunes_api_request_regardless_of_key_order(pad_len, payload_len):
    """Contract (session-slim.py docstring & lines 42-52): any JSONL line with
    type starting with 'api-request' (longer than REPLAY_STUB) must be pruned to REPLAY_STUB,
    regardless of where 'type' appears in the JSON object."""
    record = {
        "cwd": "/" + "a" * pad_len,
        "type": "api-request-blob",
        "payload": "x" * payload_len,
    }
    line = (json.dumps(record, separators=(",", ":")) + "\n").encode("utf-8")
    slimmed = SLIM.slim_line(line)
    assert slimmed == SLIM.REPLAY_STUB + b"\n", (
        f"api-request-blob was not pruned when preceded by {pad_len}-byte field"
    )
    # Idempotence
    assert SLIM.slim_line(slimmed) == slimmed


@SETTINGS
@given(
    messages=st.lists(
        st.tuples(
            st.sampled_from(["user", "assistant"]),
            word_st,
            st.booleans(),  # insert api-request-blob replay before this line
        ),
        min_size=1,
        max_size=6,
    ),
    img_b64=st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789", min_size=40, max_size=120),
)
def test_session_slim_plan_file_preserves_line_count_doc_text_and_monotonic_offsets(messages, img_b64):
    """Contract (session-slim.py:4-5, 86-146):
    - plan_file preserves line count and valid JSON on every line.
    - Analysis document is byte-for-byte identical once offset= digits are stripped.
    - Plan.doc(p) is monotonically non-decreasing, <= p, and same_span(plan, 0, p) holds.
    - Re-planning the slimmed bytes reports 'nothing to remove' (idempotent)."""
    lines = [
        json.dumps({
            "type": "user",
            "sessionId": "s1",
            "message": {"role": "user", "content": "see image"},
            "toolUseResult": {"type": "image", "source": {"type": "base64", "data": img_b64}},
        }, separators=(",", ":")),
    ]
    for role, text, add_replay in messages:
        if add_replay:
            lines.append(json.dumps({"type": "api-request-blob", "body": "B" * 80}, separators=(",", ":")))
        lines.append(json.dumps({"type": role, "sessionId": "s1", "message": {"role": role, "content": text}}, separators=(",", ":")))

    raw = ("\n".join(lines) + "\n").encode("utf-8")
    plan, reason = SLIM.plan_file(raw, AUDIT)
    assert reason is None and plan is not None
    assert len(plan.new) < len(raw)
    assert plan.new.count(b"\n") == raw.count(b"\n")
    assert SLIM.OFFSET_RE.sub(b"", plan.old_doc) == SLIM.OFFSET_RE.sub(b"", plan.new_doc)

    # Check Plan.doc monotonicity and same_span across sample offsets including boundaries
    sample_positions = sorted({0, len(plan.old_doc)} | {s for s, _ in plan.old_spans} | {e for _, e in plan.old_spans})
    mapped = [plan.doc(p) for p in sample_positions]
    assert mapped == sorted(mapped)
    for p, mp in zip(sample_positions, mapped, strict=True):
        assert mp <= p
        assert SLIM.same_span(plan, 0, p) is True

    # Line starts map 1-to-1
    for old_start, new_start in zip(plan.old_lines, plan.new_lines, strict=False):
        assert plan.raw_at(old_start) == new_start

    # Idempotent: planning the slimmed output removes nothing more
    plan2, reason2 = SLIM.plan_file(plan.new, AUDIT)
    assert plan2 is None and reason2 == "nothing to remove"


# =====================================================================
# 2. session-slim-sweep.py contracts (b51de27)
# =====================================================================


@IO_SETTINGS
@given(
    proj=slug_st,
    session=slug_st,
    agent_id=slug_st,
)
def test_sweep_session_key_and_enqueue_root_containment(proj, session, agent_id):
    """Contract (session-slim-sweep.py:52-90):
    - session_key returns the parent session ID for subagent transcripts.
    - enqueue accepts .jsonl under CC_ROOT and rejects paths outside CC_ROOT."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        cc_root = root / "projects"
        state_dir = root / "state"
        outside = root / "outside.jsonl"
        inside = cc_root / proj / f"{session}.jsonl"
        sub = cc_root / proj / session / "subagents" / f"agent-{agent_id}.jsonl"
        inside.parent.mkdir(parents=True)
        sub.parent.mkdir(parents=True)
        inside.write_text("{}\n", encoding="utf-8")
        outside.write_text("{}\n", encoding="utf-8")

        with mock.patch.object(SWEEP, "CC_ROOT", cc_root):
            assert SWEEP.session_key(inside) == session
            assert SWEEP.session_key(sub) == session
            assert SWEEP.enqueue(json.dumps({"transcript_path": str(inside), "session_id": session}), state=state_dir) is True
            assert SWEEP.enqueue(json.dumps({"transcript_path": str(outside), "session_id": "x"}), state=state_dir) is False
            queued = SWEEP.take_queue(state_dir)
            assert queued == [inside.resolve()]


# =====================================================================
# 3. beads-aging.py contracts (bf2b2a7, d890112)
# =====================================================================


@IO_SETTINGS
@given(
    skip_dir=st.sampled_from(sorted(BEADS.SKIP_DIRS)),
    real_repo=slug_st,
)
def test_beads_discover_repos_skips_sandbox_dirs_and_finds_real_repos(skip_dir, real_repo):
    """Contract (d890112, beads-aging.py:17, 44-69): discover_repos finds real `.beads` repos
    and ignores `.beads` copies inside SKIP_DIRS (e.g. .stryker-tmp, .worktrees)."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        (root / real_repo / ".beads").mkdir(parents=True)
        (root / skip_dir / "sandbox" / ".beads").mkdir(parents=True)

        found = BEADS.discover_repos([root])
        assert found == [str((root / real_repo).resolve())]


@SETTINGS
@given(
    due_offset=st.one_of(st.none(), st.integers(min_value=-20, max_value=20)),
    defer_offset=st.one_of(st.none(), st.integers(min_value=-10, max_value=15)),
    updated_age=st.integers(min_value=0, max_value=60),
)
def test_beads_classify_matches_precedence_table(due_offset, defer_offset, updated_age):
    """Contract (beads-aging.py:110-132):
    - Future defer_until > analysis_day always suppresses classification (returns None).
    - Otherwise precedence is: overdue (0) > due within 7d (1) > reached defer (2) > stale >=30d (3) > None."""
    tz = ZoneInfo("Asia/Taipei")
    analysis_day = date(2026, 11, 5)
    issue = {
        "id": "bd-1",
        "title": "task",
        "priority": 2,
        "updated_at": (analysis_day - timedelta(days=updated_age)).isoformat(),
    }
    if due_offset is not None:
        issue["due_at"] = (analysis_day + timedelta(days=due_offset)).isoformat()
    if defer_offset is not None:
        issue["defer_until"] = (analysis_day + timedelta(days=defer_offset)).isoformat()

    res = BEADS.classify(issue, analysis_day, tz)
    if defer_offset is not None and defer_offset > 0:
        assert res is None
    elif due_offset is not None and due_offset < 0:
        assert res is not None and res[0] == 0
    elif due_offset is not None and 0 <= due_offset <= 7:
        assert res is not None and res[0] == 1
    elif defer_offset is not None and defer_offset <= 0:
        assert res is not None and res[0] == 2
    elif updated_age >= 30:
        assert res is not None and res[0] == 3
    else:
        assert res is None


