"""Test known_issues.render markdown output structure."""
from datetime import datetime, timedelta, timezone

from social_info.known_issues import render

TAIPEI = timezone(timedelta(hours=8))
NOW = datetime(2026, 5, 8, 9, 0, tzinfo=TAIPEI)


def _issue(source: str, klass: str, fails: int = 1, last_ok: str | None = None) -> dict:
    return {
        "source": source,
        "last_error": f"mock error for {source}",
        "last_error_class": klass,
        "last_attempts": 4,
        "last_failed_at": "2026-05-08T01:00:00+00:00",
        "last_ok_at": last_ok,
        "consecutive_fail_runs": fails,
    }


def test_empty() -> None:
    out = render([], NOW)
    assert "✅ 所有 source 上次 fetch 都成功" in out


def test_user_action_section() -> None:
    out = render([_issue("reddit_localllama", "user_action_required")], NOW)
    assert "🚨 User action required" in out
    assert "reddit_localllama" in out
    assert "arctic-shift" in out


def test_persistent_section() -> None:
    out = render([_issue("threads_keyword", "persistent_error")], NOW)
    assert "🛠 Persistent error" in out
    assert "threads_keyword" in out


def test_stable_promotion_at_7_fails() -> None:
    out = render([_issue("threads_keyword", "persistent_error", fails=7)], NOW)
    assert "🪦 Stable failures" in out
    # not in persistent section
    assert "🛠 Persistent error — fetcher 需要更新 (1)" not in out


def test_transient_section() -> None:
    out = render([_issue("twitter_tier1", "transient")], NOW)
    assert "⏳ Transient" in out


def test_multi_classes() -> None:
    issues = [
        _issue("reddit_localllama", "user_action_required"),
        _issue("threads_keyword", "persistent_error", fails=7),
        _issue("twitter_tier1", "transient"),
    ]
    out = render(issues, NOW)
    assert "🚨 User action required (1)" in out
    assert "🪦 Stable failures" in out
    assert "⏳ Transient" in out


def test_multiline_error_collapsed_onto_bullet_line() -> None:
    item = _issue("venturebeat_ai", "transient", fails=8)
    item["last_error"] = "HTTPStatusError: 429\nFor more information check: https://developer.mozilla.org"
    out = render([item], NOW)
    matched = [line for line in out.splitlines() if "developer.mozilla.org" in line]
    assert len(matched) == 1
    assert matched[0].startswith("- **venturebeat_ai**")


def test_reddit_and_twitter_hints_match_active_fetchers() -> None:
    out = render(
        [
            _issue("reddit_claudeai", "user_action_required"),
            _issue("twitter_radar", "persistent_error"),
            _issue("twitter_matt", "persistent_error"),
        ],
        NOW,
    )
    assert "arctic-shift" in out
    assert "top.rss" not in out
    assert "old.reddit.com" not in out
    assert "OAuth API" not in out
    assert out.count("ScrapeBadger") == 2


def test_twitter_poteto_uses_twitter_hint() -> None:
    out = render([_issue("twitter_poteto", "persistent_error")], NOW)
    assert "twitter_poteto" in out
    assert "ScrapeBadger" in out




def test_recently_empty_source_gets_own_section_and_suppresses_all_ok() -> None:
    out = render([], NOW, empty=[{"source": "reddit_localllama", "last_data_at": "2026-05-07T20:00:00"}])
    assert "## 🫥 Empty — HTTP 成功但解析 0 筆 (1)" in out
    assert "✅ 所有 source 上次 fetch 都成功" not in out
    [line] = [ln for ln in out.splitlines() if ln.startswith("- **reddit_localllama**")]
    assert "最後有資料：2026-05-08 04:00 CST" in line
    assert "7 天內還有資料" in line
    assert "arctic-shift" in out


def test_long_empty_and_never_had_data_sources_are_marked_and_sorted_after_recent() -> None:
    out = render(
        [],
        NOW,
        empty=[
            {"source": "twitter_matt", "last_data_at": "2026-04-01T20:00:00"},
            {"source": "brand_new_feed", "last_data_at": None},
            {"source": "reddit_openai", "last_data_at": "2026-05-07T20:00:00"},
        ],
    )
    bullets = [ln for ln in out.splitlines() if ln.startswith("- **")]
    assert [b.split("**")[1] for b in bullets] == ["reddit_openai", "twitter_matt", "brand_new_feed"]
    assert "超過 7 天" in bullets[1]
    assert "（無紀錄）" in bullets[2] and "超過 7 天" in bullets[2]


def test_empty_section_follows_failure_sections() -> None:
    out = render(
        [_issue("twitter_tier1", "persistent_error")],
        NOW,
        empty=[{"source": "reddit_claudeai", "last_data_at": "2026-05-07T20:00:00"}],
    )
    assert out.index("🛠 Persistent error") < out.index("🫥 Empty")


def test_no_empty_sources_keeps_all_ok_line() -> None:
    assert "✅ 所有 source 上次 fetch 都成功" in render([], NOW, empty=[])
