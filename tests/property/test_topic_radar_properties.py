from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory

from hypothesis import given
from hypothesis import strategies as st

from social_info.topic_radar import RadarHistory, merge_leads_by_url

SLUGS = st.text(alphabet="abcdef123456789", min_size=2, max_size=12)


def lead(term, url, source, like_count):
    return {
        "term": term, "sources": [source], "accounts": [source], "likes": like_count,
        "evidence": [{"url": url, "source_id": source, "title": term}], "github": [],
    }


@given(SLUGS, st.lists(st.integers(0, 1000), min_size=2, max_size=12))
def test_merging_primary_post_conserves_rank_and_origin_sets(slug, counts):
    """517bc561 | 同主貼文合併後保留第一名稱、別名、來源聯集與最大互動值。"""
    url = f"https://example.invalid/posts/{slug}"
    shared = [lead(f"term-{i}", url, f"source-{i}", count) for i, count in enumerate(counts)]
    separate = lead("separate", f"{url}/second", "other", 0)
    inputs = [shared[0], separate, *shared[1:]]
    original = deepcopy(inputs)
    first, second = merge_leads_by_url(inputs)
    assert second == separate
    assert first["term"] == shared[0]["term"]
    assert first["aliases"] == [row["term"] for row in shared[1:]]
    assert set(first["sources"]) == set(first["accounts"]) == {f"source-{i}" for i in range(len(counts))}
    assert first["likes"] == max(counts)
    assert [entry["url"] for entry in first["evidence"]] == [url]
    assert merge_leads_by_url([first, second]) == [first, second]
    assert inputs == original


@given(SLUGS, SLUGS, st.integers(0, 500))
def test_primary_post_tracking_variants_still_merge(slug, tracking, likes):
    """517bc561 | 主貼文 URL 的追蹤參數和片段不該消耗額外候選名額。"""
    url = f"https://example.invalid/posts/{slug}"
    variants = [lead("primary", url, "source-a", likes),
                lead("alternate", f"{url}/?utm_source={tracking}#summary", "source-b", likes + 1)]
    merged = merge_leads_by_url(variants)
    assert len(merged) == 1
    assert merged[0]["aliases"] == ["alternate"]
    assert merged[0]["likes"] == likes + 1


@given(SLUGS, st.lists(st.integers(0, 1000), min_size=2, max_size=10))
def test_same_day_lead_updates_replace_and_round_trip(term, updates):
    """docs/topic-radar.md:21 | 同日重跑保留一筆候選，且重新載入可讀到最新寫入。"""
    day = "2026-01-15"
    following_day = "2026-01-16"
    with TemporaryDirectory(dir=Path(__file__).parent) as directory:
        history_path = Path(directory) / "history.json"
        for likes in updates:
            history = RadarHistory(history_path)
            candidate = {**lead(term, f"https://example.invalid/{term}", "fixture", likes), "date": day}
            history.remember(term, day, candidate)
            history.save()
            after = RadarHistory(history_path)
            assert after.leads_on(day) == [candidate]
            assert after.leads_on(following_day) == []
            assert not after.seen_before(term, day)
            assert after.seen_before(term, following_day)
