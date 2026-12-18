#!/bin/bash
cd /
set -euo pipefail

PATH="/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/Users/linhancheng/.local/bin"
export PATH

REPO_DIR="/Users/linhancheng/code/social-info"
OUT_DIR="$REPO_DIR/reports/local-analysis"
LOG_DIR="$REPO_DIR/logs"
DATE="${LOCAL_ANALYSIS_DATE:-$(date +%Y-%m-%d)}"
OUT="$OUT_DIR/$DATE-symlink-drift.md"
LOG="$LOG_DIR/local-analysis-symlink-drift-$DATE.log"
mkdir -p "$OUT_DIR" "$LOG_DIR"

log() { echo "[$(date -u +%FT%TZ)] $*" | tee -a "$LOG"; }

CLAUDE_ROOT="$HOME/.claude"
LOCK_DIRS=()
shopt -s nullglob
for _team_dir in "$HOME"/.claude-team-*; do
  [[ -d "$_team_dir" && ! -L "$_team_dir" ]] && LOCK_DIRS+=("$_team_dir")
done
shopt -u nullglob
if (( ${#LOCK_DIRS[@]} == 0 )); then
  LOCK_DIRS=("$HOME/.claude-team-s" "$HOME/.claude-team-p")
fi
# 必備共享項目（只要 ~/.claude 底下存在，雙 Team 目錄就必須有 symlink；缺席會讓 CC 或驗證器靜默找不到檔）
REQUIRED_SHARED=(
  CLAUDE.md
  settings.json
  agents
  commands
  hooks
  logs
  plugins
  projects
  references
  rules
  scripts
  skills
  wiki
  workflows
)

# 白名單分兩族，理由不同、不要混談：
#   (1) updater / OS ephemeral state：atomic write 必拆 symlink
#       .claude.json / .claude.json.backup.* / backups / .DS_Store / .last-update-result.json
#   (2) 帳號綁定的 server 狀態：本來就該每個 lock dir 各存一份，重建 symlink 反而是錯的
#       policy-limits.json / mcp-needs-auth-cache.json / remote-settings.json / remote-settings.json.synced-at
#       依據：~/.zshrc 的 _cc_sync_mcp 註 6 明文「claude.ai connector 的 OAuth 綁帳號、
#       同步不了，各 dir 自己 /mcp 授權」；~/.claude/.gitignore 也已把後兩者列為
#       never-sync 的 machine-specific state；且 .claude-max（alex 帳號）根本沒有這兩個檔，
#       證明是各 dir 用到才產生。反例警告：本 script 產出的修復指令是 for-loop 跑
#       **兩個** lock dir，若不白名單而照著重建，-max 一旦出現同名檔就會被 symlink 到
#       philip 的授權狀態＝跨帳號污染。2026-08-01 拍板。
is_whitelisted() {
  local name="$1"
  case "$name" in
    .claude.json|backups|policy-limits.json|.DS_Store|.last-update-result.json) return 0 ;;
    mcp-needs-auth-cache.json|remote-settings.json|remote-settings.json.synced-at) return 0 ;;
    # 簽章旁檔隨帳號狀態各自保存；只豁免精確檔名，避免漏報近似名稱的 drift。
    policy-limits.json.signature-iat.json|policy-limits.json.signature.json|remote-settings.json.signature-iat.json|remote-settings.json.signature.json) return 0 ;;
    # 2026-10-09 拍板：CC 按帳號寫的 runtime 資料（state/ 只有 mcp-discover-verdicts.json、dev-mods/ 是 session UUID 目錄），
    # hooks／scripts 沒有任何地方經 CLAUDE_CONFIG_DIR 讀它們；改 symlink 會把不同帳號的資料混在一起。
    state|dev-mods|policy-limits.json.stamp.json) return 0 ;;
    # 統計快取可由共用對話重建，各帳號更新時不要求保留共享連結。
    stats-cache.json) return 0 ;;
    # 各 config root 的程序鎖、程序狀態與 PR 快取不可合併成另一個 root 的執行期資料。
    daemon.lock|daemon.status.json|gh-pr-status-cache.json) return 0 ;;
    # 各 config root 的 CC 自己產生 rm 替身腳本，內容隨該 root 的 CC 版本不同；共用會讓不同版本互相覆寫。
    rm-guard) return 0 ;;
    .claude.json.backup.*) return 0 ;;
  esac
  return 1
}

