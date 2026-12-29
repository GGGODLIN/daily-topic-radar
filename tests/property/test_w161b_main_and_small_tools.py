"""__main__.py 的 --smoke、markdown.py 的 1c7 分組、rba-verify-finalize.py 的來源不在跳過、memory-origin-backtest.py 的題號與力度參數。"""
import asyncio
import contextlib
import io
import sys
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hypothesis import given, settings
from hypothesis import strategies as st

from social_info import __main__ as cli
from social_info import pipeline
from social_info.config import Config, SourceConfig
from social_info.fetchers.base import FetchResult, Item

LOCAL = Path(__file__).resolve().parents[2] / "scripts/local-analysis"
NOW = datetime(2026, 12, 10, 4, 0, tzinfo=UTC)


def _item(source, number, language="en", tier=1, likes=0):
    url = f"https://example.test/{source}/{number}"
    return Item(title=f"標題 {source} {number}", url=url, canonical_url=url, source=source, source_handle="main", source_tier=tier,
                posted_at=NOW, fetched_at=NOW, author="", excerpt="", language=language, engagement={"likes": likes})


OUTCOME = st.sampled_from(["empty", "empty", "data", "failed"])


@settings(max_examples=25, deadline=None)
@given(st.lists(OUTCOME, min_size=1, max_size=4), st.dictionaries(st.integers(0, 3), OUTCOME, min_size=1, max_size=3), st.integers(0, 2))
def test_every_source_whose_latest_run_was_empty_stays_listed(first, second, days):
    """known_issues.py:9-11 | 🫥 列出「最近一次成功但 0 筆」的來源，免得整批來源靜默失效；之後只重跑部分來源、日期換了也一樣。"""
    second = {n: outcome for n, outcome in second.items() if n < len(first)} or {0: "data"}
    sources = [SourceConfig(id=f"src{n}", type="rss", enabled=True, tier=1, language="en", params={}) for n in range(len(first))]
    latest = {**dict(enumerate(first)), **second}

    def run(tmp, outcomes, day, *extra):
        stamp = datetime(2026, 12, day, 2, 0)  # noqa: DTZ001 - 專案的時間一律是不帶時區的 UTC

        async def fetch(source, _http):
            outcome = outcomes[int(source.id[3:])]
            items = [_item(source.id, day)] if outcome == "data" else []
            return FetchResult(source_id=source.id, ok=outcome != "failed", items=items, error="x" if outcome == "failed" else "", started_at=stamp, ended_at=stamp)

        argv = ["social_info", "--db", f"{tmp}/state.db", "--reports", f"{tmp}/reports", "--pool", f"{tmp}/pool.db",
                "--radar-config", str(LOCAL.parents[1] / "topic-radar.yml"), "--date", f"2026-12-{day}", *extra]
        with (patch.object(sys, "argv", argv), patch.object(cli, "load_config", lambda _path: Config(defaults={}, sources=sources)),
              patch.object(pipeline, "_run_one_fetcher", fetch), contextlib.redirect_stdout(io.StringIO()), contextlib.chdir(tmp)):
            assert asyncio.run(cli._main()) == 0

    with TemporaryDirectory() as tmp:
        run(tmp, dict(enumerate(first)), 10)
        run(tmp, second, 10 + days, "--source", ",".join(f"src{n}" for n in second))
        text = (Path(tmp) / "KNOWN_ISSUES.md").read_text(encoding="utf-8")
    listed = {line.split("**")[1] for line in text.splitlines() if line.startswith("- **") and "— 0 筆；" in line}
    assert listed == {f"src{n}" for n, outcome in latest.items() if outcome == "empty"}
