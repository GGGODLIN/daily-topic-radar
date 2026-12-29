"""End-to-end orchestration: load config -> fetch all -> dedup -> render."""
import asyncio
import json
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from social_info._time import utcnow
from social_info.config import Config, SourceConfig
from social_info.db import Database
from social_info.dedup import Deduper, compute_title_hash, item_identity
from social_info.fetchers import (
    chinese_indie_dev,
    clawhub,
    devpost,
    free_radar,
    github_search,
    github_trending,
    hn,
    huggingface,
    linuxdo,
    muse_spool,
    product_hunt,
    reddit,
    rss,
    rsshub,
    skillhub_cn,
    skills_sh,
    threads,
    threads_apify,
    trendshift,
    twitter,
    v2ex,
    wewe_rss,
)
from social_info.fetchers.base import PARTIAL_CAPABLE_TYPES, FetchResult, Item
from social_info.markdown import render_file
from social_info.observation_pool import ObservationPool
from social_info.redact import redact_result

_SECRET_QS_RE = re.compile(
    r"([?&](?:token|apikey|api_key|access_token|auth|key)=)[^&\s'\"]+",
    re.IGNORECASE,
)


def _redact_secrets(s: str) -> str:
    return _SECRET_QS_RE.sub(r"\1***", s)


TRANSIENT_RETRY_DELAYS = (5, 15, 30)
HTTP_TIMEOUT = httpx.Timeout(30.0, connect=10.0)
RESURFACE_DAYS = 30


def classify_error(exc: BaseException) -> str:
    """Classify a fetch exception into one of:
    - transient: network glitch / 5xx / 429 throttling / DNS race; retry-able
    - user_action_required: 401/403; auth/VPN problem only the user can resolve
    - persistent_error: 4xx other than 401/403/429, unknown source type, etc.
    """
    if isinstance(
        exc,
        (
            TimeoutError,
            httpx.TimeoutException,
            httpx.ReadTimeout,
            httpx.ConnectTimeout,
            httpx.WriteTimeout,
            httpx.PoolTimeout,
            httpx.ReadError,
            httpx.ConnectError,
            httpx.WriteError,
            httpx.RemoteProtocolError,
            httpx.NetworkError,
        ),
    ):
        return "transient"
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        headers = getattr(exc.response, "headers", None)
        # Vercel / Cloudflare JS security checkpoints return HTTP 429; non-JS
        # httpx retries waste 50s of backoff and never solve the challenge.
        if (
            code == 429
            and headers is not None
            and (
                str(headers.get("x-vercel-mitigated", "")).lower() == "challenge"
                or str(headers.get("cf-mitigated", "")).lower() == "challenge"
            )
        ):
            return "persistent_error"
        if code >= 500 or code in (408, 425, 429):
            return "transient"
        if code in (401, 403):
            return "user_action_required"
        return "persistent_error"
    return "persistent_error"


def annotate_net_new(
    results: list["FetchResult"],
    new_items: list["Item"],
    *,
    partial_capable_ids: set[str] | frozenset[str] | None = None,
) -> None:
    """Set FetchResult.net_new = how many of a source's fetched items survived
    dedup into the report. Ok results that fetched items but contributed 0
    net-new (all duplicates) get net_new=0 — distinguishable from a failed
    fetch. Failed results keep net_new=None.
    """
    survivors = {id(it) for it in new_items}
    allowed_partial = {"linuxdo"} if partial_capable_ids is None else partial_capable_ids
    for r in results:
        if not r.ok and not (r.source_id in allowed_partial and r.items):
            continue
        r.net_new = sum(1 for it in r.items if id(it) in survivors)


FETCHER_REGISTRY = {
    "hn_algolia": hn.fetch,
    "reddit": reddit.fetch,
    "github_trending": github_trending.fetch,
    "github_search": github_search.fetch,
    "product_hunt": product_hunt.fetch,
    "huggingface": huggingface.fetch,
    "rss": rss.fetch,
    "rsshub": rsshub.fetch,
    "skills_sh": skills_sh.fetch,
    "skillhub_cn": skillhub_cn.fetch,
    "clawhub": clawhub.fetch,
    "chinese_indie_dev": chinese_indie_dev.fetch,
    "devpost": devpost.fetch,
    "twitter": twitter.fetch,
    "threads": threads.fetch,
    "threads_apify": threads_apify.fetch,
    "trendshift": trendshift.fetch,
    "v2ex": v2ex.fetch,
    "linuxdo": linuxdo.fetch,
    "wewe_rss": wewe_rss.fetch,
    "muse_spool": muse_spool.fetch,
    "new_term_radar": free_radar.fetch,
}


