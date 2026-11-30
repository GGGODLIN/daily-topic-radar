import importlib.util
import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from hypothesis import given
from hypothesis import strategies as st

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/local-analysis/session-retro.py"
SPEC = importlib.util.spec_from_file_location("property_session_retro", SCRIPT)
retro = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(retro)

WORDS = st.text(alphabet="abcdefghi甲乙丙", min_size=8, max_size=32)
STAMP = datetime(2026, 1, 1, tzinfo=UTC)


def event(line, text, stamp=STAMP):
    return {"source_line": line, "text": text, "event_time": stamp.isoformat(), "scope": "window"}


@given(st.integers(1, 1000), WORDS, st.integers(0, 2))
def test_quote_round_trips_nested_json(line, word, depth):
    """scripts/local-analysis/session-retro.test.py:345 | 巢狀 JSON 與跳脫表記仍綁定原來源行。"""
    quote = f'{word} "引用"\n尾段'
    text = json.dumps({"content": [quote]}, ensure_ascii=False)
    for _ in range(depth):
        text = json.dumps({"payload": text}, ensure_ascii=False)
    source = event(line, text)
    escaped = json.dumps(quote, ensure_ascii=False)[1:-1]
    time_in_other_zone = STAMP.astimezone(timezone(timedelta(hours=8))).isoformat()
    evidence = {"source_line": line, "quote": escaped, "event_time": time_in_other_zone}
    normalized = retro.normalize_evidence(evidence, {"session": "s"}, {"s": [source]})
    assert normalized == {
        **evidence, "session": "s", "event_time": source["event_time"], "scope": "window"
    }
    assert retro.normalize_evidence(normalized, {}, {"s": [source]}) == normalized


@given(st.integers(1, 500), WORDS, st.integers(1, 3))
def test_quote_auto_correction_refuses_ambiguous_lines(line, word, gap):
    """scripts/local-analysis/session-retro.py:1066 | 加入另一相同近鄰後，取消自動補行。"""
    evidence = {"source_line": line + gap, "quote": word}
    unique = event(line, word)
    corrected = retro.normalize_evidence(evidence, {"session": "s"}, {"s": [unique]})
    assert corrected["source_line"] == line
    assert corrected["corrected_from"] == evidence
    ambiguous = [unique, event(line + gap * 2, word)]
    with pytest.raises(retro.Invalid, match=retro.QUOTE_MISS):
        retro.normalize_evidence(evidence, {"session": "s"}, {"s": ambiguous})


@given(st.integers(1, 500), WORDS, st.integers(1, 100))
def test_same_line_format_repair_still_validates_supplied_timestamp(line, word, minutes):
    """scripts/local-analysis/session-retro.test.py:477 | 同行引文只修正格式時，仍須核對明示時間。"""
    split = len(word) // 2
    source = event(line, f"{word[:split]} **{word[split:]}**")
    correct = {"source_line": line, "quote": word, "event_time": source["event_time"]}
    assert retro.normalize_evidence(correct, {"session": "s"}, {"s": [source]})["correction"] == "format-same-line"
    wrong = {**correct, "event_time": (STAMP + timedelta(minutes=minutes)).isoformat()}
    with pytest.raises(retro.Invalid, match="event_time differs"):
        retro.normalize_evidence(wrong, {"session": "s"}, {"s": [source]})


@given(st.integers(1, 500), WORDS, st.integers(2, 4))
def test_quote_format_repair_refuses_two_spans_on_cited_line(line, word, duplicates):
    """scripts/local-analysis/session-retro.py:1049 | 同一來源行有多個可能原文時不自動改寫。"""
    split = len(word) // 2
    formatted = f"{word[:split]} **{word[split:]}**"
    text = json.dumps({"parts": [formatted] * duplicates}, ensure_ascii=False)
    evidence = {"source_line": line, "quote": word}
    with pytest.raises(retro.Invalid, match=retro.QUOTE_MISS):
        retro.normalize_evidence(evidence, {"session": "s"}, {"s": [event(line, text)]})


@given(st.integers(8, 40), st.integers(2, 10), st.sampled_from(["é", "甲", "🌱"]))
def test_pages_respect_byte_budget_when_wide_character_follows_prefix(budget, line_cap, char):
    """scripts/local-analysis/session-retro.py:17 | 分頁須無損，且多位元字元跨頁時每頁仍守位元組上限。"""
    text = "p" * (budget - 2) + "\n" + char * budget
    with patch.multiple(retro, MAX_PAGE_BYTES=budget, MAX_PAGE_LINES=line_cap):
        pages = retro.slice_page_chunks(text)
    assert "".join(pages) == text
    assert all(0 < len(page.encode("utf-8")) <= budget for page in pages)


@given(st.integers(2, 15), st.integers(12, 60), st.sampled_from(["a", "甲", "🌱"]))
def test_pages_respect_line_budget_before_splitting_a_long_line(line_cap, budget_padding, char):
    """scripts/local-analysis/session-retro.py:18 | 已滿行數的頁面不能再裝下一行的前綴。"""
    budget = 2 * line_cap + budget_padding
    text = "p\n" * line_cap + char * (budget + 1) + "\n尾"
    with patch.multiple(retro, MAX_PAGE_BYTES=budget, MAX_PAGE_LINES=line_cap):
        pages = retro.slice_page_chunks(text)
    assert "".join(pages) == text
    assert all(0 < len(page.splitlines()) <= line_cap for page in pages)


@given(st.lists(WORDS, min_size=2, max_size=8), st.integers(1, 4), st.booleans())
def test_merge_dispositions_cover_all_sources_once(words, reject_every, reverse):
    """17beb1c6 / scripts/local-analysis/session-retro.py:1179 | 每個輸入都有唯一去向，保留的項目皆要在輸出被引用。"""
    refs = [f"f-{index}" for index in range(len(words))]
    survivors = [ref for i, ref in enumerate(refs, 1) if i % (reject_every + 1)]
    dispositions = [{"source_finding_id": ref, "disposition": "kept" if ref in survivors else "rejected",
                     "reason": word} for ref, word in zip(refs, words, strict=True)]
    if reverse:
        dispositions.reverse()
    report = {"patterns": [{"source_finding_ids": survivors}], "dispositions": dispositions}
    original = {"status": "complete", "findings": [{"id": ref} for ref in refs]}
    with TemporaryDirectory(dir=Path(__file__).parent) as directory:
        path = Path(directory) / "input.json"
        path.write_text(json.dumps(original), encoding="utf-8")
        item = {"input_reports": [path]}
        retro.check_dispositions(report, item, "session-merge")
        with pytest.raises(retro.Invalid, match="missing or duplicate disposition"):
            retro.check_dispositions({**report, "dispositions": [*dispositions[:-1], dispositions[0]]}, item, "session-merge")
