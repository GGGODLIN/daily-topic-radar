#!/usr/bin/env python3
"""Unit tests for magpie-rot-audit.py (known-good, known-bad, boundary, and fail-loud lifecycle)."""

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
    }
    if extra_env:
      env.update(extra_env)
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

  def test_corrupt_ledger_or_providers_exits_nonzero_fail_loud(self):
    self.write_clean_fixture()
    self.ledger_file.write_text("{corrupt json")
    res = self.run_audit()
    self.assertNotEqual(res.returncode, 0)
    self.assertIn("failed reading ledger", res.stderr)


if __name__ == "__main__":
  unittest.main()
