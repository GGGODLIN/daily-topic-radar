import json
import re
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from social_info.config import Config, SourceConfig
from social_info.db import Database
from social_info.fetchers.relay import MAX_CONCURRENT_APIFY_RUNS
from social_info.fetchers.twitter import (
    TwitterFetchError,
    fetch,
)
from social_info.fetchers.twitter import (
    _to_items as twitter_to_items,
)
from social_info.pipeline import run_pipeline

FIXTURE = Path("tests/fixtures/xquik_tweet_response.json")
NOTE_TWEET_FIXTURE = Path("tests/fixtures/xquik_note_tweets.json")
ACTOR_PATH = "/v2/acts/xquik~x-tweet-scraper/run-sync-get-dataset-items"


def _cfg(handles: list[str], **params) -> SourceConfig:
    merged = {"handles": handles, "time_window_hours": 24}
    merged.update(params)
    return SourceConfig(
        id="twitter_tier1",
        type="twitter",
        enabled=True,
        tier=1,
        params=merged,
    )


@pytest.mark.asyncio
async def test_fetch_twitter_via_apify(httpx_mock, monkeypatch):
    monkeypatch.setenv("APIFY_TOKEN_TWITTER", "fake-token")
    fixture = json.loads(FIXTURE.read_text())
    httpx_mock.add_response(
        url=re.compile(r"https://api\.apify\.com/v2/acts/.*"),
        json=fixture,
    )
    httpx_mock.add_response(
        url=re.compile(r"https://api\.apify\.com/v2/acts/.*"),
        json=[{
            "id": "555",
            "url": "https://x.com/karpathy/status/555",
            "author": {"username": "karpathy", "name": "Andrej Karpathy"},
            "text": "notes on agents",
            "createdAt": "2026-10-09T09:00:03Z",
            "likeCount": 3,
            "retweetCount": 1,
            "replyCount": 0,
        }],
    )

    cfg = _cfg(["sama", "karpathy"], per_handle_limit=10)

    async with httpx.AsyncClient() as client:
        items = await fetch(cfg, client)

    requests = httpx_mock.get_requests()
    assert len(requests) == 2
    first, second = (json.loads(req.content) for req in requests)
    assert first["queryType"] == "Latest"
    assert first["maxItems"] == 10
    assert first["include:nativeretweets"] is True
    assert len(first["searchTerms"]) == 1
    assert first["searchTerms"][0].startswith("from:sama since:")
    assert " until:" in first["searchTerms"][0]
    assert "from:karpathy" not in first["searchTerms"][0]
    assert " OR " not in first["searchTerms"][0]
    assert second["searchTerms"][0].startswith("from:karpathy since:")
    assert second["maxItems"] == 10
    assert "query" not in first
    assert "max_results" not in first
    assert "maxTotalChargeUsd" not in first
    assert requests[0].url.params["maxTotalChargeUsd"] == "0.01"
    assert ACTOR_PATH in str(requests[0].url)

    assert len(items) == 2
    item = items[0]
    assert item.source == "x"
    assert item.source_tier == 1
    assert item.source_handle == "@sama"
    assert item.author == "Sam Altman"
    assert item.url == "https://x.com/sama/status/2048167247278207182"
    assert item.posted_at == datetime(2026, 4, 25, 22, 28, 19)
    assert item.engagement["likes"] == 734
    assert item.engagement["comments"] == 38
    assert item.engagement["retweets"] == 9
    assert items[1].source_handle == "@karpathy"
    assert items[1].posted_at == datetime(2026, 10, 9, 9, 0, 3)


@pytest.mark.asyncio
async def test_fetch_twitter_all_mock_raises(httpx_mock, monkeypatch):
    """非空但全是 mock 要進既有失敗路徑。不再為了第二種 query shape 多打一發。"""
    monkeypatch.setenv("APIFY_TOKEN_TWITTER", "fake-token")
    httpx_mock.add_response(
        url=re.compile(r"https://api\.apify\.com/v2/acts/.*"),
        json=[
            {"type": "mock_tweet", "id": -1, "text": "minimum charge..."},
            {"type": "mock_tweet", "id": -2, "text": "more mock..."},
        ],
        is_reusable=True,
    )
    cfg = _cfg(["nobody", "else"])
    async with httpx.AsyncClient() as client:
        with pytest.raises(RuntimeError, match="0 usable tweets") as exc:
            await fetch(cfg, client)
    message = str(exc.value)
    assert "twitterContent" not in message
    requests = httpx_mock.get_requests()
    assert len(requests) == 2
    for req, handle in zip(requests, ["nobody", "else"], strict=True):
        payload = json.loads(req.content)
        assert len(payload["searchTerms"]) == 1
        assert payload["searchTerms"][0].startswith(f"from:{handle} since:")
        assert "twitterContent" not in payload


