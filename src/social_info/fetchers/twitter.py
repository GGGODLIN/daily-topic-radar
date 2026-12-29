"""X / Twitter fetcher via Apify danek Twitter Scraper.

每個 handle 各打一發：把多個 handle OR 成一條 query 時，吵的帳號會吃掉其他帳號
的筆數上限；逐 handle 也讓單一 handle 失敗只影響自己。所有 twitter source 與 Reddit
備援共用 relay.py 的 Apify run 名額，避免同時啟動打爆帳號的 concurrent-runs 上限（HTTP 402）。

不打第二種 shape，單一 handle 失敗也不重送。兩個例外：撞到同時執行上限時 run 沒有啟動，
由 relay.py 等待後重送；回 0 則時同一查詢再問一次，因為 actor 偶爾漏抓卻照樣回成功
（2026-12-24 實測 49 個 handle 有 2 個），空結果只收啟動費 $0.0001。多 handle 裡單一 handle 逾時或
5xx 會保留其他已抓完的推文並以 TwitterFetchError 回報，避免 pipeline 整包
重跑重複計費。maxTotalChargeUsd 是 Apify run 的 query 參數，不是 actor input；
它只限制這次 run 的 actor 計費，不保證平台額外費也被這個數字封頂。
"""
import asyncio
import html
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from weakref import WeakKeyDictionary

import httpx

from social_info._time import utcnow
from social_info.config import SourceConfig
from social_info.fetchers.base import Item
from social_info.fetchers.relay import apify_error_detail, apify_post_url, post_apify_run
from social_info.url_utils import canonical_url

ACTOR_ID = "danek~twitter-scraper"
API_URL = f"https://api.apify.com/v2/acts/{ACTOR_ID}/run-sync-get-dataset-items"

# actor 文件：Apify 免費方案每次 run 固定最多 20 則；實測填更小的 max_posts 也照回 20 則。
FREE_PLAN_MAX_RESULTS = 20

# 20 則 * $0.0003 + 啟動費 $0.0001 = $0.0061，cap 留一點餘裕。
# 這個數字不是平台附加費的上限。
_MAX_TOTAL_CHARGE_USD = 0.01

# 客戶端逾時不會中止 Apify 上的 run。actor 內部重試可能拖很久（前一家 ScrapeBadger 實測約
# 20 分鐘），被放棄的 run 會留在 Apify 佔同時執行名額，累積到上限就連鎖觸發 402。
# run timeout 必須比客戶端早到期，讓 Apify 自己中止 run，並回 400 run-failed（TIMED-OUT）。
RUN_TIMEOUT_SECS = 165
CLIENT_TIMEOUT_SECS = 180.0

CONSECUTIVE_400_TRIP_THRESHOLD = 3
_STOP_STATUS_CODES = frozenset({401, 402, 403})


class _CircuitBreakerOpen(RuntimeError):
    """Internal signal that consecutive HTTP 400s tripped the per-loop breaker."""


class _CircuitBreaker:
    def __init__(self, threshold: int = CONSECUTIVE_400_TRIP_THRESHOLD) -> None:
        self.threshold = threshold
        self.consecutive_400 = 0
        self.tripped = False

    def reset_streak(self) -> None:
        self.consecutive_400 = 0

    def record_http_400(self) -> bool:
        self.consecutive_400 += 1
        if self.consecutive_400 >= self.threshold:
            self.tripped = True
        return self.tripped


_BREAKERS: WeakKeyDictionary[asyncio.AbstractEventLoop, _CircuitBreaker] = WeakKeyDictionary()


class TwitterFetchError(RuntimeError):
    """Raised when one or more handles fail; carries items already fetched."""

    def __init__(self, message: str, *, kept: list[Item] | None = None) -> None:
        super().__init__(message)
        self.kept = list(kept or [])


def _get_breaker() -> _CircuitBreaker:
    loop = asyncio.get_running_loop()
    breaker = _BREAKERS.get(loop)
    if breaker is None:
        breaker = _CircuitBreaker()
        _BREAKERS[loop] = breaker
    return breaker


