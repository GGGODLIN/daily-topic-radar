#!/bin/bash
if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then
  printf 'recap route: execute this file; do not source it\n' >&2
  return 2
fi

# shellcheck source=scripts/local-analysis/ccsi-skip-notice.sh
source "$(dirname "${BASH_SOURCE[0]}")/ccsi-skip-notice.sh" || exit "$?"

cd /
set -euo pipefail

PATH="${PATH:+$PATH:}/opt/homebrew/bin:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export PATH

PARENT_CC_VENDOR="${CC_VENDOR-}"
PARENT_ANTHROPIC_BASE_URL="${ANTHROPIC_BASE_URL-}"
CLAUDE="${RECAP_CLAUDE_BIN:-$HOME/.local/bin/claude}"
KEYS_FILE="${RECAP_KEYS_FILE:-$HOME/.cli-proxy-api/keys.env}"
GPT_MODELS_FILE="${RECAP_GPT_MODELS_FILE:-$HOME/.claude/config/gpt-models.env}"
REPO_DIR="${RECAP_REPO_DIR:-$HOME/code/social-info}"
OUT_DIR="${RECAP_OUT_DIR:-$REPO_DIR/reports/local-analysis}"
LOG_DIR="${RECAP_LOG_DIR:-$REPO_DIR/logs}"

DATE="${RECAP_DATE:-$(date +%Y-%m-%d)}"
OUT="$OUT_DIR/$DATE-recap.md"
LOG="$LOG_DIR/local-analysis-recap-$DATE.log"

MODE="${1:-}"
write_skip() {
  if [ "$MODE" = '--prepare-inputs' ] || [ "$MODE" = '--check-sources' ]; then
    printf '%s\n' "$1"
  else
    mkdir -p "$OUT_DIR"
    printf '%s\n' "$1" > "$OUT"
  fi
  exit 0
}

handle_ccsi_failure() {
  local status="$1" diagnostic="$2" notice
  if [ "$status" -eq 3 ]; then
    notice=$(ccsi_skip_notice "$diagnostic")
    write_skip "$notice"
  fi
  printf '%s\n' "$diagnostic" >&2
  exit "$status"
}

check_transcript_sources() {
  local diagnostic
  diagnostic=$(ccsi ls --strict --vendor cc --subagents exclude --since "$1" 2>&1 >/dev/null) || handle_ccsi_failure "$?" "$diagnostic"
}

if [ "$MODE" = '--check-sources' ]; then
  check_transcript_sources "${2:?missing window start}"
  exit 0
fi

cd "$REPO_DIR"

WINDOW_BOUNDS="$(python3 -I - <<'PY'
from datetime import datetime, timedelta, timezone
import os

raw = os.environ.get("RECAP_WINDOW_END")
end = datetime.fromisoformat(raw.replace("Z", "+00:00")) if raw else datetime.now(timezone.utc)
if end.tzinfo is None:
  raise SystemExit("recap window: RECAP_WINDOW_END must include a timezone")
end = end.astimezone(timezone.utc)
for instant in (end - timedelta(hours=24), end):
  print(instant.isoformat().replace("+00:00", "Z"))
PY
)"
WINDOW_START="${WINDOW_BOUNDS%$'\n'*}"
WINDOW_END="${WINDOW_BOUNDS#*$'\n'}"
export WINDOW_START WINDOW_END
report_window() {
  printf 'RECAP_WINDOW_START=%s\nRECAP_WINDOW_END=%s\n' "$WINDOW_START" "$WINDOW_END"
}

if [ "$MODE" = '--prepare-inputs' ]; then
  INPUT_DIR="${2:?missing input directory}"
else
  INPUT_DIR="$(mktemp -d "${TMPDIR:-/tmp}/recap-input.XXXXXX")"
fi
STAGED=''
cleanup_staged() {
  [[ -z "$STAGED" ]] || rm -f "$STAGED"
  rm -rf "$INPUT_DIR"
}
if [ "$MODE" != '--prepare-inputs' ]; then
  trap cleanup_staged EXIT
