"""social_info.observation_pool"""

from contextlib import closing
from datetime import datetime, timedelta

from hypothesis import given
from hypothesis import strategies as st

from social_info.config import Config, SourceConfig
from social_info.db import Database
from social_info.fetchers.base import FetchResult, Item
from social_info.observation_pool import ObservationPool

NOW = datetime(2026, 10, 1, 9)
DAY = "2026-10-01"


@given(
    days=st.integers(0, 100),
    keyword=st.text("abcxyz", min_size=1, max_size=15),
    ambiguous=st.booleans(),
)
def test_seed_matches_expanded_github_query_but_does_not_guess_ambiguous_source(
    days, keyword, ambiguous
):
    """src/social_info/observation_pool.py:81-124,196-239; src/social_info/fetchers/github_search.py:62-88; docs/topic-radar.md:13 | 舊摘要以實際查詢辨識設定，唯一來源才歸檔，無法區分時保留 unknown。"""
    query = f"topic:{keyword} pushed:>{{{days}d}}"
    stamp = (NOW - timedelta(days=days)).date().isoformat()
    visible_handle = f"query:topic:{keyword} pushed:>{stamp}"
    source = SourceConfig("test", "github_search", True, 2, params={"queries": [query]})
    configs = [source]
    if ambiguous:
        configs.append(SourceConfig("other", source.type, True, 2, params={"queries": [query]}))
    url = "https://example.invalid/repository"
    item = Item(
        "Synthetic repository",
        url,
        url,
        source.type,
        visible_handle,
        2,
        NOW,
        NOW,
        excerpt="old report excerpt",
    )
    with closing(Database(":memory:")) as db, closing(ObservationPool(":memory:")) as pool:
        db.init_schema()
        db.insert_item(item.to_db_row("legacy", "unused"))
        config = Config({}, configs)
        assert pool.seed_from_database(db, DAY, config) == 1
        assert pool.seed_from_database(db, DAY, config) == 0
        [observation] = pool.observations_between("2026-10-01", "2026-10-02")
    assert observation["content_status"] == "legacy_excerpt"
    assert observation["excerpt"] == item.excerpt
    assert observation["content"] == ""
    assert (observation["source_id"], observation["source_type"]) == (
        ("", "unknown") if ambiguous else (source.id, source.type)
    )


@given(
    states=st.lists(st.sampled_from(["ok", "empty", "failed", "partial"]), min_size=1, max_size=12)
)
def test_duplicate_replay_preserves_runs_and_only_usable_observations(states):
    """src/social_info/observation_pool.py:64-77,147-165,241-247; docs/topic-radar.md:3; 30f4c70 | 重複回放同一次抓取不多記，空白、失敗及 Linux DO 部分成功保持區別。"""
    src = SourceConfig("fixture", "linuxdo", True, 2)
    expected = []
    expected_partial = []
    with closing(ObservationPool(":memory:")) as pool:
        for i, state in enumerate(states):
            when = NOW + timedelta(seconds=i)
            url = f"https://example.invalid/topic/{i}"
            items = (
                [Item(f"Topic {i}", url, url, src.type, "", 2, NOW, when)]
                if state in {"ok", "partial"}
                else []
            )
            result = FetchResult(src.id, items=items, ok=state in {"ok", "empty"}, started_at=when)
            pool.record_result(src, result)
            pool.record_result(src, result)
            if items:
                expected.append(url)
                expected_partial.append(state == "partial")
        start, end = "2026-10-01", "2026-10-02"
        runs = pool.runs_between(start, end)
        rows = pool.observations_between(start, end)
    assert [row["status"] for row in runs] == [
        {"ok": "success", "empty": "empty", "failed": "failed", "partial": "failed"}[state]
        for state in states
    ]
    assert [row["canonical_url"] for row in rows] == expected
    assert [bool(row["partial"]) for row in rows] == expected_partial
