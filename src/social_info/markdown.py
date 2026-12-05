"""Markdown rendering for daily digest files."""
import html
import re
from collections import defaultdict
from datetime import datetime

from social_info.fetchers.base import FetchResult, Item
from social_info.redact import redact_text

COMMENT_TRUNCATE_CHARS = 300
_SKILLS_SH_BOARD_ORDER = {"trending": 0, "hot": 1}
_SKILL_REGISTRY_SOURCES = frozenset({"skills_sh", "skillhub_cn", "clawhub"})
_NON_SCORE_ENGAGEMENT_KEYS = frozenset({"rank", "versions"})
_SAFE_URL_SCHEMES = frozenset({"http", "https"})
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*):")

PLATFORM_GROUP_ORDER = [
    ("x", "X / Twitter"),
    ("threads", "Threads"),
    ("reddit", "Reddit"),
    ("hn", "Hacker News"),
    ("github_trending", "GitHub Trending"),
    ("trendshift", "GitHub Rising (Trendshift)"),
    ("skills_sh", "Agent Skills (skills.sh)"),
    ("skillhub_cn", "Agent Skills (騰訊 SkillHub / 中國)"),
    ("clawhub", "Agent Skills (ClawHub / OpenClaw)"),
    ("product_hunt", "Product Hunt"),
    ("huggingface", "HuggingFace"),
    ("devpost", "AI Hackathons (Devpost)"),
    ("new_term_radar", "新來源觀察"),
    ("rss_lab", "Lab Blogs & Releases"),
    ("rss_media", "English Tech Media"),
    ("v2ex", "V2EX (開發者社群)"),
    ("linuxdo", "LINUX DO"),
    ("chinese_indie_dev", "華人獨立開發者項目 (1c7)"),
    ("zh_cn", "中文 / 中國"),
    ("wechat", "中文 / 微信公眾號"),
    ("zh_tw", "中文 / 台灣"),
]


def _group_key_for_source(source: str, source_handle: str, language: str) -> str:
    """Bucket a (source, handle, language) triple into one of the platform groups."""
    if source in _SKILL_REGISTRY_SOURCES:
        return source
    if source == "v2ex":
        return "v2ex"
    if source == "linuxdo":
        return "linuxdo"
    if source == "chinese_indie_dev":
        return "chinese_indie_dev"
    if source == "github_search":
        return "github_trending"
    if language.startswith("zh-TW"):
        return "zh_tw"
    if source == "wewe_rss":
        return "wechat"
    if language.startswith("zh-CN"):
        return "zh_cn"
    if source == "rss":
        handle = source_handle or ""
        if any(k in handle for k in ("anthropic", "openai", "google", "mistral", "xai")):
            return "rss_lab"
        return "rss_media"
    return source


def _skills_sh_sort_key(item: Item) -> tuple[int, int]:
    board = (item.source_handle or "").partition(":")[0]
    return (
        _SKILLS_SH_BOARD_ORDER.get(board, len(_SKILLS_SH_BOARD_ORDER)),
        item.engagement.get("rank", 2**31),
    )


def _engagement_score(item: Item) -> int | float:
    return sum(
        v
        for k, v in item.engagement.items()
        if k not in _NON_SCORE_ENGAGEMENT_KEYS and isinstance(v, (int, float))
    )


def _sanitize_text(text: str | None) -> str:
    if not text:
        return ""
    return text.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")


def _one_line(text: str | None) -> str:
    return " ".join(html.unescape(_sanitize_text(text)).split())


def _escape_link_text(text: str) -> str:
    escaped = re.sub(r"\\(?=$|[\[\]\\])", r"\\\\", text)
    return escaped.replace("[", "\\[").replace("]", "\\]")


def _safe_markdown_url(url: str | None) -> str | None:
    cleaned = _CONTROL_CHARS_RE.sub("", url or "").strip()
    if not cleaned:
        return None
    scheme_match = _SCHEME_RE.match(cleaned)
    if not scheme_match or scheme_match.group(1).lower() not in _SAFE_URL_SCHEMES:
        return None
    return cleaned.replace(" ", "%20").replace("(", "%28").replace(")", "%29")


