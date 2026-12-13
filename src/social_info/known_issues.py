"""Auto-generate KNOWN_ISSUES.md from db.current_known_issues() output.

Two tiers:
- 🚨 user action required — likely VPN / API key / actor schema, retry won't help
- 🪦 stable failures (≥7 consecutive failed runs since last ok)
- ⏳ transient (still failing after auto-retry exhausted) — retry next run
"""
from __future__ import annotations

import os
import tempfile
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

TAIPEI = timezone(timedelta(hours=8))

_REDDIT_HINT = (
    "fetcher 抓 arctic-shift.photon-reddit.com/api/posts/search（Reddit 已於 2026-11-13 永久終止原生 RSS、"
    "官方公開 API 亦已關申請）。若回 422（ArcticShiftOverloadError，fetcher 已自動縮半單頁 limit（下限 25）重試最多 2 次仍過載，同一 process 內的後續重試沿用縮後 limit）"
    "或 429/5xx，多半是 Arctic Shift 上游限流、過載或維護，稍後跑 "
    "`uv run python -m social_info --retry-failures` 補抓；若持續不可用需改評估 Apify 備援或停用來源。"
)

_TWITTER_HINT = (
    "X 失敗看 error 文字分辨：(1)「0 usable tweets」= ScrapeBadger 有回列，但沒有可解析推文"
    "（mock_tweet，或缺少 id / username / text；正常無推文的 status=empty/no_results 已視為空集）。"
    "不是 Kaito 為湊最低收費塞的假資料，fetcher 也不會改打第二種 query。(2) 單一 handle 逾時或 HTTP 失敗"
    "會保留其餘已抓完推文並中止整包重試；401/402/403 立即停止剩餘 handle；連續 HTTP 400（常見為"
    "上游限流導致 actor 失敗）達門檻會跨 source 熔斷停轟，先確認 error 細節與上游恢復再補跑。"
    "每個 handle 各一發，已經打出去的不退費，不要盲目重跑整包。"
)

ACTION_HINTS: dict[str, str] = {
    "reddit_localllama": _REDDIT_HINT,
    "reddit_claudeai": _REDDIT_HINT,
    "reddit_openai": _REDDIT_HINT,
    "reddit_singularity": _REDDIT_HINT,
    "reddit_machinelearning": _REDDIT_HINT,
    "threads_keyword": "Apify actor 計費不受 maxItemsPerKeyword 限制（估約 $94/月），預設停用；啟用前先確認配額。",
    "twitter_tier1": _TWITTER_HINT,
    "twitter_tier2": _TWITTER_HINT,
    "twitter_radar": _TWITTER_HINT,
    "twitter_practitioners": _TWITTER_HINT,
    "twitter_anthropic": _TWITTER_HINT,
    "twitter_matt": _TWITTER_HINT,
    "twitter_poteto": _TWITTER_HINT,
}

DEFAULT_HINTS: dict[str, str] = {
    "user_action_required": "401/403 — 多半是 VPN / API key / 認證問題，需要你介入。",
    "persistent_error": "4xx 持續錯誤 — 多半是 source schema / API 變更，需要你介入更新 fetcher。",
    "transient": "暫時性錯誤 — 自動 retry 用完仍失敗，下次 run 會再試。",
}

HEADER_TMPL = (
    "# Known Issues — auto-updated by social_info pipeline\n\n"
    "> Last updated: {ts} (Asia/Taipei)\n"
    "> 來源 source 上次 fetch 失敗的最終狀態。pipeline 已自動 retry transient errors，"
    "出現在這裡的代表 retry 配額耗盡或屬於需要人介入的類別。\n\n"
)


def _format_iso(ts: str | None) -> str:
    if not ts:
        return "（無紀錄）"
    try:
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(TAIPEI).strftime("%Y-%m-%d %H:%M CST")
    except (ValueError, TypeError):
        return ts


def _hint_for(source: str, error_class: str) -> str:
    return ACTION_HINTS.get(source) or DEFAULT_HINTS.get(error_class, "")


def _issue_line(issue: dict[str, Any]) -> str:
    source = issue["source"]
    err = " ".join((issue["last_error"] or "(no error message)").splitlines()).strip()
    last_ok = _format_iso(issue.get("last_ok_at"))
    consecutive = issue.get("consecutive_fail_runs", 1)
    attempts = issue.get("last_attempts", 1)
    klass = issue.get("last_error_class") or "transient"
    hint = _hint_for(source, klass)
    return (
        f"- **{source}** ({klass}) — {err}\n"
        f"  - last ok: {last_ok} · consecutive fails: {consecutive} · last attempts: {attempts}\n"
        f"  - → {hint}\n"
    )


def render(issues: list[dict[str, Any]], generated_at: datetime) -> str:
    user_action: list[dict[str, Any]] = []
    persistent: list[dict[str, Any]] = []
    transient: list[dict[str, Any]] = []
    stable: list[dict[str, Any]] = []

    STABLE_THRESHOLD = 7
    for issue in issues:
        klass = issue.get("last_error_class") or "transient"
        if klass == "user_action_required":
            user_action.append(issue)
            continue
        if issue.get("consecutive_fail_runs", 0) >= STABLE_THRESHOLD:
            stable.append(issue)
        elif klass == "persistent_error":
            persistent.append(issue)
        else:
            transient.append(issue)

    if generated_at.tzinfo is None:
        generated_at = generated_at.replace(tzinfo=UTC)
    parts: list[str] = [HEADER_TMPL.format(ts=generated_at.astimezone(TAIPEI).strftime("%Y-%m-%d %H:%M"))]

    if not issues:
        parts.append("✅ 所有 source 上次 fetch 都成功，沒有需要處理的 issue。\n")
        return "".join(parts)

    if user_action:
        parts.append(f"## 🚨 User action required ({len(user_action)})\n\n")
        parts.extend(_issue_line(i) for i in user_action)
        parts.append("\n")

    if persistent:
        parts.append(f"## 🛠 Persistent error — fetcher 需要更新 ({len(persistent)})\n\n")
        parts.extend(_issue_line(i) for i in persistent)
        parts.append("\n")

    if stable:
        parts.append(f"## 🪦 Stable failures (≥7 連續失敗) ({len(stable)})\n\n")
        parts.extend(_issue_line(i) for i in stable)
        parts.append("\n")

    if transient:
        parts.append(f"## ⏳ Transient — retry 用完仍失敗、下次 run 會再試 ({len(transient)})\n\n")
        parts.extend(_issue_line(i) for i in transient)
        parts.append("\n")

    return "".join(parts)


def write(issues: list[dict[str, Any]], out_dir: Path, generated_at: datetime) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "KNOWN_ISSUES.md"
    content = render(issues, generated_at)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=out_dir,
            prefix=f".{out_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, out_path)
        tmp_path = None
    finally:
        if tmp_path is not None and os.path.exists(tmp_path):
            os.unlink(tmp_path)
    return out_path
