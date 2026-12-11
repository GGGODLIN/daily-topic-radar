# Known Issues — auto-updated by social_info pipeline

> Last updated: 2026-12-12 04:14 (Asia/Taipei)
> 來源 source 上次 fetch 失敗的最終狀態。pipeline 已自動 retry transient errors，出現在這裡的代表 retry 配額耗盡或屬於需要人介入的類別。

## ⏳ Transient — retry 用完仍失敗、下次 run 會再試 (3)

- **reddit_localllama** (transient) — ArcticShiftOverloadError: HTTP 422 from Arctic Shift for https://arctic-shift.photon-reddit.com/api/posts/search?subreddit=LocalLLaMA&after=1796911371&limit=100&sort=desc ({"data":null,"error":"Timeout. Maybe slow down a bit"})
  - last ok: 2026-12-11 04:00 CST · consecutive fails: 1 · last attempts: 4
  - → fetcher 抓 arctic-shift.photon-reddit.com/api/posts/search（Reddit 已於 2026-11-13 永久終止原生 RSS、官方公開 API 亦已關申請）。若回 422（ArcticShiftOverloadError，fetcher 已自動縮半單頁 limit 重試最多 2 次仍過載）或 429/5xx，多半是 Arctic Shift 上游限流、過載或維護，稍後跑 `uv run python -m social_info --retry-failures` 補抓；若持續不可用需改評估 Apify 備援或停用來源。
- **reddit_claudeai** (transient) — ArcticShiftOverloadError: HTTP 422 from Arctic Shift for https://arctic-shift.photon-reddit.com/api/posts/search?subreddit=ClaudeAI&after=1796911388&limit=100&sort=desc ({"data":null,"error":"Timeout. Maybe slow down a bit"})
  - last ok: 2026-12-10 04:00 CST · consecutive fails: 2 · last attempts: 4
  - → fetcher 抓 arctic-shift.photon-reddit.com/api/posts/search（Reddit 已於 2026-11-13 永久終止原生 RSS、官方公開 API 亦已關申請）。若回 422（ArcticShiftOverloadError，fetcher 已自動縮半單頁 limit 重試最多 2 次仍過載）或 429/5xx，多半是 Arctic Shift 上游限流、過載或維護，稍後跑 `uv run python -m social_info --retry-failures` 補抓；若持續不可用需改評估 Apify 備援或停用來源。
- **reddit_machinelearning** (transient) — ArcticShiftOverloadError: HTTP 422 from Arctic Shift for https://arctic-shift.photon-reddit.com/api/posts/search?subreddit=MachineLearning&after=1796911376&limit=100&sort=desc ({"data":null,"error":"Timeout. Maybe slow down a bit"})
  - last ok: 2026-12-11 04:00 CST · consecutive fails: 1 · last attempts: 4
  - → fetcher 抓 arctic-shift.photon-reddit.com/api/posts/search（Reddit 已於 2026-11-13 永久終止原生 RSS、官方公開 API 亦已關申請）。若回 422（ArcticShiftOverloadError，fetcher 已自動縮半單頁 limit 重試最多 2 次仍過載）或 429/5xx，多半是 Arctic Shift 上游限流、過載或維護，稍後跑 `uv run python -m social_info --retry-failures` 補抓；若持續不可用需改評估 Apify 備援或停用來源。

