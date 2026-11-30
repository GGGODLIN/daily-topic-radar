import asyncio
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from html import escape
from unittest.mock import patch

import pytest
from hypothesis import given
from hypothesis import strategies as st

from social_info.config import SourceConfig
from social_info.fetchers import linuxdo

NOW = datetime(2026, 1, 15)
WORDS = st.text(alphabet="abc甲乙丙", min_size=3, max_size=20)


def feed(entries):
    rendered = []
    for number, minutes in entries:
        posted = (NOW - timedelta(minutes=minutes)).replace(tzinfo=UTC)
        url = f"https://linux.do/t/topic/{number}"
        rendered.append(f"<item><title>Topic {number}</title><link>{url}</link>"
                        f"<pubDate>{format_datetime(posted)}</pubDate></item>")
    return '<rss version="2.0"><channel><title>Test</title>' + "".join(rendered) + "</channel></rss>"


@given(st.integers(1, 24), st.integers(1, 10_000), st.booleans())
def test_pagination_keeps_distinct_checked_entries_and_reports_incomplete_window(hours, base, broken):
    """30f4c70d / src/social_info/fetchers/linuxdo.py:43 | 跨頁去重，保留邊界內有效項，失敗頁不納入已驗證清單。"""
    cutoff = hours * 60
    first = [(base, 1), (base + 1, 2), (base + 2, cutoff // 2)]
    last = [(base + 2, cutoff // 2), (base + 3, cutoff), (base + 4, cutoff + 1)]
    ticks = [feed(first), "<html>Unavailable</html>" if broken else feed(last)]
    source = SourceConfig("linuxdo", "linuxdo", True, 2, "zh-CN", {"window_hours": hours, "max_pages": 2})
    with patch.multiple(linuxdo, PAGE_SIZE=3, REQUEST_GAP_SECONDS=0), \
            patch.object(linuxdo, "_fetch_page_text", side_effect=ticks) as request, \
            patch.object(linuxdo, "utcnow", return_value=NOW):
        if broken:
            with pytest.raises(linuxdo.LinuxDoFetchError, match="not an RSS feed") as caught:
                asyncio.run(linuxdo.fetch(source))
            items = caught.value.kept
        else:
            items = asyncio.run(linuxdo.fetch(source))
        assert [call.args for call in request.call_args_list] == [(0,), (1,)]
    count = 3 if broken else 4
    assert [item.url for item in items] == [f"https://linux.do/t/topic/{base + index}" for index in range(count)]
    assert all(item.posted_at >= NOW - timedelta(hours=hours) for item in items)


@given(WORDS, st.integers(1, 10_000), st.integers(1, 10), st.booleans())
def test_only_trailing_discourse_footer_is_removed(word, number, indent, read_link):
    """src/social_info/fetchers/linuxdo.py:58 | 附加頁尾不改正文，較早的同文與程式碼原樣保留。"""
    footer_text = f"{number} 个帖子 - {number + 1} 位参与者"
    code = f"{word}\n\n{' ' * indent}{word}\n"
    content = f"<p>{footer_text}</p><pre>{escape(code)}</pre><p>尾段 {word}</p>"
    footer = f"<p>{footer_text}</p>"
    if read_link:
        footer += '<p><a href="https://linux.do">Read the full topic</a></p>'
    original = linuxdo._strip_html(content)
    assert footer_text in original
    assert f"```\n{code}```" in original
    assert linuxdo._strip_html(content + footer) == original


@given(WORDS, WORDS, st.integers(1, 6))
def test_rendered_post_ignores_html_comments(word, note, copies):
    """src/social_info/fetchers/linuxdo.py:75 | HTML 隱藏註解不應在可見正文中出現。"""
    content = f"<p>{word}</p><p>尾段 {word}</p>"
    interleaved = f"<p>{word}</p>" + f"<!-- internal-{note} -->" * copies + f"<p>尾段 {word}</p>"
    assert linuxdo._strip_html(interleaved) == linuxdo._strip_html(content)
