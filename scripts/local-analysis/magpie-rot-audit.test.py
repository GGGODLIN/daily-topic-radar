#!/usr/bin/env python3
"""Unit tests for magpie-rot-audit.py (known-good, known-bad, boundary, and fail-loud lifecycle)."""

import datetime
import gzip
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SCRIPT = Path(__file__).parent / "magpie-rot-audit.py"


class MockServer:
  def __init__(self):
    self.pricing_models = []
    self.endpoint_models = {}
    self.gateway_models = []
    self.probe_mode = "ok"
    self.probed_models = []
    self.probed_systemone = []

    parent = self

    class Handler(BaseHTTPRequestHandler):
      def log_message(self, _fmt, *_args):
        return

      def _json(self, code, payload):
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

      def do_GET(self):
        if self.path == "/api/v1/models":
          if parent.probe_mode == "pricing_500":
            self._json(500, {"error": "upstream down"})
          else:
            self._json(200, {"data": parent.pricing_models})
        elif self.path.startswith("/api/v1/models/") and self.path.endswith("/endpoints"):
          mid = self.path[len("/api/v1/models/"):-len("/endpoints")]
          if mid in parent.endpoint_models:
            self._json(200, {"data": parent.endpoint_models[mid]})
          else:
            self._json(404, {"error": "not found"})
        elif self.path in ("/v1/models", "/models"):
          self._json(200, {"data": [{"id": m} for m in parent.gateway_models]})
        else:
          self._json(404, {})

      def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length).decode("utf-8"))
        if self.path == "/v1/systemone":
          parent.probed_systemone.append(body.get("model"))
          if parent.probe_mode == "ok":
            self._json(200, {"model": body.get("model"), "answers": {"ok": {"type": "noul", "p": 0.99}}, "usage": {"input_tokens": 8, "output_tokens": 0}})
          elif parent.probe_mode == "empty_200":
            self._json(200, {"model": body.get("model"), "answers": {}})
          else:
            self._json(402, {"error": {"message": "Insufficient balance"}})
          return
        parent.probed_models.append(body.get("model"))
        if parent.probe_mode == "ok":
          self._json(200, {"choices": [{"message": {"content": "pong"}}], "usage": {"completion_tokens": 1}})
        elif parent.probe_mode == "empty_200":
          self._json(200, {"choices": [{"message": {"content": ""}}], "usage": {"completion_tokens": 0}})
        else:
          self._json(402, {"error": {"message": "Insufficient balance"}})

    self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    self.port = self.httpd.server_address[1]
    self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
    self.thread.start()

  def close(self):
    self.httpd.shutdown()
    self.httpd.server_close()