@pytest.mark.asyncio
async def test_fetch_twitter_keeps_native_retweet_under_retweeter(httpx_mock, monkeypatch):
    """轉推算追蹤帳號自己的動態：handle 與網址都是轉推者，文字保留 RT @原作者 前綴。"""
    monkeypatch.setenv("APIFY_TOKEN_TWITTER", "fake-token")
    httpx_mock.add_response(
        url=re.compile(r"https://api\.apify\.com/v2/acts/.*"),
        json=[{
            "type": "retweet",
            "id": "2133632717703037077",
            "url": "https://x.com/huggingface/status/2133632717703037077",
            "author": {"username": "huggingface", "name": "Hugging Face"},
            "text": "RT @ben_burtenshaw: Today, @huggingface is releasing SmolSwarm-9B",
            "createdAt": "Thu Dec 17 18:37:35 +0000 2026",
            "isRetweet": True,
            "likeCount": 0,
            "retweeted_tweet": {"id": "2133630000000000000", "author": {"username": "ben_burtenshaw"}},
        }],
    )
    async with httpx.AsyncClient() as client:
        items = await fetch(_cfg(["huggingface"]), client)
    assert len(items) == 1
    assert items[0].source_handle == "@huggingface"
    assert items[0].url == "https://x.com/huggingface/status/2133632717703037077"
    assert items[0].content.startswith("RT @ben_burtenshaw: ")


@pytest.mark.asyncio
async def test_fetch_twitter_matt_limit_stays_50(httpx_mock, monkeypatch):
    monkeypatch.setenv("APIFY_TOKEN_TWITTER", "fake-token")
    httpx_mock.add_response(
        url=re.compile(r"https://api\.apify\.com/v2/acts/.*"),
        json=json.loads(FIXTURE.read_text()),
    )
    cfg = _cfg(["mattpocockuk"], per_handle_limit=50)
    async with httpx.AsyncClient() as client:
        await fetch(cfg, client)
    payload = json.loads(httpx_mock.get_requests()[0].content)
    assert payload["maxItems"] == 50
    assert payload["searchTerms"][0].startswith("from:mattpocockuk since:")


@pytest.mark.asyncio
async def test_fetch_twitter_rfc_and_iso_become_utc_naive(httpx_mock, monkeypatch):
    monkeypatch.setenv("APIFY_TOKEN_TWITTER", "fake-token")
    httpx_mock.add_response(
        url=re.compile(r"https://api\.apify\.com/v2/acts/.*"),
        json=[
            {
                "id": "1",
                "url": "https://x.com/example/status/1",
                "author": {"username": "example", "name": "Example"},
                "text": "rfc",
                "createdAt": "Fri Oct 09 09:00:03 +0000 2026",
                "likeCount": 12,
                "retweetCount": 3,
                "replyCount": 2,
            },
            {
                "id": "2",
                "url": "https://x.com/example/status/2",
                "author": {"username": "example", "name": "Example"},
                "text": "iso offset",
                "createdAt": "2026-10-09T17:00:03+08:00",
                "likeCount": 1,
                "retweetCount": 0,
                "replyCount": 4,
            },
        ],
    )
    async with httpx.AsyncClient() as client:
        items = await fetch(_cfg(["example"]), client)
    assert items[0].posted_at == datetime(2026, 10, 9, 9, 0, 3)
    assert items[0].posted_at.tzinfo is None
    assert items[1].posted_at == datetime(2026, 10, 9, 9, 0, 3)
    assert items[1].posted_at.tzinfo is None
    assert items[0].url == "https://x.com/example/status/1"
    assert items[0].engagement == {"likes": 12, "comments": 2, "retweets": 3}
    assert items[1].engagement["comments"] == 4


