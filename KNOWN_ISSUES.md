# Known Issues — auto-updated by social_info pipeline

> Last updated: 2027-01-01 04:15 (Asia/Taipei)
> 來源 source 上次 fetch 失敗的最終狀態，以及抓取成功但解析 0 筆的來源。pipeline 已自動 retry transient errors，出現在這裡的代表 retry 配額耗盡或屬於需要人介入的類別。

## ⏳ Transient — retry 用完仍失敗、下次 run 會再試 (1)

- **36kr_feed** (transient) — HTTPStatusError: Server error '503 Service Unavailable' for url 'https://rsshub.rssforever.com/36kr/motif/327686782977' For more information check: https://developer.mozilla.org/en-US/docs/Web/HTTP/Status/503
  - last ok: 2026-12-31 04:00 CST · consecutive fails: 1 · last attempts: 4
  - → 暫時性錯誤 — 自動 retry 用完仍失敗，下次 run 會再試。

## 🫥 Empty — HTTP 成功但解析 0 筆 (1)

- **twitter_matt** — 0 筆；最後有資料：2026-11-27 04:00 CST（超過 7 天沒有資料；若屬預期（如帳號停更）可忽略）
  - → HTTP 正常但解析 0 筆：先開原始來源確認是否真的沒有新內容，再判斷是上游停擺還是來源改版。

