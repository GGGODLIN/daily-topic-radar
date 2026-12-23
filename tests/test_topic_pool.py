import json
from datetime import datetime
from pathlib import Path

import pytest

from social_info.config import Config, SourceConfig
from social_info.db import Database
from social_info.fetchers.base import FetchResult, Item
from social_info.observation_pool import ObservationPool
from social_info.pipeline import hydrate_item_content, run_pipeline
from social_info.topic_radar import (
    RadarHistory,
    analyze,
    base_name,
    load_radar_config,
)


def _item(url="https://x.com/a/status/1", **kw):
    base = dict(
        title="HyperFrames ships",
        url=url,
        canonical_url=url,
        source="x",
        source_handle="@ada",
        source_tier=1,
        posted_at=datetime(2026, 10, 13, 1, 0),
        fetched_at=datetime(2026, 10, 13, 0, 0),
        author="ada",
        excerpt="short",
        content="x" * 240,
        engagement={"likes": 120},
    )
    base.update(kw)
    return Item(**base)


def _source(sid="twitter_tier1", kind="twitter"):
    return SourceConfig(id=sid, type=kind, enabled=True, tier=1)


def test_long_content_stays_out_of_state_row():
    item = _item()
    row = item.to_db_row("id", "hash")
    assert "content" not in row
    assert len(item.content) > 200
    assert len(row["excerpt"]) < 200


def test_second_observation_and_idempotent_insert(tmp_path):
    pool = ObservationPool(tmp_path / "pool.db")
    result = FetchResult(
        source_id="twitter_tier1",
        items=[_item()],
        ok=True,
        started_at=datetime(2026, 10, 13, 0, 0),
        ended_at=datetime(2026, 10, 13, 0, 0),
    )
    pool.record_result(_source(), result)
    pool.record_result(_source(), result)
    later = _item(fetched_at=datetime(2026, 10, 14, 0, 0), engagement={"likes": 180})
    pool.record_result(_source(), FetchResult(
        source_id="twitter_tier1", items=[later], ok=True,
        started_at=later.fetched_at, ended_at=later.fetched_at,
    ))
    count = pool.conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
    assert count == 2
    history = pool.history_before(later.canonical_url, later.fetched_at.isoformat())
    assert json.loads(history[0]["engagement_json"])["likes"] == 120
    pool.close()


def test_failed_linuxdo_is_partial_without_error_text(tmp_path):
    pool = ObservationPool(tmp_path / "pool.db")
    result = FetchResult(
        source_id="linuxdo", items=[_item(source="linuxdo")], ok=False,
        error="token=secret", started_at=datetime(2026, 10, 13, 0, 0),
        ended_at=datetime(2026, 10, 13, 0, 0),
    )
    pool.record_result(_source("linuxdo", "linuxdo"), result)
    run = pool.conn.execute("SELECT status, partial FROM source_runs").fetchone()
    assert run["status"] == "failed" and run["partial"] == 1
    blob = Path(tmp_path / "pool.db").read_bytes()
    assert b"token=secret" not in blob
    pool.close()


@pytest.mark.parametrize("source_type, stored", [("twitter", 1), ("reddit", 1), ("rss", 0)])
def test_one_failed_handle_keeps_the_items_already_fetched(tmp_path, source_type, stored):
    when = datetime(2026, 10, 13, 0, 0)
    with ObservationPool(tmp_path / "pool.db") as pool:
        pool.record_result(_source("tier1", source_type), FetchResult(
            source_id="tier1", items=[_item()], ok=False, error="1 handle: 502", started_at=when, ended_at=when,
        ))
        run = pool.conn.execute("SELECT status, partial FROM source_runs").fetchone()
        rows = pool.observations_between("2026-10-13", "2026-10-14")
    assert (run["status"], run["partial"]) == ("failed", stored)
    assert [row["content"] for row in rows] == ["x" * 240] * stored