@pytest.mark.asyncio
async def test_fetch_twitter_mixed_mock_and_real_keeps_real(httpx_mock, monkeypatch):
    """mock 與缺欄位列丟掉；沒有 type=tweet 的正常列留下。"""
    monkeypatch.setenv("APIFY_TOKEN_TWITTER", "fake-token")
    real = json.loads(FIXTURE.read_text())
    httpx_mock.add_response(
        url=re.compile(r"https://api\.apify\.com/v2/acts/.*"),
        json=[
            {"type": "mock_tweet", "id": -1, "text": "minimum charge..."},
            {"id": "9", "text": "no username", "author": {"username": ""}},
            *real,
            {"type": "mock_tweet", "id": -2, "text": "more mock..."},
        ],
    )
    cfg = SourceConfig(
        id="twitter_anthropic",
        type="twitter",
        enabled=True,
        tier=1,
        params={"handles": ["sama"]},
    )
    async with httpx.AsyncClient() as client:
        items = await fetch(cfg, client)
    assert len(items) == 1
    assert items[0].source_handle == "@sama"
    assert len(httpx_mock.get_requests()) == 1


@pytest.mark.asyncio
async def test_fetch_twitter_empty_dataset_returns_empty(httpx_mock, monkeypatch):
    """空 dataset 不是失敗。前一個 handle 是空的，仍要打下一個。"""
    monkeypatch.setenv("APIFY_TOKEN_TWITTER", "fake-token")
    httpx_mock.add_response(
        url=re.compile(r"https://api\.apify\.com/v2/acts/.*"),
        json=[],
    )
    httpx_mock.add_response(
        url=re.compile(r"https://api\.apify\.com/v2/acts/.*"),
        json=[],
    )
    async with httpx.AsyncClient() as client:
        items = await fetch(_cfg(["nobody", "quiet"]), client)
    assert items == []
    assert len(httpx_mock.get_requests()) == 2


def test_note_tweet_content_keeps_full_text():
    """長推文（Note Tweet）的 text 就是全文，正文不可截斷；摘要與標題才截。"""
    rows = json.loads(NOTE_TWEET_FIXTURE.read_text())
    source = _cfg(["GoogleDeepMind"])
    now = datetime(2026, 10, 14, 12, 0)
    items = twitter_to_items(rows, source, now)
    saved = next(item for item in items if item.url.endswith("2110039277442682916"))
    raw = next(row for row in rows if str(row["id"]) == "2110039277442682916")
    assert saved.excerpt == raw["text"][:200]
    assert saved.title.startswith(raw["text"][:120])
    assert saved.content == raw["text"].strip()
    assert len(saved.content) == 403
    lengths = sorted(len(item.content) for item in items if len(item.content) > 300)
    assert lengths == [403, 674, 805, 969, 1035, 1105]


@pytest.mark.asyncio
async def test_fetch_twitter_no_token_raises(monkeypatch):
    monkeypatch.setenv("APIFY_RELAY_URL", "")
    monkeypatch.delenv("APIFY_TOKEN_TWITTER", raising=False)
    cfg = SourceConfig(
        id="twitter_tier1",
        type="twitter",
        enabled=True,
        tier=1,
        params={"handles": ["karpathy"]},
    )
    async with httpx.AsyncClient() as client:
        with pytest.raises(RuntimeError, match="APIFY_TOKEN_TWITTER"):
            await fetch(cfg, client)


@pytest.mark.asyncio
async def test_fetch_twitter_http_error_is_not_retried_and_keeps_partial(httpx_mock, monkeypatch):
    """單個 handle 遇到 5xx/逾時不重試同 handle，繼續抓其餘 handle 並把已抓推文留在 kept。"""
    monkeypatch.setenv("APIFY_TOKEN_TWITTER", "fake-token")
    fixture = json.loads(FIXTURE.read_text())
    httpx_mock.add_response(
        url=re.compile(r"https://api\.apify\.com/v2/acts/.*"),
        status_code=502,
        json={"error": "bad gateway"},
    )
    httpx_mock.add_response(
        url=re.compile(r"https://api\.apify\.com/v2/acts/.*"),
        json=fixture,
    )
    async with httpx.AsyncClient() as client:
        with pytest.raises(TwitterFetchError, match=r"1/2 handles failed.*@sama \(HTTP 502\)") as exc:
            await fetch(_cfg(["sama", "karpathy"], per_handle_limit=10), client)
    assert len(httpx_mock.get_requests()) == 2
    assert len(exc.value.kept) == 1
    assert exc.value.kept[0].url == "https://x.com/sama/status/2048167247278207182"