log "═══ claude symlink drift check ($DATE) ═══"

DRIFT_COUNT=0
MISSING_COUNT=0
LOCAL_ONLY_COUNT=0
DRIFT_LINES=""
MISSING_LINES=""
MISSING_REPAIR_LINES=""
LOCAL_ONLY_LINES=""

# 收集期望共享清單 = REQUIRED_SHARED（~/.claude 有就必檢）∪ 任一 lock dir 已建為 symlink 的項目（抓單邊漏建）
EXPECTED_SHARED=()
add_expected_shared() {
  local candidate="$1"
  local existing
  for existing in "${EXPECTED_SHARED[@]+"${EXPECTED_SHARED[@]}"}"; do
    [[ "$existing" == "$candidate" ]] && return 0
  done
  EXPECTED_SHARED+=("$candidate")
}

for name in "${REQUIRED_SHARED[@]}"; do
  if [[ -e "$CLAUDE_ROOT/$name" || -L "$CLAUDE_ROOT/$name" ]]; then
    add_expected_shared "$name"
  fi
done

for lock in "${LOCK_DIRS[@]}"; do
  [[ -d "$lock" ]] || continue
  shopt -s nullglob dotglob
  for entry in "$lock"/*; do
    name=$(basename "$entry")
    [[ "$name" == "." || "$name" == ".." ]] && continue
    is_whitelisted "$name" && continue
    if [[ -L "$entry" && ( -e "$CLAUDE_ROOT/$name" || -L "$CLAUDE_ROOT/$name" ) ]]; then
      add_expected_shared "$name"
    fi
  done
  shopt -u nullglob dotglob
done

for lock in "${LOCK_DIRS[@]}"; do
  if [[ ! -d "$lock" ]]; then
    log "WARN: $lock missing — skip"
    continue
  fi
  log "scanning $lock"

  shopt -s nullglob dotglob
  for entry in "$lock"/*; do
    name=$(basename "$entry")
    [[ "$name" == "." || "$name" == ".." ]] && continue

    if is_whitelisted "$name"; then
      continue
    fi

    default_entry="$CLAUDE_ROOT/$name"

    if [[ ! -e "$default_entry" && ! -L "$default_entry" ]]; then
      LOCAL_ONLY_COUNT=$((LOCAL_ONLY_COUNT + 1))
      LOCAL_ONLY_LINES+=$'\n'"- \`$entry\` — lock-dir only（default 無對應）"
      continue
    fi

    if [[ ! -L "$entry" ]]; then
      DRIFT_COUNT=$((DRIFT_COUNT + 1))
      kind="file"
      [[ -d "$entry" ]] && kind="dir"
      DRIFT_LINES+=$'\n'"- \`$entry\` ($kind) — default has \`$default_entry\`"
      log "DRIFT: $entry"
    fi
  done
  shopt -u nullglob dotglob

  for name in "${EXPECTED_SHARED[@]+"${EXPECTED_SHARED[@]}"}"; do
    entry="$lock/$name"
    if [[ ! -e "$entry" && ! -L "$entry" ]]; then
      MISSING_COUNT=$((MISSING_COUNT + 1))
      MISSING_LINES+=$'\n'"- \`$entry\` — missing symlink to \`$CLAUDE_ROOT/$name\`"
      MISSING_REPAIR_LINES+=$'\n'"ln -s \"$CLAUDE_ROOT/$name\" \"$entry\""
      log "MISSING: $entry -> $CLAUDE_ROOT/$name"
    fi
  done
done

{
  echo "# Claude symlink drift report ($DATE)"
  echo ""
  echo "**目標**：偵測 \`~/.claude-team-*\` 內被 claude binary atomic write 拆 symlink 變 real file/dir 的 entries，以及必備或跨帳號不對稱的缺失共享 symlink。"
  echo ""
  echo "**Whitelist（不算 drift）**："
  echo "- **updater / OS ephemeral state**（atomic write 必拆 symlink，2026-07-31 拍板）：\`.claude.json\` / \`.claude.json.backup.*\` / \`backups/\` / \`.DS_Store\` / \`.last-update-result.json\`"
  echo "- **帳號綁定的 server 狀態**（本來就該各 lock dir 各存一份，重建 symlink 會跨帳號污染，2026-08-01 拍板）：\`policy-limits.json\` / \`mcp-needs-auth-cache.json\` / \`remote-settings.json\` / \`remote-settings.json.synced-at\`（同步時間戳，與 remote-settings.json 同機制、各帳號各一份，2026-10-15 補）；CC 按帳號寫的 runtime 資料 \`state/\` / \`dev-mods/\` / \`policy-limits.json.stamp.json\`（2026-10-09 拍板）"
  echo ""
  echo '- **帳號狀態簽章旁檔**：`policy-limits.json.signature-iat.json` / `policy-limits.json.signature.json` / `remote-settings.json.signature-iat.json` / `remote-settings.json.signature.json` 各帳號自行保存，只豁免這四個精確檔名。'
  echo '- **統計快取**：`stats-cache.json` 可由對話紀錄重建，各帳號自行保存，不重建共享連結。'
  echo '- **執行期狀態與 PR 快取**：`daemon.lock` / `daemon.status.json` / `gh-pr-status-cache.json` 各 config root 自行保存；只豁免這三個精確檔名，近似名稱仍列入檢查。'
  echo '- **rm 替身**：`rm-guard/` 由各 config root 的 CC 自行產生，內容隨 CC 版本不同，不重建共享連結。'
  echo ""
  echo "## 結果"
  echo ""
  echo "- Drift count: **${DRIFT_COUNT}**"
  echo "- Missing shared symlink count: **${MISSING_COUNT}**"
  echo "- Lock-only count: ${LOCAL_ONLY_COUNT}（默默存在的 lock-dir-only entries，不一定是 bug）"

  if (( DRIFT_COUNT > 0 )); then
    echo ""
    echo "## Drift 清單（要重建 symlink）"
    printf '%s' "$DRIFT_LINES"
    echo ""
    echo ""
    echo "## 修復指令"
    echo ""
    echo '```bash'
    echo 'for lock in "$HOME"/.claude-team-*; do'
    echo '  [[ -d "$lock" && ! -L "$lock" ]] || continue'
    echo '  cd "$lock"'
    echo '  shopt -s nullglob dotglob 2>/dev/null'
    echo '  for name in *; do'
    echo '    case "$name" in'
    echo '      .claude.json|.claude.json.backup.*|backups|policy-limits.json|.DS_Store|.last-update-result.json) continue ;;'
    echo '      mcp-needs-auth-cache.json|remote-settings.json|remote-settings.json.synced-at) continue ;;'
    echo '      policy-limits.json.signature-iat.json|policy-limits.json.signature.json|remote-settings.json.signature-iat.json|remote-settings.json.signature.json) continue ;;'
    echo '      state|dev-mods|policy-limits.json.stamp.json|stats-cache.json) continue ;;'
    echo '      daemon.lock|daemon.status.json|gh-pr-status-cache.json|rm-guard) continue ;;'
    echo '    esac'
    echo '    [[ -L "$name" ]] && continue'
    echo '    [[ -e "$HOME/.claude/$name" ]] || continue'
    echo '    rm -rf "$name"'
    echo '    ln -s "$HOME/.claude/$name" "$name"'
    echo '  done'
    echo 'done'
    echo '```'
  fi

  if (( MISSING_COUNT > 0 )); then
    echo ""
    echo "## 缺失共享 symlink（要補建）"
    printf '%s' "$MISSING_LINES"
    echo ""
    echo ""
    echo "## 補建指令"
    echo ""
    echo '```bash'
    printf '%s\n' "${MISSING_REPAIR_LINES#$'\n'}"
    echo '```'
  fi

  if (( DRIFT_COUNT == 0 && MISSING_COUNT == 0 )); then
    echo ""
    echo "✅ 無 drift 且無缺漏。三個 dir symlink layer 對齊。"
  fi

  if (( LOCAL_ONLY_COUNT > 0 )); then
    echo ""
    echo "## Lock-only entries（資訊）"
    printf '%s' "$LOCAL_ONLY_LINES"
    echo ""
  fi
} > "$OUT"

log "═══ done. drift=$DRIFT_COUNT  missing=$MISSING_COUNT  local-only=$LOCAL_ONLY_COUNT  report=$OUT ═══"
