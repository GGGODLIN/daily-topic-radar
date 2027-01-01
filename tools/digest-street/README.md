# 日報的街道版

`reports/digest-<date>.html` 是給程式讀的原檔，結構固定。這個工具把它轉成給人看的版面：一段是一棟樓，一則是一扇窗，讀過就熄燈。只改呈現，不增減文字、連結或星等。

- `node tools/digest-street/render.mjs reports/digest-<date>.html`：輸出到 `reports/street/`，不進 git。平常由 `~/.claude/scripts/verify-daily-digest.sh` 在查核通過後自動跑。
- 轉完會自己比對內容。少了字或連結就以非 0 結束、刪掉舊的輸出，這天改看原檔。
- 部落格在建站時把所有公開的期數一起轉；某一期轉不出來就用原版面。改這支工具，所有期數一起變。
- 測試：`node --test tools/digest-street/tests/render.test.mjs`。改到畫面時再跑 `PLAYWRIGHT_PKG=<playwright 的 package.json> node tools/digest-street/tests/browser.mjs`，需要 Chrome。

| 檔案 | 用途 |
| --- | --- |
| `transform.mjs` | 組頁 |
| `lib/digest.mjs` | 拆開頭那段、認出機器狀態、取招牌名、把重點分條 |
| `lib/street.mjs` | 街景、天空、月相、節日 |
| `lib/font.mjs`、`assets/` | 從整套圓體挑出當天用到的字（Chiron GoRound TC，SIL OFL 1.1） |
| `lib/compare.mjs` | 轉換前後的內容比對 |

限制：讀過的紀錄只存在那台瀏覽器。判讀句靠字面相似度找對應的那一則，可能連錯，不影響文字。