def test_full_text_survives_a_later_link_only_observation(tmp_path):
    first = _item(metadata={"content_kind": "post_text"})
    lead = _item(fetched_at=datetime(2026, 10, 13, 1, 0), content="", excerpt="", source="new_term_radar")
    shown = _item(content="")
    with ObservationPool(tmp_path / "pool.db") as pool:
        for source, item in ((_source(), first), (_source("radar", "new_term_radar"), lead)):
            pool.record_result(source, FetchResult(
                source_id=source.id, items=[item], ok=True, started_at=item.fetched_at, ended_at=item.fetched_at,
            ))
        hydrate_item_content([shown], pool, "2026-10-13")
    assert shown.content == "x" * 240


def test_one_fetch_reaches_pool_and_state(tmp_path, monkeypatch):
    calls = {"n": 0}

    async def fake(source, http):
        calls["n"] += 1
        return [_item()]

    monkeypatch.setitem(
        __import__("social_info.pipeline", fromlist=["FETCHER_REGISTRY"]).FETCHER_REGISTRY,
        "twitter", fake,
    )
    db = Database(tmp_path / "state.db")
    db.init_schema()
    pool = ObservationPool(tmp_path / "pool.db")
    config = Config(defaults={}, sources=[_source()])
    import asyncio
    asyncio.run(run_pipeline(config, db, pool=pool))
    assert calls["n"] == 1
    assert pool.conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 1
    cols = {row["name"] for row in db.conn.execute("PRAGMA table_info(items)")}
    assert "content" not in cols
    pool.close()
    db.close()


def test_baseline_then_new_name_survives_rerun(tmp_path):
    pool = ObservationPool(tmp_path / "pool.db")
    history = RadarHistory(tmp_path / "topic-radar.json")
    cfg = load_radar_config(Path("topic-radar.yml"))
    old = _item(content="HyperFrames arrived", engagement={"likes": 10})
    pool.record_result(_source(), FetchResult(
        source_id="twitter_tier1", items=[old], ok=True,
        started_at=old.fetched_at, ended_at=old.fetched_at,
    ))
    first = analyze(pool, cfg, history, "2026-10-13")
    assert first["baseline_only"] is True
    assert first["leads"] == []
    new = _item(
        url="https://x.com/b/status/2", canonical_url="https://x.com/b/status/2",
        author="bea", source_handle="@bea",
        fetched_at=datetime(2026, 10, 14, 0, 0),
        posted_at=datetime(2026, 10, 14, 1, 0),
        content="Qwen3.8 Flash is the one", engagement={"likes": 150},
    )
    pool.record_result(_source("twitter_tier2"), FetchResult(
        source_id="twitter_tier2", items=[new], ok=True,
        started_at=new.fetched_at, ended_at=new.fetched_at,
    ))
    second = analyze(pool, cfg, RadarHistory(history.path), "2026-10-14")
    assert any("qwen3.8 flash" in [lead["term"], *lead.get("aliases", [])] for lead in second["leads"])
    third = analyze(pool, cfg, RadarHistory(history.path), "2026-10-14")
    assert any("qwen3.8 flash" in [lead["term"], *lead.get("aliases", [])] for lead in third["leads"])
    pool.close()


def test_hf_suffixes_share_one_base_name():
    assert base_name("org/Qwen-Image-2.1-Uncensored-GGUF") == "qwen image 2.1"
    assert base_name("other/Qwen-Image-2.1-27B-Instruct") == base_name(
        "org/Qwen-Image-2.1-Uncensored-GGUF"
    )


def test_failure_is_not_a_finished_baseline(tmp_path):
    pool = ObservationPool(tmp_path / "pool.db")
    started = datetime(2026, 10, 13, 0, 0)
    pool.record_result(_source(), FetchResult(
        source_id="twitter_tier1", items=[], ok=False, error="nope",
        started_at=started, ended_at=started,
    ))
    report = analyze(pool, load_radar_config(Path("topic-radar.yml")), RadarHistory(tmp_path / "h.json"), "2026-10-13")
    assert report["status"] == "no_data"
    assert report["baseline_only"] is False
    assert report["failed"]
    pool.close()