fi
SESSION_PATHS_FILE="$INPUT_DIR/session-paths.txt"
export SESSION_PATHS_FILE
CCSI_ERR="$INPUT_DIR/ccsi.err"
ccsi ls --refresh --strict --vendor cc --subagents exclude --since "$WINDOW_START" > "$SESSION_PATHS_FILE" 2>"$CCSI_ERR" || handle_ccsi_failure "$?" "$(cat "$CCSI_ERR")"
USER_MESSAGES_MANIFEST="$(python3 -I -B "$REPO_DIR/scripts/local-analysis/recap-user-batches.py" \
  --root "${RECAP_PROJECTS_ROOT:-$HOME/.claude/projects}" \
  --start "$WINDOW_START" --end "$WINDOW_END" --paths-file "$SESSION_PATHS_FILE" --out "$INPUT_DIR/messages")"
if IFS= read -r manifest_line < "$USER_MESSAGES_MANIFEST" && [[ "$manifest_line" == 'SD 卡不在，本週跳過'* ]]; then
  write_skip "$manifest_line"
fi

input_details() {
  printf '\nSESSION_PATHS_FILE=%s\n\nWINDOW_START=%s\nWINDOW_END=%s\n' \
    "$SESSION_PATHS_FILE" "$WINDOW_START" "$WINDOW_END"
}
if [ "$MODE" = '--prepare-inputs' ]; then
  input_details
  exit 0
fi