@pytest.mark.asyncio
async def test_fetch_twitter_402_stops_remaining_handles(httpx_mock, monkeypatch):
    """非併發上限的 402（例如額度用盡）立即停止剩餘 handle，但保留前面已抓到的推文。"""
    monkeypatch.setenv("APIFY_TOKEN_TWITTER", "fake-token")
    fixture = json.loads(FIXTURE.read_text())
    httpx_mock.add_response(
        url=re.compile(r"https://api\.apify\.com/v2/acts/.*"),
        json=fixture,
    )
    httpx_mock.add_response(
        url=re.compile(r"https://api\.apify\.com/v2/acts/.*"),
        status_code=402,
        json={"error": {"type": "not-enough-credit", "message": "out of credit"}},
    )
    async with httpx.AsyncClient() as client:
        with pytest.raises(TwitterFetchError, match=r"stopped on HTTP 402") as exc:
            await fetch(_cfg(["sama", "karpathy", "simonw"], per_handle_limit=10), client)
    assert len(httpx_mock.get_requests()) == 2
    assert len(exc.value.kept) == 1


@pytest.mark.asyncio
async def test_fetch_twitter_concurrency_402_is_retried_instead_of_stopping(httpx_mock, monkeypatch):
    """撞到同時執行上限時 run 沒有啟動，等一下重送，不把後面的 handle 整批放棄。"""
    monkeypatch.setenv("APIFY_TOKEN_TWITTER", "fake-token")
    fixture = json.loads(FIXTURE.read_text())
    httpx_mock.add_response(
        url=re.compile(r"https://api\.apify\.com/v2/acts/.*"),
        status_code=402,
        json={"error": {"type": "concurrent-runs-limit-exceeded", "message": "limit of 5 concurrent Actor runs"}},
    )
    httpx_mock.add_response(url=re.compile(r"https://api\.apify\.com/v2/acts/.*"), json=fixture)
    httpx_mock.add_response(url=re.compile(r"https://api\.apify\.com/v2/acts/.*"), json=[])

    async with httpx.AsyncClient() as client:
        items = await fetch(_cfg(["sama", "karpathy"], per_handle_limit=10), client)

    assert len(httpx_mock.get_requests()) == 3
    assert len(items) == 1


@pytest.mark.asyncio
async def test_fetch_twitter_partial_timeout_kept_in_pipeline_without_retry(tmp_path, httpx_mock, monkeypatch):
    """單個 handle ReadTimeout 時，pipeline 保留已抓推文入庫、記錄失敗、且只嘗試 1 次不整包重跑。"""
    monkeypatch.setenv("APIFY_TOKEN_TWITTER", "fake-token")
    fixture = json.loads(FIXTURE.read_text())
    httpx_mock.add_response(
        url=re.compile(r"https://api\.apify\.com/v2/acts/.*"),
        json=fixture,
    )
    httpx_mock.add_exception(httpx.ReadTimeout("timed out"))

    db = Database(tmp_path / "state.db")
    db.init_schema()
    try:
        config = Config(defaults={}, sources=[_cfg(["sama", "karpathy"], per_handle_limit=10)])
        new_items, results, _ids = await run_pipeline(config, db)

        assert len(httpx_mock.get_requests()) == 2
        assert len(new_items) == 1
        assert results[0].ok is False
        assert results[0].attempts == 1
        assert results[0].net_new == 1
        assert "@karpathy (ReadTimeout" in results[0].error
        assert db.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 1
    finally:
        db.close()


@pytest.mark.asyncio
async def test_fetch_twitter_global_concurrency_is_capped(monkeypatch):
    """多支 twitter source 同時執行時，全域併發請求數不得超過 MAX_CONCURRENT_APIFY_RUNS。"""
    import asyncio

    from social_info.fetchers import twitter as twitter_mod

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
            await asyncio.sleep(0.03)
            in_flight -= 1
            return _FakeResp()

    client = _FakeClient()
    sources = [
        SourceConfig(id=f"twitter_s{i}", type="twitter", enabled=True, tier=1, params={"handles": [f"h{i}"]})
        for i in range(6)
    ]
    await asyncio.gather(*(twitter_mod.fetch(s, client) for s in sources))
    assert max_in_flight == MAX_CONCURRENT_APIFY_RUNS


