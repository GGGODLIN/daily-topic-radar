"""Fetcher for 1c7/chinese-independent-developer curated editions (main / programmer / game)."""
from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta, timezone

import httpx

from social_info._time import utcnow
from social_info.config import SourceConfig
from social_info.fetchers.base import Item
from social_info.url_utils import canonical_url

RAW_BASE_URL = "https://raw.githubusercontent.com/1c7/chinese-independent-developer/master"
EDITION_PATHS: dict[str, str] = {
    "main": "README.md",
    "programmer": ".github/pages/README-Programmer-Edition.md",
    "game": ".github/pages/README-Game.md",
}
USER_AGENT = "social-info/0.1 (daily AI raw aggregator; personal use)"
SHANGHAI_TZ = timezone(timedelta(hours=8))

# Matches both "### 2026 年 12 月 5 号添加" and older "### 2024年4月24日添加".
_DATE_HEADER_RE = re.compile(
    r"^###\s+(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*[号日]添加"
)
_AUTHOR_HEADER_RE = re.compile(r"^####\s+(.+?)\s*$")
_ITEM_LINE_RE = re.compile(
    r"^\*\s*:([a-z0-9_]+):\s*\[([^\]]+)\]\((https?://[^)\s]+)\)\s*[：:]\s*(.+?)\s*$"
)
_SECTION_BOUNDARY_RE = re.compile(r"^##\s+")
_SKIP_STATUSES = frozenset({"x"})


def _parse_author_name(raw_header: str) -> str:
    head = raw_header.split(" - [", 1)[0].strip()
    return " ".join(head.split())


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def parse_markdown(
    text: str,
    *,
    edition: str,
    tier: int,
    language: str,
    now: datetime,
    window_days: int = 7,
    exclude_keywords: list[str] | None = None,
    limit: int = 50,
    excerpt_max_chars: int = 300,
) -> list[Item]:
    now_utc = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    today_cn = now_utc.astimezone(SHANGHAI_TZ).date()
    cutoff = today_cn - timedelta(days=max(window_days, 0))
    upper_bound = today_cn + timedelta(days=1)

    norm_excludes = [
        kw.strip().lower()
        for kw in (exclude_keywords or [])
        if isinstance(kw, str) and kw.strip()
    ]

    items: list[Item] = []
    seen_canonical: set[str] = set()
    current_date: date | None = None
    current_author = ""

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        if _SECTION_BOUNDARY_RE.match(line):
            current_date = None
            current_author = ""
            continue

        dm = _DATE_HEADER_RE.match(line)
        if dm:
            current_date = _safe_date(int(dm.group(1)), int(dm.group(2)), int(dm.group(3)))
            current_author = ""
            continue

        if current_date is None or current_date < cutoff or current_date > upper_bound:
            continue

        am = _AUTHOR_HEADER_RE.match(line)
        if am:
            current_author = _parse_author_name(am.group(1))
            continue

        im = _ITEM_LINE_RE.match(line)
        if not im:
            continue

        status_icon = im.group(1).lower()
        if status_icon in _SKIP_STATUSES:
            continue

        title = " ".join(im.group(2).split())
        url = im.group(3).strip()
        desc = " ".join(im.group(4).split())
        if not title or not url:
            continue

        if norm_excludes:
            haystack = f"{title} {desc} {url}".lower()
            if any(kw in haystack for kw in norm_excludes):
                continue

        canon = canonical_url(url)
        if canon in seen_canonical:
            continue
        seen_canonical.add(canon)

        posted_at = datetime(
            current_date.year,
            current_date.month,
            current_date.day,
            0,
            0,
            tzinfo=SHANGHAI_TZ,
        ).astimezone(UTC)

        items.append(
            Item(
                title=title,
                url=url,
                canonical_url=canon,
                source="chinese_indie_dev",
                source_handle=edition,
                source_tier=tier,
                posted_at=posted_at,
                fetched_at=now_utc,
                author=current_author,
                excerpt=desc[:excerpt_max_chars],
                language=language,
                engagement={"rank": len(items) + 1},
                metadata={
                    "content_kind": "summary",
                    "edition": edition,
                    "status": status_icon,
                },
            )
        )
        if len(items) >= limit:
            break

    return items


async def fetch(source: SourceConfig, http: httpx.AsyncClient) -> list[Item]:
    edition = str(source.params.get("edition") or "main").strip().lower()
    custom_url = source.params.get("url")
    if isinstance(custom_url, str) and custom_url.strip():
        url = custom_url.strip()
    else:
        rel_path = EDITION_PATHS.get(edition)
        if not rel_path:
            raise ValueError(
                f"chinese_indie_dev: unknown edition {edition!r}; "
                f"expected one of {sorted(EDITION_PATHS)}"
            )
        url = f"{RAW_BASE_URL}/{rel_path}"

    window_days = int(source.params.get("window_days", 7))
    limit = int(source.params.get("limit", 50))
    excerpt_max_chars = int(source.params.get("excerpt_max_chars", 300))
    raw_excludes = source.params.get("exclude_keywords")
    exclude_keywords = raw_excludes if isinstance(raw_excludes, list) else []

    resp = await http.get(
        url,
        headers={"User-Agent": USER_AGENT},
        timeout=30.0,
    )
    resp.raise_for_status()

    return parse_markdown(
        resp.text,
        edition=edition,
        tier=source.tier,
        language=source.language,
        now=utcnow(),
        window_days=window_days,
        exclude_keywords=exclude_keywords,
        limit=limit,
        excerpt_max_chars=excerpt_max_chars,
    )
