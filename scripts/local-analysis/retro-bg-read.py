"""Run the retro reading stage as single-shot OpenAI background requests paid by API credits.

Each unit gets the exact reading-seat prompt retro-workflow.js would give an agent (captured by
retro-capture-prompts.mjs) plus every file that seat would Read, inlined, and a note that replaces the agent
mechanics (rounds, Write/Edit, StructuredOutput) with "reply with the report JSON". The reply goes to the unit's
report_path; a receipt (request body, response, report text) lets `session-retro.py validate` count only the
files that were actually sent. Resumable: response ids live in <out>/state.json. The key comes from Keychain
`openai-api-key` and is never printed.

Usage: python3 -I retro-bg-read.py --plan PLAN --approval-line LINE [--window 2h|8h] [--units s01-u01,...] [--count-only]
"""
import argparse
import fcntl
import http.client
import importlib.util
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
API = "https://api.openai.com/v1/responses"
MAX_OUTPUT = 128000
LONG_CONTEXT = 272_000  # above this Sol and Astra bill the whole request at 2x input and 1.5x output
MATERIALITY = Path.home() / ".claude/references/mechanism-iteration-materiality.md"
TERMINAL = {"completed", "failed", "cancelled", "incomplete"}
POLL_S = 60

SHARED_HEAD = "以下是 Retro 閱讀席每個工作單位都相同的固定資料；工作單位的指示在下一則訊息。\n\n"
OVERRIDE = """【單次送出模式：以下覆蓋上方的操作步驟】
你不是 agent，這次沒有任何工具（不能 Read、Grep、Write、Edit、Bash、StructuredOutput）。上方要你 Read 的固定方法檔、mechanism-iteration-materiality.md 與 tracking-context.json 已附在開頭的開發者訊息；本單位的 packet_path、全部 request_index_pages 與每個 pages 的完整正文附在本訊息下方的 FILE 區塊，全文附上即等同已逐頁完整讀到 END_PAGE。所以忽略上方所有「第N輪」、平行 Read、分段寫檔、Write／Edit、StructuredOutput 交件與回件字數規定；其餘判斷規則全部照舊（反自述查核、報告形狀、outcome_fact、tracking_observations 與 role／covered、canonical [line=N] 引用、短連續原句、零 finding 合法、改善一律未拍板）。
附上的 tracking-context.json 是精簡版：只留有改動的舊問題與全部改動，並拿掉各問題的歷史場次 UUID 清單（source_sessions，改附場次數）；閱讀階段只觀察改動，判斷規則不變。
context_document（時窗前的舊段落）這次沒有附上。若時窗內事件要靠更早脈絡才判得了，就照規則保留缺口並寫進 limitations，不要猜。
read_pages 列本單位全部 page id（FILE 區塊已附全文）；unread_pages 填空陣列。
最後只輸出一個完整、合法的報告 JSON 物件：不要 Markdown 圍欄，前後不要有任何其他文字。"""
REPAIR = """【補跑模式】本單位已有報告但沒通過機械驗收，現有報告附在下方 FILE 區塊（report_path）。驗收錯誤逐條如下：
{errors}
照上方規則只修正這些錯誤指出的缺口，已通過的內容原樣保留；引文改回原文中連續、逐字的短句並對上正確的 [line=N]。輸出修正後的完整報告 JSON，不是差異或 Edit 指令。"""


def repair_prompt(prompt, errors):
  return prompt + "\n\n" + REPAIR.format(errors="\n".join(f"- {error}" for error in errors))


def retro_module():
  spec = importlib.util.spec_from_file_location("session_retro", HERE / "session-retro.py")
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


def api_key():
  return subprocess.run(["security", "find-generic-password", "-s", "openai-api-key", "-w"],
                        capture_output=True, text=True, check=True).stdout.strip()


