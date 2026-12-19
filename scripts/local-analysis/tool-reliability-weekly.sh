#!/bin/bash
# tool-reliability-weekly.sh — /daily-local workflow 的 tool-reliability channel（2026-08-01 建）。
#
# kind: 'shell'——**刻意零 LLM**。這支只做確定性統計（tool_use_id 配對 + 週聚合 + 週對週差），
# 沒有任何需要判斷的環節。同領域的 skill-collision / skill-trigger-health 也是這個路線。
#
# 每次執行都全量重算（session jsonl 會持續追加，增量會雙重計數）；輸出蓋寫同一個 jsonl。

set -euo pipefail
S="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=scripts/local-analysis/ccsi-skip-notice.sh
source "$S/ccsi-skip-notice.sh"

DATE="${LOCAL_ANALYSIS_DATE:-$(date +%Y-%m-%d)}"
OUT_DIR="${TOOL_RELIABILITY_OUT_DIR:-/Users/linhancheng/code/social-info/reports/local-analysis}"
OUT="${TOOL_RELIABILITY_OUT:-$OUT_DIR/$DATE-tool-reliability.md}"
mkdir -p "$(dirname "$OUT")"

TMP="$(mktemp "$(dirname "$OUT")/.tool-reliability.XXXXXX")"
trap 'rm -f "$TMP"' EXIT
if detail="$(python3 "$S/tool-reliability-extract.py" 2>&1 >/dev/null)"; then
  if [ -n "$detail" ]; then printf '%s\n' "$detail" >&2; fi
  python3 "$S/tool-reliability-extract.py" --report > "$TMP"
else
  rc=$?
  if [ "$rc" -ne 3 ]; then
    if [ -n "$detail" ]; then printf '%s\n' "$detail" >&2; fi
    exit "$rc"
  fi
  # Rendering the old JSONL here would publish stale statistics after a skipped extraction.
  ccsi_skip_notice "$detail" > "$TMP"
fi
mv "$TMP" "$OUT"
trap - EXIT
