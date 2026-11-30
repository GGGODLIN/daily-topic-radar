"""social_info.fetchers.linuxdo"""

import asyncio
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from unittest.mock import AsyncMock, patch

import pytest
from hypothesis import given
from hypothesis import strategies as st

from social_info.config import SourceConfig
from social_info.fetchers import linuxdo

NOW = datetime(2026, 10, 1, 9)


def rss(rows):
    items = []
    for key, age in rows:
        stamp = format_datetime((NOW - timedelta(minutes=age)).replace(tzinfo=UTC))
        items.append(
            f"<item><title>topic {key}</title>"
            f"<link>https://example.invalid/topic/{key}</link>"
            f"<pubDate>{stamp}</pubDate><description>body {key}</description></item>"
        )
    return f'<?xml version="1.0"?><rss version="2.0"><channel>{"".join(items)}</channel></rss>'


@given(
    page_size=st.integers(2, 8),
    broken=st.sampled_from(["invalid", "repeat", "unordered", "short", "complete"]),
)
def test_pagination_conserves_only_validated_in_window_items(page_size, broken):
    """src/social_info/fetchers/linuxdo.py:40-47,228-294; 30f4c70 | 分頁失敗時只回傳已驗證且在時間窗中的文章，邊界時間保留，跨頁重複只算一次。"""
    first = [(i, i) for i in range(page_size)]
    second = {
        "invalid": None,
        "repeat": first,
        "unordered": [(page_size, 61), (page_size + 1, 60)],
        "short": [(page_size - 1, page_size - 1), (page_size, 60)]
        if page_size > 2
        else [(page_size, 60)],
        "complete": [(page_size - 1, page_size - 1), (page_size, 60), (page_size + 1, 61)],
    }[broken]
    replies = [rss(first), rss(second) if second is not None else "<html>not a feed</html>"]
    source = SourceConfig("linuxdo", "linuxdo", True, 2, params={"window_hours": 1, "max_pages": 2})
    with (
        patch.object(linuxdo, "_fetch_page_text", side_effect=replies) as page,
        patch.object(linuxdo, "utcnow", return_value=NOW),
        patch.object(linuxdo, "PAGE_SIZE", page_size),
        patch.object(linuxdo.asyncio, "sleep", new_callable=AsyncMock),
    ):
        if broken == "complete":
            actual = asyncio.run(linuxdo.fetch(source))
        else:
            with pytest.raises(linuxdo.LinuxDoFetchError) as error:
                asyncio.run(linuxdo.fetch(source))
            actual = error.value.kept
    assert page.call_count == 2
    expected_keys = list(range(page_size + int(broken in {"short", "complete"})))
    assert [item.title for item in actual] == [f"topic {key}" for key in expected_keys]


@given(
    text=st.text(" abcXYZ中💬\n", min_size=1, max_size=75),
    continuation=st.sampled_from(["pre", "image", "list"]),
)
def test_footer_like_link_inside_post_survives_nonparagraph_continuation(text, continuation):
    """src/social_info/fetchers/linuxdo.py:58-72,75-115; tests/fetchers/test_linuxdo.py:230 | 同樣的閱讀全文連結若出現在首帖中，後接程式碼、圖片或清單時應保留。"""
    link = '<p><a href="https://example.invalid/read">Read the full topic</a></p>'
    following = {
        "pre": f"<pre>  code{text}</pre>",
        "image": '<img src="https://example.invalid/image.png" alt="diagram">',
        "list": f"<ul><li>later{text}</li></ul>",
    }[continuation]
    assert "https://example.invalid/read" not in linuxdo._strip_html(link)
    assert "https://example.invalid/read" in linuxdo._strip_html(link + following)