def test_seed_marks_legacy_excerpt(tmp_path):
    db = Database(tmp_path / "state.db")
    db.init_schema()
    db.insert_item({
        "id": "1", "url": "https://example.com/a", "canonical_url": "https://example.com/a",
        "title": "Old", "title_hash": "h", "source": "hn", "source_handle": "front_page",
        "source_tier": 1, "posted_at": "2026-10-13T01:00:00",
        "fetched_at": "2026-10-13T00:00:00", "author": "", "excerpt": "only excerpt",
        "language": "en", "engagement_json": "{}", "also_appeared_in": "[]",
    })
    pool = ObservationPool(tmp_path / "pool.db")
    assert pool.seed_from_database(db, "2026-10-13") == 1
    status = pool.conn.execute("SELECT content_status, content FROM observations").fetchone()
    assert status["content_status"] == "legacy_excerpt"
    assert status["content"] == ""
    pool.close()
    db.close()


def test_seed_matches_live_fetcher_handles(tmp_path):
    from social_info.config import Config, SourceConfig

    db = Database(tmp_path / "state.db")
    db.init_schema()
    samples = [
        ("huggingface", "trending:models", "huggingface_models"),
        ("huggingface", "trending:spaces", "huggingface_spaces"),
        ("github_trending", "trending:python:daily", "github_trending"),
        ("github_search", "query:topic:ai", "github_search"),
        ("trendshift", "rising:rank-3", "trendshift"),
        ("skills_sh", "hot:rank-2", "skills_sh"),
        ("github_trending", "trending:nope:daily", ""),
    ]
    config = Config(defaults={}, sources=[
        SourceConfig(id="huggingface_models", type="huggingface", enabled=True, tier=1, params={"category": "models"}),
        SourceConfig(id="huggingface_spaces", type="huggingface", enabled=True, tier=1, params={"category": "spaces"}),
        SourceConfig(id="github_trending", type="github_trending", enabled=True, tier=1, params={"languages": ["python"], "since": ["daily"]}),
        SourceConfig(id="github_search", type="github_search", enabled=True, tier=1, params={"queries": ["topic:ai"]}),
        SourceConfig(id="trendshift", type="trendshift", enabled=True, tier=1),
        SourceConfig(id="skills_sh", type="skills_sh", enabled=True, tier=1),
    ])
    for index, (source, handle, _expected) in enumerate(samples):
        db.insert_item({
            "id": str(index), "url": f"https://example.com/{index}",
            "canonical_url": f"https://example.com/{index}", "title": "t",
            "title_hash": f"h{index}", "source": source, "source_handle": handle,
            "source_tier": 1, "posted_at": "2026-10-13T01:00:00",
            "fetched_at": "2026-10-13T00:00:00", "author": "", "excerpt": "",
            "language": "en", "engagement_json": "{}", "also_appeared_in": "[]",
        })
    pool = ObservationPool(tmp_path / "pool.db")
    pool.seed_from_database(db, "2026-10-13", config)
    rows = pool.conn.execute("SELECT source_id, source_type FROM observations ORDER BY url").fetchall()
    assert [(row["source_id"], row["source_type"]) for row in rows] == [
        ("huggingface_models", "huggingface"),
        ("huggingface_spaces", "huggingface"),
        ("github_trending", "github_trending"),
        ("github_search", "github_search"),
        ("trendshift", "trendshift"),
        ("skills_sh", "skills_sh"),
        ("", "unknown"),
    ]
    assert pool.conn.execute("SELECT COUNT(*) FROM source_runs").fetchone()[0] == 0
    report = analyze(pool, {"types": ["huggingface"], "source_ids": [], "exclude_source_ids": []}, RadarHistory(tmp_path / "h.json"), "2026-10-13")
    text = __import__("social_info.topic_radar", fromlist=["render_radar_markdown"]).render_radar_markdown(report)
    assert "no_run_health" in text
    assert "failed sources: none" not in text
    pool.close()
    db.close()


