"""Run the retro reading stage as single-shot OpenAI background requests paid by API credits.

Each unit gets the exact reading-seat prompt retro-workflow.js would give an agent (captured by
retro-capture-prompts.mjs) plus every file that seat would Read, inlined, and a note that replaces the agent
mechanics (rounds, Write/Edit, StructuredOutput) with "reply with the report JSON". The reply goes to the unit's
report_path; a receipt (request body, response, report text) lets `session-retro.py validate` count only the
files that were actually sent. Resumable: response ids live in <out>/state.json. The key comes from Keychain
`openai-api-key` and is never printed.

Usage: python3 -I retro-bg-read.py --plan PLAN [--window 2h|8h] [--units s01-u01,...] [--count-only]
"""
import argparse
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
MODEL = "gpt-6.2-sol"
MAX_OUTPUT = 128000
LONG_CONTEXT = 272_000  # above this Sol bills the whole request at 2x input and 1.5x output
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
  except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
    return 0, {"raw": str(e)[:300]}


def block(path, text):
  return f"===== FILE path={path} =====\n{text}\n===== END FILE path={path} =====\n"


def slim_tracking(full):
  issue_ids = {change.get("issue_id") for change in full.get("changes", [])}
  issues = [{**{k: v for k, v in issue.items() if k != "source_sessions"},
             "source_session_count": len(issue.get("source_sessions") or [])}
            for issue in full.get("issues", []) if issue.get("change_ids") or issue.get("id") in issue_ids]
  return {"changes": full.get("changes", []), "issues": issues}


def shared_material(plan, run):
  tracking = run / "tracking-context.json"
  if not tracking.is_file():
    sys.exit(f"missing {tracking}")
  slim = run / "tracking-context.reading-slim.json"
  slim.write_text(json.dumps(slim_tracking(json.loads(tracking.read_text(encoding="utf-8"))), ensure_ascii=False, indent=1),
                  encoding="utf-8")
  files = [Path(p) for p in plan["references"]] + [MATERIALITY, slim]
  return SHARED_HEAD + "".join(block(p, p.read_text(encoding="utf-8")) for p in files), [str(p) for p in files]


def unit_files(item):
  packet = json.loads(Path(item["packet_path"]).read_text(encoding="utf-8"))
  pages = [p["path"] if isinstance(p, dict) else p for p in packet["pages"]]
  return [item["packet_path"], *packet["request_index_pages"], *pages], pages + list(packet["request_index_pages"])


