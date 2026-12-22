import asyncio
import os
from collections.abc import Callable
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary

import httpx

# Apify 帳號同時最多 5 個 run（402 原文：limit of 5 concurrent Actor runs）。X 與 Reddit 備援
# 共用這個名額；2026-12-22 兩邊各自限流、合計送出 7 個 run，r/singularity 被 402 擋掉。
# 只用 2 個是留餘裕給同帳號的手動查詢（x-search.sh 也走同一個 relay）。
MAX_CONCURRENT_APIFY_RUNS = 2
# 撞到同時執行上限時 Apify 不會啟動 run（原文 By launching this job you will exceed…），等其他 run 結束再送。
CONCURRENCY_RETRY_DELAYS_SECS: tuple[float, ...] = (15.0, 30.0)
_CONCURRENCY_LIMIT_TYPE = "concurrent-runs-limit-exceeded"

_RUN_SLOTS: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = WeakKeyDictionary()


def is_valid_relay_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme != "http":
        return False
    if parts.username is not None or parts.password is not None:
        return False
    if parts.hostname != "127.0.0.1":
        return False
    if parts.path != "":
        return False
    if parts.query or parts.fragment:
        return False
    try:
        port = parts.port
    except ValueError:
        return False
    return port is not None and 0 < port <= 65535


def apify_post_url(endpoint: str, token_env_key: str) -> tuple[str, dict | None]:
    relay = os.environ.get("APIFY_RELAY_URL", "")
    if relay:
        if not is_valid_relay_url(relay):
            raise RuntimeError("invalid APIFY_RELAY_URL")
        return f"{relay}{urlsplit(endpoint).path}", None
    token = os.environ.get(token_env_key)
    if not token:
        raise RuntimeError(f"{token_env_key} env var not set")
    return endpoint, {"token": token}


def _run_slots() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    slots = _RUN_SLOTS.get(loop)
    if slots is None:
        slots = asyncio.Semaphore(MAX_CONCURRENT_APIFY_RUNS)
        _RUN_SLOTS[loop] = slots
    return slots


def apify_error_detail(resp: httpx.Response) -> str:
    """Return Apify's `error.type: error.message`, trimmed for one-line logs."""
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


def _is_concurrency_limit(resp: httpx.Response) -> bool:
    return resp.status_code == 402 and apify_error_detail(resp).startswith(_CONCURRENCY_LIMIT_TYPE)


async def post_apify_run(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: dict | None,
    payload: dict,
    timeout: float,
    before_post: Callable[[], None] | None = None,
) -> httpx.Response:
    """Start one synchronous Apify run inside the account-wide run slots.

    `before_post` runs after a slot is acquired, so a caller can abort a request
    that queued behind others. Other HTTP errors are returned unretried.
    """
    delays = iter(CONCURRENCY_RETRY_DELAYS_SECS)
    while True:
        async with _run_slots():
            if before_post is not None:
                before_post()
            resp = await http.post(url, params=params, json=payload, timeout=timeout)
        if not _is_concurrency_limit(resp):
            return resp
        delay = next(delays, None)
        if delay is None:
            return resp
        await asyncio.sleep(delay)