async def _run_one_fetcher(source: SourceConfig, http: httpx.AsyncClient) -> FetchResult:
    started = utcnow()
    fetcher = FETCHER_REGISTRY.get(source.type)
    if not fetcher:
        return FetchResult(
            source_id=source.id,
            ok=False,
            error=f"unknown source type: {source.type}",
            error_class="persistent_error",
            attempts=0,
            started_at=started,
            ended_at=utcnow(),
        )

    last_exc: BaseException | None = None
    last_class: str = ""
    kept: list[Item] = []
    attempt = 0
    for delay_index in range(len(TRANSIENT_RETRY_DELAYS) + 1):
        attempt += 1
        try:
            items = await fetcher(source, http)
            return FetchResult(
                source_id=source.id,
                items=items,
                ok=True,
                attempts=attempt,
                started_at=started,
                ended_at=utcnow(),
            )
        except Exception as e:
            last_exc = e
            last_class = classify_error(e)
            # LinuxDO, Twitter and Reddit fetchers can attach already-validated items on
            # partial failure (`exc.kept`). A retry may fail earlier and keep fewer, so
            # hold on to the fullest attempt.
            kept = max(list(getattr(e, "kept", None) or []), kept, key=len)
            if last_class != "transient":
                break
            if delay_index < len(TRANSIENT_RETRY_DELAYS):
                await asyncio.sleep(TRANSIENT_RETRY_DELAYS[delay_index])
                continue
            break

    return FetchResult(
        source_id=source.id,
        items=kept,
        ok=False,
        error=_redact_secrets(f"{type(last_exc).__name__}: {last_exc}"),
        error_class=last_class or "persistent_error",
        attempts=attempt,
        started_at=started,
        ended_at=utcnow(),
    )


async def run_pipeline(
    config: Config,
    db: Database,
    *,
    only_sources: list[str] | None = None,
    dry_run: bool = False,
    limit_per_source: int | None = None,
    resurface_days: int = RESURFACE_DAYS,
    pool: ObservationPool | None = None,
    target_date: str | None = None,
) -> tuple[list[Item], list[FetchResult], list[str]]:
    """Run all enabled fetchers in parallel, dedup, return (new_items, all_results, resurface_ids).

    resurface_ids computed by the dedup pass are returned but not resolved
    or applied here — see resolve_resurface_items() / db.update_last_surfaced_at().
    Timestamps must only be bumped once a caller has actually rendered those
    items, so it stays out of this function's unconditional per-run side effects.
    """
    enabled = config.enabled_sources()
    if only_sources:
        enabled = [s for s in enabled if s.id in only_sources]

    independent = [source for source in enabled if source.type == "new_term_radar" and not dry_run]
    regular = [source for source in enabled if source.type != "new_term_radar"]
    async with httpx.AsyncClient(follow_redirects=True, timeout=HTTP_TIMEOUT) as http:
        # Redact before the pool / dedup / DB / markdown ever see an item: one choke point for every source.
        results = [redact_result(r) for r in await asyncio.gather(*[_run_one_fetcher(s, http) for s in regular])]

        if pool is not None and not dry_run:
            by_id = {source.id: source for source in regular}
            for result in results:
                source = by_id.get(result.source_id)
                if source is not None:
                    pool.record_result(source, result)

        # The independent collector reads shared X observations from this run.
        for source in independent:
            effective = (
                SourceConfig(
                    id=source.id,
                    type=source.type,
                    enabled=source.enabled,
                    tier=source.tier,
                    language=source.language,
                    params={**source.params, "date": target_date},
                )
                if target_date and "date" not in source.params
                else source
            )
            result = redact_result(await _run_one_fetcher(effective, http))
            results.append(result)
            if pool is not None and not dry_run:
                pool.record_result(source, result)

    partial_capable_ids = {
        s.id for s in enabled if s.type in PARTIAL_CAPABLE_TYPES
    }
    all_items: list[Item] = []
    for r in results:
        # A failed source is normally dropped whole. LinuxDO (incomplete window),
        # Twitter (partial handle failure) and Reddit (later Arctic Shift page
        # overloaded) carry already-validated items so one bad page/handle does
        # not discard paid/collected items, while ok
        # stays false so failures and KNOWN_ISSUES still surface the gap.
        if not r.ok and not (r.source_id in partial_capable_ids and r.items):
            continue
        items = r.items[:limit_per_source] if limit_per_source else r.items
        all_items.extend(items)

    deduper = Deduper(db, resurface_days=resurface_days, dry_run=dry_run)
    if dry_run:
        dedup_result = deduper.process(all_items)
        new_items = dedup_result.new_items
        annotate_net_new(results, new_items, partial_capable_ids=partial_capable_ids)
    else:
        with db.transaction():
            dedup_result = deduper.process(all_items)
            new_items = dedup_result.new_items
            annotate_net_new(results, new_items, partial_capable_ids=partial_capable_ids)
            for r in results:
                db.log_fetch_run(
                    source=r.source_id,
                    started_at=r.started_at,
                    ended_at=r.ended_at or r.started_at,
                    status="ok" if r.ok else "failed",
                    items_fetched=r.items_count(),
                    error=r.error,
                    error_class=r.error_class,
                    attempts=r.attempts,
                    net_new=r.net_new,
                )
            for it in new_items:
                row = it.to_db_row(
                    item_id=item_identity(it),
                    title_hash=compute_title_hash(it.title),
                )
                row["last_surfaced_at"] = it.fetched_at.isoformat()
                db.insert_item(row)

    return new_items, results, dedup_result.resurface_ids