class MagpieRotAuditTest(unittest.TestCase):
  def setUp(self):
    self.srv = MockServer()
    self.tmp = tempfile.TemporaryDirectory()
    self.root = Path(self.tmp.name)
    self.providers_file = self.root / "providers.json"
    self.plugins_file = self.root / "plugins.json"
    self.usage_file = self.root / "usage.jsonl"
    self.routing_dir = self.root / "routing"
    self.routing_dir.mkdir()
    self.ledger_file = self.root / "ledger.json"
    # 預設餵空的額度資料，舊測試不會去叫真的 magpie CLI。
    self.quota_file = self.root / "quota.json"
    self.quota_hist_file = self.root / "quota-history.json"
    self.quota_file.write_text("[]")
    self.quota_hist_file.write_text("[]")

  def tearDown(self):
    self.srv.close()
    self.tmp.cleanup()

  def run_audit(self, date="2026-12-03", extra_env=None):
    env = {
      **os.environ,
      "MAGPIE_ROT_PROVIDERS": str(self.providers_file),
      "MAGPIE_ROT_PLUGINS": str(self.plugins_file),
      "MAGPIE_ROT_USAGE": str(self.usage_file),
      "MAGPIE_ROT_ROUTING_DIR": str(self.routing_dir),
      "MAGPIE_ROT_LEDGER": str(self.ledger_file),
      "MAGPIE_ROT_GATEWAY_URL": f"http://127.0.0.1:{self.srv.port}/v1",
      "MAGPIE_ROT_KEY": "test-key",
      "MAGPIE_ROT_DATE": date,
      "MAGPIE_ROT_QUOTA_JSON": str(self.quota_file),
      "MAGPIE_ROT_QUOTA_HISTORY_JSON": str(self.quota_hist_file),
    }
    if extra_env:
      env.update(extra_env)
    for k in [k for k, v in env.items() if v is None]:
      del env[k]
    return subprocess.run(
      [sys.executable, str(SCRIPT), "--daily-report"],
      env=env,
      text=True,
      capture_output=True,
      check=False,
    )

  def write_clean_fixture(self):
    self.srv.pricing_models = [
      {"id": "acme/free-chat:free", "pricing": {"prompt": "0", "completion": "0"}},
    ]
    self.srv.endpoint_models = {
      "acme/decider:free": {
        "id": "acme/decider:free",
        "endpoints": [{"pricing": {"prompt": "0", "completion": "0"}}],
      }
    }
    self.srv.gateway_models = ["openrouter/acme/free-chat:free", "dormant/m1"]
    self.providers_file.write_text(json.dumps({
      "providers": [
        {"id": "openrouter", "models": ["acme/free-chat:free", "acme/decider:free", "gone/old:free"], "delisted": ["gone/old:free"]},
        {"id": "dormant", "models": ["m1"]},
        {"id": "retired", "off": True, "models": ["m2"]},
      ],
      "groups": [
        {"id": "g1", "members": ["openrouter/acme/free-chat:free:high", "retired/m2"]},
      ],
    }))
    self.plugins_file.write_text(json.dumps({"plugins": [{"spec": "magpie-kiro", "off": False}]}))
    self.ledger_file.write_text(json.dumps({
      "sources": {
        "openrouter": {
          "billing_mode": "api_zero_price",
          "expires_at": None,
          "warn_days_before": 7,
          "overage_behavior": "falls_back",
          "pricing_api": f"http://127.0.0.1:{self.srv.port}/api/v1/models",
        },
        "dormant": {
          "billing_mode": "free_isolated",
          "expires_at": "2026-12-20",
          "warn_days_before": 7,
          "overage_behavior": "reject_402_or_429",
        },
        "kiro": {
          "billing_mode": "promo_credit",
          "expires_at": "2026-12-31",
          "warn_days_before": 7,
          "overage_behavior": "reject_402_or_429",
        },
      }
    }))
    self.usage_file.write_text(
      json.dumps({"t": "2026-12-03T10:00:00+08:00", "provider": "openrouter", "status": 200}) + "\n"
    )

  def test_known_good_clean_and_zero_traffic_probe_passes(self):
    self.write_clean_fixture()
    res = self.run_audit()
    self.assertEqual(res.returncode, 0, res.stderr)
    self.assertIn("Magpie 來源腐化與到期對帳無異常", res.stdout)
    self.assertEqual(self.srv.probed_models, ["dormant/m1"])
    self.assertIn("主動探測通過 1", res.stdout)

  def test_known_bad_catches_untracked_expiry_paid_flip_402_empty_group_and_fallback_masking(self):
    self.write_clean_fixture()
    # Flip free-chat:free to paid!
    self.srv.pricing_models = [
      {"id": "acme/free-chat:free", "pricing": {"prompt": "0.000001", "completion": "0.000002"}},
    ]
    self.srv.probe_mode = "402"
    self.providers_file.write_text(json.dumps({
      "providers": [
        {"id": "openrouter", "models": ["acme/free-chat:free"]},
        {"id": "dormant", "models": ["m1"]},
        {"id": "stale-zero", "models": ["z1"]},
        {"id": "mystery-new", "models": ["x1"]},
        {"id": "retired", "off": True, "models": ["m2"]},
      ],
      "groups": [
        {"id": "dead-group", "members": ["retired/m2"]},
      ],
    }))
    # Set dormant expired (must NOT be probed!), stale-zero valid zero-traffic (will be probed -> 402), openrouter expiring in 2d
    self.ledger_file.write_text(json.dumps({
      "sources": {
        "openrouter": {
          "billing_mode": "api_zero_price",
          "expires_at": "2026-12-05",
          "warn_days_before": 7,
          "overage_behavior": "cutoff_timer_armed",
          "pricing_api": f"http://127.0.0.1:{self.srv.port}/api/v1/models",
        },
        "dormant": {
          "billing_mode": "promo_credit",
          "expires_at": "2026-12-01",
          "warn_days_before": 7,
          "overage_behavior": "bills_payment_method",
        },
        "stale-zero": {
          "billing_mode": "free_isolated",
          "expires_at": None,
          "warn_days_before": 7,
          "overage_behavior": "reject_402_or_429",
        },
        "kiro": {
          "billing_mode": "promo_credit",
          "expires_at": "2026-12-31T23:59:59-08:00",
          "warn_days_before": 7,
          "overage_behavior": "reject_402_or_429",
        },
      }
    }))
    # 24h 402 on openrouter + mystery-new has traffic so dormant (expired) and stale-zero (active) have 0 traffic
    self.usage_file.write_text("\n".join([
      json.dumps({"t": "2026-12-03T12:00:00+08:00", "provider": "openrouter", "status": 402, "err": "Insufficient wallet balance"}),
      json.dumps({"t": "2026-12-03T12:05:00+08:00", "provider": "mystery-new", "status": 200}),
    ]) + "\n")
    # 10 cross-provider fallbacks in gzipped routing file using Magpie's real tries[].id ("<provider>@<acct>") schema
    with gzip.open(self.routing_dir / "2026-12-03.jsonl.gz", "wt", encoding="utf-8") as gz:
      for _ in range(10):
        gz.write(json.dumps({
          "t": "2026-12-03T11:00:00+08:00",
          "status": 200,
          "tries": [
            {"id": "openrouter@pool-1", "model": "acme/free-chat:free", "status": 429, "fail": "rate limited"},
            {"id": "mystery-new@acct-a", "model": "x1", "status": 200},
          ],
        }) + "\n")

    unsafe_out = self.root / "unsafe.txt"
    res = self.run_audit(extra_env={"MAGPIE_ROT_UNSAFE_OUT": str(unsafe_out)})
    self.assertEqual(res.returncode, 0, res.stderr)
    self.assertIn("[台帳漏登] `mystery-new`", res.stdout)
    self.assertIn("[即將到期] `openrouter` 將於 2026-12-05 到期", res.stdout)
    self.assertIn("[促銷已過期] `dormant` 台帳到期日為 2026-12-01", res.stdout)
    self.assertIn("[空群組風險] `group/dead-group`", res.stdout)
    self.assertIn("[限免轉收費] `openrouter/acme/free-chat:free`", res.stdout)
    self.assertIn("[餘額／下架拒絕] 啟用中的 `openrouter` 過去 24 小時出現 HTTP 402 ×1", res.stdout)
    self.assertIn("[備援遮蔽／灰故障] 首腿 `openrouter/acme/free-chat:free` 過去 24 小時失敗並退至 `mystery-new` 接手 ×10", res.stdout)
    self.assertIn("[零流量探測失敗] `stale-zero`", res.stdout)
    # Expired dormant and untracked mystery-new must NOT be probed; unsafe_out lists expired/paid/untracked targets
    self.assertEqual(self.srv.probed_models, ["stale-zero/z1"])
    unsafe_lines = set(unsafe_out.read_text(encoding="utf-8").splitlines())
    self.assertTrue({"dormant", "mystery-new", "openrouter", "openrouter/acme/free-chat:free"}.issubset(unsafe_lines))

  def test_boundary_below_fallback_threshold_and_decide_and_ledger_probe_model(self):
    self.write_clean_fixture()
    # Add a decide-only zero-traffic provider + a dynamic-model provider using ledger probe_model + 9 fallbacks (< 10)
    cfg = json.loads(self.providers_file.read_text())
    cfg["providers"].append({"id": "decider-only", "decide": "https://example.invalid/v1", "models": ["d1"]})
    cfg["providers"].append({"id": "dynamic-gpu", "chat": "http://100.101.86.18:8319/v1"})
    self.providers_file.write_text(json.dumps(cfg))
    led = json.loads(self.ledger_file.read_text())
    led["sources"]["decider-only"] = {"billing_mode": "free_isolated", "expires_at": None}
    led["sources"]["dynamic-gpu"] = {
      "billing_mode": "subscription_or_shared",
      "expires_at": None,
      "probe_model": "dynamic-gpu/hosted-free",
      "probe_api": "chat",
    }
    self.ledger_file.write_text(json.dumps(led))
    with (self.routing_dir / "2026-12-03.jsonl").open("w", encoding="utf-8") as fh:
      for _ in range(9):
        fh.write(json.dumps({
          "t": "2026-12-03T11:00:00+08:00",
          "status": 200,
          "tries": [
            {"id": "openrouter@acct1", "model": "acme/free-chat:free", "status": 429, "fail": "rate limited"},
            {"id": "dormant", "model": "m1", "status": 200},
          ],
        }) + "\n")
    res = self.run_audit()
    self.assertEqual(res.returncode, 0, res.stderr)
    self.assertIn("Magpie 來源腐化與到期對帳無異常", res.stdout)
    self.assertEqual(self.srv.probed_systemone, ["decider-only/d1"])
    self.assertIn("dynamic-gpu/hosted-free", self.srv.probed_models)
    self.assertIn("主動探測通過 3", res.stdout)

  def test_ledger_probe_false_never_sends_hello(self):
    self.write_clean_fixture()
    led = json.loads(self.ledger_file.read_text())
    led["sources"]["dormant"]["probe"] = False
    self.ledger_file.write_text(json.dumps(led))
    unsafe_out = self.root / "unsafe.txt"
    res = self.run_audit(extra_env={"MAGPIE_ROT_UNSAFE_OUT": str(unsafe_out)})
    self.assertEqual(res.returncode, 0, res.stderr)
    self.assertEqual(self.srv.probed_models, [])
    # free-pool-daily.sh 的逐腿 hello 讀同一份名單，兩條路要一起擋
    self.assertIn("dormant", set(unsafe_out.read_text(encoding="utf-8").splitlines()))
    self.assertIn("Magpie 來源腐化與到期對帳無異常", res.stdout)

  def test_same_day_run_windows_end_at_run_time_not_day_end(self):
    # 例行清晨跑時帶的是當天日期；窗口要從起跑時刻往回算，前一天深夜的拒絕、接手與流量都要算進來。
    tz = datetime.timezone(datetime.timedelta(hours=8))
    today = datetime.datetime.now(tz).date()
    if datetime.datetime.now(tz).time() >= datetime.time(23, 58):
      self.skipTest("最後兩分鐘新舊口徑重疊，無法區分")
    late_yesterday = datetime.datetime.combine(today, datetime.time(0, 0), tzinfo=tz) - datetime.timedelta(minutes=1)
    week_edge = late_yesterday - datetime.timedelta(days=6)
    self.write_clean_fixture()
    led = json.loads(self.ledger_file.read_text())
    for meta in led["sources"].values():
      meta["expires_at"] = None
    self.ledger_file.write_text(json.dumps(led))
    self.usage_file.write_text("\n".join([
      json.dumps({"t": week_edge.isoformat(), "provider": "dormant", "status": 200}),
      json.dumps({"t": late_yesterday.isoformat(), "provider": "openrouter", "status": 402, "err": "Insufficient balance"}),
    ]) + "\n")
    with (self.routing_dir / f"{(today - datetime.timedelta(days=1)).isoformat()}.jsonl").open("w", encoding="utf-8") as fh:
      for _ in range(10):
        fh.write(json.dumps({
          "t": late_yesterday.isoformat(),
          "status": 200,
          "tries": [
            {"id": "openrouter@acct1", "model": "acme/free-chat:free", "status": 429, "fail": "rate limited"},
            {"id": "dormant", "model": "m1", "status": 200},
          ],
        }) + "\n")
    res = self.run_audit(date=today.isoformat())
    self.assertEqual(res.returncode, 0, res.stderr)
    self.assertIn("[餘額／下架拒絕] 啟用中的 `openrouter` 過去 24 小時出現 HTTP 402 ×1", res.stdout)
    self.assertIn("[備援遮蔽／灰故障] 首腿 `openrouter/acme/free-chat:free` 過去 24 小時失敗並退至 `dormant` 接手 ×10", res.stdout)
    # dormant 六天多前有成功流量，不該被當成 7 天零流量再探一次
    self.assertEqual(self.srv.probed_models, [])

  def test_missing_usage_or_corrupt_routing_and_missing_pricing_keys_fail_loud(self):
    self.write_clean_fixture()
    # Pricing missing completion key -> must NOT default to 0!
    self.srv.pricing_models = [
      {"id": "acme/free-chat:free", "pricing": {"prompt": "0"}},
    ]
    # Remove usage.jsonl and plant a corrupt .jsonl.gz in routing/ + ISO timestamp expiry check
    self.usage_file.unlink()
    (self.routing_dir / "2026-12-03.jsonl.gz").write_bytes(b"not-a-valid-gzip")
    led = json.loads(self.ledger_file.read_text())
    led["sources"]["dormant"]["expires_at"] = "2026-12-03T08:57:39+08:00"
    self.ledger_file.write_text(json.dumps(led))

    res = self.run_audit(date="2026-12-03")
    self.assertEqual(res.returncode, 0, res.stderr)
    self.assertIn("[促銷已過期] `dormant` 台帳到期時刻為 2026-12-03T08:57:39+08:00", res.stdout)
    self.assertIn("[公開查價缺欄] `openrouter/acme/free-chat:free`", res.stdout)
    self.assertIn("[用量帳本缺失]", res.stdout)
    self.assertIn("[路由紀錄讀取異常] `2026-12-03.jsonl.gz:", res.stdout)
    # Missing usage.jsonl must block zero-traffic active probing so we never blindly ping all providers
    self.assertEqual(self.srv.probed_models, [])

  def write_credit_fixture(self, wb_credits_points, wb_total_points, wb_b_points=None):
    """WorkBuddy (ledger unknown → watched) + Kiro (promo_credit → not watched); date 2026-12-03 ends 15:59:59Z."""
    self.write_clean_fixture()
    cfg = json.loads(self.providers_file.read_text())
    cfg["providers"].append({"id": "workbuddy-ai", "models": ["hy4flash-free"]})
    self.providers_file.write_text(json.dumps(cfg))
    led = json.loads(self.ledger_file.read_text())
    led["sources"]["workbuddy-ai"] = {"billing_mode": "unknown", "expires_at": None}
    self.ledger_file.write_text(json.dumps(led))
    with self.usage_file.open("a", encoding="utf-8") as fh:
      fh.write(json.dumps({"t": "2026-12-03T10:00:00+08:00", "provider": "workbuddy-ai", "status": 200}) + "\n")

    def credits(name, limit):
      return {"name": name, "used": 0, "remaining": 100, "limit": limit, "unit": "credits"}

    self.quota_file.write_text(json.dumps([
      {"provider": "workbuddy-ai", "user": "WorkBuddy-A", "windows": [
        credits("Credits", 100), credits("Total credits", 190),
        {"name": "deepseek-v4.1-flash tokens (est.)", "used": 50, "limit": 100000000},
      ]},
      {"provider": "workbuddy-ai", "user": "workbuddy-b", "windows": [credits("Credits", 100)]},
      {"provider": "kiro", "user": "kiro-a", "windows": [credits("kiroween-2026", 4000)]},
      {"provider": "grok", "user": "g", "windows": [{"name": "7 days", "used": 100, "remaining": 0}]},
    ]))

    def line(name, pts):
      return {"name": name, "points": [{"at": at, "left": left} for at, left in pts]}

    hist = [
      {"provider": "workbuddy-ai", "user": "workbuddy-a", "lines": [
        line("Credits", wb_credits_points),
        line("Total credits", wb_total_points),
        line("deepseek-v4.1-flash tokens (est.)", [("2026-12-02T20:00:00Z", 100), ("2026-12-03T10:00:00Z", 50)]),
      ]},
      {"provider": "kiro", "user": "kiro-a", "lines": [
        line("kiroween-2026", [("2026-12-02T20:00:00Z", 80), ("2026-12-03T10:00:00Z", 70)]),
      ]},
    ]
    if wb_b_points is not None:
      hist.append({"provider": "workbuddy-ai", "user": "workbuddy-b", "lines": [line("Credits", wb_b_points)]})
    self.quota_hist_file.write_text(json.dumps(hist))

  def test_credit_watch_known_good_and_boundaries_stay_quiet(self):
    # Drop before the 24h cutoff, refill (rise), token-estimate window, promo_credit Kiro burn, and a point after end_dt are all ignored.
    self.write_credit_fixture(
      wb_credits_points=[("2026-12-01T00:00:00Z", 100), ("2026-12-02T10:00:00Z", 98), ("2026-12-03T10:00:00Z", 98), ("2026-12-04T00:00:00Z", 10)],
      wb_total_points=[("2026-12-02T12:00:00Z", 40), ("2026-12-03T01:00:00Z", 100)],
    )
    res = self.run_audit()
    self.assertEqual(res.returncode, 0, res.stderr)
    self.assertIn("Magpie 來源腐化與到期對帳無異常", res.stdout)
    self.assertNotIn("免費點數被扣", res.stdout)
    self.assertIn("點數監看 2 個帳號", res.stdout)

  def test_credit_watch_ignores_request_count_windows(self):
    # OpenRouter's "Free models" window counts daily requests (unit=requests); using it is not a credit charge.
    self.write_credit_fixture(
      wb_credits_points=[("2026-12-02T10:00:00Z", 100), ("2026-12-03T10:00:00Z", 100)],
      wb_total_points=[],
    )
    quota = json.loads(self.quota_file.read_text())
    quota[0]["windows"].append({"name": "Free models", "used": 56, "remaining": 44, "limit": 1000, "unit": "requests"})
    self.quota_file.write_text(json.dumps(quota))
    hist = json.loads(self.quota_hist_file.read_text())
    hist[0]["lines"].append({"name": "Free models", "points": [
      {"at": "2026-12-02T20:00:00Z", "left": 100}, {"at": "2026-12-03T10:00:00Z", "left": 44}]})
    self.quota_hist_file.write_text(json.dumps(hist))
    res = self.run_audit()
    self.assertEqual(res.returncode, 0, res.stderr)
    self.assertNotIn("免費點數被扣", res.stdout)

  def test_credit_watch_known_bad_flags_drain_without_double_counting(self):
    unsafe_out = self.root / "unsafe.txt"
    self.write_credit_fixture(
      # Credits 100 → 98.9 inside the window = 1.1 pts; Total credits (1.0 pts) overlaps it and must not be added (3.10 if it were).
      wb_credits_points=[("2026-12-02T10:00:00Z", 100), ("2026-12-03T05:00:00Z", 99.5), ("2026-12-03T10:00:00Z", 98.9)],
      wb_total_points=[("2026-12-02T10:00:00Z", 100), ("2026-12-03T10:00:00Z", 100 - 100 / 190)],
      # No point before the cutoff: the first in-window point is the baseline.
      wb_b_points=[("2026-12-03T02:00:00Z", 100), ("2026-12-03T09:00:00Z", 99)],
    )
    res = self.run_audit(extra_env={"MAGPIE_ROT_UNSAFE_OUT": str(unsafe_out)})
    self.assertEqual(res.returncode, 0, res.stderr)
    self.assertIn("[免費點數被扣] `workbuddy-ai`（台帳 billing_mode=unknown，不該扣點）2 個帳號共被扣約 2.10 點", res.stdout)
    self.assertIn("workbuddy-a `Credits` 1.10 點，自 12-02 18:00 起", res.stdout)
    self.assertIn("workbuddy-b `Credits` 1.00 點，自 12-03 10:00 起", res.stdout)
    self.assertNotIn("`kiro`（台帳", res.stdout)
    self.assertIn("workbuddy-ai", set(unsafe_out.read_text(encoding="utf-8").splitlines()))

  def test_credit_watch_cli_path_fail_loud_and_off_switch(self):
    self.write_credit_fixture(
      wb_credits_points=[("2026-12-02T10:00:00Z", 100), ("2026-12-03T10:00:00Z", 97)],
      wb_total_points=[],
    )
    stub = self.root / "magpie-stub.sh"
    stub.write_text(
      "#!/bin/sh\n"
      f"if [ \"$2\" = history ]; then cat '{self.quota_hist_file}'; else echo 'plugin: log line' >&2; cat '{self.quota_file}'; fi\n"
    )
    stub.chmod(0o755)
    no_fixture = {"MAGPIE_ROT_QUOTA_JSON": None, "MAGPIE_ROT_QUOTA_HISTORY_JSON": None}

    res = self.run_audit(extra_env={**no_fixture, "MAGPIE_ROT_MAGPIE_CMD": str(stub)})
    self.assertEqual(res.returncode, 0, res.stderr)
    self.assertIn("[免費點數被扣] `workbuddy-ai`", res.stdout)

    failing = self.root / "magpie-fail.sh"
    failing.write_text("#!/bin/sh\nexit 3\n")
    failing.chmod(0o755)
    res = self.run_audit(extra_env={**no_fixture, "MAGPIE_ROT_MAGPIE_CMD": str(failing)})
    self.assertEqual(res.returncode, 0, res.stderr)
    self.assertIn("[點數監看失敗] 無法讀取 `magpie quota`（RuntimeError: exit 3）", res.stdout)
    self.assertIn("點數監看未執行", res.stdout)

    self.quota_file.write_text("{corrupt")
    res = self.run_audit()
    self.assertIn("[點數監看失敗]", res.stdout)
    self.assertIn("自檢：", res.stdout)

    res = self.run_audit(extra_env={**no_fixture, "MAGPIE_ROT_CHECK_QUOTA": "0", "MAGPIE_ROT_MAGPIE_CMD": str(self.root / "missing")})
    self.assertEqual(res.returncode, 0, res.stderr)
    self.assertNotIn("點數監看失敗", res.stdout)
    self.assertIn("點數監看未執行", res.stdout)

  def test_credit_watch_live_run_counts_point_written_by_its_own_read(self):
    # Regression (2026-12-07 real Kiro replay): the audit's own `quota --json` read writes the newest history point;
    # taking "now" before that read dropped the point and hid a real 0.8-credit drain.
    self.write_credit_fixture(wb_credits_points=[], wb_total_points=[])
    stub = self.root / "magpie-live.sh"
    stub.write_text(
      "#!/bin/sh\n"
      "if [ \"$2\" = history ]; then cat '" + str(self.quota_hist_file) + "'; exit 0; fi\n"
      "sleep 1\n"
      "now=$(date -u +%Y-%m-%dT%H:%M:%SZ)\n"
      "old=$(python3 -c 'import datetime as d; print((d.datetime.now(d.timezone.utc)-d.timedelta(days=2)).strftime(\"%Y-%m-%dT%H:%M:%SZ\"))')\n"
      "printf '[{\"provider\":\"workbuddy-ai\",\"user\":\"workbuddy-a\",\"lines\":[{\"name\":\"Credits\",\"points\":"
      "[{\"at\":\"%s\",\"left\":100},{\"at\":\"%s\",\"left\":99}]}]}]' \"$old\" \"$now\" > '" + str(self.quota_hist_file) + "'\n"
      "cat '" + str(self.quota_file) + "'\n"
    )
    stub.chmod(0o755)
    res = self.run_audit(extra_env={
      "MAGPIE_ROT_DATE": None, "LOCAL_ANALYSIS_DATE": None,
      "MAGPIE_ROT_QUOTA_JSON": None, "MAGPIE_ROT_QUOTA_HISTORY_JSON": None,
      "MAGPIE_ROT_MAGPIE_CMD": str(stub), "MAGPIE_ROT_PROBE_ZERO_TRAFFIC": "0",
    })
    self.assertEqual(res.returncode, 0, res.stderr)
    self.assertIn("[免費點數被扣] `workbuddy-ai`（台帳 billing_mode=unknown，不該扣點）1 個帳號共被扣約 1.00 點", res.stdout)

  def test_corrupt_ledger_or_providers_exits_nonzero_fail_loud(self):
    self.write_clean_fixture()
    self.ledger_file.write_text("{corrupt json")
    res = self.run_audit()
    self.assertNotEqual(res.returncode, 0)
    self.assertIn("failed reading ledger", res.stderr)


if __name__ == "__main__":
  unittest.main()
