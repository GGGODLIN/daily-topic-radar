"""Mask credential-shaped tokens before anything is stored or rendered.

Why this exists: the aggregator stores social posts verbatim, and on 2026-10-17 a
LINUX DO post carried the author's own VolcEngine Ark key. GitHub push protection
(the repo is public) blocked the 06:00 commit, so the whole day's data stayed
local and nothing told anyone until the daily-local closeout noticed.

Patterns are deliberately narrow (provider prefix + length) rather than
entropy-based: a false positive costs one token inside a digest quote, a false
negative costs a blocked push. detect-secrets / gitleaks would do this better but
add a dependency and a baseline file to a launchd job that only needs a regex.
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Any

from social_info.fetchers.base import FetchResult, Item

_KINDS: tuple[tuple[str, str], ...] = (
    ("ark", r"ark-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?:-[0-9a-z]{3,})?"),
    # OpenAI / Anthropic / DeepSeek / Moonshot all use sk-… with optional vendor infix (sk-ant-, sk-proj-).
    ("sk", r"sk-[A-Za-z0-9_-]{20,}"),
    ("aws", r"AKIA[0-9A-Z]{16}"),
    ("github", r"gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,}"),
    ("google", r"AIza[0-9A-Za-z_-]{35}"),
    # 2026-12-11: a LINUX DO post shared harness OAuth client id/secret pairs; GitHub push
    # protection flags both halves, so the client id is masked too even though it is public-ish.
    ("google_oauth_client", r"[0-9]{6,}-[a-z0-9]{32}\.apps\.googleusercontent\.com"),
    ("google_oauth_secret", r"GOCSPX-[A-Za-z0-9_-]{20,}"),
    ("google_oauth_refresh", r"1//0[A-Za-z0-9_-]{30,}"),
    ("slack", r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    ("stripe", r"[sr]k_live_[0-9a-zA-Z]{24,}"),
    ("groq", r"gsk_[A-Za-z0-9]{20,}"),
    ("hf", r"hf_[A-Za-z0-9]{30,}"),
    ("jwt", r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
)

# sk-… keeps hyphen in look-around so ordinary hyphenated slugs (e.g. "non-sk-…") do not
# match inside prose; vendor-prefixed sk-proj-/sk-ant- tokens and distinct vendor prefixes
# still match after a hyphen (e.g. "tag-sk-proj-…", "user-ghp_…").
def _wrap_kind(kind: str, pattern: str) -> str:
    if kind == "sk":
        return (
            rf"(?P<{kind}>(?:(?<![A-Za-z0-9_-]){pattern}"
            r"|(?<![A-Za-z0-9_])sk-(?:proj|ant|svcacct|admin)-(?=[A-Za-z0-9_-]*[A-Z0-9])[A-Za-z0-9_-]{20,}))"
            r"(?![A-Za-z0-9_-])"
        )
    return rf"(?<![A-Za-z0-9_])(?P<{kind}>{pattern})(?![A-Za-z0-9_])"


_TOKEN_RE = re.compile("|".join(_wrap_kind(kind, pattern) for kind, pattern in _KINDS))


def _replacement(match: re.Match[str]) -> str:
    kind = match.lastgroup or "token"
    return f"[REDACTED-KEY:{kind}]"


def redact_text(text: str) -> str:
    if not text:
        return text
    return _TOKEN_RE.sub(_replacement, text)


def _redact_value(value: Any, *, skip_keys: frozenset[str] = frozenset()) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return _redact_mapping_values(value, skip_keys=skip_keys)
    if isinstance(value, list):
        return [_redact_value(elem, skip_keys=skip_keys) for elem in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(elem, skip_keys=skip_keys) for elem in value)
    return value


def _redact_mapping_values(
    mapping: dict[str, Any], *, skip_keys: frozenset[str] = frozenset()
) -> dict[str, Any]:
    return {
        key: value if key in skip_keys else _redact_value(value, skip_keys=skip_keys)
        for key, value in mapping.items()
    }


def redact_item(item: Item) -> Item:
    # Leave url and canonical_url untouched: sk-[A-Za-z0-9_-]{20,} matches ordinary
    # news slugs such as "sk-hynix-hbm4-production-2026", which would collapse
    # distinct articles onto one L1 SHA-1 id and break rendered links.
    return replace(
        item,
        title=redact_text(item.title),
        author=redact_text(item.author),
        excerpt=redact_text(item.excerpt),
        content=redact_text(item.content),
        also_appeared_in=[
            _redact_mapping_values(entry, skip_keys=frozenset({"url"}))
            for entry in item.also_appeared_in
        ],
        comments=[_redact_mapping_values(comment) for comment in item.comments],
        metadata=_redact_mapping_values(item.metadata),
    )


def redact_result(result: FetchResult) -> FetchResult:
    items = [redact_item(item) for item in result.items] if result.items else result.items
    error = redact_text(result.error) if result.error else result.error
    if items is result.items and error == result.error:
        return result
    return replace(result, items=items, error=error)


def redact_row(row: dict[str, Any]) -> dict[str, Any]:
    return _redact_mapping_values(row)