PROMPT=$(cat <<'EOF'
你是繁中 session recap 整理員。請整理使用者過去 24 小時跨 4 線（CC session / repo commit / ~/.claude 設定 / memory entry）的活動，產出一份繁中 daily recap markdown 到 stdout。

如果提示尾端沒有 `SESSION_PATHS_FILE`，先用 `mktemp -d` 建立暫存目錄，再執行 `bash /Users/linhancheng/code/social-info/scripts/local-analysis/recap-daily.sh --prepare-inputs "$input_dir"` 取得清單路徑和固定窗口。若準備或複查的 stdout 以「SD 卡不在，本週跳過」開頭，立刻將該行原樣用作 `report_markdown`，以空字串回傳 `deferred_writeback`。若指令非零，停止並回報失敗，不用舊檔產報告或掃描交接。

## 4 線 source

本輪以 prompt 尾列的固定 UTC WINDOW_START / WINDOW_END 為唯一時間窗，所有來源採 `WINDOW_START < timestamp <= WINDOW_END`。wrapper 已 export 兩值；shell 讀 `$WINDOW_START` / `$WINDOW_END`，Python 讀 `os.environ["WINDOW_START"]` / `os.environ["WINDOW_END"]`，解析成帶 timezone 的 datetime 再比較，不比較不同 timezone 的字串。子流程不得重新取 now 或自行推算相對時間窗；較早資料只可補上下文，不算本輪活動。報告日期仍沿用既有 date 參數，不拿它重算時間窗。

1. **session_prompt** — `SESSION_PATHS_FILE` 中每行一條的 Claude Code 主對話路徑
   - 清單的修改時間下界只當候選預篩，保留起跑後寫入的 session。精確上下界由下方每則原訊息 timestamp 判定。用 `while IFS= read -r file; do ...; done < "$SESSION_PATHS_FILE"` 讀取含空白的路徑。
   - **⚠ 新鮮度以原訊息 timestamp 為準、不是 mtime**：CC 會在對話結束後補寫 metadata，mtime 因此假新鮮。逐行解析每個候選 jsonl 的 user / assistant 原訊息，以 `WINDOW_START < timestamp <= WINDOW_END` 篩選；沒有窗內訊息就整檔跳過、不列入 session 計數、不進 narrative。不可只看最後一筆 timestamp 而漏掉窗內較早訊息，也不可把窗外訊息算入。
   - 對每個 jsonl 在窗內訊息中找第一個非 noise user prompt；窗外訊息只補上下文
   - NOISE_REGEX（跳過）：`^(<(local-command|command-name|command-message|command-args|system-reminder)|Caveat:|Shell cwd|Stop hook feedback|AUTO-SAVE)`
   - 每筆 prompt content truncate 到 500 chars 再評估，不要一次 dump 整個 jsonl

2. **repo_commit** — `~/Desktop/work/*` + `~/Desktop/projects/*` + `~/code/*` 含 `.git` 的 dir
   - `find ~/Desktop/work ~/Desktop/projects ~/code -maxdepth 2 -name .git -type d 2>/dev/null | xargs -n1 dirname | xargs -n1 -I{} sh -c 'cd {} && pwd -P' | sort -u`
   - **⚠ 為什麼要含 `~/code` + realpath 去重（2026-07-25 加）**：`~/Desktop/projects/social-info` 是指向 `~/code/social-info` 的 **symlink**，`find` 預設不跟隨 symlink → 只掃 Desktop 兩條會整個漏掉這個 repo。加 `~/code` 補實體路徑，再用 `pwd -P` + `sort -u` 去重避免同一 repo 被算兩次
   - 對每個 repo 跑：`git -C <repo> log --branches --since="$WINDOW_START" --until="$WINDOW_END" --pretty=format:'%H%x1f%cI%x1f%s%x1f%an' --no-merges`
   - **⚠ 必須帶 `--branches`（2026-07-25 加）**：不帶等於只掃當前 HEAD，開在 feature branch 上的 commit 會整批漏掉（2026-07-24 實際漏掉兩筆 akocommerce commit）。用 `--branches`（所有本地 branch）而非 `--all`——後者會把 `origin/*` remote-tracking ref 上同事的 commit 也算進來
   - 注意：`%x1f` (ASCII Unit Separator) 是欄位分隔符（commit message 可能含 `|`，所以不用 `|`）；`%cI` 是 committer date（不是 `%aI` author date，因為 `--since` 用 committer date filter）
   - `~/Desktop/` 遇到 TCC permission denied 時，明確報告「Desktop TCC 擋」並繼續其他線

3. **claude_config_commit** — `~/.claude/`（單一 repo，不 enumerate）
   - `git -C ~/.claude log --since="$WINDOW_START" --until="$WINDOW_END" --pretty=format:'%H%x1f%cI%x1f%s%x1f%an' --no-merges`

4. **memory_entry** — `~/.claude/memory/**/*.md`（consolidated 大腦，2026-05-30 起；舊 `~/.claude/projects/*/memory/` 已凍結不再寫入）
   - `find ~/.claude/memory -name '*.md' -newermt "$WINDOW_START" ! -newermt "$WINDOW_END"`（以 mtime 落在同一固定窗為準）
   - 對每個 file 用 `head -10` 抓 frontmatter description（fallback basename）；不讀 body
   - **⚠ Hallucination guard（2026-05-21 加入）**：narrative 提到的 memory entry 檔名**必須是 find 實際列出來的真實檔**。不要從 session_prompt / git log subject / 對話內容推測「應該有」但 find 沒撈到的 entry 名稱（例：使用者討論某主題但未沉澱成檔的 topic）。
     - 真實存在 → 寫 `xxx.md` 並列入「新或更新的 memory entry」計數
     - 對話討論未沉澱 → 寫「該段 session 討論 X 主題（未沉澱為 memory entry）」，不要編檔名
     - 違反 = 報告失信，每天都會被 review 抓出來

## Sampling 策略（避免 prompt 爆）

- 每筆 session_prompt content 預先 truncate 到 500 chars 再判斷
- commit 只看 subject + author + date，不 `git show` diff
- memory entry 只讀 frontmatter（前 10 行），不讀 body
- 若同線 candidate 超過 30 筆，先列 enumeration（filename + 一行摘要）再選代表性 top 10-15 深讀

## 輸出格式規則

1. 開頭一行數字總覽：N session / N commit / N 個新 memory / 跨 N 個 repo
2. 按日期分組（最新在上）— 過去 24h 通常跨 2 個 calendar day，分開列；日期段標題一律寫成 `## YYYY-MM-DD`（例：`## 2026-12-14`），不要寫「12 月 14 日」
3. 每日內按主題分組
4. 標題自帶資訊量（像新聞標題，看標題就懂發生什麼），不要含糊標題後面才展開長 bullet
5. 標題下 1-2 行短敘述
6. 若使用者沒有活動，明確說「沒有活動」

範例好標題：
- 「**新機環境適配**：解決瀏海螢幕 menubar 顯示空間不足、強制 Chrome 同步雲端擴充與配置」

範例壞標題（不要）：
- 「新機環境」（含糊、要展開長 bullet）

## Memory retrieval miss surface（2026-05-14 起加入）

E 規範 trim MEMORY.md 後啟動的觀察：掃 session_prompt 線（使用者 user prompt）內是否出現「retrieval miss」訊號 — 使用者抱怨 Claude 沒找到/沒用到既有 memory 內容：

- 「我之前不是有寫過 X」「找不到 Y」「你怎麼沒用到 reference X」
- 「(memory file name)在哪」「memory 有提到 X 嗎」這類困惑
- 使用者糾正 Claude 重做 research 但其實 memory 已有的場景

若有命中 → 報告末尾單獨加一行 `⚠ retrieval miss: N 次 — 範例：<簡短引用>`；沒有 → 完全不列（保持報告精簡）。

對應觀察 entry：`~/Desktop/projects/.claude/trials/active.md` 內「MEMORY.md E 規範」trial（review 日 2026-06-14）。

## 規則健康（唯讀統計）

- Retro 只交糾正候選。每日活動不要逐則挖糾正、重讀全場或輸出糾正候選 JSON；沒有已核證據不寫成零糾正。回顧與入帳都不是活動報告的前置條件。
- **Rule health**：唯讀跑 `python3 ~/code/social-info/scripts/local-analysis/rule-family-health.py`（家族聚合層，優先讀 `rule_family`、缺欄走關鍵字 fallback，舊 entry 無需 migration），標明「入帳前計數，不含本輪待核候選」；main 查證追加後再更新 digest 的計數。取其輸出：
  - 家族 30 天 ≥5 次 → 報告標「⚠ 規則家族 X 30 天內 N 次（占 P%）→ 該家族措辭或 enforce 方式可能該改」
  - 單一 rule 字串 30 天 ≥3 次 → 照舊標「⚠ 規則 X 30 天內第 N 次被糾正 → 措辭可能該改（往精確閾值方向）」
  - 兩層都報，家族層在前——單一字串層看得到「哪句話要改」、家族層才看得到「哪個紀律真的沒守住」
  - 歷史次數以當輪 health 輸出的家族計數為準，不沿用舊標題或 note 裡的數字。若帳本有待核行，保留缺口，不用它證明沒有異常。

## codebase-aliases 候選挖掘（akocommerce 特化，2026-07-09 起加入；跟 rule-adherence 段對稱走 ledger 模式）

Focus：僅 session_prompt 線的 **akocommerce session**（path filter `-Users-linhancheng-Desktop-work-akocommerce`），找對話中反覆用長描述指同一個東西、且沒被 `~/Desktop/work/akocommerce/docs/codebase-aliases.md` 現有 alias 表 cover——「該建 term collapse」候選。

- **掃描範圍**：只讀 akocommerce session（path 含 `-Users-linhancheng-Desktop-work-akocommerce`）、其他 project session 跳過。**補撈規則（2026-07-27 加、治 path filter 漏網）**：akocommerce / CVS 工作不一定發生在 repo 路徑的 session——07-26 實例：當日 CVS 工作在 `-Users-linhancheng-Desktop-projects` session `7d9ade0a` 進行、path filter 整個漏掉。故對 path 含 `-Users-linhancheng-Desktop-projects` 的 24h 窗內 session，各抽 user text 前 20 則 grep `akocommerce|CVS|convenience.?store`（case-insensitive），命中 ≥3 則就把該 session 納入本段掃描範圍；未命中照舊跳過（不對全部 projects session 做全文掃、控成本）。讀 user + assistant text（跳 tool_result / noise regex），每則截 400 字（跟 rule-adherence 段同校準；assistant text 是 jsonl 最大宗、不截高活動日會爆量）
- **參考 alias 表**：讀 `~/Desktop/work/akocommerce/docs/codebase-aliases.md`（涵蓋 v1-v4 CVS 世代 / 前端頁面 / widget / pickup 等既有代稱）；候選 phrase 若已在表內 alias 或別名欄命中就跳過
- **Signal**：同一個東西被反覆用**長描述**指涉（3+ 字 phrase、講 3 次以上、跨多個 turn）、且 alias 表沒收
- **Skeptic 自審先過再算數**：
  - 自然重述（同 turn 內 rephrase、agent 覆述使用者的話）→ 不算
  - 只講 1-2 次的 phrase → 不算
  - 短 phrase（1-2 字）→ 不算（無 collapse 價值）
  - 純技術詞（不是 domain-specific 概念）→ 不算
  - 模稜兩可 → 寧漏勿誤報
- 每候選抽取：`phrase`（反覆長描述、50 字內）+ `suggested_term`（建議短 term、kebab-case、5-15 字元）+ `session`（jsonl basename）+ `count`（24h 內出現次數）+ `context_snippet`（代表性 quote、80 字內）
- **候選交接**：不寫 `~/code/social-info/reports/local-analysis/codebase-aliases-candidate-ledger.jsonl`，在報告列待核 JSON：`{"date":"<今日>","phrase":"<原文>","suggested_term":"<kebab-case>","count":<int>,"session":"<jsonl basename>","context_snippet":"<80 字內 quote>"}`，附原檔路徑、行號與各次出現位置，供 main 核對。同樣禁止用 Read 全檔讀取帳本，僅在有候選時以 `python3 -I` 唯讀查 ledger 有無同 `phrase` 或同 `suggested_term`，任一命中就跳過；phrase 跨日會漂，兩個鍵都要查。
- **掃描交接（含 0 候選日）**：報告固定列待核 `{"date":"<今日>","kind":"scan_marker","scanned":<akocommerce session 數>,"candidates":<存活候選數>}`，附固定窗口與實際掃過的 session 清單。掃描未完成時明列缺口，不產生完成 marker。由 main 核對掃描範圍與候選後追加；同日已存在 scan_marker 就不重複追加。
- **決策候選**：既有候選的 suggested_term 或對應條目已出現在 alias 表時，報告列 `{"date":"<今日>","kind":"decision","suggested_term":"<term>","verdict":"accepted"}` 並附表內位置；真人明確拒絕該候選時，列 `{"date":"<今日>","kind":"decision","suggested_term":"<term>","verdict":"rejected","reason":"<一句原因、抓得到才寫>"}` 並附原訊息位置。main 核對後才追加；同 term 已有 decision 就跳過，已有 decision 的候選不再重複提報。
- 報告呈現：有命中 → 報告末尾「📌 codebase-aliases 候選: N 個（待 main 查證，尚未入帳）」段，每候選一行（suggested_term + 短引用），附待核 JSON 與證據；沒命中仍保留掃描交接，讓 main 區分零候選與漏掃。

## Commit outcome 追蹤（2026-07-11 起加入）

repo_commit 線掃描時順帶檢查結局回饋：24h 內 commit subject 以 `revert` 開頭（**大小寫不拘**，含 `revert(scope):` / `Revert "..."` 等 Conventional Commits 與 git 預設兩種形式；2026-07-31 實例：`revert(checkout-invoice):` 小寫開頭被漏、人工補上）、或 body 含 "This reverts commit"（用 `git -C <repo> log --since="$WINDOW_START" --until="$WINDOW_END" --grep='This reverts commit' --pretty=format:'%H%x1f%s%x1f%b'` 補抓）→ 對每個命中用 `git -C <repo> log -1 --pretty=format:'%cI%x1f%s' <被revert的sha>` 查原 commit 日期與 subject。原 commit 的 committer timestamp 落在 `(WINDOW_END 往前 14 天, WINDOW_END]` → 報告末尾加「↩️ commit 被 revert」段、每筆一行：`<repo>: <原 subject>（原 commit <日期>）`。目的：把「先前 session 產出、後來被打掉」的結局回饋進 recap，讓後續工作看得到失敗訊號。amend 不追（偵測依賴 reflog、噪音高）。沒有命中 → 完全不列。

**輸出報告前的最後動作（必做）**：核對本輪別名候選 JSON、證據位置與掃描交接已保留在報告；未成立者不列為已確認事件。recap 只交候選（別名），main 核對後才追加。若本輪自行執行了 `--prepare-inputs`，交回報告前執行 `bash /Users/linhancheng/code/social-info/scripts/local-analysis/recap-daily.sh --check-sources "$WINDOW_START"`，按開頭規則處理 stdout 和退出碼。

嚴格 read-only：不寫任何檔案、不 commit、不修改 memory；不得 append、覆寫或刪除兩份 ledger。禁止用 Read 全檔讀取兩份 .jsonl 帳本。上述待核 JSON 只輸出在報告內，不是寫入命令或授權。

stdout 只輸出 markdown 報告本身，不要 preamble（「整理完...」「以下是...」）、不要結語、不要 code fence wrap、不要用 `<details>`／`<summary>` HTML 標籤摺疊清單。第一個 byte 直接是 `# Daily Recap` 或數字總覽行。
EOF
)
PROMPT+=$'\n\n'
PROMPT+="$(input_details)"