def test_seed_maps_x_to_twitter_config_id(tmp_path):
    from social_info.config import Config, SourceConfig

    db = Database(tmp_path / "state.db")
    db.init_schema()
    db.insert_item({
        "id": "1", "url": "https://x.com/ada/status/1",
        "canonical_url": "https://x.com/ada/status/1",
        "title": "Old", "title_hash": "h", "source": "x",
        "source_handle": "@ada", "source_tier": 1,
        "posted_at": "2026-10-13T01:00:00", "fetched_at": "2026-10-13T00:00:00",
        "author": "Ada", "excerpt": "only excerpt", "language": "en",
        "engagement_json": "{}", "also_appeared_in": "[]",
    })
    config = Config(defaults={}, sources=[
        SourceConfig(id="twitter_tier1", type="twitter", enabled=True, tier=1, params={"handles": ["ada"]}),
    ])
    pool = ObservationPool(tmp_path / "pool.db")
    pool.seed_from_database(db, "2026-10-13", config)
    row = pool.conn.execute("SELECT source_id, source_type FROM observations").fetchone()
    assert row["source_id"] == "twitter_tier1"
    assert row["source_type"] == "twitter"
    pool.close()
    db.close()


def test_single_hf_model_is_a_lead_after_baseline(tmp_path):
    pool = ObservationPool(tmp_path / "pool.db")
    history = RadarHistory(tmp_path / "h.json")
    cfg = load_radar_config(Path("topic-radar.yml"))
    old = _item(source="huggingface", content="", excerpt="text-generation", fetched_at=datetime(2026, 10, 12, 0, 0))
    pool.record_result(_source("huggingface_models", "huggingface"), FetchResult(
        source_id="huggingface_models", items=[old], ok=True,
        started_at=old.fetched_at, ended_at=old.fetched_at,
    ))
    analyze(pool, cfg, history, "2026-10-12")
    new = _item(
        title="org/Qwen-Image-2.1-GGUF", url="https://huggingface.co/org/Qwen-Image-2.1-GGUF",
        canonical_url="https://huggingface.co/org/Qwen-Image-2.1-GGUF", source="huggingface",
        content="", excerpt="text-generation", metadata={"id": "org/Qwen-Image-2.1-GGUF"},
        fetched_at=datetime(2026, 10, 13, 0, 0), author="org",
    )
    pool.record_result(_source("huggingface_models", "huggingface"), FetchResult(
        source_id="huggingface_models", items=[new], ok=True,
        started_at=new.fetched_at, ended_at=new.fetched_at,
    ))
    report = analyze(pool, cfg, RadarHistory(history.path), "2026-10-13")
    assert any(lead["term"] == "qwen image 2.1" for lead in report["leads"])
    pool.close()


def test_latest_observation_supplies_likes(tmp_path):
    pool = ObservationPool(tmp_path / "pool.db")
    history = RadarHistory(tmp_path / "h.json")
    cfg = load_radar_config(Path("topic-radar.yml"))
    prior = _item(content="known", fetched_at=datetime(2026, 10, 12, 0, 0))
    pool.record_result(_source(), FetchResult(
        source_id="twitter_tier1", items=[prior], ok=True,
        started_at=prior.fetched_at, ended_at=prior.fetched_at,
    ))
    analyze(pool, cfg, history, "2026-10-12")
    early = _item(
        url="https://x.com/bea/status/2", canonical_url="https://x.com/bea/status/2",
        author="Bea Display", source_handle="@bea", content="BrandNewTerm x",
        engagement={"likes": 1}, fetched_at=datetime(2026, 10, 13, 0, 0),
    )
    late = _item(
        url=early.url, canonical_url=early.canonical_url, author="Other Name",
        source_handle="@bea", content="BrandNewTerm x", engagement={"likes": 180},
        fetched_at=datetime(2026, 10, 13, 4, 0),
    )
    for item in (early, late):
        pool.record_result(_source(), FetchResult(
            source_id="twitter_tier1", items=[item], ok=True,
            started_at=item.fetched_at, ended_at=item.fetched_at,
        ))
    report = analyze(pool, cfg, RadarHistory(history.path), "2026-10-13")
    lead = next(row for row in report["leads"] if row["term"] == "brandnewterm")
    assert lead["likes"] == 180
    assert lead["accounts"] == ["bea"]
    pool.close()


