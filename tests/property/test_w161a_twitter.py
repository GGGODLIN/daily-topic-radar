"""Billing-sensitive per-handle isolation with an offline sequence of actor replies."""

import asyncio
from unittest.mock import AsyncMock, patch

import httpx
from hypothesis import given, settings
from hypothesis import strategies as st

from social_info.config import SourceConfig
from social_info.fetchers import twitter

URL = "https://example.invalid/run"


def response(code, data=None):
    return httpx.Response(
        code, request=httpx.Request("POST", URL), json={} if data is None else data
    )


def fetch_sequence(handle_count, responses):
    handles = [f"handle{i}" for i in range(handle_count)]
    source = SourceConfig(id="x", type="twitter", enabled=True, tier=1, params={"handles": handles})
    submit = AsyncMock(side_effect=responses)
    with (
        patch.object(twitter, "apify_post_url", return_value=(URL, None)),
        patch.object(twitter, "post_apify_run", submit),
    ):
        try:
            items = asyncio.run(twitter.fetch(source, None))
        except twitter.TwitterFetchError as exc:
            items = exc.kept
    return submit.await_count, [item.url for item in items]


def tweet(n):
    return dict(screen_name=f"handle{n}", tweet_id=str(n + 1), text="post")


@settings(max_examples=15, deadline=None)
@given(st.integers(1, 2), st.sampled_from([429, 500, 502, 503, 504]))
def test_only_consecutive_http_400s_stop_later_handles(prefix, interruption):
    """tests/fetchers/test_twitter.py:512-527. The threshold is three consecutive HTTP 400s."""
    responses = [response(400)] * prefix + [response(interruption)] + [response(400)] * (3 - prefix)
    responses.append(response(200, [tweet(4)]))
    assert fetch_sequence(5, responses) == (5, ["https://x.com/handle4/status/5"])
