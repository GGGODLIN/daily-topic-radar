"""The rolling known-issues page must track the latest run even across report dates."""

import asyncio
import sys
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from hypothesis import given, settings
from hypothesis import strategies as st

from social_info import __main__ as cli
from social_info.config import Config, SourceConfig
from social_info.db import Database
from social_info.fetchers.base import FetchResult, Item


def diagnostics(root, day):
    sources = [SourceConfig(name, "rss", True, 1) for name in ("untouched", "active")]
    url = "https://example.test/story"
    item = Item("Story", url, url, "rss", "active", 1, day, day)
    result = FetchResult("active", items=[item], started_at=day, ended_at=day)
    argv = [
        "social_info",
        "--source",
        "active",
        "--date",
        day.date().isoformat(),
        "--db",
        str(root / "state.db"),
    ]
    with (
        patch.object(sys, "argv", argv),
        patch.object(cli, "load_config", return_value=Config({}, sources)),
        patch.object(cli, "ObservationPool", return_value=None),
        patch.object(cli, "run_pipeline", AsyncMock(return_value=([item], [result], []))),
        patch.object(cli, "write_report"),
        patch.object(cli.known_issues, "write") as publish,
        redirect_stdout(StringIO()),
    ):
        assert asyncio.run(cli._main()) == 0
    issues, _, now, empty = publish.call_args.args
    return cli.known_issues.render(issues, now, empty)


@settings(max_examples=6, deadline=None)
@given(st.integers(1, 6))
def test_partial_run_next_day_cannot_clear_untouched_empty_source(days):
    """known_issues.py:9-11. Latest run for this enabled source is still a zero-item success."""
    with TemporaryDirectory() as folder:
        root = Path(folder)
        day = datetime(2026, 12, 1, 4)
        with closing(Database(root / "state.db")) as db:
            db.init_schema()
            db.log_fetch_run("untouched", day, day, "ok", 0, "")
        assert "untouched" in diagnostics(root, day)
        assert "untouched" in diagnostics(root, day + timedelta(days=days))


@settings(max_examples=6, deadline=None)
@given(st.integers(1, 6))
def test_backfill_cannot_reopen_empty_warning_for_recovered_source(days):
    """__main__.py:242-247. A past digest day does not override the current issue state."""
    with TemporaryDirectory() as folder:
        root = Path(folder)
        day = datetime(2026, 12, 1, 4)
        later = day + timedelta(days=days)
        with closing(Database(root / "state.db")) as db:
            db.init_schema()
            db.log_fetch_run("untouched", day, day, "ok", 0, "")
            db.log_fetch_run("untouched", later, later, "ok", 1, "")
        assert "untouched" not in diagnostics(root, day)
