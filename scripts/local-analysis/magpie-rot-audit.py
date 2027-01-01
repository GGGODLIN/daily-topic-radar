#!/usr/bin/env python3
"""magpie-rot-audit.py — Magpie 已接入來源腐化、到期、灰故障與零流量主動健檢（唯讀提示型 detector）。

Threat model（對齊 gate-authoring）：
- 類型：提示型 detector（掛在 /daily-local 的 free-pool-daily.sh 內，非 CC PreToolUse hook）。
- 只讀與診斷探測：不自動停用 provider、不刪路由、不改台帳；處置一律交人類拍板。
- Fail-loud：台帳或 providers.json 缺檔／損壞時以非零退出；公開查價或零流量探測失敗一律列 ⚠，不靜默當成綠燈。
- 明文不保證：公開 JSON 零價僅涵蓋文字輸入／輸出單價（不含 web_search 等附加費）；未提供公開價格 API 的預付／訂閱池靠台帳到期日與錯誤碼對帳，不保證即時讀到第三方後台餘額。
- 免費點數被扣（事後偵測）：台帳 `billing_mode` 不是 `promo_credit`／`subscription_or_shared` 的來源，登記上不該花點數；
  比對 Magpie 額度歷史，有單位、有上限的點數窗比 24 小時前（或之前最後一筆紀錄）少就報。明文不保證：只在扣了之後才知道；
  重置當下扣掉的點會被重置蓋掉；token 估算窗與只有百分比的速率窗不看；`magpie quota` 讀不到的供應商不在範圍內。
"""

import datetime
import gzip
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
import zlib
from collections import Counter, defaultdict
from pathlib import Path

TAIPEI = datetime.timezone(datetime.timedelta(hours=8))
FALLBACK_MASK_THRESHOLD = 10
# 台帳登記本來就會花點數的計費模式；其餘來源（零價、隔離免費、未知）點數一變少就是異常。
CREDIT_SPENDING_MODES = ("promo_credit", "subscription_or_shared")


def parse_iso_ts(raw):
  if not raw or not isinstance(raw, str):
    return None
  s = raw.strip()
  if s.endswith("Z"):
    s = s[:-1] + "+00:00"
  # Python 3.11+ handles nanoseconds in fromisoformat on some builds, trim >6 fractional digits safely.
  if "." in s:
    head, tail = s.split(".", 1)
    tz_pos = -1
    for idx in range(len(tail)):
      if tail[idx] in "+-":
        tz_pos = idx
        break
    if tz_pos != -1:
      frac, tz_part = tail[:tz_pos], tail[tz_pos:]
    else:
      frac, tz_part = tail, ""
    s = f"{head}.{frac[:6]}{tz_part}"
  try:
    dt = datetime.datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)
  except ValueError:
    return None


def iter_usage_since(usage_path: Path, cutoff_dt: datetime.datetime):
  """Read usage.jsonl from EOF backwards in 4MB chunks until timestamps precede cutoff_dt."""
  if not usage_path.is_file():
    return [], False
  chunk_size = 4 * 1024 * 1024
  matched = []
  try:
    with usage_path.open("rb") as f:
      f.seek(0, os.SEEK_END)
      pos = f.tell()
      carry = b""
      while pos > 0:
        read_len = min(chunk_size, pos)
        pos -= read_len
        f.seek(pos)
        buf = f.read(read_len) + carry
        lines = buf.split(b"\n")
        if pos > 0:
          carry = lines[0]
          lines = lines[1:]
        else:
          carry = b""
        oldest_in_chunk = None
        for raw_line in reversed(lines):
          raw_line = raw_line.strip()
          if not raw_line:
            continue
          try:
            row = json.loads(raw_line)
          except ValueError:
            continue
          ts = parse_iso_ts(row.get("t") or row.get("time") or row.get("timestamp"))
          if ts is None:
            continue
          if oldest_in_chunk is None or ts < oldest_in_chunk:
            oldest_in_chunk = ts
          if ts >= cutoff_dt:
            matched.append((ts, row))
        if oldest_in_chunk is not None and oldest_in_chunk < cutoff_dt - datetime.timedelta(hours=6):
          break
  except OSError:
    return [], False
  matched.reverse()
  return matched, True