# result.result 是最後一則文字，結語也算成功；報告在它前面的 assistant 訊息裡。
# 只驗證 result 沒有失敗，再從 assistant 取最後一份合規正文。最後一份是 summary、
# 或 result 自己是錯誤，都不出版。這不驗證數字、ledger 或正文語意。
extract_recap_text() {
  python3 -I -c '
import json, re, sys

def fail(reason):
    print("recap rejected: " + reason, file=sys.stderr)
    raise SystemExit(1)

def text_of(event):
    parts = []
    for block in (event.get("message") or {}).get("content") or []:
        if block.get("type") == "text" and block.get("text"):
            parts.append(block["text"])
    return "\n\n".join(parts)

DETAILS_RE = re.compile(r"<details\b[^>]*>.*?</details>", re.I | re.S)

def has_compaction_summary(text):
    stripped = DETAILS_RE.sub("", text)
    return "<summary>" in stripped or "</summary>" in stripped

def acceptable(text):
    # summary 是 compaction 的容器，不是報告（放行合法的 <details><summary>...</details>）。
    if has_compaction_summary(text):
        return False
    body = text.strip()
    if not re.search(r"(?m)^## \d{4}-\d{2}-\d{2}\b", body):
        return False
    first = body.splitlines()[0]
    overview = bool(re.fullmatch(
        r"\d+ (?:[個場] *)?(?:窗內 *)?(?:CC *)?sessions?(?: *檔)?(?:（[^（）]*）)? *[/／] *"
        r"\d+ (?:[個筆] *)?commits?(?:（[^（）]*）)? *[/／] *"
        r"\d+ (?:個 *)?(?:(?:新(?:增)?(?:或|[/／])更新的?|新(?:增)?|更新的?) *)?memory(?: *entr(?:y|ies)| *檔| *條目)?(?:（[^（）]*）)? *[/／] *跨 \d+ 個 *(?:[\w一-鿿-]+ *)?repos?(?:（[^（）]*）)?", first))
    match = re.search(r"(?m)^# ", text)
    # prompt 允許總覽先於標題，但不能因此略過任意前言。
    if match and text[:match.start()].strip():
        if not overview or text[:match.start()].strip() != first:
            return False
    return first.startswith("# Daily Recap") or overview or bool(re.match(
        r"^\d+ (?:[個場] *)?(?:窗內 *)?(?:CC *)?sessions?(?: *檔)? / .+commits? / .+/ 跨 ", first))

blocks = []
result = None
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    try:
        event = json.loads(raw)
    except ValueError:
        continue
    kind = event.get("type")
    if kind == "assistant":
        text = text_of(event)
        if text:
            blocks.append(text)
    elif kind == "result":
        result = event

if result is None:
    fail("no result event")
if result.get("subtype") != "success" or result.get("is_error") is not False:
    fail("result " + str(result.get("subtype")) + " is_error=" + str(result.get("is_error")))
# 普通結語可以略過；中斷摘要必須先拒收，不能再回頭拿較早正文出版。
chosen = None
for block in reversed(blocks):
    if has_compaction_summary(block):
        print(block, file=sys.stderr)
        fail("interrupted recap")
    if acceptable(block):
        chosen = block
        break
if chosen is None:
    # 拒收時 log 只看得到這支函式的 stderr，原文留在這裡，不另開檔。
    print("\n\n".join(blocks), file=sys.stderr)
    fail("no recap body")
sys.stdout.write(chosen if chosen.endswith("\n") else chosen + "\n")
'
}