def render_item(item: Item, is_resurface: bool = False) -> str:
    lines = []
    prefix = "🔁 " if is_resurface else ""
    title_text = _escape_link_text(_one_line(item.title))
    safe_url = _safe_markdown_url(item.url)
    if safe_url:
        lines.append(f"### {prefix}[{title_text}]({safe_url})")
    else:
        lines.append(f"### {prefix}{title_text}")
    lines.append("")

    source_handle = _sanitize_text(item.source_handle)
    author = _sanitize_text(item.author)
    meta_parts = [
        f"`{item.source}:{source_handle}`",
        f"T{item.source_tier}",
        item.posted_at.strftime("%Y-%m-%d %H:%M UTC"),
        item.language,
    ]
    if author and author != source_handle.lstrip("@"):
        meta_parts.append(f"by {author}")
    if item.engagement.get("likes"):
        meta_parts.append(f"♥ {item.engagement['likes']}")
    if item.engagement.get("comments"):
        meta_parts.append(f"💬 {item.engagement['comments']}")
    if item.engagement.get("score") and item.source != "x":
        meta_parts.append(f"▲ {item.engagement['score']}")
    if "rank" in item.engagement and (
        item.source in _SKILL_REGISTRY_SOURCES or item.source == "trendshift"
    ):
        meta_parts.append(f"rank #{item.engagement['rank']}")
    if item.engagement.get("downloads"):
        meta_parts.append(f"{item.engagement['downloads']:,} downloads")
    if item.engagement.get("installs"):
        meta_parts.append(f"{item.engagement['installs']:,} installs")
    if item.engagement.get("stars"):
        meta_parts.append(f"★ {item.engagement['stars']:,}")
    lines.append(" · ".join(meta_parts))
    lines.append("")

    clean_excerpt = _sanitize_text(item.excerpt)
    if clean_excerpt:
        # Other sources stay one collapsed line. LINUX DO keeps the first post's
        # paragraphs and code indent; a single replace("\n") would flatten both.
        if item.source == "linuxdo":
            for excerpt_line in clean_excerpt.strip("\n").split("\n"):
                lines.append(f"> {excerpt_line}".rstrip())
        else:
            lines.append(f"> {_one_line(clean_excerpt)}")
        lines.append("")

    lines.extend(_content_lines(item))

    if item.comments:
        lines.append("> 💬 Top comments:")
        for c in item.comments:
            text = _sanitize_text(c.get("text", "")).replace("\n", " ").strip()
            if len(text) > COMMENT_TRUNCATE_CHARS:
                text = text[:COMMENT_TRUNCATE_CHARS] + "…"
            c_author = _sanitize_text(c.get("author", "?")) or "?"
            lines.append(f"> - **@{c_author}**: {text}")
        lines.append("")

    if item.also_appeared_in:
        seen = "; ".join(
            f"{a['source']}:{_sanitize_text(a.get('source_handle'))}"
            + (f" ({_sanitize_text(a.get('metrics'))})" if a.get("metrics") else "")
            for a in item.also_appeared_in
        )
        lines.append(f"_also seen at: {seen}_")
        lines.append("")

    lines.append("---")
    lines.append("")
    return "\n".join(lines)


RADAR_START = "<!-- topic-radar:start -->"
RADAR_END = "<!-- topic-radar:end -->"


def _content_lines(item: Item) -> list[str]:
    kind = str((item.metadata or {}).get("content_kind") or "")
    # Only text the source already returned as a post or feed body. Descriptions,
    # titles and RSS summaries stay in the excerpt and are not labelled full text.
    if kind not in {"post_text", "feed_content"}:
        return []
    clean_content = _sanitize_text(item.content)
    clean_excerpt = _sanitize_text(item.excerpt)
    if not clean_content or clean_content == clean_excerpt:
        return []
    lines = ["> 來源提供的正文:"]
    for content_line in clean_content.strip("\n").split("\n"):
        lines.append(f"> {content_line}".rstrip())
    lines.append("")
    return lines


def render_file(
    date: str,
    generated_at: datetime,
    items: list[Item],
    failures: list[FetchResult],
    stale: list[FetchResult] | None = None,
    resurface_items: list[Item] | None = None,
    empty: list[FetchResult] | None = None,
    radar_markdown: str | None = None,
) -> str:
    resurface_items = resurface_items or []
    resurface_object_ids = {id(it) for it in resurface_items}
    all_items = items + resurface_items

    grouped: dict[str, list[Item]] = defaultdict(list)
    for it in all_items:
        grouped[_group_key_for_source(it.source, it.source_handle, it.language)].append(it)

    for k in grouped:
        if k == "skills_sh":
            grouped[k].sort(key=_skills_sh_sort_key)
        else:
            grouped[k].sort(
                key=lambda x: (
                    x.source_tier,
                    -_engagement_score(x),
                    x.engagement.get("rank", 2**31),
                )
            )

    sources_active = len({(i.source, i.source_handle) for i in all_items})

    empty = empty or []
    summary = (
        f"> total_items: {len(all_items)}  |  sources_active: {sources_active}"
        f"  |  sources_failed: {len(failures)}"
    )
    if empty:
        summary += f"  |  sources_empty: {len(empty)}"

    lines = [
        f"# AI Daily Digest — {date}",
        "",
        f"> generated_at: {generated_at.isoformat()} (Asia/Taipei)",
        summary,
    ]
    if failures:
        lines.append("> failures:")
        for f in failures:
            err_line = " ".join((f.error or "").splitlines()).strip()
            lines.append(f">   - {f.source_id}: {err_line}")
    if empty:
        lines.append("> empty (HTTP ok but 0 items parsed — source may be silently broken):")
        for e in empty:
            lines.append(f">   - {e.source_id}: fetched=0")
    if stale:
        lines.append("> stale (fetched ok but 0 net-new after dedup):")
        for s in stale:
            lines.append(f">   - {s.source_id}: fetched={s.items_count()} net_new=0")
    lines.append("")
    lines.append("---")
    lines.append("")

    for key, label in PLATFORM_GROUP_ORDER:
        bucket = grouped.get(key, [])
        if not bucket:
            continue
        lines.append(f"## {label} ({len(bucket)} items)")
        lines.append("")
        for it in bucket:
            lines.append(render_item(it, is_resurface=id(it) in resurface_object_ids))

    if radar_markdown:
        lines.extend(["", RADAR_START, redact_text(radar_markdown.rstrip("\n")), RADAR_END, ""])

    return "\n".join(lines)


def splice_radar_section(markdown: str, radar_markdown: str) -> str:
    """Replace only the last radar marker block. Text outside it, including diagnostics, stays."""
    clean_radar = redact_text(radar_markdown.rstrip("\n"))
    block = f"{RADAR_START}\n{clean_radar}\n{RADAR_END}\n"
    matches = list(
        re.finditer(
            re.escape(RADAR_START) + r".*?" + re.escape(RADAR_END) + r"\n?",
            markdown,
            re.DOTALL,
        )
    )
    if matches:
        last = matches[-1]
        return markdown[: last.start()] + block + markdown[last.end() :]
    suffix = "" if markdown.endswith("\n") else "\n"
    return markdown + suffix + "\n" + block