def iter_routing_24h(routing_dir: Path, cutoff_24h: datetime.datetime, ref_date: datetime.date):
  if not routing_dir.is_dir():
    return [], ["routing 目錄不存在"]
  min_date = (ref_date - datetime.timedelta(days=2)).isoformat()
  try:
    files = sorted(routing_dir.iterdir())
  except OSError as exc:
    return [], [f"無法列舉 routing 目錄 ({type(exc).__name__})"]
  out = []
  read_errors = []
  for p in files:
    name = p.name
    if not (name.endswith(".jsonl") or name.endswith(".jsonl.gz")):
      continue
    date_prefix = name[:10]
    if len(date_prefix) == 10 and date_prefix[4] == "-" and date_prefix < min_date:
      continue
    opener = gzip.open if name.endswith(".gz") else open
    try:
      with opener(p, "rt", encoding="utf-8", errors="replace") as fh:
        for line in fh:
          line = line.strip()
          if not line:
            continue
          try:
            rec = json.loads(line)
          except ValueError:
            continue
          ts = parse_iso_ts(rec.get("t") or rec.get("time") or rec.get("started_at"))
          if ts is not None and not cutoff_24h <= ts <= cutoff_24h + datetime.timedelta(hours=24):
            continue
          out.append(rec)
    except (OSError, EOFError, zlib.error) as exc:
      read_errors.append(f"{name}:{type(exc).__name__}")
  return out, read_errors


def try_provider_id(try_obj: dict) -> str:
  raw = str(try_obj.get("provider") or try_obj.get("id") or "")
  return raw.split("@", 1)[0].split(":", 1)[0]


def fetch_endpoint_fallback(base_models_url: str, mid: str):
  ep_url = f"{base_models_url.rstrip('/')}/{mid}/endpoints"
  req = urllib.request.Request(ep_url, headers={"User-Agent": "magpie-rot-audit/1.0"})
  try:
    with urllib.request.urlopen(req, timeout=12) as r:
      payload = json.loads(r.read().decode("utf-8", errors="replace"))
    data = payload.get("data") if isinstance(payload, dict) else None
    if isinstance(data, dict):
      eps = data.get("endpoints") or []
      if eps and isinstance(eps[0], dict) and isinstance(eps[0].get("pricing"), dict):
        return {"id": data.get("id") or mid, "pricing": eps[0]["pricing"]}
  except Exception:
    return None
  return None


def check_public_pricing(pid: str, url: str, free_models: list[str], ref_date: datetime.date, warn_days: int):
  findings = []
  unsafe_targets = {f"{pid}/{m}" for m in free_models}
  req = urllib.request.Request(url, headers={"User-Agent": "magpie-rot-audit/1.0"})
  try:
    with urllib.request.urlopen(req, timeout=15) as r:
      payload = json.loads(r.read().decode("utf-8", errors="replace"))
  except Exception as exc:
    findings.append(f"⚠ [公開查價失敗] `{pid}` 無法讀取定價目錄（{type(exc).__name__}）——零價狀態未驗證")
    return findings, {pid} | unsafe_targets

  items = payload.get("data") if isinstance(payload, dict) else payload
  if not isinstance(items, list):
    findings.append(f"⚠ [公開查價失敗] `{pid}` 定價目錄格式非預期——零價狀態未驗證")
    return findings, {pid} | unsafe_targets

  flagged = set()
  catalog = {str(m.get("id")): m for m in items if isinstance(m, dict) and m.get("id")}
  for mid in sorted(set(free_models)):
    entry = catalog.get(mid)
    if entry is None:
      entry = fetch_endpoint_fallback(url, mid)
    if entry is None:
      findings.append(f"⚠ [免費型號下架] `{pid}/{mid}` 已不在上游公開目錄")
      flagged.add(f"{pid}/{mid}")
      continue
    pricing = entry.get("pricing")
    if not isinstance(pricing, dict):
      findings.append(f"⚠ [公開查價缺欄] `{pid}/{mid}` 公開目錄缺少 `pricing` 欄位")
      flagged.add(pid)
      flagged.add(f"{pid}/{mid}")
      continue
    raw_in = pricing.get("prompt") if "prompt" in pricing else pricing.get("input")
    raw_out = pricing.get("completion") if "completion" in pricing else pricing.get("output")
    if raw_in is None or raw_out is None:
      findings.append(f"⚠ [公開查價缺欄] `{pid}/{mid}` 公開目錄缺少輸入或輸出單價欄位 `{pricing}`")
      flagged.add(pid)
      flagged.add(f"{pid}/{mid}")
      continue
    try:
      p_in = float(raw_in)
      p_out = float(raw_out)
    except (TypeError, ValueError):
      findings.append(f"⚠ [公開查價異常] `{pid}/{mid}` 無法解析價格欄位 `{pricing}`")
      flagged.add(pid)
      flagged.add(f"{pid}/{mid}")
      continue
    if p_in != 0.0 or p_out != 0.0:
      findings.append(f"⚠ [限免轉收費] `{pid}/{mid}` 上游公開單價已非零（prompt={p_in}, completion={p_out}）")
      flagged.add(pid)
      flagged.add(f"{pid}/{mid}")
    exp_raw = entry.get("expiration_date")
    if isinstance(exp_raw, str) and len(exp_raw) >= 10:
      try:
        exp_date = datetime.date.fromisoformat(exp_raw[:10])
        days_left = (exp_date - ref_date).days
        if days_left < 0:
          findings.append(f"⚠ [限免型號已過期] `{pid}/{mid}` 公開 `expiration_date={exp_date.isoformat()}` 已過期")
          flagged.add(f"{pid}/{mid}")
        elif days_left <= warn_days:
          findings.append(f"⚠ [限免型號即將到期] `{pid}/{mid}` 公開 `expiration_date={exp_date.isoformat()}`（剩 {days_left} 天）")
      except ValueError:
        pass
  return findings, flagged