def test_leads_citing_one_post_merge_into_one():
    from social_info.topic_radar import merge_leads_by_url, render_radar_markdown

    def lead(term, url, likes=10, sources=("twitter_radar",), accounts=("teksedge",)):
        return {
            "term": term, "date": "2026-10-20", "sources": list(sources),
            "accounts": list(accounts), "likes": likes, "github": [],
            "evidence": [{"url": url, "account": accounts[0], "title": "t",
                          "body_excerpt": "b", "source_id": sources[0],
                          "content_status": "content"}],
        }

    post = "https://x.com/TeksEdge/status/1"
    merged = merge_leads_by_url([
        lead("minimax m2.7", post, likes=298),
        lead("other model", "https://x.com/b/status/2"),
        lead("33.3gib", post, likes=298),
        lead("that 192gb", post, likes=298, accounts=("teksedge", "ada")),
    ])
    assert [row["term"] for row in merged] == ["minimax m2.7", "other model"]
    assert merged[0]["aliases"] == ["33.3gib", "that 192gb"]
    assert merged[0]["accounts"] == ["ada", "teksedge"]
    assert merged[0]["likes"] == 298
    assert len(merged[0]["evidence"]) == 1
    assert "aliases" not in merged[1]
    text = render_radar_markdown({"date": "2026-10-20", "status": "ok", "health": [{}],
                                  "leads": merged})
    assert text.count(post) == 1
    assert "### minimax m2.7 / 33.3gib / that 192gb" in text


def test_long_alias_lists_are_capped_in_heading():
    from social_info.topic_radar import lead_heading

    lead = {"term": "a", "aliases": ["b", "c", "d", "e", "f", "g"]}
    assert lead_heading(lead) == "a / b / c / d / e (+2)"
    assert lead_heading({"term": "a"}) == "a"


def test_analyze_sorts_leads_before_top_cap_and_skips_retweets(tmp_path):
    pool = ObservationPool(tmp_path / "pool.db")
    history = RadarHistory(tmp_path / "h.json")
    cfg = {**load_radar_config(Path("topic-radar.yml")), "top": 1}

    base = _item(content="BaselineTerm shipped", fetched_at=datetime(2026, 10, 12, 0, 0))
    pool.record_result(_source(), FetchResult(
        source_id="twitter_tier1", items=[base], ok=True,
        started_at=base.fetched_at, ended_at=base.fetched_at,
    ))
    analyze(pool, cfg, history, "2026-10-12")

    low_early = _item(
        url="https://x.com/a/status/10", canonical_url="https://x.com/a/status/10",
        source_handle="@ada", content="AlphaLow launches today",
        engagement={"likes": 110}, fetched_at=datetime(2026, 10, 13, 0, 1),
    )
    high_late_1 = _item(
        url="https://x.com/b/status/11", canonical_url="https://x.com/b/status/11",
        source_handle="@bea", content="ZetaHigh launches today",
        engagement={"likes": 500}, fetched_at=datetime(2026, 10, 13, 0, 5),
    )
    high_late_2 = _item(
        url="https://x.com/c/status/12", canonical_url="https://x.com/c/status/12",
        source_handle="@cal", content="ZetaHigh is everywhere",
        engagement={"likes": 300}, fetched_at=datetime(2026, 10, 13, 0, 6),
    )
    rt_orig = _item(
        url="https://x.com/d/status/13", canonical_url="https://x.com/d/status/13",
        source_handle="@dan", content="RetweetOnlyName test",
        engagement={"likes": 10}, fetched_at=datetime(2026, 10, 13, 0, 7),
    )
    rt_copy = _item(
        url="https://x.com/e/status/14", canonical_url="https://x.com/e/status/14",
        source_handle="@eve", content="RT @dan: RetweetOnlyName test",
        engagement={"likes": 10}, fetched_at=datetime(2026, 10, 13, 0, 8),
    )
    pool.record_result(_source("twitter_tier1"), FetchResult(
        source_id="twitter_tier1", items=[low_early, rt_orig], ok=True,
        started_at=low_early.fetched_at, ended_at=low_early.fetched_at,
    ))
    pool.record_result(_source("twitter_radar"), FetchResult(
        source_id="twitter_radar", items=[high_late_1, high_late_2, rt_copy], ok=True,
        started_at=high_late_1.fetched_at, ended_at=high_late_2.fetched_at,
    ))

    report = analyze(pool, cfg, RadarHistory(history.path), "2026-10-13")
    assert [row["term"] for row in report["leads"]] == ["zetahigh"]
    all_saved = {row["term"] for row in RadarHistory(history.path).leads_on("2026-10-13")}
    assert "retweetonlyname" not in all_saved
    pool.close()


