"""social_info.db"""

from contextlib import closing
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from hypothesis import given
from hypothesis import strategies as st

from social_info.db import Database
from social_info.fetchers.base import Item


@given(
    day=st.dates(min_value=date(2020, 1, 1), max_value=date(2031, 1, 1)),
    extra=st.lists(st.integers(-120, 86_520), max_size=12),
)
def test_taipei_daily_views_partition_fetches_and_resurfaces(day, extra):
    """src/social_info/db.py:165-210; a089cbf; f450c39 | 台北日半開區間、重現與當日新收之區隔、查詢排序及重跑一致。"""
    start = (
        datetime.combine(day, time(), ZoneInfo("Asia/Taipei")).astimezone(UTC).replace(tzinfo=None)
    )
    offsets = [-1, 0, 1, 86_399, 86_400, *extra]
    fetched_today = []
    resurfaced = []
    with closing(Database(":memory:")) as db:
        db.init_schema()
        for index, offset in enumerate(offsets):
            when = start + timedelta(seconds=offset)
            posted_at = start + timedelta(minutes=index - len(offsets))
            for state in ("new", "old"):
                item_id = f"{state}-{index}"
                fetched_at = when if state == "new" else start - timedelta(days=2)
                url = f"https://example.invalid/{item_id}"
                item = Item(item_id, url, url, "feed", "", 1, posted_at, fetched_at)
                row = item.to_db_row(item_id, item_id)
                row["last_surfaced_at"] = when.isoformat()
                db.insert_item(row)
                if 0 <= offset < 86_400:
                    (fetched_today if state == "new" else resurfaced).append(item_id)
        for _ in range(2):
            assert [row["id"] for row in db.items_for_date(day.isoformat())] == fetched_today[::-1]
            assert db.resurfaced_item_ids_for_date(day.isoformat()) == resurfaced[::-1]


@given(
    history=st.lists(st.tuples(st.integers(0, 4), st.booleans(), st.integers(1, 4)), max_size=23)
)
def test_fetch_failure_streak_tracks_each_source_and_resets_after_success(history):
    """src/social_info/db.py:230-289; f450c39 | 多來源交錯重跑時，各自連續失敗次數獨立，成功清除既有失敗狀態。"""
    expected = {}
    start = datetime(2026, 10, 1)
    with closing(Database(":memory:")) as db:
        db.init_schema()
        for i, (source_number, ok, attempts) in enumerate(history):
            source = f"source-{source_number}"
            when = start + timedelta(seconds=i)
            db.log_fetch_run(
                source, when, when, "ok" if ok else "fail", 0, "test issue", attempts=attempts
            )
            if ok:
                expected.pop(source, None)
            else:
                previous, _ = expected.get(source, (0, 0))
                expected[source] = previous + 1, attempts
            assert set(db.last_failed_sources()) == set(expected)
            assert {
                row["source"]: (row["consecutive_fail_runs"], row["last_attempts"])
                for row in db.current_known_issues()
            } == expected


@given(count=st.integers(1, 12), delay=st.integers(0, 12))
def test_failure_streak_counts_runs_after_success_even_when_start_times_tie(count, delay):
    """src/social_info/db.py:135-163,230-289 | 同一開始時間的重跑不會吞掉失敗次數，以紀錄順序為準。"""
    source = "test"
    when = datetime(2026, 10, 1)
    with closing(Database(":memory:")) as db:
        db.init_schema()
        db.log_fetch_run(source, when, when, "failed", 0, "older error")
        db.log_fetch_run(source, when, when, "ok", 1, "")
        failure_time = when + timedelta(seconds=delay)
        for index in range(1, count + 1):
            db.log_fetch_run(source, failure_time, failure_time, "failed", 0, f"new error {index}")
            [issue] = db.current_known_issues()
            assert issue["consecutive_fail_runs"] == index
            assert issue["last_error"] == f"new error {index}"