@pytest.mark.asyncio
async def test_fetch_twitter_duplicate_url_emitted_once(httpx_mock, monkeypatch):
    monkeypatch.setenv("APIFY_TOKEN_TWITTER", "fake-token")
    row = json.loads(FIXTURE.read_text())
    httpx_mock.add_response(
        url=re.compile(r"https://api\.apify\.com/v2/acts/.*"),
        json=row,
        is_reusable=True,
    )
    async with httpx.AsyncClient() as client:
        items = await fetch(_cfg(["sama", "karpathy"]), client)
    assert len(httpx_mock.get_requests()) == 2
    assert len(items) == 1
    assert items[0].url == "https://x.com/sama/status/2048167247278207182"


@pytest.mark.asyncio
async def test_fetch_twitter_relay_mode_omits_token(httpx_mock, monkeypatch):
    monkeypatch.setenv("APIFY_RELAY_URL", "http://127.0.0.1:8317")
    monkeypatch.delenv("APIFY_TOKEN_TWITTER", raising=False)
    fixture = json.loads(FIXTURE.read_text())
    httpx_mock.add_response(
        url=re.compile(r"http://127\.0\.0\.1:8317"),
        json=fixture,
    )

    async with httpx.AsyncClient() as client:
        items = await fetch(_cfg(["sama"], per_handle_limit=10), client)

    req = httpx_mock.get_requests()[0]
    assert req.url.path == ACTOR_PATH
    assert str(req.url).startswith("http://127.0.0.1:8317/v2/acts/")
    assert "token" not in req.url.params
    assert req.url.params["maxTotalChargeUsd"] == "0.01"
    assert req.headers.get("Authorization") is None
    payload = json.loads(req.content)
    assert payload["searchTerms"][0].startswith("from:sama since:")
    assert payload["maxItems"] == 10
    assert len(items) == 1
    assert items[0].source == "x"
    assert items[0].engagement["likes"] == 734


@pytest.mark.asyncio
@pytest.mark.parametrize("relay", [None, "http://127.0.0.1:8317"])
async def test_fetch_twitter_run_timeout_fires_before_client_gives_up(httpx_mock, monkeypatch, relay):
    """Apify 只有在 run 自己的 timeout 到期才中止 run；客戶端先放棄的話 run 會留在 Apify 佔同時執行名額。"""
    if relay:
        monkeypatch.setenv("APIFY_RELAY_URL", relay)
        monkeypatch.delenv("APIFY_TOKEN_TWITTER", raising=False)
    else:
        monkeypatch.delenv("APIFY_RELAY_URL", raising=False)
        monkeypatch.setenv("APIFY_TOKEN_TWITTER", "fake-token")
    httpx_mock.add_response(json=json.loads(FIXTURE.read_text()))

    async with httpx.AsyncClient() as client:
        await fetch(_cfg(["sama"], per_handle_limit=10), client)

    req = httpx_mock.get_requests()[0]
    run_timeout = int(req.url.params["timeout"])
    client_read_timeout = req.extensions["timeout"]["read"]
    assert 0 < run_timeout < client_read_timeout


@pytest.mark.asyncio
async def test_fetch_twitter_non_tweet_rows_raise(httpx_mock, monkeypatch):
    """xquik 查無推文時回空 dataset；回了列卻沒有一筆能解析，代表 schema 變了，要觸發 0 usable tweets 警報。"""
    monkeypatch.setenv("APIFY_TOKEN_TWITTER", "fake-token")
    httpx_mock.add_response(
        url=re.compile(r"https://api\.apify\.com/v2/acts/.*"),
        json=[{"status": "error", "reason": "unexpected_schema"}],
    )
    async with httpx.AsyncClient() as client:
        with pytest.raises(RuntimeError, match="0 usable tweets"):
            await fetch(_cfg(["mattpocockuk"], per_handle_limit=50), client)


