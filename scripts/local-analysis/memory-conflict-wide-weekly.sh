#!/bin/bash
# memory-conflict-wide-weekly.sh — launchd（com.gggodlin.memory-conflict-wide）每週四 22:00 執行的跨批記憶矛盾補掃。
# 上次窗尾之後新寫的筆記逐則交給 SubQ，全庫當固定前綴；一則約 10～30 分鐘、只能一次一則，整輪常跑到隔天下午。
# 報告寫在 runs/<日期>/report.md，每日 /daily-local 的 memory-conflict-wide channel 撈出還沒呈現過的報告。
set -euo pipefail
cd /
PATH="/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/Users/linhancheng/.local/bin"
export PATH
REPO_DIR="/Users/linhancheng/code/social-info"
STATE="$REPO_DIR/reports/local-analysis/memory-conflict-wide"
mkdir -p "$STATE/runs"

# 同時只跑一輪：SubQ 同時在途輸入上限 5M token，兩則 2.6M 的請求會互相擠掉。
# lockf 的鎖跟著程序走，當機或被砍也會釋放；-t 0 拿不到鎖時以 75 結束。
if [ -z "${MCW_LOCKED:-}" ]; then
  set +e
  MCW_LOCKED=1 lockf -t 0 "$STATE/run.lock" /bin/bash "$0" "$@"
  rc=$?
  set -e
  if [ "$rc" -eq 75 ]; then
    echo "[memory-conflict-wide] another run holds $STATE/run.lock; skip" >&2
    exit 0
  fi
  exit "$rc"
fi

DATE="${MEMORY_CONFLICT_WIDE_DATE:-$(date +%Y-%m-%d)}"
RUN="$STATE/runs/$DATE"
CURSOR="$STATE/cursor.json"
SCRIPT="$REPO_DIR/scripts/local-analysis/memory-conflict-wide.py"

caffeinate -i python3 -I "$SCRIPT" select --run-dir "$RUN" --cursor "$CURSOR" --days 7 --cap 80
# SubQ 限時免費期間（2026-12-18 起）不靠省錢停損收手：快取沒命中照樣問完，預算放寬到 80 則全按冷價估算（約 $0.29／則）也夠用，否則每週只掃幾則就停。
# 免費期結束時改回 --budget 3.0、--min-cache-hit 0.9。
caffeinate -i python3 -I "$SCRIPT" scan --run-dir "$RUN" --budget "${MEMORY_CONFLICT_WIDE_BUDGET:-30}" --min-cache-hit "${MEMORY_CONFLICT_WIDE_MIN_CACHE_HIT:-0}"
python3 -I "$SCRIPT" judge --run-dir "$RUN"
python3 -I "$SCRIPT" report --run-dir "$RUN" --date "$DATE" --out "$RUN/report.md"
python3 -I "$SCRIPT" commit-cursor --run-dir "$RUN" --cursor "$CURSOR"
