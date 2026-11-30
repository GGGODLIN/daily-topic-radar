from contextlib import closing
from datetime import datetime, timedelta

from hypothesis import given
from hypothesis import strategies as st

from social_info.db import Database
from social_info.fetchers.base import FetchResult, Item
from social_info.pipeline import resolve_stale_and_empty

DAY = "2026-01-15"
FROM_DAY = datetime(2026, 1, 14, 16)
AT = FROM_DAY + timedelta(hours=1)
STATES = st.sampled_from(["stale", "empty", "fresh", "failed"])


def result(source, status, fetched_count):
    items = []
    if status in {"stale", "fresh"}:
        uri = f"https://example.invalid/{source}"
        items = [Item(source, uri, uri, "rss", source, 2, AT, AT) for _ in range(fetched_count)]
    return FetchResult(source, items=items, ok=status != "failed", started_at=AT,
                       net_new=1 if status == "fresh" else 0 if status in {"stale", "empty"} else None)


def expected_diagnostics(states, count):
    return tuple({source: count if target == "stale" else 0
                  for source, state in states.items() if state == target} for target in ("stale", "empty"))


def diagnostic_counts(db, current):
    return tuple({row.source_id: row.items_count() for row in group}
                 for group in resolve_stale_and_empty(db, DAY, current))


@given(st.lists(st.tuples(STATES, STATES, st.booleans()), min_size=1, max_size=12), st.integers(1, 8))
def test_partial_rerun_combines_untouched_diagnostics_with_all_current_outcomes(transitions, count):
    """src/social_info/pipeline.py:310 / f450c397 | 部分重跑保留未觸碰來源，所有當次結果覆蓋舊狀態。"""
    with closing(Database(":memory:")) as db:
        db.init_schema()
        before, after, current = {}, {}, []
        for index, (old, new, rerun) in enumerate(transitions):
            source = f"source-{index}"
            previous = result(source, old, count)
            db.log_fetch_run(source, AT, AT, "ok" if previous.ok else "error", previous.items_count(),
                             "", net_new=previous.net_new)
            before[source] = old
            after[source] = new if rerun else old
            if rerun:
                current.append(result(source, new, count))
        assert diagnostic_counts(db, []) == expected_diagnostics(before, count)
        assert diagnostic_counts(db, current) == expected_diagnostics(after, count)


@given(st.lists(st.tuples(STATES, STATES), min_size=1, max_size=12), st.integers(1, 8))
def test_successful_reruns_can_replace_stale_and_empty_in_either_direction(transitions, count):
    """src/social_info/pipeline.py:315 | 同來源重跑成功後，舊的空或過期分類被清除。"""
    with closing(Database(":memory:")) as db:
        db.init_schema()
        expected, current = {}, []
        for index, (old, new) in enumerate(transitions):
            source = f"source-{index}"
            previous = result(source, old, count)
            db.log_fetch_run(source, AT, AT, "ok" if previous.ok else "error", previous.items_count(),
                             "", net_new=previous.net_new)
            if new != "failed":
                expected[source] = new
                current.append(result(source, new, count))
            else:
                expected[source] = old
        assert diagnostic_counts(db, current) == expected_diagnostics(expected, count)
