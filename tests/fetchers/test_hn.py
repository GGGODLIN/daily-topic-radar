import json
import re
import time
from pathlib import Path

import httpx
import pytest

from social_info.config import SourceConfig
from social_info.fetchers.hn import _matches_any_keyword, fetch


@pytest.mark.asyncio
async def test_fetch_hn_parses_response(httpx_mock):
    fixture = json.loads(Path("tests/fixtures/hn_response.json").read_text())
    httpx_mock.add_response(
        url=re.compile(r"https://hn\.algolia\.com/api/v1/search\?.*"),
        json=fixture,
        is_reusable=True,
    )
    httpx_mock.add_response(
        url=re.compile(r"https://hacker-news\.firebaseio\.com/v0/item/.*"),
        json={"id": 0, "type": "story", "time": 1747000000},
        is_reusable=True,
    )

    cfg = SourceConfig(
        id="hn",
        type="hn_algolia",
        enabled=True,
        tier=1,
        params={"keywords": [], "limit": 30},
    )

    async with httpx.AsyncClient() as client:
        items = await fetch(cfg, client)

    assert len(items) > 0
    item = items[0]
    assert item.source == "hn"
    assert item.source_handle == "front_page"
    assert item.source_tier == 1
    assert item.url
    assert item.title
    assert "score" in item.engagement


@pytest.mark.asyncio
async def test_fetch_hn_filters_by_keyword(httpx_mock):
    fixture = {
        "hits": [
            {
                "objectID": "1",
                "title": "AI breakthrough in agents",
                "url": "https://example.com/a",
                "author": "u1",
                "points": 100,
                "num_comments": 10,
                "created_at": "2026-04-26T08:00:00.000Z",
            },
            {
                "objectID": "2",
                "title": "Cooking pasta the Italian way",
                "url": "https://example.com/b",
                "author": "u2",
                "points": 50,
                "num_comments": 5,
                "created_at": "2026-04-26T08:30:00.000Z",
            },
        ]
    }
    httpx_mock.add_response(
        url=re.compile(r"https://hn\.algolia\.com/api/v1/search\?.*"),
        json=fixture,
        is_reusable=True,
    )
    httpx_mock.add_response(
        url=re.compile(r"https://hacker-news\.firebaseio\.com/v0/item/.*"),
        json={"id": 0, "type": "story", "time": 1747000000},
        is_reusable=True,
    )

    cfg = SourceConfig(
        id="hn",
        type="hn_algolia",
        enabled=True,
        tier=1,
        params={"keywords": ["AI"], "limit": 30},
    )

    async with httpx.AsyncClient() as client:
        items = await fetch(cfg, client)

    assert len(items) == 1
    assert "AI" in items[0].title


def _hit(n: int, title: str, points: int) -> dict:
    return {
        "objectID": str(n),
        "title": title,
        "url": f"https://example.com/{n}",
        "author": "u",
        "points": points,
        "num_comments": 0,
        "created_at": "2026-12-24T08:00:00.000Z",
    }


def _hn_source(keywords: list[str], limit: int) -> SourceConfig:
    return SourceConfig(
        id="hn", type="hn_algolia", enabled=True, tier=1,
        params={"keywords": keywords, "limit": limit},
    )


async def test_fetch_hn_filters_before_applying_limit(httpx_mock):
    """limit 是「留下幾則」；先截斷再過濾會把排在後面的相關文章全部漏掉。"""
    hits = [_hit(n, "Cooking pasta", 900 - n) for n in range(40)]
    hits += [_hit(100 + n, f"New LLM release {n}", 300 - n) for n in range(5)]
    httpx_mock.add_response(
        url=re.compile(r"https://hn\.algolia\.com/api/v1/search\?.*"), json={"hits": hits},
    )
    httpx_mock.add_response(
        url=re.compile(r"https://hacker-news\.firebaseio\.com/v0/item/.*"),
        json={"id": 0, "type": "story"}, is_reusable=True,
    )
    async with httpx.AsyncClient() as client:
        items = await fetch(_hn_source(["LLM"], 3), client)
    assert [i.metadata["id"] for i in items] == ["100", "101", "102"]
    # 沒被留下的文章不去抓留言。
    assert len(httpx_mock.get_requests()) == 1 + 3


async def test_fetch_hn_window_start_is_30_hours_ago_in_any_timezone(httpx_mock, monkeypatch):
    httpx_mock.add_response(
        url=re.compile(r"https://hn\.algolia\.com/api/v1/search\?.*"), json={"hits": []},
    )
    monkeypatch.setenv("TZ", "Asia/Taipei")
    time.tzset()
    try:
        async with httpx.AsyncClient() as client:
            await fetch(_hn_source([], 30), client)
    finally:
        monkeypatch.undo()
        time.tzset()
    params = httpx_mock.get_requests()[0].url.params
    since = int(params["numericFilters"].removeprefix("created_at_i>"))
    assert abs((time.time() - since) - 30 * 3600) < 60


@pytest.mark.parametrize("title", [
    "AI breakthrough", "OpenAI bans composing", "Show HN: my ai tool", "AIs that argue", "xAI raises money",
    "ChatGPT is down", "vLLM 1.0", "Agentic coding", "Coding agents compared", "Claude's new trick",
])
def test_keyword_matches_real_mentions(title):
    assert _matches_any_keyword(title, ["AI", "LLM", "GPT", "agent", "Claude"])


@pytest.mark.parametrize("title", [
    "When Failing Was Fun", "Starlink in Ukraine", "A full 0-click AirDrop chain", "He Waited Nine Years",
    "RAID is not a backup", "Rust email client", "Reagent grade water", "Precursor chemicals",
])
def test_keyword_ignores_letters_inside_other_words(title):
    assert not _matches_any_keyword(title, ["AI", "agent", "Cursor"])
