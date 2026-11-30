"""Property-based tests for:
- `social_info.markdown` (`_group_key_for_source`, `render_item`, `render_file`, `splice_radar_section`)
- `social_info.pipeline` (`classify_error`, `_redact_secrets`, `annotate_net_new`)
- `scripts/digest-linuxdo-batches.py` (`build`, `_cut_spans`, `_heading_identity`, `_section_span`)
"""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

from social_info.fetchers.base import FetchResult, Item
from social_info.markdown import (
    PLATFORM_GROUP_ORDER,
    RADAR_END,
    RADAR_START,
    _group_key_for_source,
    render_file,
    splice_radar_section,
)
from social_info.pipeline import _redact_secrets, annotate_net_new

LINUXDO_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "digest-linuxdo-batches.py"


def _load_linuxdo_batches():
    spec = importlib.util.spec_from_file_location("digest_linuxdo_batches_mod", LINUXDO_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


DLB = _load_linuxdo_batches()

SETTINGS = settings(database=None, deadline=None, max_examples=120)
FIXED_TS = datetime(2026, 11, 5, 6, 0, 0, tzinfo=UTC)
VALID_GROUP_KEYS = {k for k, _ in PLATFORM_GROUP_ORDER}


def _item(
    *,
    title: str,
    url: str,
    source: str = "hn",
    source_handle: str = "",
    source_tier: int = 2,
    language: str = "en",
    engagement: dict | None = None,
    excerpt: str = "",
) -> Item:
    return Item(
        title=title,
        url=url,
        canonical_url=url,
        source=source,
        source_handle=source_handle,
        source_tier=source_tier,
        posted_at=FIXED_TS,
        fetched_at=FIXED_TS,
        language=language,
        engagement=engagement or {},
        excerpt=excerpt,
    )


# =====================================================================
# 1. social_info.markdown contracts
# =====================================================================


@SETTINGS
@given(
    source=st.sampled_from([
        "x", "threads", "reddit", "hn", "github_trending", "github_search",
        "trendshift", "skills_sh", "skillhub_cn", "clawhub", "product_hunt",
        "huggingface", "devpost", "new_term_radar", "rss", "v2ex", "linuxdo", "wewe_rss",
    ]),
    handle=st.sampled_from(["", "anthropic_blog", "openai", "techcrunch", "trending:all", "hot:ai"]),
    lang=st.sampled_from(["en", "zh-TW", "zh-CN"]),
)
def test_group_key_for_known_sources_always_maps_into_platform_group_order(source, handle, lang):
    """Contract (8b0a6bb, db170c6, markdown.py:12-56): every known source maps to a key present
    in PLATFORM_GROUP_ORDER so items are never silently dropped during render_file."""
    key = _group_key_for_source(source, handle, lang)
    assert key in VALID_GROUP_KEYS, f"({source}, {handle}, {lang}) mapped to unrendered key {key!r}"


@SETTINGS
@given(
    specs=st.lists(
        st.tuples(
            st.sampled_from(["trending", "hot"]),
            st.integers(min_value=1, max_value=100),
            st.integers(min_value=0, max_value=50000),
        ),
        min_size=2,
        max_size=12,
        unique_by=lambda x: (x[0], x[1]),
    )
)
def test_render_file_preserves_skills_sh_board_and_rank_order(specs):
    """Contract (56b58e0, markdown.py:59-64, 172-176): skills_sh items are ordered by
    board ('trending' before 'hot') then ascending rank, ignoring installs/stars."""
    items = [
        _item(
            title=f"skill-{board}-{rank}",
            url=f"https://skills.sh/{board}/{rank}",
            source="skills_sh",
            source_handle=f"{board}:ai",
            engagement={"rank": rank, "installs": installs},
        )
        for board, rank, installs in specs
    ]
    md = render_file("2026-11-05", FIXED_TS, items, failures=[])
    expected_order = sorted(specs, key=lambda s: (0 if s[0] == "trending" else 1, s[1]))
    positions = [md.index(f"skill-{board}-{rank}") for board, rank, _ in expected_order]
    assert positions == sorted(positions)


@SETTINGS
@given(
    n_new=st.integers(min_value=0, max_value=5),
    n_resurface=st.integers(min_value=0, max_value=5),
    n_empty=st.integers(min_value=0, max_value=3),
)
def test_render_file_counts_and_resurface_and_empty_diagnostics(n_new, n_resurface, n_empty):
    """Contract (bebf80a, 0f8a042, markdown.py:154-222):
    - total_items == len(items) + len(resurface_items)
    - every resurface item carries the 🔁 marker, regular items do not
    - sources_empty appears iff empty list is non-empty."""
    new_items = [
        _item(title=f"new-item-{i}", url=f"https://example.com/n/{i}", source="hn", source_handle="front")
        for i in range(n_new)
    ]
    resurf = [
        _item(title=f"old-item-{i}", url=f"https://example.com/r/{i}", source="hn", source_handle="front")
        for i in range(n_resurface)
    ]
    empties = [
        FetchResult(source_id=f"empty_{i}", started_at=FIXED_TS, ok=True, items=[])
        for i in range(n_empty)
    ]
    md = render_file("2026-11-05", FIXED_TS, new_items, failures=[], resurface_items=resurf, empty=empties)
    assert f"total_items: {n_new + n_resurface}" in md
    for i in range(n_new):
        assert f"### [new-item-{i}]" in md
        assert f"### 🔁 [new-item-{i}]" not in md
    for i in range(n_resurface):
        assert f"### 🔁 [old-item-{i}]" in md
    if n_empty:
        assert f"sources_empty: {n_empty}" in md
    else:
        assert "sources_empty:" not in md


@SETTINGS
@given(
    prefix=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 #\n-", min_size=1, max_size=80),
    radar1=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 #\n-", min_size=1, max_size=60),
    radar2=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 #\n-", min_size=1, max_size=60),
)
def test_splice_radar_section_idempotent_and_preserves_surrounding_text(prefix, radar1, radar2):
    """Contract (markdown.py:225-235): splice_radar_section is idempotent, replaces only the
    radar marker block on update, and preserves everything outside markers."""
    first = splice_radar_section(prefix, radar1)
    assert first.count(RADAR_START) == 1
    assert first.count(RADAR_END) == 1
    assert splice_radar_section(first, radar1) == first

    second = splice_radar_section(first, radar2)
    assert second.count(RADAR_START) == 1
    assert second.count(RADAR_END) == 1
    assert second.startswith(prefix.rstrip("\n"))
    assert radar2.rstrip("\n") in second


# =====================================================================
# 2. social_info.pipeline contracts
# =====================================================================




@SETTINGS
@given(
    param=st.sampled_from(["token", "apikey", "api_key", "access_token", "auth", "key", "TOKEN", "API_KEY"]),
    secret=st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-", min_size=8, max_size=24),
)
def test_pipeline_redact_secrets_masks_query_secrets_and_is_idempotent(param, secret):
    """Contract (3a6a389, pipeline.py:44-51): query-string API secrets in fetcher error messages
    are masked to '***' and redaction is idempotent."""
    msg = f"HTTPStatusError for url 'https://api.example.com/v1?{param}={secret}&limit=10'"
    once = _redact_secrets(msg)
    assert secret not in once
    assert f"{param}=***" in once
    assert "limit=10" in once
    assert _redact_secrets(once) == once


@SETTINGS
@given(
    n_a=st.integers(min_value=0, max_value=5),
    n_b=st.integers(min_value=0, max_value=5),
    keep_mask_a=st.lists(st.booleans(), min_size=5, max_size=5),
    keep_mask_b=st.lists(st.booleans(), min_size=5, max_size=5),
    linuxdo_failed=st.booleans(),
)
def test_annotate_net_new_counts_survivors_and_respects_linuxdo_partial_exception(
    n_a, n_b, keep_mask_a, keep_mask_b, linuxdo_failed
):
    """Contract (30f4c70, pipeline.py:90-103):
    - ok results get net_new = count of their items surviving in new_items
    - failed non-linuxdo results keep net_new=None
    - failed linuxdo result with kept items still gets net_new annotated."""
    items_a = [_item(title=f"a{i}", url=f"https://a.test/{i}", source="hn") for i in range(n_a)]
    items_b = [_item(title=f"b{i}", url=f"https://linux.do/t/topic/{i}", source="linuxdo") for i in range(n_b)]

    res_ok = FetchResult(source_id="hn", started_at=FIXED_TS, ok=True, items=items_a)
    res_fail_other = FetchResult(source_id="reddit_ai", started_at=FIXED_TS, ok=False, items=[])
    res_linuxdo = FetchResult(source_id="linuxdo", started_at=FIXED_TS, ok=not linuxdo_failed, items=items_b)

    survivors = [it for i, it in enumerate(items_a) if keep_mask_a[i]] + [
        it for i, it in enumerate(items_b) if keep_mask_b[i]
    ]
    annotate_net_new([res_ok, res_fail_other, res_linuxdo], survivors)

    assert res_ok.net_new == sum(1 for i in range(n_a) if keep_mask_a[i])
    assert res_fail_other.net_new is None
    if linuxdo_failed and n_b == 0:
        assert res_linuxdo.net_new is None
    else:
        assert res_linuxdo.net_new == sum(1 for i in range(n_b) if keep_mask_b[i])


# =====================================================================
# 3. scripts/digest-linuxdo-batches.py contracts
# =====================================================================


@SETTINGS
@given(
    text=st.text(alphabet="abcdefghij \n中文", min_size=1, max_size=300),
    max_chars=st.integers(min_value=5, max_value=60),
)
def test_linuxdo_cut_spans_lossless_partition_within_budget(text, max_chars):
    """Contract (digest-linuxdo-batches.py:4-6, 151-167): _cut_spans partitions text contiguously,
    respects max_chars on every slice, and reconstructs text losslessly."""
    spans = DLB._cut_spans(text, max_chars)
    assert spans
    assert spans[0][0] == 0
    assert spans[-1][1] == len(text)
    rebuilt = []
    prev = 0
    for start, end in spans:
        assert start == prev
        assert 0 < end - start <= max_chars
        rebuilt.append(text[start:end])
        prev = end
    assert "".join(rebuilt) == text


@SETTINGS
@given(
    n_entries=st.integers(min_value=1, max_value=6),
    body_lines=st.lists(st.text(alphabet="abcdefghij 0123456789中文", min_size=5, max_size=40), min_size=1, max_size=5),
    max_chars=st.integers(min_value=30, max_value=120),
    max_items=st.integers(min_value=1, max_value=4),
    resurface_first=st.booleans(),
)
def test_linuxdo_build_reconstructs_every_entry_and_respects_batch_caps(
    n_entries, body_lines, max_chars, max_items, resurface_first
):
    """Contract (f0d2e40, digest-linuxdo-batches.py:4-6, 170-265):
    - Every LINUX DO entry is preserved character-for-character when its fragments are joined.
    - Every batch respects max_chars and max_items.
    - non_linuxdo preserves all sections outside LINUX DO."""
    entries_md = []
    for i in range(n_entries):
        prefix = "🔁 " if (resurface_first and i == 0) else ""
        lines = [
            f"### {prefix}[Topic {i}](https://linux.do/t/topic/{1000 + i})",
            "",
            "`linuxdo:` · T2 · 2026-11-05 00:00 UTC · zh-CN",
            "",
            *[f"> {ln}" for ln in body_lines],
            "",
            "---",
            "",
        ]
        entries_md.append("\n".join(lines))

    before = "# AI Daily Digest — 2026-11-05\n\n## Hacker News (1 items)\n\n### [HN](https://hn.test/1)\n\n"
    after = "## V2EX (1 items)\n\n### [V](https://v2ex.test/1)\n"
    raw = before + f"## LINUX DO ({n_entries} items)\n\n" + "".join(entries_md) + after

    built = DLB.build(raw, "reports/2026-11-05.md", max_chars=max_chars, max_items=max_items)
    assert len(built["entries"]) == n_entries
    assert built["non_linuxdo"] == before + after

    # Reconstruct each entry from fragments across all batches
    by_entry: dict[str, list[dict]] = {}
    for batch in built["batches"]:
        assert 1 <= len(batch["fragments"]) <= max_items
        assert batch["chars"] <= max_chars
        assert batch["chars"] == sum(len(f["text"]) for f in batch["fragments"])
        for frag in batch["fragments"]:
            by_entry.setdefault(frag["entry_id"], []).append(frag)

    for idx, entry in enumerate(built["entries"]):
        eid = f"e{idx + 1:04d}"
        frags = sorted(by_entry[eid], key=lambda f: f["part"])
        assert "".join(f["text"] for f in frags) == entry["text"]
        assert entry["url"] == f"https://linux.do/t/topic/{1000 + idx}"


@SETTINGS
@given(
    left=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 ", min_size=1, max_size=12),
    right=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 ", min_size=1, max_size=12),
    topic_id=st.integers(min_value=1, max_value=999999),
)
def test_linuxdo_heading_identity_handles_markdown_link_like_title(left, right, topic_id):
    """Contract (digest-linuxdo-batches.py:112-120): _heading_identity extracts (title, url)
    from `### [title](url)` even when the post title itself contains `](`."""
    title = f"[{left}]({right})"
    url = f"https://linux.do/t/topic/{topic_id}"
    parsed_title, parsed_url = DLB._heading_identity(f"### [{title}]({url})\n")
    assert parsed_title == title
    assert parsed_url == url
