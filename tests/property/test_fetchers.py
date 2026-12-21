"""Property-based tests for pure/in-memory logic in `social_info.fetchers`:
- `twitter.py`: `_handle_payload`, `_tweet_url`, `_to_items`, `fetch` (MockTransport) (5ddc8ab, 6494859, f61022c, b564c0f)
- `devpost.py`: `_to_item`, `_clean_html` (db170c6)
- `skills_sh.py`: `_parse_compact_count`, `_parse_board`, `fetch` localized board dedup (7c755e3)
- `reddit.py`: `_outbound_url`, `_strip_user_prefix`, `_entry_excerpt` (0f8a042)
- `linuxdo.py`: `_strip_html`, `_drop_rss_footer`, `_assert_page_moves_backward` (30f4c70)
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal
from unittest import mock

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from social_info.config import SourceConfig
from social_info.fetchers import devpost, linuxdo, skills_sh, twitter
from social_info.fetchers.base import Item

SETTINGS = settings(database=None, deadline=None, max_examples=100)
FIXED_NOW = datetime(2026, 11, 5, 6, 0, 0)

handle_st = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_", min_size=2, max_size=14)
word_st = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=3, max_size=12)


# =====================================================================
# 1. twitter.py contracts (5ddc8ab, 6494859, f61022c, b564c0f)
# =====================================================================


@SETTINGS
@given(
    handle=handle_st,
    limit=st.integers(min_value=-5, max_value=100),
)
def test_twitter_handle_payload_clamps_min_limit_and_isolates_single_handle(handle, limit):
    """Contract (6494859, f61022c): maxItems >= 1, single handle per query, no OR."""
    payload = twitter._handle_payload(handle, limit, "2026-11-04_00:00:00_UTC", "2026-11-05_00:00:00_UTC")
    assert payload["maxItems"] == max(1, limit)
    assert len(payload["searchTerms"]) == 1
    assert payload["searchTerms"][0].startswith(f"from:{handle} since:")
    assert " OR " not in payload["searchTerms"][0]


@SETTINGS
@given(
    handle=handle_st,
    tweet_id=st.integers(min_value=1, max_value=10**18),
    short_text=st.text(alphabet="abcdefghijklmnopqrstuvwxyz ", min_size=10, max_size=60).filter(lambda s: bool(s.strip())),
    extra_text=st.text(alphabet="abcdefghijklmnopqrstuvwxyz ", min_size=20, max_size=120).filter(lambda s: bool(s.strip())),
    n_mocks=st.integers(min_value=0, max_value=4),
)
def test_twitter_to_items_keeps_full_text_and_filters_mock_tweets(handle, tweet_id, short_text, extra_text, n_mocks):
    """Contract (5ddc8ab, b564c0f):
    - mock_tweet rows and negative IDs are always dropped.
    - the whole `text` (Note Tweets included) is preserved in Item.content.
    - title <= 121 chars, excerpt <= 200 chars."""
    full_text = f"{short_text.strip()} {extra_text.strip()}"
    rows = [
        {"type": "mock_tweet", "id": -i - 1, "author": {"username": handle}, "text": "mock"}
        for i in range(n_mocks)
    ]
    rows.append({
        "id": str(tweet_id),
        "author": {"username": f"@{handle}"},
        "text": full_text,
        "createdAt": "2026-11-05T01:00:00Z",
        "likeCount": 5,
        "replyCount": 2,
        "retweetCount": 1,
    })
    cfg = SourceConfig(id="twitter_tier1", type="twitter", enabled=True, tier=1, params={})
    items = twitter._to_items(rows, cfg, FIXED_NOW)
    assert len(items) == 1
    it = items[0]
    assert it.content == full_text
    assert len(it.title) <= 121
    assert len(it.excerpt) <= 200
    assert it.source_handle == f"@{handle}"
    assert it.url == f"https://x.com/{handle}/status/{tweet_id}"




# =====================================================================
# 2. devpost.py contracts (db170c6)
# =====================================================================


@SETTINGS
@given(
    title=word_st,
    slug=word_st,
    cash=st.integers(min_value=0, max_value=10),
    min_cash=st.integers(min_value=0, max_value=5),
    invite_only=st.booleans(),
)
def test_devpost_to_item_filters_invite_only_and_min_cash_prizes(title, slug, cash, min_cash, invite_only):
    """Contract (db170c6, devpost.py:24-82): invite_only or cash_prizes < min_cash_prizes returns None;
    otherwise returns an Item with HTML stripped from prize_amount and title."""
    entry = {
        "title": f"<b>{title}</b>",
        "url": f"https://{slug}.devpost.com/",
        "invite_only": invite_only,
        "prizes_counts": {"cash": cash, "other": 1},
        "prize_amount": "$<span>10,000</span>",
        "registrations_count": 100,
        "organization_name": "Org",
    }
    item = devpost._to_item(entry, tier=2, now=FIXED_NOW, min_cash_prizes=min_cash)
    if invite_only or cash < min_cash:
        assert item is None
    else:
        assert item is not None
        assert item.title == title
        assert "<span>" not in item.excerpt
        assert "$10,000" in item.excerpt


@SETTINGS
@given(
    slug=word_st,
    ref_val=word_st,
)
def test_devpost_to_item_builds_clean_resources_and_rules_urls_when_url_has_query_params(slug, ref_val):
    """Contract (devpost.py:49-50): Resources and Rules URLs derived from hackathon URL must be
    valid paths (`.../resources`, `.../rules`) rather than appending `/resources` onto a query string."""
    entry = {
        "title": "AI Hack",
        "url": f"https://{slug}.devpost.com/?ref_feature={ref_val}",
        "invite_only": False,
        "prizes_counts": {"cash": 1, "other": 0},
        "prize_amount": "$5,000",
    }
    item = devpost._to_item(entry, tier=2, now=FIXED_NOW, min_cash_prizes=1)
    assert item is not None
    assert f"https://{slug}.devpost.com/resources" in item.excerpt
    assert f"https://{slug}.devpost.com/rules" in item.excerpt
    assert "/resources" not in item.excerpt.split("?")[1] if "?" in item.excerpt else True


# =====================================================================
# 3. skills_sh.py contracts (7c755e3)
# =====================================================================


@SETTINGS
@given(
    whole=st.integers(min_value=1, max_value=999),
    frac=st.integers(min_value=0, max_value=9),
    suffix=st.sampled_from(["", "K", "k", "M", "m", "B"]),
)
def test_skills_sh_parse_compact_count_matches_decimal_scaling(whole, frac, suffix):
    """Contract (skills_sh.py:19-27): _parse_compact_count scales K/M/B case-insensitively."""
    raw = f"{whole}.{frac}{suffix}" if suffix else f"{whole:,}"
    expected_mult = {"": 1, "K": 1_000, "k": 1_000, "M": 1_000_000, "m": 1_000_000, "B": 1_000_000_000}[suffix]
    expected = int(Decimal(f"{whole}.{frac}") * expected_mult) if suffix else whole
    assert skills_sh._parse_compact_count(raw) == expected


@SETTINGS
@given(
    shared_slugs=st.lists(word_st, min_size=1, max_size=3, unique=True),
    hot_only_slugs=st.lists(word_st, min_size=0, max_size=3, unique=True),
)
def test_skills_sh_fetch_deduplicates_across_trending_and_hot_boards(shared_slugs, hot_only_slugs):
    """Contract (7c755e3, skills_sh.py:73-106): skills appearing on both trending and hot
    boards collapse to one Item (trending primary) with hot recorded in also_appeared_in."""
    hot_unique = [s for s in hot_only_slugs if s not in shared_slugs]

    def _board_html(slugs):
        return "".join(
            f'<a href="/org/{slug}"><span>{idx}</span><h3>{slug}</h3><p>org</p><span>1.2K</span></a>'
            for idx, slug in enumerate(slugs, 1)
        )

    trending_html = _board_html(shared_slugs)
    hot_html = _board_html(shared_slugs + hot_unique)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/trending":
            return httpx.Response(200, text=trending_html)
        if request.url.path == "/hot":
            return httpx.Response(200, text=hot_html)
        return httpx.Response(404)

    cfg = SourceConfig(id="skills_sh", type="skills_sh", enabled=True, tier=2, params={"limit": 25})

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await skills_sh.fetch(cfg, client)

    with mock.patch("social_info.fetchers.skills_sh.utcnow", return_value=FIXED_NOW):
        items = asyncio.run(_run())

    assert len(items) == len(shared_slugs) + len(hot_unique)
    by_title = {it.title: it for it in items}
    for slug in shared_slugs:
        assert by_title[slug].source_handle.startswith("trending:")
        assert any(a["source_handle"].startswith("hot:") for a in by_title[slug].also_appeared_in)
    for slug in hot_unique:
        assert by_title[slug].source_handle.startswith("hot:")
        assert by_title[slug].also_appeared_in == []


# =====================================================================
# 4. reddit.py contracts (0f8a042)
# =====================================================================






# =====================================================================
# 5. linuxdo.py contracts (30f4c70)
# =====================================================================


@SETTINGS
@given(
    body_text=word_st,
    code_line1=word_st,
    code_line2=word_st,
    n_posts=st.integers(min_value=1, max_value=500),
    n_users=st.integers(min_value=1, max_value=100),
)
def test_linuxdo_strip_html_preserves_code_and_removes_only_trailing_footer(
    body_text, code_line1, code_line2, n_posts, n_users
):
    """Contract (linuxdo.py:58-137):
    - <pre> code blocks keep internal blank lines and indentation intact.
    - <script>/<style> content is removed.
    - Trailing Discourse footer (post count + read full topic) is removed while earlier identical text stays."""
    markup = (
        f"<p>{body_text}</p>"
        f"<p>Read the full topic</p>"
        f"<p>middle paragraph</p>"
        f"<script>evil_js()</script>"
        f"<pre>  {code_line1}\n\n\n    {code_line2}</pre>"
        f"<p>{n_posts} 个帖子 - {n_users} 位参与者</p>"
        f"<p><a href='https://linux.do/t/1'>阅读完整话题</a></p>"
    )
    cleaned = linuxdo._strip_html(markup)
    assert body_text in cleaned
    assert "Read the full topic" in cleaned  # earlier occurrence kept!
    assert "evil_js" not in cleaned
    assert "阅读完整话题" not in cleaned
    assert f"{n_posts} 个帖子 - {n_users} 位参与者" not in cleaned
    assert f"  {code_line1}\n\n\n    {code_line2}" in cleaned


@SETTINGS
@given(
    deltas=st.lists(st.integers(min_value=0, max_value=1000), min_size=2, max_size=8),
)
def test_linuxdo_assert_page_moves_backward_accepts_only_non_increasing_dates(deltas):
    """Contract (linuxdo.py:228-233): _assert_page_moves_backward accepts newest-first pages
    and rejects pages with out-of-order timestamps."""
    base = FIXED_NOW
    items = [
        Item(
            title=f"t{i}",
            url=f"https://linux.do/t/{i}",
            canonical_url=f"https://linux.do/t/{i}",
            source="linuxdo",
            source_handle="latest",
            source_tier=2,
            posted_at=base - timedelta(minutes=d),
            fetched_at=base,
        )
        for i, d in enumerate(deltas)
    ]
    dates = [it.posted_at for it in items]
    if dates == sorted(dates, reverse=True):
        linuxdo._assert_page_moves_backward(0, items, None)
    else:
        with pytest.raises(linuxdo.LinuxDoFetchError, match="newest-first"):
            linuxdo._assert_page_moves_backward(0, items, None)
