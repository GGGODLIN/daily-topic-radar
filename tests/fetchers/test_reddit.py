import json
import re
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from social_info.config import SourceConfig
from social_info.fetchers import reddit, relay
from social_info.fetchers.reddit import ArcticShiftOverloadError, RedditFallbackError, fetch
from social_info.pipeline import classify_error

APIFY_FIXTURE = Path("tests/fixtures/apify_reddit_posts.json")
APIFY_PATH = "/v2/acts/automation-lab~reddit-scraper/run-sync-get-dataset-items"
RELAY = "http://127.0.0.1:8788"


@pytest.fixture(autouse=True)
def _no_throttle(monkeypatch):
    """Collapse the inter-request gap and backoff so tests do not sleep."""
    monkeypatch.setattr(reddit, "MIN_REQUEST_GAP_SECONDS", 0.0)
    monkeypatch.setattr(reddit, "THROTTLED_RETRY_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(reddit, "_last_request_finished_at", None)
    monkeypatch.setattr(reddit, "_first_request_started_at", None)


@pytest.fixture(autouse=True)
def _no_apify(monkeypatch):
    """預設沒有 Apify 設定，備援不會啟動；要測備援的 test 自己呼叫 _enable_apify。"""
    monkeypatch.delenv("APIFY_RELAY_URL", raising=False)
    monkeypatch.delenv("APIFY_TOKEN_TWITTER", raising=False)


def _enable_apify(monkeypatch):
    monkeypatch.setenv("APIFY_RELAY_URL", RELAY)


def _add_apify(httpx_mock, **kwargs):
    httpx_mock.add_response(url=re.compile(re.escape(RELAY) + r"/v2/acts/.*"), **kwargs)


def _cfg(limit: int = 10, **extra) -> SourceConfig:
    params = {"subreddit": "LocalLLaMA", "time_window": "day", "limit": limit, **extra}
    return SourceConfig(
        id="reddit_localllama",
        type="reddit",
        enabled=True,
        tier=1,
        params=params,
    )


def _add_search(httpx_mock, **kwargs):
    httpx_mock.add_response(
        url=re.compile(r"https://arctic-shift\.photon-reddit\.com/api/posts/search.*"),
        **kwargs,
    )


def _sample_posts() -> list[dict]:
    return [
        {
            "id": "aaa",
            "title": "Qwen3.6 Q6 is finally usable for local coding agents",
            "permalink": "/r/LocalLLaMA/comments/aaa/qwen36_q6_is_finally_usable/",
            "author": "alice_dev",
            "created_utc": 1786366829,  # 2026-08-10 13:00:29 UTC
            "score": 420,
            "num_comments": 88,
            "is_self": True,
            "selftext": "After a week of testing,\n\nQwen3.6 Q6 finally holds up as a local coding agent.",
            "url": "https://www.reddit.com/r/LocalLLaMA/comments/aaa/qwen36_q6_is_finally_usable/",
            "removed_by_category": None,
        },
        {
            "id": "bbb",
            "title": "Nvidia CUDA 13.3 landed",
            "permalink": "/r/LocalLLaMA/comments/bbb/nvidia_cuda_133_landed/",
            "author": "/u/bob_gpu",
            "created_utc": 1786366000,
            "score": 910,
            "num_comments": 150,
            "is_self": False,
            "selftext": "",
            "url": "https://example.com/cuda-13-3-release",
            "removed_by_category": None,
        },
        {
            "id": "ccc",
            "title": "Gallery post with benchmarks",
            "permalink": "/r/LocalLLaMA/comments/ccc/gallery_post/",
            "author": "carol",
            "created_utc": 1786365000,
            "score": 120,
            "num_comments": 12,
            "is_self": False,
            "selftext": "Benchmarks in the gallery.",
            "url": "https://www.reddit.com/gallery/ccc",
            "removed_by_category": None,
        },
        {
            "id": "ddd",
            "title": "Removed by mod",
            "permalink": "/r/LocalLLaMA/comments/ddd/removed/",
            "author": "spammer",
            "created_utc": 1786364000,
            "score": 9999,
            "num_comments": 500,
            "is_self": True,
            "selftext": "spam",
            "removed_by_category": "moderator",
        },
        {
            "id": "eee",
            "title": "Body removed",
            "permalink": "/r/LocalLLaMA/comments/eee/body_removed/",
            "author": "user2",
            "created_utc": 1786363000,
            "score": 5000,
            "num_comments": 200,
            "is_self": True,
            "selftext": "[removed]",
            "removed_by_category": None,
        },
        {
            "id": "fff",
            "title": "   ",
            "permalink": "/r/LocalLLaMA/comments/fff/blank/",
            "author": "user3",
            "created_utc": 1786362000,
            "score": 100,
            "num_comments": 5,
        },
    ]


@pytest.mark.asyncio
async def test_fetch_reddit_parses_arctic_shift_ranks_and_filters_removed(httpx_mock):
    _add_search(httpx_mock, json={"data": _sample_posts()}, is_reusable=True)

    async with httpx.AsyncClient() as client:
        items = await fetch(_cfg(), client)

    # 6 raw posts: 3 filtered (removed_by_category, [removed], blank title) -> 3 usable
    assert len(items) == 3
    # Ranked by score descending
    assert [it.title for it in items] == [
        "Nvidia CUDA 13.3 landed",
        "Qwen3.6 Q6 is finally usable for local coding agents",
        "Gallery post with benchmarks",
    ]

    ext_post, self_post, gallery_post = items
    assert ext_post.engagement == {"score": 910, "comments": 150}
    assert ext_post.author == "bob_gpu"
    assert ext_post.excerpt == "src [https://example.com/cuda-13-3-release](https://example.com/cuda-13-3-release)"

    assert self_post.source == "reddit"
    assert self_post.source_handle == "r/LocalLLaMA"
    assert self_post.source_tier == 1
    # 只用貼文 ID 組網址：Apify 備援回的 slug 截斷位置不同，帶 slug 會讓跨天去重失效。
    assert self_post.url == "https://www.reddit.com/r/LocalLLaMA/comments/aaa/"
    assert self_post.author == "alice_dev"
    assert self_post.language == "en"
    assert self_post.posted_at == datetime(2026, 8, 10, 13, 0, 29)
    assert self_post.excerpt == "After a week of testing, Qwen3.6 Q6 finally holds up as a local coding agent."
    assert self_post.engagement == {"score": 420, "comments": 88}
    assert self_post.metadata["id"] == "aaa"

    # Gallery URL points inside reddit -> falls back to selftext
    assert "reddit.com/gallery" not in gallery_post.excerpt
    assert gallery_post.excerpt == "Benchmarks in the gallery."


@pytest.mark.asyncio
async def test_limit_caps_returned_items(httpx_mock):
    _add_search(httpx_mock, json={"data": _sample_posts()}, is_reusable=True)

    async with httpx.AsyncClient() as client:
        items = await fetch(_cfg(limit=1), client)

    assert len(items) == 1
    assert items[0].title == "Nvidia CUDA 13.3 landed"


@pytest.mark.asyncio
async def test_paginates_backwards_with_before_and_dedups(httpx_mock, monkeypatch):
    monkeypatch.setattr(reddit, "PAGE_LIMIT", 2)
    now_ts = int(datetime(2026, 11, 24, 4, 0, 0).timestamp())
    monkeypatch.setattr(reddit, "utcnow", lambda: datetime(2026, 11, 24, 4, 0, 0))

    page1 = [
        {"id": "p1", "title": "Recent low score", "permalink": "/r/LocalLLaMA/comments/p1/a/", "created_utc": now_ts - 600, "score": 5, "num_comments": 1},
        {"id": "p2", "title": "Older mid score", "permalink": "/r/LocalLLaMA/comments/p2/b/", "created_utc": now_ts - 3600, "score": 20, "num_comments": 4},
    ]
    page2 = [
        {"id": "p2", "title": "Older mid score", "permalink": "/r/LocalLLaMA/comments/p2/b/", "created_utc": now_ts - 3600, "score": 20, "num_comments": 4},
        {"id": "p3", "title": "Earlier high score", "permalink": "/r/LocalLLaMA/comments/p3/c/", "created_utc": now_ts - 18000, "score": 800, "num_comments": 90},
    ]
    page3 = [
        {"id": "p4", "title": "Oldest post", "permalink": "/r/LocalLLaMA/comments/p4/d/", "created_utc": now_ts - 36000, "score": 50, "num_comments": 3},
    ]
    _add_search(httpx_mock, json={"data": page1})
    _add_search(httpx_mock, json={"data": page2})
    _add_search(httpx_mock, json={"data": page3})

    async with httpx.AsyncClient() as client:
        items = await fetch(_cfg(limit=2, max_pages=5), client)

    reqs = httpx_mock.get_requests()
    assert len(reqs) == 3
    assert "before" not in reqs[0].url.params
    assert reqs[1].url.params["before"] == str(now_ts - 3601)
    assert reqs[2].url.params["before"] == str(now_ts - 18001)
    assert [it.title for it in items] == ["Earlier high score", "Oldest post"]


@pytest.mark.asyncio
async def test_retries_after_429_then_succeeds(httpx_mock):
    _add_search(httpx_mock, status_code=429, text="")
    _add_search(httpx_mock, json={"data": _sample_posts()})

    async with httpx.AsyncClient() as client:
        items = await fetch(_cfg(), client)

    assert len(items) == 3
    assert len(httpx_mock.get_requests()) == 2


@pytest.mark.asyncio
async def test_persistent_429_raises_so_pipeline_records_a_failure(httpx_mock):
    _add_search(httpx_mock, status_code=429, text="", is_reusable=True)

    async with httpx.AsyncClient() as client:
        with pytest.raises(httpx.HTTPStatusError) as exc:
            await fetch(_cfg(), client)

    assert exc.value.response.status_code == 429


@pytest.mark.asyncio
async def test_non_json_error_page_yields_no_items(httpx_mock):
    _add_search(httpx_mock, text="<html><body>bad gateway</body></html>", is_reusable=True)

    async with httpx.AsyncClient() as client:
        items = await fetch(_cfg(), client)

    assert items == []


@pytest.mark.asyncio
async def test_retries_422_at_same_limit_and_continues_to_next_page(
    httpx_mock, monkeypatch
):
    now_ts = int(datetime(2026, 11, 27, 4, 0, 0).timestamp())
    monkeypatch.setattr(reddit, "utcnow", lambda: datetime(2026, 11, 27, 4, 0, 0))

    page1 = [
        {
            "id": f"p1_{i}",
            "title": f"Page 1 post {i}",
            "permalink": f"/r/LocalLLaMA/comments/p1_{i}/a/",
            "created_utc": now_ts - 600 - i * 60,
            "score": 10 + i,
            "num_comments": 1,
        }
        for i in range(100)
    ]
    page2 = [
        {
            "id": "p2_top",
            "title": "Earlier top post",
            "permalink": "/r/LocalLLaMA/comments/p2_top/b/",
            "created_utc": now_ts - 20000,
            "score": 999,
            "num_comments": 42,
        }
    ]
    _add_search(
        httpx_mock,
        status_code=422,
        text='{"data":null,"error":"Timeout. Maybe slow down a bit"}',
    )
    _add_search(httpx_mock, json={"data": page1})
    _add_search(httpx_mock, json={"data": page2})

    async with httpx.AsyncClient() as client:
        items = await fetch(_cfg(limit=2, max_pages=5), client)

    reqs = httpx_mock.get_requests()
    assert [r.url.params["limit"] for r in reqs] == ["100", "100", "100"]
    assert "before" not in reqs[1].url.params
    assert "before" in reqs[2].url.params
    assert items[0].title == "Earlier top post"


@pytest.mark.asyncio
async def test_persistent_422_raises_transient_overload_error_with_body_preview(httpx_mock):
    _add_search(
        httpx_mock,
        status_code=422,
        text='{"data":null,"error":"Timeout. Maybe slow down a bit"}',
        is_reusable=True,
    )

    async with httpx.AsyncClient() as client:
        with pytest.raises(ArcticShiftOverloadError) as exc:
            await fetch(_cfg(), client)

    reqs = httpx_mock.get_requests()
    assert [r.url.params["limit"] for r in reqs] == ["100", "100", "100"]
    assert "HTTP 422" in str(exc.value)
    assert "Timeout. Maybe slow down a bit" in str(exc.value)
    assert classify_error(exc.value) == "transient"



@pytest.mark.asyncio
async def test_422_on_later_page_keeps_items_from_earlier_pages(httpx_mock, monkeypatch):
    # 2026-12-13 reddit_localllama failed on a `before=` page and the whole
    # source rendered empty although page 1 had already arrived.
    now_ts = int(datetime(2026, 12, 13, 4, 0, 0).timestamp())
    monkeypatch.setattr(reddit, "utcnow", lambda: datetime(2026, 12, 13, 4, 0, 0))
    page1 = [
        {
            "id": f"p1_{i}",
            "title": f"Page 1 post {i}",
            "permalink": f"/r/LocalLLaMA/comments/p1_{i}/a/",
            "created_utc": now_ts - 600 - i * 60,
            "score": i,
            "num_comments": 1,
        }
        for i in range(100)
    ]
    _add_search(httpx_mock, json={"data": page1})
    _add_search(
        httpx_mock,
        status_code=422,
        text='{"data":null,"error":"Timeout. Maybe slow down a bit"}',
        is_reusable=True,
    )

    async with httpx.AsyncClient() as client:
        with pytest.raises(ArcticShiftOverloadError) as exc:
            await fetch(_cfg(limit=2), client)

    assert [item.title for item in exc.value.kept] == ["Page 1 post 99", "Page 1 post 98"]
    assert "before" in httpx_mock.get_requests()[-1].url.params


@pytest.mark.asyncio
async def test_empty_arctic_shift_falls_back_to_apify(httpx_mock, monkeypatch):
    _enable_apify(monkeypatch)
    _add_search(httpx_mock, json={"data": []})
    _add_apify(httpx_mock, json=json.loads(APIFY_FIXTURE.read_text()))

    async with httpx.AsyncClient() as client:
        items = await fetch(_cfg(limit=10), client)

    arctic, apify = httpx_mock.get_requests()
    assert "arctic-shift" in str(arctic.url)
    assert apify.url.path == APIFY_PATH
    assert "token" not in apify.url.params
    assert float(apify.url.params["maxTotalChargeUsd"]) <= 0.05
    assert 0 < int(apify.url.params["timeout"]) < apify.extensions["timeout"]["read"]
    payload = json.loads(apify.content)
    assert payload == {
        "urls": ["https://www.reddit.com/r/LocalLLaMA/"],
        "sort": "top",
        "timeFilter": "day",
        "maxPostsPerSource": 10,
        "includeComments": False,
    }

    # comment 列與 [removed] 貼文丟掉，其餘照分數排序
    assert [it.metadata["id"] for it in items] == ["1yp6p2z", "1ypebvq", "1ypiq8v"]
    link_post, self_post, image_post = items
    assert link_post.url == "https://www.reddit.com/r/LocalLLaMA/comments/1yp6p2z/"
    assert link_post.engagement == {"score": 3107, "comments": 571}
    assert link_post.author == "citrusalex"
    assert link_post.posted_at == datetime(2026, 12, 20, 5, 0, 52)
    assert link_post.excerpt == (
        "src [https://x.com/coldniko/status/2134318279757865235]"
        "(https://x.com/coldniko/status/2134318279757865235)"
    )
    assert self_post.excerpt == (
        "Following this post from Niko, Strata's developer, I wanted to share my experience."
    )
    assert image_post.excerpt == ""
    assert all(it.source == "reddit" and it.source_handle == "r/LocalLLaMA" for it in items)


@pytest.mark.asyncio
async def test_arctic_shift_error_falls_back_to_apify(httpx_mock, monkeypatch):
    _enable_apify(monkeypatch)
    _add_search(httpx_mock, status_code=429, text="", is_reusable=True)
    _add_apify(httpx_mock, json=json.loads(APIFY_FIXTURE.read_text()))

    async with httpx.AsyncClient() as client:
        items = await fetch(_cfg(limit=2), client)

    assert [it.metadata["id"] for it in items] == ["1yp6p2z", "1ypebvq"]
    assert json.loads(httpx_mock.get_requests()[-1].content)["maxPostsPerSource"] == 2


@pytest.mark.asyncio
async def test_both_paths_failing_reports_both_and_is_not_retried(httpx_mock, monkeypatch):
    """兩條都失敗時不交給 pipeline 重試：重試會再跑一次付費的 Apify run。"""
    _enable_apify(monkeypatch)
    _add_search(httpx_mock, status_code=429, text="", is_reusable=True)
    _add_apify(httpx_mock, status_code=502, json={"error": "bad gateway"})

    async with httpx.AsyncClient() as client:
        with pytest.raises(RedditFallbackError) as exc:
            await fetch(_cfg(), client)

    message = str(exc.value)
    assert "Arctic Shift" in message and "429" in message
    assert "Apify" in message and "502" in message
    assert classify_error(exc.value) == "persistent_error"


_CONCURRENCY_402 = {
    "error": {
        "type": "concurrent-runs-limit-exceeded",
        "message": "By launching this job you will exceed your limit of 5 concurrent Actor runs.",
    }
}


@pytest.mark.asyncio
async def test_apify_concurrency_402_waits_and_retries(httpx_mock, monkeypatch):
    """2026-12-22 r/singularity：同時執行數滿了、run 沒有啟動，等一下重送即可。"""
    _enable_apify(monkeypatch)
    _add_search(httpx_mock, json={"data": []})
    _add_apify(httpx_mock, status_code=402, json=_CONCURRENCY_402)
    _add_apify(httpx_mock, json=json.loads(APIFY_FIXTURE.read_text()))

    async with httpx.AsyncClient() as client:
        items = await fetch(_cfg(limit=2), client)

    assert [it.metadata["id"] for it in items] == ["1yp6p2z", "1ypebvq"]
    assert len(httpx_mock.get_requests()) == 3


@pytest.mark.asyncio
async def test_persistent_concurrency_402_names_the_apify_error_type(httpx_mock, monkeypatch):
    """錯誤訊息要寫出 Apify 回的原因，避免把併發上限誤判成額度用盡。"""
    _enable_apify(monkeypatch)
    _add_search(httpx_mock, json={"data": []})
    _add_apify(httpx_mock, status_code=402, json=_CONCURRENCY_402, is_reusable=True)

    async with httpx.AsyncClient() as client:
        with pytest.raises(RedditFallbackError, match="concurrent-runs-limit-exceeded"):
            await fetch(_cfg(), client)

    assert len(httpx_mock.get_requests()) == 1 + 1 + len(relay.CONCURRENCY_RETRY_DELAYS_SECS)


@pytest.mark.asyncio
async def test_empty_arctic_shift_and_empty_apify_returns_empty(httpx_mock, monkeypatch):
    _enable_apify(monkeypatch)
    _add_search(httpx_mock, json={"data": []})
    _add_apify(httpx_mock, json=[])

    async with httpx.AsyncClient() as client:
        items = await fetch(_cfg(), client)

    assert items == []
    assert len(httpx_mock.get_requests()) == 2


@pytest.mark.asyncio
async def test_partial_overload_keeps_arctic_items_without_apify(httpx_mock, monkeypatch):
    """前面頁已抓到貼文就走原本的部分失敗路徑，不花錢叫 Apify。"""
    _enable_apify(monkeypatch)
    now_ts = int(datetime(2026, 12, 13, 4, 0, 0).timestamp())
    monkeypatch.setattr(reddit, "utcnow", lambda: datetime(2026, 12, 13, 4, 0, 0))
    page1 = [
        {
            "id": f"p1_{i}",
            "title": f"Page 1 post {i}",
            "permalink": f"/r/LocalLLaMA/comments/p1_{i}/a/",
            "created_utc": now_ts - 600 - i * 60,
            "score": i,
            "num_comments": 1,
        }
        for i in range(100)
    ]
    _add_search(httpx_mock, json={"data": page1})
    _add_search(httpx_mock, status_code=422, text="{}", is_reusable=True)

    async with httpx.AsyncClient() as client:
        with pytest.raises(ArcticShiftOverloadError) as exc:
            await fetch(_cfg(limit=2), client)

    assert len(exc.value.kept) == 2
    assert all("arctic-shift" in str(r.url) for r in httpx_mock.get_requests())


@pytest.mark.asyncio
async def test_no_apify_config_keeps_empty_result(httpx_mock):
    _add_search(httpx_mock, json={"data": []})

    async with httpx.AsyncClient() as client:
        items = await fetch(_cfg(), client)

    assert items == []
    assert len(httpx_mock.get_requests()) == 1
