"""Property-based tests for:
- `scripts/local-analysis/rba-verify-finalize.py` (`validate_packets`, `batch_id`,
  `merge_verifier`, `preserve_existing_failures`, `json_line`, `single_line`)
- `scripts/local-analysis/rule-family-health.py` (`classify`, `load`)
"""

from __future__ import annotations

import copy
import importlib.util
import json
import tempfile
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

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


RBA = _load("rba-verify-finalize.py", "rba_verify_finalize_mod")
RFH = _load("rule-family-health.py", "rule_family_health_mod")

SETTINGS = settings(database=None, deadline=None, max_examples=100)
IO_SETTINGS = settings(database=None, deadline=None, max_examples=30)

slug_st = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789-", min_size=2, max_size=12).filter(
    lambda s: not s.startswith("-") and not s.endswith("-")
)
word_st = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 ", min_size=2, max_size=24).filter(
    lambda s: bool(s.strip())
)


def _sample(session: str, invoke: str, r1="PASS", r2="PASS", r3="PASS", note=""):
    return {
        "session": session,
        "invoke": invoke,
        "path": f"/tmp/{session}.jsonl",
        "topic": "topic",
        "claims": [{"quote": "q", "source_pointer": "p:1", "evidence": "ev"}],
        "R1": r1,
        "R2": r2,
        "R3": r3,
        "note": note,
    }


# =====================================================================
# 1. rba-verify-finalize.py contracts (9066a23, 1ff1743, 1ffbb11)
# =====================================================================


@SETTINGS
@given(
    flag=st.booleans(),
)
def test_rba_validate_packets_rejects_boolean_eligible(flag):
    """Contract (rba-verify-finalize.py:71): `eligible` must be a non-negative int, not a bool."""
    samples = [_sample("s1", "inv1")] if flag else []
    primary = {"eligible": flag, "samples": samples}
    verifier = {"missed_claims": [], "false_greens": []}
    with pytest.raises(ValueError, match="eligible"):
        RBA.validate_packets(primary, verifier)


@SETTINGS
@given(
    sessions=st.lists(slug_st, min_size=1, max_size=3, unique=True),
    rubric_states=st.lists(st.sampled_from(["PASS", "FAIL"]), min_size=9, max_size=9),
    missed_rubric=st.sampled_from(["R2", "R3"]),
    fg_rubric=st.sampled_from(RBA.RUBRICS),
    reason1=word_st,
    reason2=word_st,
)
def test_rba_merge_verifier_is_monotonic_and_order_invariant(
    sessions, rubric_states, missed_rubric, fg_rubric, reason1, reason2
):
    """Contract (rba-verify-finalize.py:160-203):
    - merge_verifier only downgrades PASS -> FAIL (never upgrades FAIL -> PASS).
    - Permuting input samples or verifier findings yields the exact same output."""
    samples = [
        _sample(
            s,
            f"inv-{i}",
            r1=rubric_states[i * 3],
            r2=rubric_states[i * 3 + 1],
            r3=rubric_states[i * 3 + 2],
            note="init",
        )
        for i, s in enumerate(sessions)
    ]
    verifier = {
        "missed_claims": [{"session": sessions[0], "rubric": missed_rubric, "claim": "c1", "reason": reason1}],
        "false_greens": [{"session": sessions[-1], "rubric": fg_rubric, "reason": reason2}],
    }
    merged1 = RBA.merge_verifier(samples, verifier)
    merged_rev = RBA.merge_verifier(list(reversed(samples)), {
        "missed_claims": list(reversed(verifier["missed_claims"])),
        "false_greens": list(reversed(verifier["false_greens"])),
    })
    assert merged1 == merged_rev

    # Monotonicity: no FAIL ever becomes PASS
    orig_by_s = {s["session"]: s for s in samples}
    for m in merged1:
        for r in RBA.RUBRICS:
            if orig_by_s[m["session"]][r] == "FAIL":
                assert m[r] == "FAIL"




@SETTINGS
@given(
    sessions=st.lists(slug_st, min_size=1, max_size=3, unique=True),
    prev_r1=st.sampled_from(["PASS", "FAIL"]),
    curr_r1=st.sampled_from(["PASS", "FAIL"]),
    prev_note=word_st,
    curr_note=word_st,
)
def test_rba_preserve_existing_failures_monotonic_and_idempotent(sessions, prev_r1, curr_r1, prev_note, curr_note):
    """Contract (rba-verify-finalize.py:206-226): existing FAIL verdicts are preserved monotonically
    and repeated application with the same ledger rows is idempotent."""
    rows = [{"session": sessions[0], "invoke": "inv-0", "R1": prev_r1, "R2": "PASS", "R3": "PASS", "note": prev_note}]
    samples = [_sample(s, f"inv-{i}", r1=curr_r1, note=curr_note) for i, s in enumerate(sessions)]

    once = RBA.preserve_existing_failures(copy.deepcopy(samples), rows)
    if prev_r1 == "FAIL":
        assert once[0]["R1"] == "FAIL"
    twice = RBA.preserve_existing_failures(copy.deepcopy(once), rows)
    assert twice == once


