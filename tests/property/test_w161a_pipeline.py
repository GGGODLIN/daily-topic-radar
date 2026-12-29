"""Partial Reddit pages and retry outcomes across the actual fetcher boundary."""

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

from hypothesis import given, settings
from hypothesis import strategies as st

from social_info import pipeline
from social_info.config import SourceConfig
from social_info.fetchers import reddit


@settings(max_examples=15, deadline=None)
@given(st.integers(1, 8), st.integers(1, 3))
def test_later_empty_overload_cannot_erase_a_validated_page(limit, retries):
    """pipeline.py:260-270. A later Arctic Shift overload must not discard collected items."""
    now = datetime(2026, 12, 13, 4)
    now_ts = int(now.replace(tzinfo=UTC).timestamp())
    source = SourceConfig(
        id="r",
        type="reddit",
        enabled=True,
        tier=1,
        params={"subreddit": "example", "limit": limit, "max_pages": 2},
    )
    page = [
        dict(id=f"p{i}", title=f"Post {i}", created_utc=now_ts - 60 - i, score=i)
        for i in range(reddit.PAGE_LIMIT)
    ]
    # The first attempt validates one page. Every subsequent attempt fails before page one.
    responses = [page] + [reddit.ArcticShiftOverloadError("422") for _ in range(1 + retries)]
    with (
        patch.object(reddit, "utcnow", return_value=now),
        patch.object(reddit, "_fetch_search_page", AsyncMock(side_effect=responses)),
        patch.object(reddit, "apify_post_url", side_effect=RuntimeError("no fallback configured")),
        patch.object(pipeline, "TRANSIENT_RETRY_DELAYS", (0,) * retries),
    ):
        result = asyncio.run(pipeline._run_one_fetcher(source, None))
    assert not result.ok
    assert [item.engagement["score"] for item in result.items] == list(
        range(len(page) - 1, len(page) - limit - 1, -1)
    )
