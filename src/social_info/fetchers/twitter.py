"""X / Twitter fetcher via Apify ScrapeBadger.

每個 handle 各打一發：這個 actor 只有一條 query，把多個 handle OR 在一起時，
吵的帳號會吃掉其他帳號的 max_results。所有 twitter source 共用全域併發上限，
避免多個 source 同毫秒啟動打爆 Apify concurrent-runs 上限（HTTP 402）。

不打第二種 shape，單一 handle 失敗也不重送；多 handle 裡單一 handle 逾時或
5xx 會保留其他已抓完的推文並以 TwitterFetchError 回報，避免 pipeline 整包
重跑重複計費。maxTotalChargeUsd 是 Apify run 的 query 參數，不是 actor input；
它只限制這次 run 的 actor 計費，不保證平台額外費也被這個數字封頂。
"""
import asyncio
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from weakref import WeakKeyDictionary

import httpx

from social_info._time import utcnow
from social_info.config import SourceConfig
from social_info.fetchers.base import Item
from social_info.fetchers.relay import apify_post_url
from social_info.url_utils import canonical_url

ACTOR_ID = "scrape.badger~twitter-tweets-scraper"
API_URL = f"https://api.apify.com/v2/acts/{ACTOR_ID}/run-sync-get-dataset-items"

# 現行最大 per_handle_limit 50 * $0.00015 = $0.0075，cap 留一點餘裕。
# 這個數字不是平台附加費的上限。
_MAX_TOTAL_CHARGE_USD = 0.01

# 避免 6 個 twitter_* source 同毫秒並發打爆 Apify concurrent-runs 上限（402）。
MAX_CONCURRENT_REQUESTS = 2

# 客戶端逾時不會中止 Apify 上的 run。ScrapeBadger 沒有可用 X session 時，actor 內部重試
# 可拖約 20 分鐘，被放棄的 run 會留在 Apify 佔同時執行名額，累積到上限就連鎖觸發 402。
# run timeout 必須比客戶端早到期，讓 Apify 自己中止 run，並回 400 run-failed（TIMED-OUT）。
RUN_TIMEOUT_SECS = 165
CLIENT_TIMEOUT_SECS = 180.0

CONSECUTIVE_400_TRIP_THRESHOLD = 3
_SEMAPHORES: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = WeakKeyDictionary()
_STOP_STATUS_CODES = frozenset({401, 402, 403})


class _CircuitBreakerOpen(RuntimeError):
    """Internal signal that consecutive HTTP 400s tripped the per-loop breaker."""


class _CircuitBreaker:
    def __init__(self, threshold: int = CONSECUTIVE_400_TRIP_THRESHOLD) -> None:
        self.threshold = threshold
        self.consecutive_400 = 0
        self.tripped = False

    def record_success(self) -> None:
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


def _get_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _SEMAPHORES.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)
        _SEMAPHORES[loop] = sem
    return sem


def _get_breaker() -> _CircuitBreaker:
    loop = asyncio.get_running_loop()
    breaker = _BREAKERS.get(loop)
    if breaker is None:
        breaker = _CircuitBreaker()
        _BREAKERS[loop] = breaker
    return breaker


def _extract_apify_error_detail(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except (ValueError, TypeError):
        return ""
    if not isinstance(body, dict):
        return ""
    err = body.get("error")
    if not isinstance(err, dict):
        return ""
    err_type = str(err.get("type") or "").strip()
    err_msg = str(err.get("message") or "").strip()
    parts = [part for part in (err_type, err_msg) if part]
    if not parts:
        return ""
    joined = " ".join(": ".join(parts).split())
    return joined[:120]


def _format_handle_error(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        detail = _extract_apify_error_detail(exc.response)
        if detail:
            return f"HTTP {exc.response.status_code}: {detail}"
        return f"HTTP {exc.response.status_code}"
    detail = str(exc).strip()
    if detail:
        return f"{type(exc).__name__}: {detail[:120]}"
    return type(exc).__name__


def _is_empty_result_row(tw: object) -> bool:
    """ScrapeBadger 查無推文時回傳單筆 status=empty/reason=no_results，屬合法空集而非 schema 錯誤。"""
    return (
        isinstance(tw, dict)
        and tw.get("status") == "empty"
        and tw.get("reason") == "no_results"
    )


def _format_window(window_hours: int) -> tuple[str, str]:
    now = utcnow()
    since = (now - timedelta(hours=window_hours)).strftime("%Y-%m-%d_%H:%M:%S_UTC")
    until = now.strftime("%Y-%m-%d_%H:%M:%S_UTC")
    return since, until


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


def _handle_payload(
    handle: str, per_handle_limit: int, since: str, until: str
) -> dict:
    # actor 下限是 1。10 維持 10，不要把 Kaito 的 20 筆底數加回來。
    limit = int(per_handle_limit)
    if limit < 1:
        limit = 1
    return {
        "mode": "Advanced Search",
        "query": f"from:{handle} since:{since} until:{until}",
        "query_type": "Latest",
        "max_results": limit,
    }


def _count_mocks(data: list) -> int:
    return sum(
        1 for tw in data
        if isinstance(tw, dict) and tw.get("type") == "mock_tweet"
    )


def _tweet_url(tw: dict) -> str:
    username = str(tw.get("username") or "").strip().lstrip("@")
    tweet_id = str(tw.get("id") or "").strip()
    if not username or not tweet_id or tweet_id.startswith("-"):
        return ""
    return f"https://x.com/{username}/status/{tweet_id}"


def _to_items(data: list, source: SourceConfig, now: datetime) -> list[Item]:
    items: list[Item] = []
    for tw in data:
        # 新 actor 不帶 type=tweet。mock / 缺 id 或 username 仍丟，其餘留下。
        if not isinstance(tw, dict) or tw.get("type") == "mock_tweet":
            continue
        raw_text = tw.get("text")
        if not isinstance(raw_text, str):
            continue
        text = raw_text.strip()
        raw_full_text = tw.get("full_text")
        full_text = (raw_full_text.strip() if isinstance(raw_full_text, str) else "") or text
        tweet_url = _tweet_url(tw)
        if not text or not tweet_url:
            continue
        username = str(tw.get("username") or "").strip().lstrip("@")
        posted_at = _parse_tweet_time(tw.get("created_at")) or now
        author = str(tw.get("user_name") or username).strip()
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
            content=full_text,
            metadata={"content_kind": "post_text"},
            engagement={
                "likes": int(tw.get("favorite_count") or 0),
                "comments": int(tw.get("reply_count") or 0),
                "retweets": int(tw.get("retweet_count") or 0),
            },
        ))
    return items


async def _post(
    http: httpx.AsyncClient, url: str, params: dict | None, payload: dict
) -> list:
    breaker = _get_breaker()
    async with _get_semaphore():
        if breaker.tripped:
            raise _CircuitBreakerOpen("HTTP 400 circuit breaker")
        resp = await http.post(url, params=params, json=payload, timeout=CLIENT_TIMEOUT_SECS)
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

    since, until = _format_window(window_hours)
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
        payload = _handle_payload(handle, per_handle_limit, since, until)
        try:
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
        breaker.record_success()
        non_empty_rows = [row for row in data if not _is_empty_result_row(row)]
        if not non_empty_rows:
            continue
        saw_rows = True
        mock_rows += _count_mocks(non_empty_rows)
        batch = _to_items(non_empty_rows, source, now)
        invalid_rows += len(non_empty_rows) - len(batch)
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
