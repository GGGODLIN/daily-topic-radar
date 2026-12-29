"""CLI entrypoint: `uv run python -m social_info [--flags]`."""
import argparse
import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

from social_info import known_issues
from social_info.config import load_config
from social_info.db import Database
from social_info.fetchers.base import Item
from social_info.free_radar import render_report as render_free_radar_report
from social_info.markdown import render_item, splice_radar_section
from social_info.observation_pool import ObservationPool
from social_info.pipeline import (
    hydrate_item_content,
    resolve_resurface_items,
    resolve_stale_and_empty,
    run_pipeline,
    write_report,
)
from social_info.redact import redact_text
from social_info.topic_radar import (
    RadarHistory,
    analyze,
    load_radar_config,
    render_radar_markdown,
    write_radar_reports,
)

TAIPEI = timezone(timedelta(hours=8))


def _row_to_item(row: dict) -> Item:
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
    )


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Daily AI raw aggregator")
    p.add_argument("--config", type=Path, default=Path("sources.yml"))
    p.add_argument("--db", type=Path, default=Path("state.db"))
    p.add_argument("--reports", type=Path, default=Path("reports"))
    p.add_argument(
        "--source",
        type=str,
        default=None,
        help="comma-separated source ids to run (default: all enabled)",
    )
    p.add_argument(
        "--date",
        type=str,
        default=None,
        help="YYYY-MM-DD (Asia/Taipei) for output filename; default = today",
    )
    p.add_argument("--dry-run", action="store_true", help="don't write db / .md")
    p.add_argument(
        "--smoke",
        action="store_true",
        help="real API, print 3 items per source, no write; sources still fetch (and may bill) as usual",
    )
    p.add_argument(
        "--retry-failures",
        action="store_true",
        help="re-run only sources whose most recent fetch_run was a failure",
    )
    p.add_argument("--pool", type=Path, default=Path("data/topic-pool.db"))
    p.add_argument("--radar-config", type=Path, default=Path("topic-radar.yml"))
    p.add_argument(
        "--analyze-pool",
        action="store_true",
        help="analyze the local pool and splice the radar into the day's raw report",
    )
    p.add_argument(
        "--seed-pool",
        action="store_true",
        help="with --analyze-pool, copy today's state.db excerpts into the pool",
    )
    return p.parse_args()


def _free_radar_markdown(config, date: str) -> str:
    sections = []
    for source in config.enabled_sources():
        if source.type != "new_term_radar":
            continue
        report_path = Path(source.params.get("report_dir", "reports/new-term-radar")) / f"{date}.json"
        if report_path.exists():
            try:
                payload = json.loads(report_path.read_text(encoding="utf-8"))
                rendered = render_free_radar_report(payload)
            except (OSError, json.JSONDecodeError, ValueError, TypeError, AttributeError):
                continue
            sections.append(redact_text(rendered))
    return "\n\n".join(sections)


def _run_radar(args: argparse.Namespace, db: Database, date: str, raw_path: Path) -> Path:
    with ObservationPool(args.pool) as pool:
        if args.seed_pool:
            pool.seed_from_database(db, date, load_config(args.config))
        history = RadarHistory(args.pool.parent / "topic-radar.json")
        report = analyze(pool, load_radar_config(args.radar_config), history, date)
        write_radar_reports(report, args.reports / "topic-radar")
        radar_md = render_radar_markdown(report)
        free_md = _free_radar_markdown(load_config(args.config), date)
        if free_md:
            radar_md += "\n\n" + free_md
        if raw_path.exists():
            raw_path.write_text(
                splice_radar_section(raw_path.read_text(encoding="utf-8"), radar_md),
                encoding="utf-8",
            )
        else:
            rows = db.items_for_date(date)
            items = [_row_to_item(row) for row in rows]
            hydrate_item_content(items, pool, date)
            resurface = resolve_resurface_items(db, db.resurfaced_item_ids_for_date(date))
            hydrate_item_content(resurface, pool, date)
            stale, empty = resolve_stale_and_empty(db, date, [])
            write_report(
                items, [], args.reports, date, datetime.now(TAIPEI),
                stale=stale, resurface_items=resurface, empty=empty,
                radar_markdown=radar_md,
            )
    return raw_path