def test_github_trending_breakout_fires_on_second_day_and_with_trendshift(tmp_path):
    pool = ObservationPool(tmp_path / "pool.db")
    history = RadarHistory(tmp_path / "h.json")
    cfg = load_radar_config(Path("topic-radar.yml"))

    base = _item(content="BaselineTerm", fetched_at=datetime(2026, 10, 11, 0, 0))
    pool.record_result(_source(), FetchResult(
        source_id="twitter_tier1", items=[base], ok=True,
        started_at=base.fetched_at, ended_at=base.fetched_at,
    ))
    analyze(pool, cfg, history, "2026-10-11")

    day1_gh = Item(
        title="acme/rocket", url="https://github.com/acme/rocket",
        canonical_url="https://github.com/acme/rocket", source="github_trending",
        source_handle="trending:python:daily", source_tier=1,
        posted_at=datetime(2026, 10, 12, 0, 0), fetched_at=datetime(2026, 10, 12, 0, 0),
        author="acme", excerpt="fast engine", engagement={"stars": 1000},
    )
    pool.record_result(_source("github_trending", "github_trending"), FetchResult(
        source_id="github_trending", items=[day1_gh], ok=True,
        started_at=day1_gh.fetched_at, ended_at=day1_gh.fetched_at,
    ))
    day1_report = analyze(pool, cfg, RadarHistory(history.path), "2026-10-12")
    assert day1_report["leads"] == []

    day2_gh = Item(
        title="acme/rocket", url="https://github.com/acme/rocket",
        canonical_url="https://github.com/acme/rocket", source="github_trending",
        source_handle="trending:python:daily", source_tier=1,
        posted_at=datetime(2026, 10, 13, 0, 0), fetched_at=datetime(2026, 10, 13, 0, 0),
        author="acme", excerpt="fast engine", engagement={"stars": 1600},
    )
    both_gh = Item(
        title="morluto/rea", url="https://github.com/morluto/rea",
        canonical_url="https://github.com/morluto/rea", source="github_trending",
        source_handle="trending:rust:daily", source_tier=1,
        posted_at=datetime(2026, 10, 13, 0, 0), fetched_at=datetime(2026, 10, 13, 0, 0),
        author="morluto", excerpt="agent runtime", engagement={"stars": 5000},
    )
    both_ts = Item(
        title="morluto/rea", url="https://github.com/morluto/rea",
        canonical_url="https://github.com/morluto/rea", source="trendshift",
        source_handle="rising:rank-1", source_tier=1,
        posted_at=datetime(2026, 10, 13, 0, 0), fetched_at=datetime(2026, 10, 13, 0, 0),
        author="morluto", excerpt="agent runtime", engagement={"rank": 1, "score": 900},
    )
    pool.record_result(_source("github_trending", "github_trending"), FetchResult(
        source_id="github_trending", items=[day2_gh, both_gh], ok=True,
        started_at=day2_gh.fetched_at, ended_at=day2_gh.fetched_at,
    ))
    pool.record_result(_source("trendshift", "trendshift"), FetchResult(
        source_id="trendshift", items=[both_ts], ok=True,
        started_at=both_ts.fetched_at, ended_at=both_ts.fetched_at,
    ))

    day2_report = analyze(pool, cfg, RadarHistory(history.path), "2026-10-13")
    lead_terms = {row["term"] for row in day2_report["leads"]}
    assert "acme/rocket" in lead_terms
    assert "morluto/rea" in lead_terms
    pool.close()


