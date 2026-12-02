# Known Issues — auto-updated by social_info pipeline

> Last updated: 2026-12-02 04:10 (Asia/Taipei)
> 來源 source 上次 fetch 失敗的最終狀態。pipeline 已自動 retry transient errors，出現在這裡的代表 retry 配額耗盡或屬於需要人介入的類別。

## 🛠 Persistent error — fetcher 需要更新 (3)

- **twitter_matt** (persistent_error) — RuntimeError: actor returned 1 records but 0 usable tweets (0 mock_tweet) — no usable row for 1 handles over 36h; not retrying another query shape
  - last ok: 2026-11-27 04:00 CST · consecutive fails: 5 · last attempts: 1
  - → X 失敗看 error 文字分辨：(1)「0 usable tweets」= ScrapeBadger 有回列，但沒有可解析推文（mock_tweet，或缺少 id / username / text）。不是 Kaito 為湊最低收費塞的假資料，fetcher 也不會改打第二種 query。(2) HTTP 錯誤 / ReadError / timeout = 該請求失敗，source 內不會自動重打。每個 handle 各一發，已經打出去的不退費，不要盲目重跑整包。
- **linuxdo** (persistent_error) — LinuxDoFetchError: curl failed on page 6: curl: (28) Resolving timed out after 25146 milliseconds
  - last ok: 2026-12-01 04:00 CST · consecutive fails: 1 · last attempts: 1
  - → 4xx 持續錯誤 — 多半是 source schema / API 變更，需要你介入更新 fetcher。
- **free_radar** (persistent_error) — RuntimeError: free_radar incomplete: hf, github, sitemap
  - last ok: 2026-12-01 04:11 CST · consecutive fails: 1 · last attempts: 1
  - → 4xx 持續錯誤 — 多半是 source schema / API 變更，需要你介入更新 fetcher。