async def _main() -> int:
    args = _parse_args()
    if args.analyze_pool:
        with Database(args.db) as db:
            db.init_schema()
            date = args.date or datetime.now(TAIPEI).strftime("%Y-%m-%d")
            out = _run_radar(args, db, date, args.reports / f"{date}.md")
            print(f"Analyzed pool into {out}")
            return 0
    config = load_config(args.config)
    db = Database(args.db)
    pool: ObservationPool | None = None
    try:
        db.init_schema()

        only_sources = [s.strip() for s in args.source.split(",")] if args.source else None
        if args.retry_failures:
            enabled_ids = {s.id for s in config.enabled_sources()}
            retry_targets = [s for s in db.last_failed_sources() if s in enabled_ids]
            if not retry_targets:
                print("No sources to retry — every enabled source's last run was successful.")
                return 0
            only_sources = retry_targets
            print(f"Retrying {len(retry_targets)} failed source(s): {', '.join(retry_targets)}")
        limit_per_source = 3 if args.smoke else None
        dry_run = args.dry_run or args.smoke
        if dry_run and any(
            source.type == "new_term_radar" and (only_sources is None or source.id in only_sources)
            for source in config.enabled_sources()
        ):
            print("Skipped free_radar in dry-run/smoke: its comparison snapshots must not be updated.")

        pool = None if dry_run else ObservationPool(args.pool)
        new_items, results, resurface_ids = await run_pipeline(
            config,
            db,
            only_sources=only_sources,
            dry_run=dry_run,
            limit_per_source=limit_per_source,
            pool=pool,
            target_date=args.date,
        )
        failures = [r for r in results if not r.ok]

        if args.smoke:
            print("--- SMOKE RUN ---")
            print(
                f"Sources requested: {len(results)}, "
                f"succeeded: {len(results) - len(failures)}"
            )
            for it in new_items[:30]:
                print(render_item(it))
            for f in failures:
                print(f"FAILED: {f.source_id}: {f.error}")
            return 0

        if dry_run:
            print(f"DRY-RUN: {len(new_items)} new items, {len(failures)} failures")
            return 0

        now_tw = datetime.now(TAIPEI)
        date = args.date or now_tw.strftime("%Y-%m-%d")
        rows = db.items_for_date(date)
        all_items_today = [_row_to_item(r) for r in rows]
        # Rendering reads the whole day back out of the db rather than from this run's
        # results, so re-rendering a date is idempotent regardless of which sources the
        # run touched. --retry-failures only re-fetches the failed sources; deriving
        # these three from run scope made the second render of a day drop every 🔁
        # entry and both diagnostic blocks. failures stays run-scoped on purpose: a
        # source that just succeeded on retry is genuinely no longer failing.
        #
        # Both sides are merged rather than swapped: the db recomputation covers what a
        # partial re-run no longer sees, and this run's own ids cover the first render
        # of the day (last_surfaced_at is only stamped further down) and --date
        # backfills (where the db side keys off wall-clock time and finds nothing).
        resurface_items = resolve_resurface_items(
            db, sorted(set(resurface_ids) | set(db.resurfaced_item_ids_for_date(date)))
        )
        stale, empty = resolve_stale_and_empty(db, date, results)
        hydrate_item_content(all_items_today, pool, date)
        hydrate_item_content(resurface_items, pool, date)
        radar_md = None
        if pool is not None:
            history = RadarHistory(args.pool.parent / "topic-radar.json")
            report = analyze(pool, load_radar_config(args.radar_config), history, date)
            write_radar_reports(report, args.reports / "topic-radar")
            radar_md = render_radar_markdown(report)
            free_md = _free_radar_markdown(config, date)
            if free_md:
                radar_md += "\n\n" + free_md
        out = write_report(
            all_items_today, failures, args.reports, date, now_tw,
            stale=stale, resurface_items=resurface_items, empty=empty,
            radar_markdown=radar_md,
        )
        db.update_last_surfaced_at(resurface_ids)

        enabled_ids = {s.id for s in config.enabled_sources()}
        issues = [i for i in db.current_known_issues() if i["source"] in enabled_ids]
        empty_ids = [sid for sid in db.current_empty_sources() if sid in enabled_ids]
        last_data = db.last_nonempty_ok_at(empty_ids)
        empty_entries = [{"source": sid, "last_data_at": last_data.get(sid)} for sid in empty_ids]
        issues_path = known_issues.write(issues, Path("."), now_tw, empty_entries)
        db.compact()

        print(
            f"Wrote {out} ({len(all_items_today)} items rendered, "
            f"{len(new_items)} new this run, {len(resurface_items)} resurfaced, "
            f"{len(failures)} failures)"
        )
        print(f"Wrote {issues_path} ({len(issues)} known issue(s))")
        return 0
    finally:
        if pool is not None:
            pool.close()
        db.close()


def main() -> None:
    load_dotenv()
    raise SystemExit(asyncio.run(_main()))


if __name__ == "__main__":
    main()
