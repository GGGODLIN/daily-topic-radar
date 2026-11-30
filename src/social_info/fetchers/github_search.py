"""GitHub search API fetcher — repositories by description + name + topic.

Discovery-oriented complement to github_trending (which only shows
rising-period repos). Uses `gh api` CLI wrapper for auth (reuses existing
`gh auth` token, no separate credential management).
"""
import asyncio
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from social_info._time import parse_iso_utc, utcnow
from social_info.config import SourceConfig
from social_info.fetchers.base import Item
from social_info.url_utils import canonical_url

_DATE_TEMPLATE_RE = re.compile(r"\{(\d+)d\}")


def _substitute_template(query: str, now: datetime | None = None) -> str:
    """Replace {Nd} with (now - N days) in YYYY-MM-DD format."""
    now = now or utcnow()

    def repl(match: re.Match) -> str:
        days = int(match.group(1))
        target = now - timedelta(days=days)
        return target.strftime("%Y-%m-%d")

    return _DATE_TEMPLATE_RE.sub(repl, query)


def query_handle(query: str) -> str:
    return f"query:{query[:50]}"


def _gh_search(query: str, per_page: int = 30) -> dict[str, Any]:
    """Sync gh api call. Kept out of async path via asyncio.to_thread.

    Unencoded spaces in `q` make `gh api` hang indefinitely instead of
    erroring (verified 2026-07-09) — urlencode is required, not cosmetic.
    """
    qs = urlencode({"q": query, "per_page": per_page})
    result = subprocess.run(
        ["gh", "api", f"/search/repositories?{qs}"],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return json.loads(result.stdout)


async def fetch(source: SourceConfig, http=None) -> list[Item]:
    queries = source.params.get("queries", [])
    per_query_limit = source.params.get("per_query_limit", 30)

    now = utcnow()
    items: list[Item] = []
    seen_urls: set[str] = set()
    succeeded = 0
    last_exc: Exception | None = None

    for query_template in queries:
        query = _substitute_template(query_template, now=now)
        try:
            data = await asyncio.to_thread(_gh_search, query, per_query_limit)
            succeeded += 1

            raw_items = data.get("items") if isinstance(data, dict) else None
            if not isinstance(raw_items, list):
                continue
            for repo in raw_items:
                if not isinstance(repo, dict):
                    continue
                full_name = repo.get("full_name")
                url = repo.get("html_url")
                if not isinstance(full_name, str) or not full_name or not isinstance(url, str) or not url:
                    continue
                if url in seen_urls:
                    continue
                seen_urls.add(url)

                desc = str(repo.get("description") or "")
                pushed_at = parse_iso_utc(repo.get("pushed_at"), now)
                metadata = {"id": full_name}
                if repo.get("created_at"):
                    metadata["created_at"] = repo["created_at"]
                owner = repo.get("owner")
                owner_login = owner.get("login") if isinstance(owner, dict) else None
                author = str(owner_login or full_name.split("/")[0])
                try:
                    stars = int(repo.get("stargazers_count") or 0)
                except (TypeError, ValueError, OverflowError):
                    stars = 0

                items.append(Item(
                    title=full_name,
                    url=url,
                    canonical_url=canonical_url(url),
                    source="github_search",
                    source_handle=query_handle(query),
                    source_tier=source.tier,
                    posted_at=pushed_at,
                    fetched_at=now,
                    author=author,
                    excerpt=desc[:200],
                    language="en",
                    engagement={"stars": stars},
                    metadata={**metadata, "content_kind": "description"},
                ))
        except Exception as e:
            last_exc = e
            print(f"github_search query '{query}' failed: {e}", file=sys.stderr)
            continue

    if succeeded == 0 and last_exc is not None:
        raise last_exc
    return items