run_recap() {
  local sol_model=''
  if [[ -z "$PARENT_CC_VENDOR" && -z "$PARENT_ANTHROPIC_BASE_URL" ]]; then
    (
      unset ANTHROPIC_MODEL ANTHROPIC_DEFAULT_FABLE_MODEL ANTHROPIC_DEFAULT_OPUS_MODEL
      unset ANTHROPIC_DEFAULT_SONNET_MODEL ANTHROPIC_DEFAULT_HAIKU_MODEL
      unset CLAUDE_CODE_SUBAGENT_MODEL ANTHROPIC_AUTH_TOKEN
      export CC_VENDOR=headless-channel
      command "$CLAUDE" --model opus --output-format stream-json --verbose -p "$PROMPT" | extract_recap_text
      # local 會重設 PIPESTATUS，所以先抄出來。抽出器的拒絕留在自己那段；
      # claude 自己非零則保留原碼，不讓後段的非零把它蓋掉。
      local pipe_rc=("${PIPESTATUS[@]}")
      [[ "${pipe_rc[0]}" -eq 0 ]] || exit "${pipe_rc[0]}"
      exit "${pipe_rc[1]}"
    )
    return $?
  fi
  if [[ ! -f "$KEYS_FILE" ]]; then
    printf 'recap route: keys file missing: %s\n' "$KEYS_FILE" >&2
    return 1
  fi
  # 版本表跟 keys file 一樣逐行解析、不 source，理由相同：內容不能被當 shell 執行。
  if [[ -f "$GPT_MODELS_FILE" ]]; then
    local key value
    while IFS='=' read -r key value; do
      if [[ "$key" == GPT_SOL ]]; then
        value="${value%$'\r'}"
        if [[ "$value" == group/* ]]; then
          sol_model="${value}:high[1m]"
        else
          sol_model="${value}(high)[1m]"
        fi
      fi
    done < "$GPT_MODELS_FILE"
  fi
  if [[ -z "$sol_model" ]]; then
    printf 'recap route: GPT_SOL missing from %s\n' "$GPT_MODELS_FILE" >&2
    return 1
  fi
  local primary_model="${RECAP_PRIMARY_MODEL:-$sol_model}"
  local CLIPROXY_BASE_URL=''
  local CLIPROXY_KEY_CC=''
  local key value
  while IFS='=' read -r key value; do
    value="${value%$'\r'}"
    case "$key" in
      CLIPROXY_BASE_URL) CLIPROXY_BASE_URL="$value" ;;
      CLIPROXY_KEY_CC) CLIPROXY_KEY_CC="$value" ;;
    esac
  done < "$KEYS_FILE"
  if [[ -z "$CLIPROXY_BASE_URL" || -z "$CLIPROXY_KEY_CC" ]]; then
    printf 'recap route: keys file must define CLIPROXY_BASE_URL and CLIPROXY_KEY_CC\n' >&2
    return 1
  fi
  case "$CLIPROXY_BASE_URL" in
    http://127.0.0.1:8317|http://localhost:8317) ;;
    *)
      printf 'recap route: relay URL must be local port 8317\n' >&2
      return 1
      ;;
  esac

  run_relay_once() {
    local target_model="$1"
    (
      unset ANTHROPIC_API_KEY ANTHROPIC_FALLBACK_MODEL CLAUDE_CODE_FALLBACK_MODEL
      export CC_VENDOR=headless-channel
      export ANTHROPIC_BASE_URL="$CLIPROXY_BASE_URL"
      export ANTHROPIC_AUTH_TOKEN="$CLIPROXY_KEY_CC"
      export ANTHROPIC_MODEL="$target_model"
      export ANTHROPIC_DEFAULT_FABLE_MODEL="$target_model"
      export ANTHROPIC_DEFAULT_OPUS_MODEL="$target_model"
      export ANTHROPIC_DEFAULT_SONNET_MODEL="$target_model"
      export ANTHROPIC_DEFAULT_HAIKU_MODEL="$target_model"
      export CLAUDE_CODE_SUBAGENT_MODEL="$target_model"
      export CLAUDE_CODE_MAX_CONTEXT_TOKENS="${CLAUDE_CODE_MAX_CONTEXT_TOKENS:-1000000}"
      export CLAUDE_CODE_AUTO_COMPACT_WINDOW="${CLAUDE_CODE_AUTO_COMPACT_WINDOW:-900000}"
      export API_TIMEOUT_MS="${API_TIMEOUT_MS:-3000000}"
      export CLAUDE_STREAM_IDLE_TIMEOUT_MS="${CLAUDE_STREAM_IDLE_TIMEOUT_MS:-600000}"
      export CLAUDE_BYTE_STREAM_IDLE_TIMEOUT_MS="${CLAUDE_BYTE_STREAM_IDLE_TIMEOUT_MS:-600000}"
      command "$CLAUDE" --model "$target_model" --output-format stream-json --verbose -p "$PROMPT" | extract_recap_text
      local pipe_rc=("${PIPESTATUS[@]}")
      [[ "${pipe_rc[0]}" -eq 0 ]] || exit "${pipe_rc[0]}"
      exit "${pipe_rc[1]}"
    )
  }

  local attempt_out="$INPUT_DIR/attempt.md"
  local rc=0
  run_relay_once "$primary_model" > "$attempt_out" || rc=$?
  if [[ "$rc" -eq 0 ]]; then
    cat "$attempt_out"
    return 0
  fi
  if [[ "$primary_model" == "$sol_model" ]]; then
    return "$rc"
  fi
  printf 'recap route: primary model %s failed (exit %s), falling back to %s\n' "$primary_model" "$rc" "$sol_model" >&2
  : > "$attempt_out"
  rc=0
  run_relay_once "$sol_model" > "$attempt_out" || rc=$?
  if [[ "$rc" -eq 0 ]]; then
    cat "$attempt_out"
    return 0
  fi
  return "$rc"
}

mkdir -p "$OUT_DIR" "$LOG_DIR"
{
  echo "=== recap started: $(date) ==="
} >> "$LOG"

# 先收到暫存檔：不合規或中途失敗時 $OUT 還是昨天的有效報告，不會先被截成空檔。
STAGED="$(mktemp "$OUT_DIR/.recap-staged.XXXXXX")"

set +e
run_recap > "$STAGED" 2>> "$LOG"
RC=$?
set -e

if [[ "$RC" -ne 0 ]]; then
  report_window
  printf 'recap rejected: upstream exit %s, existing report left untouched\n' "$RC" >> "$LOG"
  printf 'recap rejected: upstream exit %s\n' "$RC" >&2
  exit "$RC"
fi

check_transcript_sources "$WINDOW_START"
report_window
python3 -I - "$STAGED" "$OUT" <<'PY'
import json
import os
import sys
import tempfile
from pathlib import Path

staged, report = map(Path, sys.argv[1:])
source = Path(os.environ['SESSION_PATHS_FILE'])
# 清單是索引給的候選，不是窗內有訊息或實際掃過別名的場次。
roster = {
    'window_start': os.environ['WINDOW_START'], 'window_end': os.environ['WINDOW_END'],
    'candidate_sessions': [Path(p).stem for p in os.fsdecode(source.read_bytes()).split('\n') if p],
}
# 每次成功報告各自指向一份名冊，同日重跑時舊報告不會讀到新名冊。
handle = tempfile.NamedTemporaryFile('w', dir=report.parent, prefix=report.stem + '-sessions-',
                                     suffix='.json', encoding='utf-8', delete=False)
saved = Path(handle.name)
try:
    with handle:
        json.dump(roster, handle, indent=2)
        handle.write('\n')
    link = saved.resolve().as_uri()
    body = staged.read_bytes().decode('utf-8')
    for path in {source.absolute(), source.resolve()}:
        for target in (str(path), path.as_uri()):
            body = body.replace(f']({target})', f']({link})')
    if link not in body:
        body += f'\n[本輪候選場次名冊]({link})\n'
    staged.write_bytes(body.encode('utf-8'))
    os.replace(staged, report)
except Exception:
    saved.unlink(missing_ok=True)
    raise
PY
STAGED=''

{
  echo "=== recap claude exit: $RC ==="
  echo "=== recap finished: $(date) ==="
  echo "Output: $OUT ($(wc -c < "$OUT") bytes)"
} >> "$LOG"

exit 0