def test_render_radar_markdown_collapses_multiline_evidence_titles():
    from social_info.topic_radar import render_radar_markdown

    md = render_radar_markdown({
        "date": "2026-11-12",
        "status": "ok",
        "health": [{"source_id": "twitter_tier1", "status": "success"}],
        "leads": [{
            "term": "claude data",
            "sources": ["twitter_anthropic"],
            "accounts": ["claudeai"],
            "likes": 60000,
            "evidence": [{
                "url": "https://x.com/claudeai/status/1",
                "account": "claudeai",
                "title": "Line one.\n\nLine [two]",
                "body_excerpt": "excerpt",
                "source_id": "twitter_anthropic",
                "content_status": "content",
            }],
            "github": [],
        }],
    })
    assert "- [Line one. Line \\[two\\]](https://x.com/claudeai/status/1) @claudeai (content)" in md


def test_seed_maps_reddit_product_hunt_v2ex_and_skill_registries_and_taipei_window(tmp_path):
    from social_info.observation_pool import pool_window

    assert pool_window("2026-10-13") == Database._utc_range_for_date("2026-10-13")

    db = Database(tmp_path / "state.db")
    db.init_schema()
    samples = [
        ("reddit", "r/LocalLLaMA", "reddit_localllama", "reddit"),
        ("product_hunt", "daily_top_ai", "product_hunt", "product_hunt"),
        ("v2ex", "create", "v2ex_create", "v2ex"),
        ("skillhub_cn", "rank-1", "skillhub_cn", "skillhub_cn"),
        ("clawhub", "rank-2", "clawhub", "clawhub"),
        ("hn", "front_page", "hn", "hn_algolia"),
    ]
    config = Config(defaults={}, sources=[
        SourceConfig(id="reddit_localllama", type="reddit", enabled=True, tier=1, params={"subreddit": "LocalLLaMA"}),
        SourceConfig(id="product_hunt", type="product_hunt", enabled=True, tier=2),
        SourceConfig(id="v2ex_create", type="v2ex", enabled=True, tier=2, params={"node": "create"}),
        SourceConfig(id="skillhub_cn", type="skillhub_cn", enabled=True, tier=2),
        SourceConfig(id="clawhub", type="clawhub", enabled=True, tier=2),
        SourceConfig(id="hn", type="hn_algolia", enabled=True, tier=1),
    ])
    for idx, (src, handle, _, _) in enumerate(samples):
        db.insert_item({
            "id": str(idx), "url": f"https://example.com/s{idx}",
            "canonical_url": f"https://example.com/s{idx}", "title": "t",
            "title_hash": f"h{idx}", "source": src, "source_handle": handle,
            "source_tier": 1, "posted_at": "2026-10-13T01:00:00",
            "fetched_at": "2026-10-13T00:00:00", "author": "", "excerpt": "",
            "language": "en", "engagement_json": "{}", "also_appeared_in": "[]",
        })
    pool = ObservationPool(tmp_path / "pool.db")
    pool.seed_from_database(db, "2026-10-13", config)
    rows = pool.conn.execute("SELECT source_id, source_type FROM observations ORDER BY url").fetchall()
    assert [(r["source_id"], r["source_type"]) for r in rows] == [
        (sid, stype) for _, _, sid, stype in samples
    ]
    pool.close()
    db.close()

