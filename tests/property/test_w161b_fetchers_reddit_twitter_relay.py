"""reddit.py／twitter.py／relay.py：付費備援觸發條件、部分失敗保留、熔斷與同時執行名額。"""
import asyncio
import time
from unittest.mock import patch

import httpx
from hypothesis import given, settings
from hypothesis import strategies as st

from social_info.config import SourceConfig
from social_info.fetchers import reddit, twitter

SETTINGS = settings(max_examples=50, deadline=None)
ENV = {"APIFY_RELAY_URL": "http://127.0.0.1:9", "APIFY_TOKEN_TWITTER": ""}


class FakeHttp:
    """依序回放結果；元素是 httpx.Response 工廠、例外，或 (狀態碼, JSON)。"""

    def __init__(self, on_get=None, on_post=None):
        self.on_get, self.on_post = on_get, on_post
        self.gets, self.posts = [], []

    @staticmethod
    def _answer(method, url, outcome):
        if isinstance(outcome, Exception):
            raise outcome
        status, body = outcome
        return httpx.Response(status, json=body, request=httpx.Request(method, url))

    async def get(self, url, params=None, headers=None, timeout=None):
        self.gets.append(dict(params or {}))
        return self._answer("GET", url, self.on_get(len(self.gets) - 1, dict(params or {})))

    async def post(self, url, params=None, json=None, timeout=None):
        self.posts.append(json)
        await asyncio.sleep(0)
        return self._answer("POST", url, self.on_post(len(self.posts) - 1, json))


def _source(kind, **params):
    return SourceConfig(id=f"{kind}_x", type=kind, enabled=True, tier=1, language="en", params=params)


def _run_reddit(http, **params):
    reddit._request_lock = asyncio.Lock()
    reddit._first_request_started_at = None
    reddit._last_request_finished_at = None
    with (patch.dict("os.environ", ENV), patch.object(reddit, "MIN_REQUEST_GAP_SECONDS", 0.0),
          patch.object(reddit, "THROTTLED_RETRY_DELAY_SECONDS", 0.0)):
        try:
            return asyncio.run(reddit.fetch(_source("reddit", subreddit="LocalLLaMA", **params), http)), None
        except Exception as exc:  # noqa: BLE001 - 例外本身是受測輸出
            return None, exc


def _page(now, page):
    return {"data": [{"id": f"p{page}x{n}", "title": f"t{page}-{n}", "score": 10, "num_comments": 1,
                      "created_utc": now - 60 - page * 3600 - n, "is_self": True, "selftext": "b"}
                     for n in range(reddit.PAGE_LIMIT)]}


LATER_FAILURES = st.sampled_from([429, 500, 502, 503, 422, "timeout", "read"])


def _failure(kind):
    if kind == "timeout":
        return httpx.ReadTimeout("slow")
    if kind == "read":
        return httpx.ReadError("reset")
    return kind, {"error": "upstream"}


@SETTINGS
@given(st.integers(1, 4), LATER_FAILURES)
def test_failure_after_a_page_arrived_keeps_posts_and_never_pays(good_pages, kind):
    """reddit.py:20-21、known_issues.py:24-27 | 只有 0 則或第一頁前就失敗才付費；後面頁失敗要保留前面頁、不叫 Apify。"""
    now = int(time.time())
    http = FakeHttp(lambda i, _p: (200, _page(now, i)) if i < good_pages else _failure(kind), lambda *_a: (200, []))
    items, error = _run_reddit(http)
    kept = items if items is not None else getattr(error, "kept", [])
    assert not http.posts, "已有一頁成功時不該再付一次 Apify"
    assert kept, "前面頁已抓到的貼文被丟掉"


def _run_twitter(outcomes):
    handles = [f"h{n}" for n in range(len(outcomes))]

    def answer(_index, payload):
        handle = payload["query"].split()[0].removeprefix("from:")
        kind = outcomes[handles.index(handle)]
        if kind == "timeout":
            return httpx.ReadTimeout("slow")
        if kind in ("400", "500"):
            return int(kind), {"error": {"type": "run-failed", "message": "x"}}
        rows = [] if kind == "empty" else [{"tweet_id": "1", "screen_name": handle, "text": "hi", "user_info": {}}]
        return 200, rows

    http = FakeHttp(on_post=answer)
    with patch.dict("os.environ", ENV):
        try:
            return handles, http, asyncio.run(twitter.fetch(_source("twitter", handles=handles), http)), None
        except twitter.TwitterFetchError as exc:
            return handles, http, exc.kept, exc


@settings(max_examples=250, deadline=None)
@given(st.lists(st.sampled_from(["400", "500", "timeout", "ok"]), min_size=3, max_size=7))
def test_breaker_trips_only_on_consecutive_http_400(outcomes):
    """twitter.py:49、57-71；known_issues.py:37-38 | 「連續」3 次 HTTP 400 才熔斷；其餘情況每個 handle 都要問到。"""
    handles, http, kept, error = _run_twitter(outcomes)
    streak, reached = 0, []
    for handle, kind in zip(handles, outcomes, strict=True):
        reached.append(handle)
        streak = streak + 1 if kind == "400" else 0
        if streak == twitter.CONSECUTIVE_400_TRIP_THRESHOLD:
            break
    asked = [p["query"].split()[0].removeprefix("from:") for p in http.posts]
    assert list(dict.fromkeys(asked)) == reached
    ok = [h for h, kind in zip(handles, outcomes, strict=True) if kind == "ok" and h in reached]
    assert [i.source_handle for i in kept] == [f"@{h}" for h in ok]
    failed = any(outcomes[handles.index(h)] in ("400", "500", "timeout") for h in reached)
    assert (error is not None) == failed