@SETTINGS
@given(
    pairs=st.lists(st.tuples(slug_st, slug_st), min_size=1, max_size=4, unique=True),
    date_str=st.sampled_from(["2026-10-25", "2026-11-01", "2026-11-05"]),
)
def test_rba_batch_id_is_permutation_invariant(pairs, date_str):
    """batch_id depends only on date and the set of (session, invoke) identities, not ordering."""
    samples = [{"session": s, "invoke": inv} for s, inv in pairs]
    assert RBA.batch_id(date_str, samples) == RBA.batch_id(date_str, list(reversed(samples)))


@SETTINGS
@given(
    text=st.text(
        alphabet="abc \n\r\t\x00\x1f  ⚠🚨中文",
        min_size=0,
        max_size=80,
    )
)
def test_rba_json_line_and_single_line_sanitization_contracts(text):
    """json_line round-trips through json.loads with no raw line separators;
    single_line strips control chars, line separators, and warning glyphs idempotently."""
    encoded = RBA.json_line({"v": text})
    assert "\n" not in encoded
    assert " " not in encoded
    assert " " not in encoded
    assert json.loads(encoded) == {"v": text}

    s1 = RBA.single_line(text)
    assert "⚠" not in s1 and "🚨" not in s1
    assert "\n" not in s1 and "\r" not in s1 and " " not in s1 and " " not in s1
    assert RBA.single_line(s1) == s1


# =====================================================================
# 2. rule-family-health.py contracts (70408b8, e20e717)
# =====================================================================


@SETTINGS
@given(
    explicit_fam=slug_st,
    rule_text=st.sampled_from(["證據不足", "白話說明", "先查文件", "其他文字"]),
)
def test_rule_family_classify_prefers_explicit_rule_family_over_keywords(explicit_fam, rule_text):
    """Contract (rule-family-health.py:9-10, 50-58): explicit non-empty rule_family always
    takes precedence over keyword regex fallback."""
    assert RFH.classify({"rule_family": f"  {explicit_fam}  ", "rule": rule_text}) == explicit_fam


@SETTINGS
@given(
    idx=st.integers(min_value=0, max_value=len(RFH.FAMILY_PATTERNS) - 1),
    prefix=st.text(alphabet="xyz ", max_size=10),
)
def test_rule_family_classify_fallback_routes_each_family_and_unclassified(idx, prefix):
    """When rule_family is absent, each family's first keyword routes to that family,
    and unrelated ASCII text routes to 'unclassified'."""
    fam_name, pattern = RFH.FAMILY_PATTERNS[idx]
    sample_kw = pattern.split("|")[0]
    assert RFH.classify({"rule": f"{prefix}{sample_kw}"}) == fam_name
    assert RFH.classify({"rule": "completely unrelated ascii text"}) == "unclassified"


@IO_SETTINGS
@given(
    days=st.integers(min_value=1, max_value=60),
    entries=st.lists(
        st.tuples(
            st.integers(min_value=0, max_value=90),
            st.sampled_from(["rule_violation", "other_kind"]),
        ),
        min_size=1,
        max_size=12,
    ),
)
def test_rule_family_load_filters_by_kind_and_inclusive_cutoff_date(days, entries):
    """Contract (rule-family-health.py:61-81): load() retains only entries with
    kind == 'rule_violation' and date >= today - timedelta(days=days)."""
    fixed_today = date(2026, 11, 5)
    cutoff = fixed_today - timedelta(days=days)

    class FixedDate(date):
        @classmethod
        def today(cls):
            return fixed_today

    with tempfile.TemporaryDirectory() as tmp:
        ledger = Path(tmp) / "ledger.jsonl"
        lines = []
        expected_count = 0
        for age, kind in entries:
            d = fixed_today - timedelta(days=age)
            lines.append(json.dumps({"date": d.isoformat(), "kind": kind, "rule": "證據不足"}))
            if kind == "rule_violation" and d >= cutoff:
                expected_count += 1
        ledger.write_text("\n".join(lines) + "\n", encoding="utf-8")

        with mock.patch.object(RFH.dt, "date", FixedDate):
            loaded = RFH.load(str(ledger), days)

    assert len(loaded) == expected_count