def load_magpie_quota(file_env: str, cli_args: list[str], timeout: int):
  path = (os.environ.get(file_env) or "").strip()
  if path:
    return json.loads(Path(path).read_text(encoding="utf-8"))
  cmd = os.environ.get("MAGPIE_ROT_MAGPIE_CMD") or str(Path.home() / ".magpie-machine/bin/magpie-run")
  res = subprocess.run([cmd, *cli_args], capture_output=True, text=True, timeout=timeout, check=False)
  if res.returncode != 0:
    raise RuntimeError(f"exit {res.returncode}")
  return json.loads(res.stdout)


def check_credit_drain(quota_now, quota_hist, watched_pids: set[str], end_dt: datetime.datetime):
  """Return ({pid: [(user, window, points, since)]}, watched account count).

  since 是比對起點：24 小時前（含）最後一筆紀錄；中間沒人讀額度時它會更早，扣點可能發生在這段期間任何時候。
  """
  limits = {}
  for entry in quota_now if isinstance(quota_now, list) else []:
    if not isinstance(entry, dict) or entry.get("provider") not in watched_pids:
      continue
    user = str(entry.get("user") or "").lower()
    for w in entry.get("windows") or []:
      if not isinstance(w, dict):
        continue
      limit = w.get("limit")
      # 請求次數窗（如 OpenRouter「Free models」每日 1,000 次）只是用量配額，耗用不代表扣點。
      if w.get("unit") == "requests":
        continue
      if w.get("unit") and isinstance(limit, (int, float)) and limit > 0:
        limits[(entry["provider"], user, w.get("name"))] = float(limit)

  cutoff = end_dt - datetime.timedelta(hours=24)
  per_account = {}
  for acct in quota_hist if isinstance(quota_hist, list) else []:
    if not isinstance(acct, dict):
      continue
    pid = acct.get("provider")
    user = str(acct.get("user") or "").lower()
    for line in acct.get("lines") or []:
      key = (pid, user, line.get("name") if isinstance(line, dict) else None)
      if key not in limits:
        continue
      pts = []
      for p in line.get("points") or []:
        at = parse_iso_ts(p.get("at")) if isinstance(p, dict) else None
        left = p.get("left") if isinstance(p, dict) else None
        if at is not None and isinstance(left, (int, float)) and at <= end_dt:
          pts.append((at, float(left)))
      pts.sort()
      # Magpie 只留同值連續段的頭尾點，所以 cutoff 前最後一點就是當時的餘額。
      start = 0
      for i, (at, _) in enumerate(pts):
        if at <= cutoff:
          start = i
      # 只加總下降；回升是週期重置或補點，不抵銷已扣的。
      drop_pct = sum(max(0.0, pts[i - 1][1] - pts[i][1]) for i in range(start + 1, len(pts)))
      if drop_pct > 1e-6:
        amount = drop_pct * limits[key] / 100
        # 同一帳號的「點數／加購點數／總點數」互相包含，取最大的一個窗，避免重複計算。
        prev = per_account.get((pid, user))
        if prev is None or amount > prev[1]:
          per_account[(pid, user)] = (line.get("name"), amount, pts[start][0])

  drained = defaultdict(list)
  for (pid, user), (window, amount, since) in per_account.items():
    drained[pid].append((user, window, amount, since))
  return drained, len({(pid, user) for pid, user, _ in limits})


