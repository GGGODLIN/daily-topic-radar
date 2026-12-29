"""pipeline.py／observation_pool.py／db.py：部分失敗保留、觀察池只回有正文的一筆、空來源的最後有資料時間。"""
import asyncio
from datetime import datetime
from unittest.mock import patch

from hypothesis import given, settings
from hypothesis import strategies as st

from social_info import pipeline
from social_info.config import SourceConfig
from social_info.fetchers.base import Item
from social_info.fetchers.reddit import ArcticShiftOverloadError

SETTINGS = settings(max_examples=60, deadline=None)
T0 = datetime(2026, 12, 1, 3, 0)


def _item(name, at=T0, source="reddit", **extra):
    url = f"https://www.reddit.com/r/x/comments/{name}"
    return Item(title=f"標題 {name}", url=url, canonical_url=url, source=source, source_handle="r/x", source_tier=1,
                posted_at=at, fetched_at=at, **extra)


def _source(kind="reddit"):
    return SourceConfig(id=f"{kind}_x", type=kind, enabled=True, tier=1, language="en", params={"subreddit": "x"})


@SETTINGS
@given(st.lists(st.integers(0, 3), min_size=1, max_size=4), st.booleans())
def test_items_kept_by_an_earlier_attempt_survive_a_worse_retry(kept_counts, recovers):
    """pipeline.py:191-193、265-269 | 一頁過載不得丟掉已抓到的項目；自動重試若更早就失敗，先前保留的仍要留下。"""
    attempts = []

    async def fetch(_source, _http):
        number = len(attempts)
        attempts.append(number)
        if number < len(kept_counts):
            raise ArcticShiftOverloadError("HTTP 422", kept=[_item(f"a{number}n{n}") for n in range(kept_counts[number])])
        if recovers:
            return [_item("ok")]
        raise ArcticShiftOverloadError("HTTP 422", kept=[])

    with (patch.dict(pipeline.FETCHER_REGISTRY, {"reddit": fetch}),
          patch.object(pipeline, "TRANSIENT_RETRY_DELAYS", tuple(0 for _ in kept_counts))):
        result = asyncio.run(pipeline._run_one_fetcher(_source(), None))
    assert len(attempts) == len(kept_counts) + 1
    assert result.ok == recovers
    if recovers:
        assert [i.title for i in result.items] == ["標題 ok"]
    else:
        assert len(result.items) >= max(kept_counts)
