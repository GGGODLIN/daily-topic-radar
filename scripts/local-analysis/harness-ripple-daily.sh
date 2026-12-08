#!/bin/bash
# harness-ripple-daily — 每日 shell channel：上次掃到現在，~/.claude 指令層的 commit 有沒有留下「沒跟上新規則」的地方。
#
# 為什麼存在：2026-12-07 瀏覽器預設改 Aside，同一天留下 16 處仍把 LCU 當預設；契約測試只認固定字樣抓不到，
# 改規則的 session 也沒做全庫盤點（f73b24bc 才補修）。回測見 social-info
# reports/local-analysis/retro-workflow-experiments/2026-12-08-harness-ripple-backtest/report.html。
# 不保證：舊做法只剩很常見的字（例如 hash）時約一半機率漏；報出來的是候選，讀取模型對規則明列的例外判得偏寬。
# 游標檔記上次掃到的 HEAD，只有工具成功跑完才前進；哪天沒跑，下次會把中間的 commit 一起讀。
cd /
set -euo pipefail

PATH="/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/Users/linhancheng/.local/bin"
export PATH

REPO_DIR="/Users/linhancheng/code/social-info"
OUT_DIR="$REPO_DIR/reports/local-analysis"
DATE="${LOCAL_ANALYSIS_DATE:-$(date +%Y-%m-%d)}"
OUT="${HARNESS_RIPPLE_OUT:-$OUT_DIR/$DATE-harness-ripple.md}"
STATE_DIR="${HARNESS_RIPPLE_STATE_DIR:-$OUT_DIR/harness-ripple}"
CURSOR="$STATE_DIR/cursor"
mkdir -p "$STATE_DIR" "$(dirname "$OUT")"

MD="$STATE_DIR/$DATE.md"
JSON="$STATE_DIR/$DATE.json"
rm -f "$MD"
python3 -I /Users/linhancheng/.claude/scripts/harness-ripple.py --cursor "$CURSOR" --out-md "$MD" --out-json "$JSON"
if [ -s "$MD" ]; then
  cp "$MD" "$OUT"
else
  printf '__SILENT__\n' > "$OUT"
fi