@pytest.mark.asyncio
async def test_fetch_twitter_400_surfaces_apify_error_detail(httpx_mock, monkeypatch):
    """HTTP 400 的 Apify JSON error.type 與 error.message 應保留在錯誤訊息內以便診斷。"""
    monkeypatch.setenv("APIFY_TOKEN_TWITTER", "fake-token")
    httpx_mock.add_response(
        url=re.compile(r"https://api\.apify\.com/v2/acts/.*"),
        status_code=400,
        json={
            "error": {
                "type": "actor-run-failed",
                "message": "The Actor run has failed (Rate limited. Retry after 73s)",
            }
        },
    )
    async with httpx.AsyncClient() as client:
        with pytest.raises(
            TwitterFetchError,
            match=r"@poteto \(HTTP 400: actor-run-failed: The Actor run has failed",
        ):
            await fetch(_cfg(["poteto"]), client)


@pytest.mark.asyncio
async def test_fetch_twitter_consecutive_400_trips_circuit_breaker(httpx_mock, monkeypatch):
    """連續 3 發 HTTP 400 觸發熔斷，剩餘 handle 不再送出請求。"""
    monkeypatch.setenv("APIFY_TOKEN_TWITTER", "fake-token")
    httpx_mock.add_response(
        url=re.compile(r"https://api\.apify\.com/v2/acts/.*"),
        status_code=400,
        json={"error": {"type": "actor-run-failed", "message": "Rate limited"}},
        is_reusable=True,
    )
    async with httpx.AsyncClient() as client:
        with pytest.raises(TwitterFetchError, match=r"HTTP 400 circuit breaker") as exc:
            await fetch(_cfg(["h1", "h2", "h3", "h4", "h5"]), client)
    assert len(httpx_mock.get_requests()) == 3
    assert exc.value.kept == []


@pytest.mark.asyncio
async def test_fetch_twitter_circuit_breaker_stops_sibling_sources_on_same_loop(monkeypatch):
    """同一個 event loop 內多支 twitter source 並行時，連續 400 熔斷應阻止後續 source 繼續轟炸。"""
    import asyncio

    from social_info.fetchers import twitter as twitter_mod

    monkeypatch.setenv("APIFY_TOKEN_TWITTER", "fake-token")
    calls = 0

    class _Fake400Resp:
        status_code = 400

        def json(self):
            return {"error": {"type": "actor-run-failed", "message": "Rate limited"}}

        def raise_for_status(self):
            req = httpx.Request("POST", "https://api.apify.com/v2/acts/test")
            raise httpx.HTTPStatusError("400 Bad Request", request=req, response=self)

    class _FakeClient:
        async def post(self, *args, **kwargs):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.01)
            return _Fake400Resp()

    client = _FakeClient()
    sources = [
        SourceConfig(
            id=f"twitter_s{i}",
            type="twitter",
            enabled=True,
            tier=1,
            params={"handles": [f"h{i}_{j}" for j in range(5)]},
        )
        for i in range(4)
    ]
    results = await asyncio.gather(
        *(twitter_mod.fetch(s, client) for s in sources),
        return_exceptions=True,
    )
    assert all(isinstance(r, TwitterFetchError) for r in results)
    assert any("HTTP 400 circuit breaker" in str(r) for r in results)
    # 20 handles total; with threshold=3 and concurrency=2, at most 3 + 1 in-flight calls may fire.
    assert calls <= 4


@pytest.mark.asyncio
async def test_fetch_twitter_success_resets_consecutive_400_counter(httpx_mock, monkeypatch):
    """中間穿插一次成功應歸零連續 400 計數，不誤觸熔斷且保留已抓推文。"""
    monkeypatch.setenv("APIFY_TOKEN_TWITTER", "fake-token")
    fixture = json.loads(FIXTURE.read_text())
    for status, body in [
        (400, {"error": {"type": "actor-run-failed", "message": "transient 1"}}),
        (400, {"error": {"type": "actor-run-failed", "message": "transient 2"}}),
        (200, fixture),
        (400, {"error": {"type": "actor-run-failed", "message": "transient 3"}}),
        (400, {"error": {"type": "actor-run-failed", "message": "transient 4"}}),
    ]:
        httpx_mock.add_response(
            url=re.compile(r"https://api\.apify\.com/v2/acts/.*"),
            status_code=status,
            json=body,
        )
    async with httpx.AsyncClient() as client:
        with pytest.raises(TwitterFetchError, match=r"4/5 handles failed") as exc:
            await fetch(_cfg(["h1", "h2", "h3", "h4", "h5"]), client)
    assert len(httpx_mock.get_requests()) == 5
    assert "circuit breaker" not in str(exc.value)
    assert len(exc.value.kept) == 1