def pick_probe_model(prov: dict, listed_models: set[str], ledger_meta: dict | None = None, unsafe_targets: set[str] | None = None):
  pid = prov["id"]
  unsafe = unsafe_targets or set()
  meta = ledger_meta or {}
  require_free = meta.get("billing_mode") == "api_zero_price"
  delisted = set(prov.get("delisted") or []) if isinstance(prov.get("delisted"), list) else set()

  def acceptable(full_id: str) -> bool:
    if full_id in unsafe:
      return False
    if require_free and ":free" not in full_id:
      return False
    return True

  explicit = meta.get("probe_model")
  if isinstance(explicit, str) and explicit.strip():
    raw_exp = explicit.strip()
    full_exp = raw_exp if raw_exp.startswith(f"{pid}/") else f"{pid}/{raw_exp}"
    if full_exp.removeprefix(f"{pid}/") not in delisted and acceptable(full_exp):
      return full_exp

  models = prov.get("models")
  if isinstance(models, list):
    for m in models:
      mid = m.get("id") if isinstance(m, dict) else (m if isinstance(m, str) else None)
      if mid and mid not in delisted:
        full = mid if mid.startswith(f"{pid}/") else f"{pid}/{mid}"
        if acceptable(full):
          return full
  elif isinstance(models, dict):
    for mid, mobj in models.items():
      if mid in delisted or (isinstance(mobj, dict) and mobj.get("delisted")):
        continue
      full = mid if mid.startswith(f"{pid}/") else f"{pid}/{mid}"
      if acceptable(full):
        return full
  prefix = f"{pid}/"
  candidates = sorted(
    m for m in listed_models
    if m.startswith(prefix) and m.removeprefix(prefix) not in delisted and acceptable(m)
  )
  return candidates[0] if candidates else None


def probe_zero_traffic_provider(
  base_url: str,
  key: str,
  prov: dict,
  listed_models: set[str],
  ledger_meta: dict | None = None,
  unsafe_targets: set[str] | None = None,
):
  pid = prov["id"]
  meta = ledger_meta or {}
  target_model = pick_probe_model(prov, listed_models, meta, unsafe_targets)
  if not target_model:
    return "fail", f"⚠ [零流量探測失敗] `{pid}`（7 天零流量）找不到可探測模型 ID（設定、台帳與 `/v1/models` 皆無可用型號）"

  probe_api = str(meta.get("probe_api") or "").strip().lower()
  if probe_api == "systemone":
    use_systemone = True
  elif probe_api == "chat":
    use_systemone = False
  else:
    lower_m = target_model.lower()
    use_systemone = bool(prov.get("decide")) and (
      not bool(prov.get("chat") or prov.get("url"))
      or any(tok in lower_m for tok in ("decider", "/jev", "jev-", "/d3", "/clef"))
    )

  headers = {"Content-Type": "application/json", "User-Agent": "magpie-rot-audit/1.0"}
  if key:
    headers["Authorization"] = f"Bearer {key}"

  if use_systemone:
    body = json.dumps({
      "model": target_model,
      "state": {"ping": "1"},
      "questions": {"ok": {"type": "noul", "instructions": "Is ping equal to 1?"}},
    }).encode("utf-8")
    endpoint = f"{base_url.rstrip('/')}/systemone"
  else:
    body = json.dumps({
      "model": target_model,
      "messages": [{"role": "user", "content": "ping"}],
      "max_tokens": 64,
      "temperature": 0,
      "metadata": {"budget_mode": "diagnostic"},
    }).encode("utf-8")
    endpoint = f"{base_url.rstrip('/')}/chat/completions"

  req = urllib.request.Request(endpoint, data=body, method="POST", headers=headers)
  try:
    with urllib.request.urlopen(req, timeout=45) as r:
      data = json.loads(r.read().decode("utf-8", errors="replace"))
      if use_systemone:
        answers = (data.get("answers") if isinstance(data, dict) else None) or {}
        if not isinstance(answers.get("ok"), dict):
          return "fail", f"⚠ [零流量探測失敗] `{pid}`（7 天零流量，`{target_model}`）決策端點回 HTTP 200 但缺少 answers.ok"
        return "ok", f"{pid} ({target_model}) systemone 200 OK"
      msg = ((data.get("choices") or [{}])[0].get("message")) or {}
      content = (msg.get("content") or "").strip()
      reasoning = (msg.get("reasoning") or msg.get("reasoning_content") or "").strip()
      comp_tok = ((data.get("usage") or {}).get("completion_tokens")) or 0
      if not content and not reasoning and comp_tok <= 0:
        return "fail", f"⚠ [零流量探測失敗] `{pid}`（7 天零流量，`{target_model}`）回 HTTP 200 但零輸出"
      return "ok", f"{pid} ({target_model}) 200 OK"
  except urllib.error.HTTPError as exc:
    try:
      err_txt = exc.read(160).decode("utf-8", errors="replace").replace("\n", " ").strip()
    except Exception:
      err_txt = ""
    return "fail", f"⚠ [零流量探測失敗] `{pid}`（7 天零流量，`{target_model}`）回 HTTP {exc.code}：{err_txt[:120]}"
  except Exception as exc:
    return "fail", f"⚠ [零流量探測失敗] `{pid}`（7 天零流量，`{target_model}`）連線異常：{type(exc).__name__}"