def _format_handle_error(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        detail = apify_error_detail(exc.response)
        if detail:
            return f"HTTP {exc.response.status_code}: {detail}"
        return f"HTTP {exc.response.status_code}"
    detail = str(exc).strip()
    if detail:
        return f"{type(exc).__name__}: {detail[:120]}"
    return type(exc).__name__


def _since_date(window_hours: int) -> str:
    """X 搜尋的 since 只用到日期（UTC）；起點當天較早的推文會多回，跨天重複的由 DB 去重。"""
    return (utcnow() - timedelta(hours=window_hours)).strftime("%Y-%m-%d")


def _parse_tweet_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    dt: datetime | None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        dt = None
    if dt is None:
        try:
            dt = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(UTC).replace(tzinfo=None)


def _handle_payload(handle: str, per_handle_limit: int, since: str) -> dict:
    return {
        "query": f"from:{handle} since:{since}",
        "search_type": "Latest",
        "max_posts": min(max(1, int(per_handle_limit)), FREE_PLAN_MAX_RESULTS),
    }


def _count_mocks(data: list) -> int:
    return sum(
        1 for tw in data
        if isinstance(tw, dict) and tw.get("type") == "mock_tweet"
    )


def _username(tw: dict) -> str:
    return str(tw.get("screen_name") or "").strip().lstrip("@")


def _tweet_url(tw: dict) -> str:
    username = _username(tw)
    tweet_id = str(tw.get("tweet_id") or "").strip()
    if not username or not tweet_id or tweet_id.startswith("-"):
        return ""
    return f"https://x.com/{username}/status/{tweet_id}"


def _to_items(data: list, source: SourceConfig, now: datetime) -> list[Item]:
    items: list[Item] = []
    for tw in data:
        # mock / 缺 tweet_id 或 screen_name 的列丟掉，其餘留下。
        if not isinstance(tw, dict) or tw.get("type") == "mock_tweet":
            continue
        raw_text = tw.get("text")
        if not isinstance(raw_text, str):
            continue
        # 長推文（Note Tweet）的 text 就是全文；轉推的 text 約 140 字後截斷，actor 沒給原文欄。
        # actor 會留下 HTML 跳脫字元（&gt; &amp;），這裡還原。
        text = html.unescape(raw_text).strip()
        tweet_url = _tweet_url(tw)
        if not text or not tweet_url:
            continue
        username = _username(tw)
        posted_at = _parse_tweet_time(tw.get("created_at")) or now
        user_info = tw.get("user_info")
        name = user_info.get("name") if isinstance(user_info, dict) else None
        author = str(name or username).strip()
        items.append(Item(
            title=text[:120] + ("…" if len(text) > 120 else ""),
            url=tweet_url,
            canonical_url=canonical_url(tweet_url),
            source="x",
            source_handle=f"@{username}" if username else "",
            source_tier=source.tier,
            posted_at=posted_at,
            fetched_at=now,
            author=author,
            excerpt=text[:200],
            language="en",
            content=text,
            metadata={"content_kind": "post_text"},
            engagement={
                "likes": int(tw.get("favorites") or 0),
                "comments": int(tw.get("replies") or 0),
                "retweets": int(tw.get("retweets") or 0),
            },
        ))
    return items


async def _post(
    http: httpx.AsyncClient, url: str, params: dict | None, payload: dict
) -> list:
    breaker = _get_breaker()

    def _abort_if_tripped() -> None:
        if breaker.tripped:
            raise _CircuitBreakerOpen("HTTP 400 circuit breaker")

    try:
        resp = await post_apify_run(
            http, url, params=params, payload=payload, timeout=CLIENT_TIMEOUT_SECS,
            before_post=_abort_if_tripped,
        )
    except httpx.HTTPError:
        breaker.reset_streak()
        raise
    if resp.status_code != 400:
        breaker.reset_streak()
    resp.raise_for_status()
    rows = resp.json()
    if not isinstance(rows, list):
        raise ValueError("X response is not a list")
    return rows


async def fetch(source: SourceConfig, http: httpx.AsyncClient) -> list[Item]:
    url, params = apify_post_url(API_URL, "APIFY_TOKEN_TWITTER")
    # relay 模式 params 是 None（token 不進 URL）；cap 仍要帶上。
    query = dict(params or {})
    query["maxTotalChargeUsd"] = _MAX_TOTAL_CHARGE_USD
    query["timeout"] = RUN_TIMEOUT_SECS

    handles = source.params.get("handles", [])
    per_handle_limit = source.params.get("per_handle_limit", 10)
    window_hours = source.params.get("time_window_hours", 36)

    since = _since_date(window_hours)
    now = utcnow()
    breaker = _get_breaker()

    items: list[Item] = []
    seen: set[str] = set()
    invalid_rows = 0
    mock_rows = 0
    saw_rows = False
    failed_handles: list[str] = []
    stopped_reason: str | None = None

    for handle in handles:
        if breaker.tripped:
            stopped_reason = "HTTP 400 circuit breaker"
            break
        payload = _handle_payload(handle, per_handle_limit, since)
        try:
            data = await _post(http, url, query, payload)
            if not data:
                data = await _post(http, url, query, payload)
        except _CircuitBreakerOpen:
            stopped_reason = "HTTP 400 circuit breaker"
            break
        except httpx.HTTPStatusError as exc:
            failed_handles.append(f"@{handle} ({_format_handle_error(exc)})")
            if exc.response.status_code in _STOP_STATUS_CODES:
                if not items and len(handles) == 1:
                    raise
                stopped_reason = f"HTTP {exc.response.status_code}"
                break
            if exc.response.status_code == 400 and breaker.record_http_400():
                stopped_reason = "HTTP 400 circuit breaker"
                break
            continue
        except (httpx.HTTPError, ValueError) as exc:
            failed_handles.append(f"@{handle} ({_format_handle_error(exc)})")
            continue
        if not data:
            continue
        saw_rows = True
        mock_rows += _count_mocks(data)
        batch = _to_items(data, source, now)
        invalid_rows += len(data) - len(batch)
        for item in batch:
            # 只避免同一個 source 輸出兩筆相同 URL。前一發已經計費，這裡退不了。
            key = item.canonical_url or item.url
            if key in seen:
                continue
            seen.add(key)
            items.append(item)

    if failed_handles or stopped_reason:
        suffix = f" (stopped on {stopped_reason})" if stopped_reason else ""
        detail = f": {', '.join(failed_handles)}" if failed_handles else ""
        raise TwitterFetchError(
            f"{len(failed_handles)}/{len(handles)} handles failed{suffix}{detail}",
            kept=items,
        )

    if items:
        return items
    if saw_rows:
        raise RuntimeError(
            f"actor returned {invalid_rows} records but 0 usable tweets "
            f"({mock_rows} mock_tweet) — no usable row for {len(handles)} handles "
            f"over {window_hours}h; not retrying another query shape"
        )
    return []
