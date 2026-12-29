"""SQLite layer for items + fetch_runs."""
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from social_info._time import utcnow
from social_info.redact import redact_row, redact_text

TAIPEI = timezone(timedelta(hours=8))

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY,
    url TEXT NOT NULL,
    canonical_url TEXT NOT NULL,
    title TEXT NOT NULL,
    title_hash TEXT NOT NULL,
    source TEXT NOT NULL,
    source_handle TEXT,
    source_tier INTEGER,
    posted_at TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    author TEXT,
    excerpt TEXT,
    language TEXT,
    engagement_json TEXT,
    also_appeared_in TEXT,
    comments_json TEXT,
    last_surfaced_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_items_title_hash ON items(title_hash);
CREATE INDEX IF NOT EXISTS idx_items_posted_at ON items(posted_at);
CREATE INDEX IF NOT EXISTS idx_items_fetched_at ON items(fetched_at);

CREATE TABLE IF NOT EXISTS fetch_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    status TEXT,
    items_fetched INTEGER,
    error TEXT,
    error_class TEXT,
    attempts INTEGER,
    net_new INTEGER
);
CREATE INDEX IF NOT EXISTS idx_fetch_runs_source ON fetch_runs(source);
CREATE INDEX IF NOT EXISTS idx_fetch_runs_started ON fetch_runs(started_at);
"""


class Database:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.conn = sqlite3.connect(str(self.path), timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout = 30000")
        self._tx_depth = 0
        self._savepoint_seq = 0

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _maybe_commit(self) -> None:
        if self._tx_depth == 0:
            self.conn.commit()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        outermost = self._tx_depth == 0 and not self.conn.in_transaction
        sp_name: str | None = None
        if outermost:
            self.conn.execute("BEGIN IMMEDIATE")
        else:
            self._savepoint_seq += 1
            sp_name = f"sp_{self._savepoint_seq}"
            self.conn.execute(f"SAVEPOINT {sp_name}")
        self._tx_depth += 1
        try:
            yield
        except BaseException:
            self._tx_depth -= 1
            if outermost:
                if self.conn.in_transaction:
                    self.conn.rollback()
            elif sp_name is not None:
                self.conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                self.conn.execute(f"RELEASE SAVEPOINT {sp_name}")
            raise
        else:
            self._tx_depth -= 1
            if outermost:
                if self.conn.in_transaction:
                    self.conn.commit()
            elif sp_name is not None:
                self.conn.execute(f"RELEASE SAVEPOINT {sp_name}")

    def init_schema(self) -> None:
        if self._tx_depth > 0:
            raise RuntimeError("init_schema() cannot be called inside an active transaction")
        self.conn.executescript(SCHEMA)
        existing_cols = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(fetch_runs)")
        }
        if "error_class" not in existing_cols:
            self.conn.execute("ALTER TABLE fetch_runs ADD COLUMN error_class TEXT")
        if "attempts" not in existing_cols:
            self.conn.execute("ALTER TABLE fetch_runs ADD COLUMN attempts INTEGER")
        if "net_new" not in existing_cols:
            self.conn.execute("ALTER TABLE fetch_runs ADD COLUMN net_new INTEGER")

        existing_item_cols = {
            row["name"]
            for row in self.conn.execute("PRAGMA table_info(items)")
        }
        if "comments_json" not in existing_item_cols:
            self.conn.execute("ALTER TABLE items ADD COLUMN comments_json TEXT")

        if "last_surfaced_at" not in existing_item_cols:
            self.conn.execute("ALTER TABLE items ADD COLUMN last_surfaced_at TEXT")
            self.conn.execute(
                "UPDATE items SET last_surfaced_at = posted_at "
                "WHERE last_surfaced_at IS NULL"
            )

        self.conn.commit()

    def has_item_id(self, item_id: str) -> bool:
        cur = self.conn.execute("SELECT 1 FROM items WHERE id = ? LIMIT 1", (item_id,))
        return cur.fetchone() is not None

    def find_by_title_hash(self, title_hash: str) -> dict[str, Any] | None:
        cur = self.conn.execute(
            "SELECT * FROM items WHERE title_hash = ? LIMIT 1", (title_hash,)
        )
        row = cur.fetchone()
        return dict(row) if row else None

    def insert_item(self, row: dict[str, Any]) -> None:
        # Second guard for callers that build rows without going through the pipeline fetch path.
        row = redact_row(row)
        cols = ",".join(row.keys())
        placeholders = ",".join("?" for _ in row)
        self.conn.execute(
            f"INSERT OR IGNORE INTO items ({cols}) VALUES ({placeholders})",
            tuple(row.values()),
        )
        self._maybe_commit()

    def update_also_appeared_in(self, item_id: str, also_appeared_in_json: str) -> None:
        self.conn.execute(
            "UPDATE items SET also_appeared_in = ? WHERE id = ?",
            (redact_text(also_appeared_in_json), item_id),
        )
        self._maybe_commit()

    def update_last_surfaced_at(self, item_ids: list[str]) -> None:
        if not item_ids:
            return
        now = utcnow().isoformat()
        self.conn.executemany(
            "UPDATE items SET last_surfaced_at = ? WHERE id = ?",
            [(now, item_id) for item_id in item_ids],
        )
        self._maybe_commit()

    def get_items_by_ids(self, item_ids: list[str]) -> list[dict[str, Any]]:
        if not item_ids:
            return []
        placeholders = ",".join("?" for _ in item_ids)
        cur = self.conn.execute(
            f"SELECT * FROM items WHERE id IN ({placeholders})", item_ids
        )
        return [dict(row) for row in cur.fetchall()]

    def log_fetch_run(
        self,
        source: str,
        started_at: datetime,
        ended_at: datetime,
        status: str,
        items_fetched: int,
        error: str,
        error_class: str = "",
        attempts: int = 1,
        net_new: int | None = None,
    ) -> None:
        self.conn.execute(
            "INSERT INTO fetch_runs "
            "(source, started_at, ended_at, status, items_fetched, error, error_class, attempts, net_new) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                source,
                started_at.isoformat(),
                ended_at.isoformat(),
                status,
                items_fetched,
                error,
                error_class,
                attempts,
                net_new,
            ),
        )
        self._maybe_commit()

    @staticmethod
    def _utc_range_for_date(date: str) -> tuple[str, str]:
        """Translate an Asia/Taipei date (YYYY-MM-DD) to a naive-UTC half-open range.

        Timestamps are stored as naive UTC. Without this translation, same-day
        re-runs at different wall clock times yield different batches: launchd at
        06:05 CST writes rows with UTC date = previous day; a manual re-run after
        08:00 CST queries UTC = today and gets nothing.
        """
        day_start = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=TAIPEI)
        start_utc = day_start.astimezone(UTC).replace(tzinfo=None).isoformat()
        end_utc = (
            (day_start + timedelta(days=1))
            .astimezone(UTC)
            .replace(tzinfo=None)
            .isoformat()
        )
        return start_utc, end_utc

    def items_for_date(self, date: str) -> list[dict[str, Any]]:
        """Return items fetched during the given Asia/Taipei date (YYYY-MM-DD)."""
        start_utc, end_utc = self._utc_range_for_date(date)
        cur = self.conn.execute(
            "SELECT * FROM items WHERE fetched_at >= ? AND fetched_at < ? "
            "ORDER BY posted_at DESC",
            (start_utc, end_utc),
        )
        return [dict(r) for r in cur]

    def resurfaced_item_ids_for_date(self, date: str) -> list[str]:
        """Return IDs of items surfaced on the given date that were fetched earlier.

        Recomputed from stored state rather than from one run's in-memory result,
        so a partial re-run (e.g. --retry-failures, which only re-fetches failed
        sources) still renders the full 🔁 set. Deriving this from run scope drops
        every resurfaced entry on the second render of the same day, because
        update_last_surfaced_at() already ran during the first one.
        """
        start_utc, end_utc = self._utc_range_for_date(date)
        cur = self.conn.execute(
            "SELECT id FROM items "
            "WHERE last_surfaced_at >= ? AND last_surfaced_at < ? AND fetched_at < ? "
            "ORDER BY posted_at DESC",
            (start_utc, end_utc, start_utc),
        )
        return [r["id"] for r in cur]

    def source_stats_for_date(self, date: str) -> list[dict[str, Any]]:
        """Return each source's latest fetch_run of the given date.

        Same motivation as resurfaced_item_ids_for_date: the stale/empty
        diagnostics must reflect every source seen that day, not just the subset
        a partial re-run happened to touch.
        """
        start_utc, end_utc = self._utc_range_for_date(date)
        cur = self.conn.execute(
            "SELECT source, status, items_fetched, net_new FROM fetch_runs "
            "WHERE id IN ("
            "  SELECT MAX(id) FROM fetch_runs "
            "  WHERE started_at >= ? AND started_at < ? GROUP BY source"
            ")",
            (start_utc, end_utc),
        )
        return [dict(r) for r in cur]

    def last_failed_sources(self) -> list[str]:
        """Return source IDs whose most recent fetch_run was a failure.

        For each source, looks at its latest fetch_run row; if status != 'ok'
        the source ID is included. Sources that succeeded last (even if
        previously failed) are excluded.
        """
        cur = self.conn.execute(
            "SELECT source, status FROM fetch_runs "
            "WHERE id IN (SELECT MAX(id) FROM fetch_runs GROUP BY source) "
            "AND status != 'ok'"
        )
        return [r["source"] for r in cur]

    def current_known_issues(self) -> list[dict[str, Any]]:
        """For each source, return aggregated state if its last run was a failure.

        Returns a list of dicts: {source, last_error, last_error_class,
        last_attempts, last_failed_at, last_ok_at, consecutive_fail_runs}.
        Sources whose latest run succeeded are excluded.
        """
        cur = self.conn.execute(
            """
            SELECT source, status, error, error_class, attempts, started_at
            FROM fetch_runs
            WHERE id IN (SELECT MAX(id) FROM fetch_runs GROUP BY source)
            AND status != 'ok'
            """
        )
        issues: list[dict[str, Any]] = []
        for row in cur.fetchall():
            source = row["source"]
            last_ok = self.conn.execute(
                "SELECT id, started_at FROM fetch_runs "
                "WHERE source = ? AND status = 'ok' ORDER BY id DESC LIMIT 1",
                (source,),
            ).fetchone()
            last_ok_at = last_ok["started_at"] if last_ok else None
            if last_ok:
                consecutive = self.conn.execute(
                    "SELECT COUNT(*) AS n FROM fetch_runs "
                    "WHERE source = ? AND id > ? AND status != 'ok'",
                    (source, last_ok["id"]),
                ).fetchone()["n"]
            else:
                consecutive = self.conn.execute(
                    "SELECT COUNT(*) AS n FROM fetch_runs "
                    "WHERE source = ? AND status != 'ok'",
                    (source,),
                ).fetchone()["n"]
            issues.append(
                {
                    "source": source,
                    "last_error": row["error"] or "",
                    "last_error_class": row["error_class"] or "",
                    "last_attempts": row["attempts"] or 1,
                    "last_failed_at": row["started_at"],
                    "last_ok_at": last_ok_at,
                    "consecutive_fail_runs": consecutive,
                }
            )
        return issues

    def current_empty_sources(self) -> list[str]:
        """Return source IDs whose most recent fetch_run succeeded with 0 items.

        Unlike source_stats_for_date, this ignores the report date, so a partial
        run or a --date backfill neither drops nor revives a source.
        """
        cur = self.conn.execute(
            "SELECT source FROM fetch_runs "
            "WHERE id IN (SELECT MAX(id) FROM fetch_runs GROUP BY source) "
            "AND status = 'ok' AND COALESCE(items_fetched, 0) = 0"
        )
        return [r["source"] for r in cur]

    def last_nonempty_ok_at(self, sources: list[str]) -> dict[str, str]:
        """Latest started_at per source among successful runs that fetched at least one item."""
        if not sources:
            return {}
        placeholders = ",".join("?" * len(sources))
        cur = self.conn.execute(
            "SELECT source, MAX(started_at) AS last_at FROM fetch_runs "
            f"WHERE status = 'ok' AND items_fetched > 0 AND source IN ({placeholders}) "
            "GROUP BY source",
            sources,
        )
        return {row["source"]: row["last_at"] for row in cur.fetchall()}

    def recent_fetch_runs(self, days: int = 7) -> list[dict[str, Any]]:
        since = (utcnow() - timedelta(days=days)).isoformat()
        cur = self.conn.execute(
            "SELECT * FROM fetch_runs WHERE started_at >= ? ORDER BY started_at DESC",
            (since,),
        )
        return [dict(r) for r in cur]

    def compact(
        self,
        *,
        retain_days: int = 35,
        full_excerpt_days: int = 3,
        max_excerpt_chars: int = 200,
        now: datetime | None = None,
    ) -> dict[str, int]:
        """Keep state.db bounded below GitHub's 100 MiB file limit.

        Full multi-kilobyte excerpts (e.g. LINUX DO opening posts) are only
        needed when re-rendering the current or recent day's raw report; older
        rows only need dedup keys and a short excerpt for 30-day resurface.
        """
        if self._tx_depth > 0:
            raise RuntimeError("compact() cannot be called inside an active transaction")
        ref = now or utcnow()
        retain_cutoff = (ref - timedelta(days=retain_days)).isoformat()
        full_cutoff = (ref - timedelta(days=full_excerpt_days)).isoformat()

        del_items = self.conn.execute(
            "DELETE FROM items "
            "WHERE COALESCE(last_surfaced_at, fetched_at, posted_at) < ?",
            (retain_cutoff,),
        ).rowcount

        trimmed_items = self.conn.execute(
            "UPDATE items "
            "SET excerpt = SUBSTR(excerpt, 1, ?), comments_json = '[]' "
            "WHERE fetched_at < ? "
            "AND COALESCE(last_surfaced_at, fetched_at) < ? "
            "AND (LENGTH(excerpt) > ? OR (comments_json IS NOT NULL AND comments_json NOT IN ('', '[]')))",
            (max_excerpt_chars, full_cutoff, full_cutoff, max_excerpt_chars),
        ).rowcount

        del_runs = self.conn.execute(
            "DELETE FROM fetch_runs "
            "WHERE started_at < ? "
            "AND status = 'ok' "
            "AND id NOT IN (SELECT MAX(id) FROM fetch_runs WHERE status = 'ok' GROUP BY source) "
            "AND id NOT IN (SELECT MAX(id) FROM fetch_runs GROUP BY source)",
            (retain_cutoff,),
        ).rowcount

        self.conn.commit()
        self.conn.execute("VACUUM")
        return {
            "deleted_items": del_items,
            "trimmed_items": trimmed_items,
            "deleted_runs": del_runs,
        }

    def close(self) -> None:
        self.conn.close()