def request_body(shared, prompt, files, effort, window):
  text = prompt + "\n\n" + OVERRIDE + "\n\n" + "".join(block(p, Path(p).read_text(encoding="utf-8")) for p in files)
  body = {"model": MODEL, "reasoning": {"effort": effort}, "max_output_tokens": MAX_OUTPUT,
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
  response_path = out / "responses" / f"{unit}.json"
  save(response_path, response)
  usage = response.get("usage")
  if response.get("status") != "completed":
    state[unit] = {**state[unit], "status": response.get("status")}
    log(out, {"unit": unit, "phase": "not_completed", "status": response.get("status"),
              "incomplete": response.get("incomplete_details"), "error": response.get("error"), "usage": usage})
    return
  try:
    report = retro.model_json(retro.model_output_text(response))
  except ValueError as error:
    state[unit] = {**state[unit], "status": "unparseable"}
    log(out, {"unit": unit, "phase": "unparseable", "error": str(error)[:200], "usage": usage})
    return
  report_text = json.dumps(report, ensure_ascii=False, indent=1)
  Path(item["report_path"]).parent.mkdir(parents=True, exist_ok=True)
  Path(item["report_path"]).write_text(report_text, encoding="utf-8")
  save(out / f"bg-receipt-{unit}.json", {
    "kind": retro.BACKGROUND_RECEIPT, "unit": unit, "session": item["session"], "response_id": response["id"],
    "model": response.get("model"), "service_tier": response.get("service_tier"), "window": state[unit].get("window"),
    "request_path": str(out / "requests" / f"{unit}.json"), "response_path": str(response_path),
    "report_path": item["report_path"], "report_text": report_text, "inlined_files": sent_files, "usage": usage})
  state[unit] = {**state[unit], "status": "completed"}
  log(out, {"unit": unit, "phase": "done", "findings": len(report.get("findings") or []),
            "tracking": len(report.get("tracking_observations") or []), "report_status": report.get("status"), "usage": usage})


def main():
  ap = argparse.ArgumentParser()
  ap.add_argument("--plan", required=True)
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
  plan, run = retro.plan_context(plan_path)
  # A repair round needs its own state, or the first round's "completed" marks would skip every failed unit.
  default_out = run / ("bg-reading-repair-" + time.strftime("%Y%m%d%H%M") if a.repair else "bg-reading")
  out = Path(a.out).resolve() if a.out else default_out
  for sub in ("requests", "responses"):
    (out / sub).mkdir(parents=True, exist_ok=True)
  args = json.loads(subprocess.run([sys.executable, "-I", str(HERE / "session-retro.py"), "stage-args", "--plan", str(plan_path),
                                    "--stage", "reading"], capture_output=True, text=True, check=True).stdout)
  prompts = json.loads(subprocess.run(["node", str(HERE / "retro-capture-prompts.mjs"), args["workflow_script_path"]],
                                      capture_output=True, text=True, check=True).stdout)
  wanted = set(a.units.split(",")) if a.units else None
  items = [item for item in args["items"] if wanted is None or item["unit"] in wanted]
  errors = {failure["unit"]: failure.get("errors") or [] for failure in args.get("failures", [])}
  if a.repair:
    items = [item for item in items if errors.get(item["unit"])]
    if not items:
      sys.exit("no failed units to repair; run validate for the reading stage first")
  effort = plan["efforts"]["read"]
  shared, shared_files = shared_material(plan, run)
  key = api_key()
  state_path = out / "state.json"
  state = json.loads(state_path.read_text()) if state_path.exists() else {}
  counts_path = out / "token-counts.json"
  counts = json.loads(counts_path.read_text()) if counts_path.exists() else {}

  bodies = {}
  for item in items:
    unit = item["unit"]
    if state.get(unit, {}).get("status") == "completed":
      continue
    files, coverage = unit_files(item)
    prompt = prompts[unit]
    if a.repair:
      prompt = repair_prompt(prompt, errors[unit])
      files = files + [item["report_path"]]
    body = request_body(shared, prompt, files, effort, a.window)
    if isinstance(counts.get(unit), int):
      bodies[unit] = (body, shared_files + files)
      continue
    status, got = call("POST", API + "/input_tokens", key, {"model": MODEL, "input": body["input"]})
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

  pending = [u for u in bodies]
  inflight = {u: state[u]["response_id"] for u in pending if state.get(u, {}).get("status") in {"queued", "in_progress"}}
  pending = [u for u in pending if u not in inflight]
  by_unit = {item["unit"]: item for item in items}
  deadline = time.time() + a.deadline_hours * 3600
  while (pending or inflight) and time.time() < deadline:
    # Hold the rest until one request is running so the shared prefix is cached once, not written by every
    # concurrent miss (each 30m write bills 1.25x input on 58K shared tokens).
    warmed = a.no_warm_first or any(state.get(u, {}).get("status") in {"in_progress", "completed"} for u in bodies)
    while pending and len(inflight) < (a.max_inflight if warmed else 1):
      unit = pending[0]
      body, sent_files = bodies[unit]
      save(out / "requests" / f"{unit}.json", body)
      status, got = call("POST", API, key, body)
      if status == 429 or status >= 500 or status == 0:
        log(out, {"unit": unit, "phase": "submit_retry", "http": status, "error": got.get("error") or got.get("raw")})
        break
      pending.pop(0)
      if status != 200 or "id" not in got:
        log(out, {"unit": unit, "phase": "submit_failed", "http": status, "error": got.get("error") or got.get("raw")})
        continue
      state[unit] = {"response_id": got["id"], "status": got.get("status"), "window": a.window, "submitted": time.time()}
      save(state_path, state)
      inflight[unit] = got["id"]
      log(out, {"unit": unit, "phase": "submitted", "response_id": got["id"], "status": got.get("status"),
                "input_tokens": counts.get(unit)})
    time.sleep(POLL_S)
    for unit, rid in list(inflight.items()):
      status, got = call("GET", f"{API}/{rid}", key)
      if status != 200:
        continue
      if got.get("status") != state[unit].get("status"):
        state[unit]["status"] = got.get("status")
        log(out, {"unit": unit, "phase": "status", "status": got.get("status")})
      if got.get("status") in TERMINAL:
        finish(out, retro, by_unit[unit], got, bodies[unit][1], state)
        del inflight[unit]
      save(state_path, state)
  summary = {s: sum(1 for u in bodies if state.get(u, {}).get("status") == s) for s in
             ("completed", "failed", "incomplete", "cancelled", "unparseable", "queued", "in_progress")}
  log(out, {"phase": "summary", "units": len(bodies), "pending_unsubmitted": pending, **summary})


if __name__ == "__main__":
  main()
