import asyncio

import httpx
import pytest

from social_info.config import SourceConfig
from social_info.fetchers import reddit, relay, twitter
from social_info.fetchers.relay import apify_post_url, is_valid_relay_url, post_apify_run

APIFY_URL = "https://api.apify.com/v2/acts/x~y/run-sync-get-dataset-items"
# Apify 帳號撞到同時執行上限時的回應原文（2026-12-19 X 抓取紀錄）。
CONCURRENCY_402 = {
    "error": {
        "type": "concurrent-runs-limit-exceeded",
        "message": "By launching this job you will exceed your limit of 5 concurrent Actor runs.",
    }
}


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8317",
        "http://127.0.0.1:80",
        "http://127.0.0.1:65535",
    ],
)
def test_is_valid_relay_url_accepts_bare_loopback(url):
    assert is_valid_relay_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1:8317",
        "http://127.0.0.1",
        "http://127.0.0.1:0",
        "http://127.0.0.1:65536",
        "http://127.0.0.1:8317/",
        "http://127.0.0.1:8317/path",
        "http://127.0.0.1:8317?x=1",
        "http://127.0.0.1:8317#frag",
        "http://127.0.0.1:8317:bad",
        "http://user@127.0.0.1:8317",
        "http://127.0.0.1:8317/path#frag?x=1",
        "http://localhost:8317",
        "http://10.0.0.2:8317",
        "http://[::1]:8317",
        "http://127.0.0.2:8317",
        "http://192.168.1.1:8317",
        "ftp://127.0.0.1:8317",
        "ws://127.0.0.1:8317",
        "127.0.0.1:8317",
        "",
        "not-a-url",
    ],
)
def test_is_valid_relay_url_rejects_invalid(url):
    assert not is_valid_relay_url(url)


def test_apify_post_url_direct_token(monkeypatch):
    monkeypatch.setenv("APIFY_RELAY_URL", "")
    monkeypatch.setenv("APIFY_TOKEN_TWITTER", "fake-token")
    url, params = apify_post_url("https://api.apify.com/endpoint", "APIFY_TOKEN_TWITTER")
    assert url == "https://api.apify.com/endpoint"
    assert params == {"token": "fake-token"}


async def _post(client: httpx.AsyncClient) -> httpx.Response:
    return await post_apify_run(client, APIFY_URL, params=None, payload={}, timeout=5.0)


@pytest.mark.asyncio
async def test_concurrency_402_waits_and_retries_until_a_slot_frees(httpx_mock):
    httpx_mock.add_response(url=APIFY_URL, status_code=402, json=CONCURRENCY_402)
    httpx_mock.add_response(url=APIFY_URL, json=[{"ok": 1}])

    async with httpx.AsyncClient() as client:
        resp = await _post(client)

    assert resp.status_code == 200
    assert len(httpx_mock.get_requests()) == 2


@pytest.mark.asyncio
async def test_concurrency_402_gives_up_after_the_configured_retries(httpx_mock):
    httpx_mock.add_response(url=APIFY_URL, status_code=402, json=CONCURRENCY_402, is_reusable=True)

    async with httpx.AsyncClient() as client:
        resp = await _post(client)

    assert resp.status_code == 402
    assert len(httpx_mock.get_requests()) == 1 + len(relay.CONCURRENCY_RETRY_DELAYS_SECS)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body"),
    [
        (402, {"error": {"type": "not-enough-credit", "message": "out of credit"}}),
        (502, {"error": "bad gateway"}),
    ],
)
async def test_other_errors_are_returned_without_retry(httpx_mock, status, body):
    httpx_mock.add_response(url=APIFY_URL, status_code=status, json=body)

    async with httpx.AsyncClient() as client:
        resp = await _post(client)

    assert resp.status_code == status
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.asyncio
async def test_x_and_reddit_fallback_share_one_apify_run_cap(monkeypatch):
    """2026-12-22 X 與 Reddit 備援同時送出 7 個 run，超過帳號上限 5，r/singularity 被 402 擋掉。"""
    monkeypatch.setenv("APIFY_TOKEN_TWITTER", "fake-token")
    in_flight = 0
    max_in_flight = 0

    class _FakeResp:
        status_code = 200
        text = "[]"

        def raise_for_status(self):
            return None

        def json(self):
            return []

    class _FakeClient:
        async def post(self, *args, **kwargs):
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            await asyncio.sleep(0.02)
            in_flight -= 1
            return _FakeResp()

    client = _FakeClient()
    x_sources = [
        SourceConfig(id=f"twitter_s{i}", type="twitter", enabled=True, tier=1, params={"handles": [f"h{i}"]})
        for i in range(6)
    ]
    reddit_sources = [
        SourceConfig(id=f"reddit_s{i}", type="reddit", enabled=True, tier=2, params={"subreddit": f"s{i}"})
        for i in range(5)
    ]
    await asyncio.gather(
        *(twitter.fetch(s, client) for s in x_sources),
        *(reddit._fetch_apify(s, client, APIFY_URL, None) for s in reddit_sources),
    )
    assert max_in_flight == relay.MAX_CONCURRENT_APIFY_RUNS
