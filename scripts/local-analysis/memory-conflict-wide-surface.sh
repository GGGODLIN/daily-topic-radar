#!/bin/bash
# memory-conflict-wide-surface.sh — 每日 local-analysis channel：把 launchd 補掃已完成、還沒呈現過的報告搬進當日 outfile。
# 補掃要跑十幾小時，完成時間不固定，所以每天看一次；沒有新報告就靜默。週六另查排程是否一週都沒跑。
# .surfaced 記「報告版本（mtime）＋呈現日」：報告改寫過會再交一次；同一天重跑 channel 時沿用當天交過的那份。
set -euo pipefail
cd /
REPO_DIR="/Users/linhancheng/code/social-info"
OUT_DIR="$REPO_DIR/reports/local-analysis"
STATE="$OUT_DIR/memory-conflict-wide"
DATE="${LOCAL_ANALYSIS_DATE:-$(date +%Y-%m-%d)}"
OUT="$OUT_DIR/$DATE-memory-conflict-wide.md"

pending=""
today=""
if [ -d "$STATE/runs" ]; then
  for run in $(find "$STATE/runs" -mindepth 1 -maxdepth 1 -type d | sort); do
    [ -s "$run/report.md" ] || continue
    version=$(stat -f %m "$run/report.md")
    marker=$(cat "$run/.surfaced" 2>/dev/null || true)
    if [ "${marker%% *}" != "$version" ]; then
      pending="$run"
    elif [ "${marker#* }" = "$DATE" ]; then
      today="$run"
    fi
  done
fi

if [ -n "$pending" ]; then
  cp "$pending/report.md" "$OUT"
  printf '%s %s\n' "$(stat -f %m "$pending/report.md")" "$DATE" > "$pending/.surfaced"
  exit 0
fi
if [ -n "$today" ]; then
  cp "$today/report.md" "$OUT"
  exit 0
fi

recent=""
if [ -d "$STATE/runs" ]; then
  recent=$(find "$STATE/runs" -mindepth 1 -maxdepth 1 -type d -mtime -8 | head -1)
fi
if [ "$(date -j -f %Y-%m-%d "$DATE" +%u 2>/dev/null || date +%u)" = "6" ] && [ -z "$recent" ]; then
  printf '# 每週跨批記憶矛盾補掃\n\n- 近 8 天沒有任何一輪紀錄；用 `launchctl print gui/$(id -u)/com.gggodlin.memory-conflict-wide` 查排程，日誌在 `~/Library/Logs/memory-conflict-wide.log`。\n' > "$OUT"
else
  printf '__SILENT__\n' > "$OUT"
fi
