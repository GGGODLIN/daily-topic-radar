# Known Issues — auto-updated by social_info pipeline

> Last updated: 2026-12-07 15:53 (Asia/Taipei)
> 來源 source 上次 fetch 失敗的最終狀態。pipeline 已自動 retry transient errors，出現在這裡的代表 retry 配額耗盡或屬於需要人介入的類別。

## 🛠 Persistent error — fetcher 需要更新 (1)

- **twitter_radar** (persistent_error) — TwitterFetchError: 1/14 handles failed: @GoogleDeepMind (ReadTimeout)
  - last ok: 2026-12-05 04:00 CST · consecutive fails: 3 · last attempts: 1
  - → X 失敗看 error 文字分辨：(1)「0 usable tweets」= ScrapeBadger 有回列，但沒有可解析推文（mock_tweet，或缺少 id / username / text；正常無推文的 status=empty/no_results 已視為空集）。不是 Kaito 為湊最低收費塞的假資料，fetcher 也不會改打第二種 query。(2) 單一 handle 逾時或 HTTP 失敗會保留其餘已抓完推文並中止整包重試；401/402/403 立即停止剩餘 handle；連續 HTTP 400（常見為上游限流導致 actor 失敗）達門檻會跨 source 熔斷停轟，先確認 error 細節與上游恢復再補跑。每個 handle 各一發，已經打出去的不退費，不要盲目重跑整包。