def call(method, url, key, body=None, timeout=180):
  data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
  req = urllib.request.Request(url, data=data, method=method,
                               headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
  try:
    with urllib.request.urlopen(req, timeout=timeout) as r:
      return r.status, json.loads(r.read().decode())
  except urllib.error.HTTPError as e:
    text = e.read().decode(errors="replace")
    try:
      return e.code, json.loads(text)
    except ValueError:
      return e.code, {"raw": text[:500]}
  except (urllib.error.URLError, TimeoutError, ConnectionError,
          http.client.IncompleteRead, json.JSONDecodeError, UnicodeDecodeError) as e:
    return 0, {"raw": str(e)[:300]}


def block(path, text):
  return f"===== FILE path={path} =====\n{text}\n===== END FILE path={path} =====\n"


def slim_tracking(full):
  issue_ids = {change.get("issue_id") for change in full.get("changes", [])}
  issues = [{**{k: v for k, v in issue.items() if k != "source_sessions"},
             "source_session_count": len(issue.get("source_sessions") or [])}
            for issue in full.get("issues", [])
            if issue.get("decision") or issue.get("change_ids") or issue.get("id") in issue_ids]
  return {"changes": full.get("changes", []), "issues": issues,
          **{key: full[key] for key in ("approved_observations", "workflow_intents") if key in full}}


def shared_material(payload, run):
  files = [Path(p) for p in payload["references"]] + [MATERIALITY]
  if payload.get("tracking_context"):
    tracking = Path(payload["tracking_context"])
    slim = run / "tracking-context.reading-slim.json"
    save(slim, slim_tracking(json.loads(tracking.read_text(encoding="utf-8"))))
    files.append(slim)
  return SHARED_HEAD + "".join(block(p, p.read_text(encoding="utf-8")) for p in files), [str(p) for p in files]


def unit_files(item):
  packet = json.loads(Path(item["packet_path"]).read_text(encoding="utf-8"))
  pages = [p["path"] if isinstance(p, dict) else p for p in packet["pages"]]
  roster = [item["rule_roster"]] if item.get("rule_roster") else []
  return [item["packet_path"], *roster, *packet["request_index_pages"], *pages], pages + list(packet["request_index_pages"])


def request_body(model, shared, prompt, files, effort, window):
  text = prompt + "\n\n" + OVERRIDE + "\n\n" + "".join(block(p, Path(p).read_text(encoding="utf-8")) for p in files)
  body = {"model": model, "reasoning": {"effort": effort}, "max_output_tokens": MAX_OUTPUT,
          "prompt_cache_options": {"mode": "explicit"},
          "input": [{"role": "developer", "content": [{"type": "input_text", "text": shared,
                                                       "prompt_cache_breakpoint": {"mode": "explicit"}}]},
                    {"role": "user", "content": [{"type": "input_text", "text": text}]}],
          "background": True, "service_tier": "default"}
  if window != "soonest":
    body["background_options"] = {"completion_window": window}
  return body


def log(out, event):
  event = {"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **event}
  with open(out / "events.jsonl", "a", encoding="utf-8") as fh:
    fh.write(json.dumps(event, ensure_ascii=False) + "\n")
  print(json.dumps(event, ensure_ascii=False), flush=True)


def save(path, value):
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding="utf-8")


def finish(out, retro, item, response, sent_files, state):
  unit = item["unit"]
  request_path = Path(state[unit].get("request_path", out / "requests" / f"{unit}.json"))
  response_path = out / "responses" / request_path.name
  save(response_path, response)
  usage = response.get("usage")
  if response.get("status") != "completed":
    state[unit] = {**state[unit], "status": response.get("status")}
    log(out, {"unit": unit, "phase": "not_completed", "status": response.get("status"), "usage": usage})
    return
  raw = retro.model_output_text(response)
  try:
    try:
      report = retro.model_json(raw)
    except ValueError:
      if not raw.strip():
        raise
      # Validation counts an unparsable report file as returned but failed; without it --repair waits forever.
      report = None
    if report is not None and (not isinstance(report, dict) or report.get("unit") != unit or report.get("session") != item["session"]):
      raise ValueError("reading report identity mismatch")
    if report is not None and report.get("status") not in ("complete", "partial", "failed"):
      raise ValueError("reading report outcome unavailable")
  except ValueError as error:
    state[unit] = {**state[unit], "status": "receipt-needs-inspection"}
    log(out, {"unit": unit, "phase": "receipt-needs-inspection", "reason": str(error), "usage": usage})
    return
  report_text = raw if report is None else json.dumps(report, ensure_ascii=False, indent=1)
  Path(item["report_path"]).parent.mkdir(parents=True, exist_ok=True)
  Path(item["report_path"]).write_text(report_text, encoding="utf-8")
  save(out / f"bg-receipt-{unit}.json", {
    "kind": retro.BACKGROUND_RECEIPT, "unit": unit, "session": item["session"], "response_id": response["id"],
    "model": response.get("model"), "service_tier": response.get("service_tier"), "window": state[unit].get("window"),
    "request_path": str(request_path), "response_path": str(response_path),
    "report_path": item["report_path"], "report_text": report_text, "inlined_files": sent_files, "usage": usage})
  state[unit] = {**state[unit], "status": "completed"}
  if report is None:
    log(out, {"unit": unit, "phase": "done-unparsable", "usage": usage})
    return
  # A malformed field has no count; validation reports the shape, so logging must not stop the run here.
  findings, tracking = (len(rows) if isinstance(rows, list) else None
                        for rows in (report.get("findings") or [], report.get("tracking_observations") or []))
  log(out, {"unit": unit, "phase": "done", "findings": findings, "tracking": tracking,
            "report_status": report.get("status"), "usage": usage})


def repair_items(items, dispatches, errors):
  # A unit still awaiting readback keeps its original attempt and receipt directory; mixing it in blocks the rest.
  return [item for item in items if errors.get(item["unit"]) and dispatches[item["unit"]]["kind"] == "confirmed-retry"]


def main():
  ap = argparse.ArgumentParser()
  ap.add_argument("--plan", required=True)
  ap.add_argument("--approval-line", type=int, help="line of the current human approval in the plan's transcript")
  ap.add_argument("--out", help="transcript dir for receipts (default <run>/bg-reading)")
  ap.add_argument("--window", default="2h", choices=["soonest", "2h", "8h"])
  ap.add_argument("--units", help="comma-separated subset of the stage-args items")
  ap.add_argument("--max-inflight", type=int, default=300)
  ap.add_argument("--deadline-hours", type=float, default=8.0)
  ap.add_argument("--count-only", action="store_true", help="build requests and count input tokens; submit nothing")
  ap.add_argument("--allow-long-context", action="store_true", help="submit units above 272K input tokens anyway")
  ap.add_argument("--no-warm-first", action="store_true", help="submit everything at once instead of waiting for one to start")
  ap.add_argument("--repair", action="store_true",
                  help="resend units that failed validation with their report and errors; pass this round's receipts dir to validate after the earlier ones")
  a = ap.parse_args()

  retro = retro_module()
  plan_path = Path(a.plan).resolve()
  if a.approval_line is None:
    sys.exit("reading confirmation requires --approval-line")
  plan, run = retro.plan_context(plan_path)
  try:
    retro.verify_reading_confirmation(plan, a.approval_line)
  except (OSError, ValueError, TypeError, KeyError):
    sys.exit("reading confirmation is no longer current")
  with (run / ".bg-reading.lock").open("a") as lock:
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
    run_reading(a, retro, plan_path, plan, run)


def run_reading(a, retro, plan_path, plan, run):
  command = [sys.executable, "-I", str(HERE / "session-retro.py"), "stage-args", "--plan", str(plan_path),
             "--stage", "reading", "--approval-line", str(a.approval_line), "--background-window", a.window]
  if a.units:
    command.extend(["--reading-units", a.units])
  if a.count_only:
    command.append("--reading-preview-only")
  if a.repair:
    command.append("--reading-repair")
  prepared = subprocess.run(command, capture_output=True, text=True)
  if prepared.returncode != 0:
    sys.exit("reading confirmation or packet preparation failed: " + json.loads(prepared.stdout)["error"])
  args = json.loads(prepared.stdout)

  def current_approval():
    try:
      retro.verify_reading_confirmation(plan, a.approval_line)
      return True
    except (OSError, ValueError, TypeError, KeyError):
      return False

  def require_current_approval():
    if not current_approval():
      sys.exit("reading confirmation is no longer current")

  wanted = set(a.units.split(",")) if a.units else None
  items = [item for item in args["items"] if wanted is None or item["unit"] in wanted]
  errors = {failure["unit"]: failure.get("errors") or [] for failure in args.get("failures", [])}
  dispatches = {row["unit"]: row for row in args["reading_dispatch"]}
  if a.repair:
    items = repair_items(items, dispatches, errors)
    if not items:
      sys.exit("no failed units to repair; run validate for the reading stage first")
  if not items:
    print(json.dumps({"units": 0, "reading_gaps": args["reading_gaps"]}))
    return
  prompts = json.loads(subprocess.run(["node", str(HERE / "retro-capture-prompts.mjs"), args["workflow_script_path"]],
                                      capture_output=True, text=True, check=True).stdout)
  require_current_approval()
  attempt_ids = {dispatches[item["unit"]]["attempt"] for item in items}
  mapping_path = run / "private/background-output.json"
  mapping = retro.load(mapping_path) if mapping_path.exists() else {}
  known = {mapping[attempt] for attempt in attempt_ids if attempt in mapping}
  if len(known) > 1 or (a.out and known and str(Path(a.out).resolve()) not in known):
    sys.exit("reading attempts are bound to their original receipt directories; use --units to resume each separately")
  default_out = run / ("bg-reading-repair-" + min(attempt_ids) if a.repair else "bg-reading")
  out = Path(a.out).resolve() if a.out else Path(next(iter(known))) if known else default_out
  if known and not out.is_dir():
    sys.exit("original background receipt directory unavailable; delivery is unknown")
  for sub in ("requests", "responses"):
    (out / sub).mkdir(parents=True, exist_ok=True)
  if not a.count_only:
    retro.atomic_json(mapping_path, {**mapping, **{attempt: str(out) for attempt in attempt_ids}})
  effort = args["effort"]
  model = retro.background_model(plan, a.window)
  shared, shared_files = shared_material(args, run)
  key = api_key()
  if not key:
    sys.exit("background credential is unavailable; nothing submitted")
  state_path = out / "state.json"
  state = json.loads(state_path.read_text()) if state_path.exists() else {}
  if not state_path.exists() and any((out / "requests").glob("*.json")):
    sys.exit("background receipt state unavailable; delivery is unknown")
  counts_path = out / "token-counts.json"
  counts = json.loads(counts_path.read_text()) if counts_path.exists() else {}

  bodies = {}
  for item in items:
    unit = item["unit"]
    previous = state.get(unit, {})
    attempt = dispatches[unit]["attempt"]
    if previous and previous.get("attempt") not in (attempt, None):
      sys.exit("receipt directory already contains another attempt for " + unit)
    status = previous.get("status")
    if status == "receipt-needs-inspection" and not a.count_only:
      stored = json.loads((out / "responses" / Path(previous["request_path"]).name).read_text(encoding="utf-8"))
      finish(out, retro, item, stored, shared_files + unit_files(item)[0], state)
      retro.atomic_json(state_path, state)
      continue
    if status and status not in {"queued", "in_progress", "readback", "rejected", "failed", "incomplete"}:
      log(out, {"unit": unit, "phase": "not-redispatched", "status": status})
      continue
    if status in {"rejected", "failed", "incomplete"} and not a.repair:
      log(out, {"unit": unit, "phase": "confirmed-failure", "status": status})
      continue
    files, _ = unit_files(item)
    prompt = prompts[unit]
    if a.repair and Path(item["report_path"]).is_file():
      prompt = repair_prompt(prompt, errors[unit])
      files = files + [item["report_path"]]
    body = request_body(model, shared, prompt, files, effort, a.window)
    if (isinstance(counts.get(unit), int) and status not in {"rejected", "failed", "incomplete"}) or status in {"queued", "in_progress", "readback"}:
      bodies[unit] = (body, shared_files + files)
      continue
    require_current_approval()
    status, got = call("POST", API + "/input_tokens", key, {"model": model, "input": body["input"]})
    tokens = got.get("input_tokens") if status == 200 else None
    counts[unit] = tokens
    bodies[unit] = (body, shared_files + files)
    log(out, {"unit": unit, "phase": "counted", "input_tokens": tokens, "http": status})
  save(counts_path, counts)
  over = [u for u in bodies if not isinstance(counts.get(u), int) or counts[u] > LONG_CONTEXT]
  if a.count_only:
    known = [counts[u] for u in bodies if isinstance(counts.get(u), int)]
    print(json.dumps({"units": len(bodies), "input_tokens": sum(known), "max": max(known, default=0),
                      "over_long_context_or_uncounted": over}, ensure_ascii=False))
    return
  if over and not a.allow_long_context:
    sys.exit(f"units above {LONG_CONTEXT} input tokens or uncounted: {over}; rerun with --allow-long-context or exclude them")

  inflight = {u: state[u]["response_id"] for u in bodies if state.get(u, {}).get("status") in {"queued", "in_progress", "readback"}}
  pending = [u for u in bodies if u not in inflight]
  by_unit = {item["unit"]: item for item in items}
  deadline = time.time() + a.deadline_hours * 3600
  while (pending or inflight) and time.time() < deadline:
    # Hold the rest until one request is running so the shared prefix is cached once, not written by every
    # concurrent miss (each 30m write bills 1.25x input on 58K shared tokens).
    warmed = a.no_warm_first or any(state.get(u, {}).get("status") in {"in_progress", "completed"} for u in bodies)
    while pending and len(inflight) < (a.max_inflight if warmed else 1):
      unit = pending[0]
      body, _ = bodies[unit]
      require_current_approval()
      previous = state.get(unit, {})
      send_number = previous.get("send_number", 0) + 1
      name = unit if send_number == 1 else f"{unit}-retry-{send_number - 1:02d}"
      request_path = out / "requests" / f"{name}.json"
      save(request_path, body)
      state[unit] = {"attempt": dispatches[unit]["attempt"], "status": "submission-unknown", "window": a.window,
                     "send_number": send_number, "request_path": str(request_path)}
      if previous:
        log(out, {"unit": unit, "phase": "confirmed-retry", "previous_status": previous.get("status"), "send_number": send_number})
      retro.atomic_json(state_path, state)
      if not current_approval():
        state[unit]["status"] = "cancelled-before-send"
        retro.atomic_json(state_path, state)
        return
      status, got = call("POST", API, key, body)
      pending.pop(0)
      response_id = got.get("id") if isinstance(got, dict) else None
      if status == 200 and isinstance(response_id, str) and response_id:
        remote_status = got.get("status")
        state[unit].update(response_id=response_id, status=remote_status if remote_status in {"queued", "in_progress"} else "readback")
        retro.atomic_json(state_path, state)
        inflight[unit] = response_id
        log(out, {"unit": unit, "phase": "submitted", "response_id": response_id, "status": state[unit]["status"],
                  "input_tokens": counts.get(unit)})
      else:
        if status in {400, 401, 403, 404, 413, 422, 429} and isinstance(got, dict) and got.get("error") and not response_id:
          state[unit]["status"] = "rejected"
          retro.atomic_json(state_path, state)
        log(out, {"unit": unit, "phase": state[unit]["status"], "http": status})
    time.sleep(POLL_S)
    for unit, rid in list(inflight.items()):
      status, got = call("GET", f"{API}/{rid}", key)
      if status != 200 or not isinstance(got, dict) or got.get("id") != rid:
        log(out, {"unit": unit, "phase": "readback-unverified", "http": status})
        continue
      remote_status = got.get("status")
      if not current_approval():
        save(out / "responses" / f"{unit}.json", got)
        state[unit]["status"] = "cancelled-late-reply"
        retro.atomic_json(state_path, state)
        log(out, {"unit": unit, "phase": "cancelled-late-reply"})
        return
      if remote_status in TERMINAL:
        finish(out, retro, by_unit[unit], got, bodies[unit][1], state)
        del inflight[unit]
      elif remote_status in {"queued", "in_progress"} and remote_status != state[unit].get("status"):
        state[unit]["status"] = remote_status
        log(out, {"unit": unit, "phase": "status", "status": remote_status})
      retro.atomic_json(state_path, state)
  summary = {u: state[u]["status"] for u in dispatches if u in state and "status" in state[u]}
  log(out, {"phase": "summary", "units": len(items), "pending_unsubmitted": pending, "statuses": summary,
            "reading_gaps": args["reading_gaps"]})


if __name__ == "__main__":
  main()
