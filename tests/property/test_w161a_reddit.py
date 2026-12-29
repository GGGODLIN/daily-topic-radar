"""Offline primary pagination and paid fallback invariants."""

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import httpx
from hypothesis import given, settings
from hypothesis import strategies as st

from social_info.config import SourceConfig
from social_info.fetchers import reddit

NOW = datetime(2026, 12, 13, 4)
URL = "https://example.invalid/posts"


def source(limit):
    return SourceConfig(
        id="r",
        type="reddit",
        enabled=True,
        tier=1,
        params={"subreddit": "example", "limit": limit, "max_pages": 2},
    )


@settings(max_examples=14, deadline=None)
@given(st.integers(1, 8), st.sampled_from([429, 500, 502, 503, 504]))
def test_late_http_error_keeps_free_page_without_starting_paid_run(limit, status):
    """reddit.py:19-24. Only an empty primary or failure before the first page warrants a paid run."""
    now = int(NOW.replace(tzinfo=UTC).timestamp())
    page = [
        dict(id=f"p{i}", title=f"Post {i}", created_utc=now - 60 - i, score=i)
        for i in range(reddit.PAGE_LIMIT)
    ]
    request = httpx.Request("GET", URL)
    responses = [httpx.Response(200, request=request, json={"data": page})]
    responses += [httpx.Response(status, request=request)] * (reddit.MAX_THROTTLED_RETRIES + 1)
    paid = AsyncMock(return_value=[])
    with (
        patch.object(reddit, "utcnow", return_value=NOW),
        patch.object(reddit, "_get_serialised", AsyncMock(side_effect=responses)),
        patch.object(reddit, "_retry_delay", return_value=0),
        patch.object(reddit, "apify_post_url", return_value=(URL, None)),
        patch.object(reddit, "_fetch_apify", paid),
    ):
        try:
            kept = asyncio.run(reddit.fetch(source(limit), None))
        except (httpx.HTTPError, RuntimeError, TimeoutError) as exc:
            kept = getattr(exc, "kept", [])
    assert paid.await_count == 0, "a later-page failure triggered a billable fallback"
    assert [item.engagement["score"] for item in kept] == list(
        range(len(page) - 1, len(page) - limit - 1, -1)
    )