def main(argv=None):
  argv = list(sys.argv[1:] if argv is None else argv)
  if argv and argv[0] not in ("--daily-report",):
    print(f"Unsupported arguments: {argv}", file=sys.stderr)
    return 2

  home = Path.home()
  providers_path = Path(os.environ.get("MAGPIE_ROT_PROVIDERS") or (home / ".magpie-machine/home/.config/magpie/providers.json"))
  plugins_path = Path(os.environ.get("MAGPIE_ROT_PLUGINS") or (home / ".magpie-machine/home/.config/magpie/plugins.json"))
  usage_path = Path(os.environ.get("MAGPIE_ROT_USAGE") or (home / ".magpie-machine/home/.config/magpie/usage.jsonl"))
  routing_dir = Path(os.environ.get("MAGPIE_ROT_ROUTING_DIR") or (home / ".magpie-machine/home/.config/magpie/routing"))
  ledger_path = Path(os.environ.get("MAGPIE_ROT_LEDGER") or (home / "Desktop/projects/magpie-sources-ledger.json"))
  gateway_url = (os.environ.get("MAGPIE_ROT_GATEWAY_URL") or os.environ.get("FREE_POOL_MAGPIE_URL") or "http://127.0.0.1:18417/v1").rstrip("/")
  probed_already = {
    x.strip()
    for x in (os.environ.get("MAGPIE_ROT_ALREADY_PROBED") or "").split(",")
    if x.strip()
  }
  do_probe_zero = (os.environ.get("MAGPIE_ROT_PROBE_ZERO_TRAFFIC") or "1").strip() not in ("0", "false", "off")
  do_pricing_api = (os.environ.get("MAGPIE_ROT_CHECK_PRICING_API") or "1").strip() not in ("0", "false", "off")
  do_credit_watch = (os.environ.get("MAGPIE_ROT_CHECK_QUOTA") or "1").strip() not in ("0", "false", "off")

  key = (os.environ.get("MAGPIE_ROT_KEY") or os.environ.get("FREE_POOL_MAGPIE_KEY") or "").strip()
  key_file = home / ".magpie-machine/probe-key.private"
  if not key and key_file.is_file():
    try:
      key = key_file.read_text(encoding="utf-8").strip()
    except OSError:
      key = ""

  date_str = (os.environ.get("MAGPIE_ROT_DATE") or os.environ.get("LOCAL_ANALYSIS_DATE") or "").strip()
  if date_str:
    try:
      ref_date = datetime.date.fromisoformat(date_str)
    except ValueError as exc:
      print(f"magpie-rot-audit: invalid date {date_str!r}: {exc}", file=sys.stderr)
      return 2
    # 當天清晨例行跑時若用當日 23:59:59 當結算點，24h 窗起點會落在當日零時、實際只涵蓋起跑前幾小時（2026-12-10 漏算 102 筆接手、誤探有流量的來源）；重播過去日期才停在當日結尾。
    day_end = datetime.datetime.combine(ref_date, datetime.time(23, 59, 59), tzinfo=TAIPEI)
    now_dt = min(day_end, datetime.datetime.now(TAIPEI))
  else:
    now_dt = datetime.datetime.now(TAIPEI)
    ref_date = now_dt.date()

  try:
    cfg = json.loads(providers_path.read_text(encoding="utf-8"))
    providers_list = cfg.get("providers")
    groups_list = cfg.get("groups")
    if not isinstance(providers_list, list) or not isinstance(groups_list, list):
      raise ValueError("providers/groups must be lists")
  except Exception as exc:
    print(f"magpie-rot-audit: failed reading providers.json ({providers_path}): {exc}", file=sys.stderr)
    return 1

  try:
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    ledger_sources = ledger.get("sources")
    if not isinstance(ledger_sources, dict):
      raise ValueError("ledger.sources must be object")
  except Exception as exc:
    print(f"magpie-rot-audit: failed reading ledger ({ledger_path}): {exc}", file=sys.stderr)
    return 1

  providers = {p["id"]: p for p in providers_list if isinstance(p, dict) and p.get("id")}
  enabled_pids = [pid for pid, p in providers.items() if not p.get("off")]

  active_plugin_ids = set()
  if plugins_path.is_file():
    try:
      pdata = json.loads(plugins_path.read_text(encoding="utf-8"))
      for entry in pdata.get("plugins") or []:
        if isinstance(entry, dict) and not entry.get("off"):
          spec = str(entry.get("spec") or "")
          for known in ("kiro", "qoder"):
            if known in spec:
              active_plugin_ids.add(known)
    except Exception:
      pass

  findings = []
  unsafe_targets = set()

  # 1. 台帳覆蓋與到期日檢查
  tracked_count = 0
  for pid in sorted(set(enabled_pids) | active_plugin_ids):
    meta = ledger_sources.get(pid)
    if not isinstance(meta, dict):
      findings.append(f"⚠ [台帳漏登] `{pid}` 已啟用但未登錄於 `magpie-sources-ledger.json`（請補計費模式與到期日）")
      unsafe_targets.add(pid)
      continue
    tracked_count += 1
    # 有些來源（如 Pirten）會把單句 hello 判成一場失敗的對話，探測本身就扣分
    if meta.get("probe") is False:
      unsafe_targets.add(pid)
    exp_raw = meta.get("expires_at")
    warn_days = int(meta.get("warn_days_before", 7))
    overage = meta.get("overage_behavior") or "unknown"
    if isinstance(exp_raw, str) and exp_raw.strip():
      raw_s = exp_raw.strip()
      if "T" in raw_s:
        exp_dt = parse_iso_ts(raw_s)
        if exp_dt is None:
          findings.append(f"⚠ [台帳格式錯誤] `{pid}` 的 `expires_at={exp_raw!r}` 非有效 ISO-8601")
          unsafe_targets.add(pid)
        else:
          delta_sec = (exp_dt - now_dt).total_seconds()
          days_left = int(delta_sec // 86400)
          if delta_sec <= 0:
            findings.append(f"⚠ [促銷已過期] `{pid}` 台帳到期時刻為 {raw_s} 但仍啟用（overage={overage}）")
            unsafe_targets.add(pid)
          elif days_left <= warn_days:
            findings.append(f"⚠ [即將到期] `{pid}` 將於 {raw_s} 到期（剩 {days_left} 天，overage={overage}）")
      else:
        try:
          exp_date = datetime.date.fromisoformat(raw_s[:10])
          days_left = (exp_date - ref_date).days
          if days_left < 0:
            findings.append(f"⚠ [促銷已過期] `{pid}` 台帳到期日為 {exp_date.isoformat()}（已過期 {-days_left} 天）但仍啟用（overage={overage}）")
            unsafe_targets.add(pid)
          elif days_left <= warn_days:
            findings.append(f"⚠ [即將到期] `{pid}` 將於 {exp_date.isoformat()} 到期（剩 {days_left} 天，overage={overage}）")
        except ValueError:
          findings.append(f"⚠ [台帳格式錯誤] `{pid}` 的 `expires_at={exp_raw!r}` 非有效 YYYY-MM-DD")
          unsafe_targets.add(pid)

  # 2. 空群組風險（群組啟用且有成員，但所有成員所屬 provider 均已 off）
  for g in groups_list:
    if not isinstance(g, dict) or g.get("off"):
      continue
    gid = g.get("id") or "?"
    mems = [m for m in (g.get("members") or []) if isinstance(m, str) and "/" in m]
    if not mems:
      continue
    active_mems = []
    for m in mems:
      mpid = m.split("/", 1)[0]
      if mpid in providers and providers[mpid].get("off") is True:
        continue
      active_mems.append(m)
    if not active_mems:
      findings.append(f"⚠ [空群組風險] `group/{gid}` 全部 {len(mems)} 個靜態成員所屬 provider 皆已停用")

  # 3. 公開零價 API 事前核對（如 openrouter :free）
  if do_pricing_api:
    for pid in enabled_pids:
      meta = ledger_sources.get(pid) or {}
      pricing_url = meta.get("pricing_api")
      if not pricing_url:
        continue
      free_models = []
      delisted = set(providers[pid].get("delisted") or []) if isinstance(providers[pid].get("delisted"), list) else set()
      def strip_effort(mid_str: str) -> str:
        for eff in (":low", ":medium", ":high", ":xhigh", ":max"):
          if mid_str.endswith(eff):
            return mid_str[:-len(eff)]
        return mid_str

      p_models = providers[pid].get("models")
      if isinstance(p_models, dict):
        for mid, mobj in p_models.items():
          if mid in delisted or (isinstance(mobj, dict) and mobj.get("delisted")):
            continue
          clean_mid = strip_effort(mid.removeprefix(f"{pid}/"))
          if clean_mid.endswith(":free"):
            free_models.append(clean_mid)
      elif isinstance(p_models, list):
        for m in p_models:
          mid = m.get("id") if isinstance(m, dict) else (m if isinstance(m, str) else "")
          if mid in delisted:
            continue
          clean_mid = strip_effort(mid.removeprefix(f"{pid}/"))
          if clean_mid.endswith(":free"):
            free_models.append(clean_mid)
      for g in groups_list:
        for m in g.get("members") or []:
          if isinstance(m, str) and m.startswith(f"{pid}/") and ":free" in m:
            sub = strip_effort(m.split("/", 1)[1])
            if sub not in delisted and sub.endswith(":free"):
              free_models.append(sub)
      if free_models:
        warn_days = int(meta.get("warn_days_before", 7))
        p_findings, p_flagged = check_public_pricing(pid, pricing_url, free_models, ref_date, warn_days)
        findings.extend(p_findings)
        unsafe_targets.update(p_flagged)

  # 3b. 免費點數被扣（限免結束或模型轉收費的事後訊號；沒有公開價格的來源只能靠這個）
  credit_selfcheck = "點數監看未執行"
  if do_credit_watch:
    watched = {
      pid for pid in set(enabled_pids) | active_plugin_ids
      if isinstance(ledger_sources.get(pid), dict)
      and ledger_sources[pid].get("billing_mode") not in CREDIT_SPENDING_MODES
    }
    try:
      # 先讀一次即時額度，Magpie 才會在歷史裡記下現在這一點。
      quota_now = load_magpie_quota("MAGPIE_ROT_QUOTA_JSON", ["quota", "--json"], 120)
      quota_hist = load_magpie_quota("MAGPIE_ROT_QUOTA_HISTORY_JSON", ["quota", "history", "--days", "8", "--json"], 60)
    except Exception as exc:
      findings.append(f"⚠ [點數監看失敗] 無法讀取 `magpie quota`（{type(exc).__name__}: {str(exc)[:80]}）——免費點數有沒有被扣未驗證")
    else:
      # 讀完才取時間，剛觸發的那筆紀錄才不會被當成未來排除；帶日期時只以當天 23:59:59 封頂，不能用讀取前取的 now_dt。
      read_dt = datetime.datetime.now(TAIPEI)
      end_dt = min(day_end, read_dt) if date_str else read_dt
      drained, watched_accounts = check_credit_drain(quota_now, quota_hist, watched, end_dt)
      credit_selfcheck = f"點數監看 {watched_accounts} 個帳號"
      for pid in sorted(drained):
        rows = sorted(drained[pid], key=lambda r: -r[2])
        total = sum(r[2] for r in rows)
        sample = "、".join(
          f"{u.split(' (', 1)[0][:24]} `{w}` {a:.2f} 點，自 {since.astimezone(TAIPEI):%m-%d %H:%M} 起" for u, w, a, since in rows[:3]
        )
        mode = ledger_sources[pid].get("billing_mode")
        findings.append(
          f"⚠ [免費點數被扣] `{pid}`（台帳 billing_mode={mode}，不該扣點）{len(rows)} 個帳號共被扣約 {total:.2f} 點"
          f"（{sample}）——可能是限免結束或模型轉收費"
        )
        unsafe_targets.add(pid)

  unsafe_out = (os.environ.get("MAGPIE_ROT_UNSAFE_OUT") or "").strip()
  if unsafe_out:
    try:
      Path(unsafe_out).write_text("\n".join(sorted(unsafe_targets)) + ("\n" if unsafe_targets else ""), encoding="utf-8")
    except OSError as exc:
      print(f"magpie-rot-audit: failed writing unsafe targets ({unsafe_out}): {exc}", file=sys.stderr)
      return 1

  # 4. 用量與路由對帳（7d 流量分母＋24h 402/410 終端錯誤＋24h 跨商備援遮蔽）
  cutoff_7d = now_dt - datetime.timedelta(days=7)
  cutoff_24h = now_dt - datetime.timedelta(hours=24)
  usage_7d, usage_ok = iter_usage_since(usage_path, cutoff_7d)
  if not usage_ok:
    findings.append(f"⚠ [用量帳本缺失] 無法讀取 `{usage_path.name}`——7 天流量未驗證，已略過零流量主動探測以免盲打全池")

  req_count_7d = Counter()
  term_err_24h = defaultdict(Counter)
  term_err_msg = {}

  for ts, row in usage_7d:
    if ts > now_dt:
      continue
    pid = row.get("provider") or ""
    if not pid and isinstance(row.get("served"), str) and "/" in row["served"]:
      pid = row["served"].split("/", 1)[0]
    if pid:
      req_count_7d[pid] += 1
    if ts >= cutoff_24h and pid in enabled_pids:
      status = row.get("status")
      if status in (402, 410):
        term_err_24h[pid][status] += 1
        if (pid, status) not in term_err_msg and row.get("err"):
          term_err_msg[(pid, status)] = str(row.get("err"))[:100]

  for pid, scounts in sorted(term_err_24h.items()):
    for code, cnt in sorted(scounts.items()):
      sample = term_err_msg.get((pid, code), "")
      extra = f"（{sample}）" if sample else ""
      findings.append(f"⚠ [餘額／下架拒絕] 啟用中的 `{pid}` 過去 24 小時出現 HTTP {code} ×{cnt}{extra}")

  routing_24h, routing_errs = iter_routing_24h(routing_dir, cutoff_24h, ref_date)
  if routing_errs:
    findings.append(f"⚠ [路由紀錄讀取異常] `{', '.join(routing_errs[:3])}`——跨商備援遮蔽未完整驗證")
  fb_pairs = Counter()
  fb_reasons = defaultdict(Counter)
  for rec in routing_24h:
    tries = rec.get("tries")
    if not isinstance(tries, list) or len(tries) < 2:
      continue
    first = tries[0] if isinstance(tries[0], dict) else {}
    last = tries[-1] if isinstance(tries[-1], dict) else {}
    first_status = first.get("status") or 0
    last_status = last.get("status") or rec.get("status") or 0
    if first_status == 200 or not (200 <= int(last_status) < 300):
      continue
    p1 = try_provider_id(first)
    m1 = first.get("model") or ""
    p2 = try_provider_id(last)
    if not p1 or not p2 or p1 == p2:
      continue
    if p1 not in enabled_pids:
      continue
    key_pair = (f"{p1}/{m1}" if m1 else p1, p2)
    fb_pairs[key_pair] += 1
    err_s = str(first.get("error") or first.get("fail") or f"HTTP {first_status}")[:80]
    fb_reasons[key_pair][err_s] += 1

  for (leg1, p2), cnt in fb_pairs.most_common():
    if cnt >= FALLBACK_MASK_THRESHOLD:
      top_err = fb_reasons[(leg1, p2)].most_common(1)[0][0]
      findings.append(f"⚠ [備援遮蔽／灰故障] 首腿 `{leg1}` 過去 24 小時失敗並退至 `{p2}` 接手 ×{cnt}（主因：{top_err}）")

  # 5. 7 天零流量啟用來源主動探測（使用者拍板 1.b；跳過已過期／轉收費／缺帳本者）
  zero_pids = (
    [pid for pid in enabled_pids if req_count_7d[pid] == 0 and pid not in probed_already and pid not in unsafe_targets]
    if usage_ok else []
  )
  probed_ok = 0
  if do_probe_zero and usage_ok and zero_pids:
    listed_models = set()
    try:
      with urllib.request.urlopen(f"{gateway_url}/models", timeout=10) as r:
        listed_models = {
          str(m.get("id"))
          for m in (json.loads(r.read().decode("utf-8", errors="replace")).get("data") or [])
          if isinstance(m, dict) and m.get("id")
        }
    except Exception:
      listed_models = set()
    for pid in zero_pids:
      kind, detail = probe_zero_traffic_provider(
        gateway_url, key, providers[pid], listed_models, ledger_sources.get(pid), unsafe_targets
      )
      if kind == "ok":
        probed_ok += 1
      else:
        findings.append(detail)

  print("## Magpie 來源腐化與到期對帳")
  print()
  print("> 資料來源：`providers.json`＋獨立台帳 `magpie-sources-ledger.json`＋近 7 天 `usage.jsonl`／24 小時 `routing/`。")
  print()
  if not findings:
    print("Magpie 來源腐化與到期對帳無異常")
  else:
    print(f"結論：⚠ {len(findings)} 項腐化或到期提醒")
    print()
    for item in findings:
      print(f"- {item}")
  print(
    f"自檢：啟用 provider {len(enabled_pids)} 個（外掛 {len(active_plugin_ids)} 個）｜"
    f"台帳已對齊 {tracked_count} 個｜7 天零流量未探來源 {len(zero_pids)} 個（主動探測通過 {probed_ok}）｜{credit_selfcheck}"
  )
  return 0


if __name__ == "__main__":
  sys.exit(main())
