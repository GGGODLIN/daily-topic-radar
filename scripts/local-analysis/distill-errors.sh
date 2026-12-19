#!/bin/bash
# distill-errors.sh — distill-weekly C 線的確定性前濾：把近 7 天 Claude Code 與 Codex session jsonl
# 的失敗工具呼叫機械抽成一份 digest，LLM 只讀 digest 不翻 raw jsonl。
# 抽取引擎 = ~/.claude/scripts/extract-errors.py（vendored 自 EveryInc/compound-engineering，2026-07-11 抽件）
set -uo pipefail

# shellcheck source=scripts/local-analysis/ccsi-skip-notice.sh
source "$(dirname "${BASH_SOURCE[0]}")/ccsi-skip-notice.sh" || exit "$?"

OUT_DIR="${DISTILL_OUT_DIR:-$HOME/code/social-info/reports/local-analysis}"
OUT="$OUT_DIR/distill-errors.txt"
EXTRACTOR="$HOME/.claude/scripts/extract-errors.py"

SINCE=$(date -u -v-7d '+%Y-%m-%dT%H:%M:%SZ') || exit "$?"
CCSI_ERR=$(mktemp) || exit "$?"
STAGED=''
trap 'rm -f "$CCSI_ERR"; [ -z "$STAGED" ] || rm -f "$STAGED"' EXIT
handle_ccsi_failure() {
  local status="$1" diagnostic notice
  diagnostic=$(cat "$CCSI_ERR")
  if [ "$status" -eq 3 ]; then
    notice=$(ccsi_skip_notice "$diagnostic") || exit "$?"
    mkdir -p "$OUT_DIR" && printf '%s\n' "$notice" > "$OUT" || exit "$?"
    printf '%s\n' "$notice"
    exit 0
  fi
  printf '%s\n' "$diagnostic" >&2
  exit "$status"
}

paths=$("${CCSI_BIN:-ccsi}" ls --refresh --strict --vendor cc --vendor codex --subagents include --since "$SINCE" 2>"$CCSI_ERR") || handle_ccsi_failure "$?"
paths=$(python3 -IB "$(dirname "${BASH_SOURCE[0]}")/session_jsonl.py" <<< "$paths") || exit "$?"
mkdir -p "$OUT_DIR" || exit "$?"
STAGED=$(mktemp "$OUT.XXXXXX") || exit "$?"

total_sessions=0
total_errors=0

while IFS= read -r f; do
  [ -f "$f" ] || continue
  size=$(stat -f '%z' "$f" 2>/dev/null) || continue
  [ "$size" -gt 1024 ] || continue
  out=$(python3 "$EXTRACTOR" < "$f" 2>/dev/null) || continue
  meta=$(printf '%s\n' "$out" | tail -1)
  n=$(printf '%s' "$meta" | python3 -c 'import sys,json;print(json.load(sys.stdin).get("errors_found",0))' 2>/dev/null) || n=0
  [ "${n:-0}" -gt 0 ] || continue
  total_sessions=$((total_sessions + 1))
  total_errors=$((total_errors + n))
  {
    echo "=== session: $f (errors: $n)"
    printf '%s\n' "$out" | sed '$d'
    echo
  } >> "$STAGED" || exit "$?"
done <<< "$paths"

"${CCSI_BIN:-ccsi}" ls --strict --vendor cc --vendor codex --subagents include --since "$SINCE" >/dev/null 2>"$CCSI_ERR" || handle_ccsi_failure "$?"
mv "$STAGED" "$OUT" || exit "$?"

echo "digest → $OUT (sessions with errors: $total_sessions, total errors: $total_errors)"