def _row_to_item(row: dict[str, Any]) -> Item:
    return Item(
        title=row["title"],
        url=row["url"],
        canonical_url=row["canonical_url"],
        source=row["source"],
        source_handle=row["source_handle"] or "",
        source_tier=row["source_tier"] or 2,
        posted_at=datetime.fromisoformat(row["posted_at"]),
        fetched_at=datetime.fromisoformat(row["fetched_at"]),
        author=row.get("author") or "",
        excerpt=row.get("excerpt") or "",
        language=row.get("language") or "en",
        engagement=json.loads(row.get("engagement_json") or "{}"),
        also_appeared_in=json.loads(row.get("also_appeared_in") or "[]"),
        comments=json.loads(row.get("comments_json") or "[]"),
        content=row.get("content") or "",
    )


def resolve_resurface_items(db: Database, resurface_ids: list[str]) -> list[Item]:
    """Rebuild full Item objects for resurface_ids so they can be rendered.

    Does not touch last_surfaced_at — call db.update_last_surfaced_at()
    separately, after the caller has actually rendered the returned items.
    """
    rows = db.get_items_by_ids(resurface_ids)
    return [_row_to_item(r) for r in rows]


@dataclass(frozen=True)
class SourceStat:
    """Per-source counts for the stale/empty diagnostic blocks.

    render_file only reads .source_id and .items_count() off those lists, so this
    carries just enough to render without rebuilding whole FetchResult objects
    (whose items are no longer in memory on a re-render).
    """

    source_id: str
    fetched: int

    def items_count(self) -> int:
        return self.fetched


def resolve_stale_and_empty(
    db: Database, date: str, results: list[FetchResult]
) -> tuple[list[SourceStat], list[SourceStat]]:
    """Build the stale/empty diagnostics from stored fetch_runs plus this run.

    Deriving these from one run's results alone silently drops both blocks on a
    partial re-run such as --retry-failures, which only re-fetches the failed
    sources: the other ~66 sources are absent from that run, so every stale/empty
    signal — including the sources_empty line that flags a silently broken feed —
    vanishes from the report even though nothing about them changed.

    The db side alone is not enough either: it keys off fetch_runs.started_at,
    which is real wall-clock time, so a --date backfill of an earlier day finds
    nothing. Merging both keeps each one's blind spot covered, with this run
    winning on conflict since it is the fresher observation.
    """
    stale: dict[str, SourceStat] = {}
    empty: dict[str, SourceStat] = {}
    for row in db.source_stats_for_date(date):
        if row["status"] != "ok":
            continue
        fetched = row["items_fetched"] or 0
        if fetched == 0:
            empty[row["source"]] = SourceStat(row["source"], 0)
        elif row["net_new"] == 0:
            stale[row["source"]] = SourceStat(row["source"], fetched)
    for r in results:
        stale.pop(r.source_id, None)
        empty.pop(r.source_id, None)
        if not r.ok:
            continue
        if r.items_count() == 0:
            empty[r.source_id] = SourceStat(r.source_id, 0)
        elif r.net_new == 0:
            stale[r.source_id] = SourceStat(r.source_id, r.items_count())
    return list(stale.values()), list(empty.values())


def hydrate_item_content(items: list[Item], pool: ObservationPool | None, date: str) -> None:
    """Fill Item.content from the pool. Missing full text stays an excerpt."""
    if pool is None:
        return
    start, end = Database._utc_range_for_date(date)
    for item in items:
        row = pool.latest_content(item.canonical_url, start, end)
        if not row or not row.get("content"):
            continue
        meta = json.loads(row.get("metadata_json") or "{}")
        kind = meta.get("content_kind") or ""
        if kind not in {"post_text", "feed_content"}:
            continue
        item.content = row["content"]
        item.metadata = {**item.metadata, "content_kind": kind}


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(text)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None and os.path.exists(tmp_path):
            os.unlink(tmp_path)


def write_report(
    new_items: list[Item],
    failures: list[FetchResult],
    out_dir: Path,
    date: str,
    generated_at: datetime,
    stale: list[FetchResult] | None = None,
    resurface_items: list[Item] | None = None,
    empty: list[FetchResult] | None = None,
    radar_markdown: str | None = None,
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    md = render_file(
        date=date,
        generated_at=generated_at,
        items=new_items,
        failures=failures,
        stale=stale,
        resurface_items=resurface_items,
        empty=empty,
        radar_markdown=radar_markdown,
    )
    out_path = out_dir / f"{date}.md"
    _atomic_write_text(out_path, md)
    return out_path
