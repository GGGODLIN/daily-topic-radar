from datetime import UTC, datetime

import httpx
import pytest

from social_info.config import SourceConfig
from social_info.fetchers.chinese_indie_dev import (
    EDITION_PATHS,
    RAW_BASE_URL,
    fetch,
    parse_markdown,
)
from social_info.markdown import render_file

SAMPLE_MD = """## 中国独立开发者项目列表（程序员版）

### 2026 年 12 月 5 号添加

#### blowxian - [Github](https://github.com/blowxian)
* :white_check_mark: [FactPack](https://github.com/Horace-Maxwell/factpack)：自托管的每日新闻简报 Agent，发送前逐条核对数字和引语
* :clock8: [OneBrain Rooms](https://github.com/0xTaoZ/onebrain-rooms)：Mac 原生多编程 Agent 协作工作台
* :x: [DeadTool](https://dead.example.com)：已关闭的旧项目

#### ProxyVendor - [Github](https://github.com/proxy)
* :white_check_mark: [NiceAI](https://niceai.dev/)：AI 大模型 API 中转站，基于 sub2api，一个 Key 调多模型

### 2026年12月1日添加

#### 小码
* :white_check_mark: [Wiretap](https://github.com/aixisstudio/Wiretap)：开源跨平台防火墙与实时网络监控工具

### 2026 年 11 月 20 号添加

#### OldAuthor
* :white_check_mark: [TooOld](https://old.example.com)：超出 7 天窗口的旧项目

## 对独立开发者有帮助的网站：

* :white_check_mark: [NotAnEntry](https://example.com/footer)：页尾静态区不应解析
"""


def _cfg(**params) -> SourceConfig:
    defaults = {"edition": "programmer", "window_days": 7, "limit": 40}
    defaults.update(params)
    return SourceConfig(
        id="indie_dev_programmer",
        type="chinese_indie_dev",
        enabled=True,
        tier=2,
        language="zh-CN",
        params=defaults,
    )


def test_parse_markdown_window_status_and_excludes():
    now = datetime(2026, 12, 5, 4, 0, tzinfo=UTC)
    items = parse_markdown(
        SAMPLE_MD,
        edition="programmer",
        tier=2,
        language="zh-CN",
        now=now,
        window_days=7,
        exclude_keywords=["中转站", "sub2api"],
        limit=40,
    )

    assert [it.title for it in items] == ["FactPack", "OneBrain Rooms", "Wiretap"]
    assert all(it.source == "chinese_indie_dev" for it in items)
    assert all(it.source_handle == "programmer" for it in items)
    assert items[0].author == "blowxian"
    assert items[1].metadata["status"] == "clock8"
    assert items[2].author == "小码"
    assert [it.engagement["rank"] for it in items] == [1, 2, 3]


def test_parse_markdown_respects_limit_and_dedups_urls():
    dup_md = """### 2026 年 12 月 5 号添加

#### alice
* :white_check_mark: [ToolA](https://example.com/tool/)：描述 A
* :white_check_mark: [ToolADup](https://example.com/tool)：描述重复
* :white_check_mark: [ToolB](https://example.com/b)：描述 B
"""
    now = datetime(2026, 12, 5, 4, 0, tzinfo=UTC)
    items = parse_markdown(
        dup_md,
        edition="main",
        tier=2,
        language="zh-CN",
        now=now,
        window_days=7,
        limit=1,
    )
    assert [it.title for it in items] == ["ToolA"]

    items_all = parse_markdown(
        dup_md,
        edition="main",
        tier=2,
        language="zh-CN",
        now=now,
        window_days=7,
        limit=10,
    )
    assert [it.title for it in items_all] == ["ToolA", "ToolB"]


@pytest.mark.asyncio
async def test_fetch_uses_edition_raw_url_and_filters(httpx_mock, monkeypatch):
    monkeypatch.setattr(
        "social_info.fetchers.chinese_indie_dev.utcnow",
        lambda: datetime(2026, 12, 5, 4, 0, tzinfo=UTC),
    )
    expected_url = f"{RAW_BASE_URL}/{EDITION_PATHS['programmer']}"
    httpx_mock.add_response(url=expected_url, text=SAMPLE_MD)

    async with httpx.AsyncClient() as client:
        items = await fetch(_cfg(exclude_keywords=["中转站"]), client)

    assert [it.title for it in items] == ["FactPack", "OneBrain Rooms", "Wiretap"]


@pytest.mark.asyncio
async def test_fetch_rejects_unknown_edition():
    async with httpx.AsyncClient() as client:
        with pytest.raises(ValueError, match="unknown edition"):
            await fetch(_cfg(edition="unknown"), client)


def test_render_file_groups_chinese_indie_dev_separately():
    now = datetime(2026, 12, 5, 4, 0, tzinfo=UTC)
    items = parse_markdown(
        SAMPLE_MD,
        edition="programmer",
        tier=2,
        language="zh-CN",
        now=now,
        window_days=7,
        exclude_keywords=["中转站"],
    )
    md = render_file("2026-12-05", now, items, failures=[])
    assert "## 華人獨立開發者項目 (1c7)" in md
    assert "`chinese_indie_dev:programmer`" in md
    assert "FactPack" in md
