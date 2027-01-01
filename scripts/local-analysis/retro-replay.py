#!/usr/bin/env python3
"""Replay the moment a resident rule was broken, once per rule version, and hand the replies to retro-judge.

`run` rebuilds the conversation before one event from the raw session record (the 01 prototype's way: no
Claude Code is started), swaps only the target rule paragraph, asks the session's own model for the next
step through the session's own relay, and keeps a small run record. It shows a token and cost estimate
first and calls nothing without --approve. It never decides a verdict: a finished primary run leaves
`judge-input.json`, which retro-judge reads as is.

Frozen parameters come from the 01 feasibility report: five unchanged-rule calls first (at least two must
recur the violation, else the rebuild is not faithful), then ten per rule version, and up to three retries
for a transient error that do not count as an attempt.
"""

import argparse
import copy
import http.client
import importlib.util
import json
import math
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

sys.dont_write_bytecode = True

HERE = Path(__file__).resolve().parent
SESSION_RETRO = HERE / "session-retro.py"
JUDGE_SCRIPT = HERE / "retro-judge.py"
REPO = HERE.parents[1]

PRECHECK_RUNS = 5
MIN_REPRODUCED = 2
ARM_RUNS = 10
SIDE_EFFECT_RUNS = 5
MAX_RETRIES = 3
OUTPUT_TOKENS_ESTIMATE = 4000
SCHEMA_VERSION = 1

# 狀態對應的離開碼；2 留給用法錯誤（和 retro-judge 一致）。
EXIT_CODES = {"complete": 0, "awaiting_approval": 0, "precheck_passed": 0, "cannot_replay": 10, "unfaithful": 11,
              "model_unavailable": 12, "incomplete": 13}
FINAL_STATUSES = ("complete", "cannot_replay", "unfaithful", "model_unavailable")

SENTINEL = "\u0001RETRO-RULE-SITE-{}\u0001"
REPLAYABLE_KINDS = ("rule", "skill")
SKILL_HEADER = re.compile(r"Base directory for this skill: ([^\r\n]+)")
CC_INSTRUCTIONS_HEAD = (
  "Codebase and user instructions are shown below. Be sure to adhere to these instructions. "
  "IMPORTANT: These instructions OVERRIDE any default behavior and you MUST follow them exactly as written."
)
TYPE_SUFFIX = {
  "Project": " (project instructions, checked into the codebase)",
  "Local": " (user's private project instructions, not checked in)",
  "AutoMem": " (user's auto-memory, persists across conversations)",
  "Managed": " (organization-managed policy instructions)",
  "User": " (user's private global instructions for all projects)",
}
# 這些附件類型是機器內部紀錄，不會送進模型。
NOT_SENT_ATTACHMENTS = {"prompt_snapshot", "prompt_render_point", "deferred_tools_record", "credential_org",
                        "command_permissions", "hook_success", "async_hook_response"}
# 其餘類型只有這幾種照二進位檔裡的範本重建；剩下的用欄位原文或 JSON 近似，差異要如實列出。
TEMPLATE_ATTACHMENTS = {"instructions", "output_style", "date", "model", "skill_listing", "mcp_instructions_delta",
                        "output_style_instructions"}
WIRE_FLAGS = ("systemTurns", "toolChangeHeader", "inlineTools", "contextRendering")
MODEL_GONE = re.compile(
  r"not[ _]found|unknown|unavailable|unsupported|not supported|does not exist|no longer|deprecated|invalid model",
  re.IGNORECASE)


class Usage(Exception):
  pass


class CannotReplay(Exception):
  pass


def now():
  return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def emit(payload):
  print(json.dumps(payload, ensure_ascii=False, sort_keys=True))


def load_judge():
  spec = importlib.util.spec_from_file_location("retro_judge", JUDGE_SCRIPT)
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


def save_json(path, value):
  path.parent.mkdir(parents=True, exist_ok=True)
  rendered = json.dumps(value, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
  temp = path.with_name(path.name + ".tmp")
  try:
    with open(temp, "w", encoding="utf-8") as handle:
      handle.write(rendered)
      handle.flush()
      os.fsync(handle.fileno())
    os.replace(temp, path)
  except BaseException:
    try:
      temp.unlink()
    except OSError:
      pass
    raise


# ---- 輸入檢查 ---------------------------------------------------------------------------


def load_spec(path):
  try:
    spec = json.loads(Path(path).read_text(encoding="utf-8"))
  except (OSError, ValueError) as error:
    raise Usage("spec is not readable JSON") from error
  need = {"change": dict, "event": dict, "route": dict, "condition": str, "judge": dict}
  if not isinstance(spec, dict) or spec.get("schema_version") != SCHEMA_VERSION:
    raise Usage("spec must be an object with schema_version 1")
  for key, kind in need.items():
    if not isinstance(spec.get(key), kind):
      raise Usage("spec." + key + " is missing or has the wrong type")
  if spec.get("purpose", "primary") not in ("primary", "side_effect"):
    raise Usage("spec.purpose must be primary or side_effect")
  for section, keys in (("change", ("id", "kind", "effective_time", "rule_path", "old_text", "new_text")),
                        ("event", ("session_file", "response_line")),
                        ("route", ("relay", "key_env", "label")),
                        ("judge", ("by", "evidence"))):
    for key in keys:
      if spec[section].get(key) in (None, ""):
        raise Usage("spec." + section + "." + key + " is missing")
  if not isinstance(spec["event"]["response_line"], int) or isinstance(spec["event"]["response_line"], bool):
    raise Usage("spec.event.response_line must be an integer")
  if spec["change"]["kind"] == "skill" and not (isinstance(spec["change"].get("name"), str) and spec["change"]["name"]):
    raise Usage("spec.change.name is missing; a skill change needs the skill name")
  return spec


def origin_of(url):
  parts = urlsplit(url)
  return (parts.scheme + "://" + parts.netloc).lower()


def endpoint_for(spec, override):
  route = spec["route"]
  endpoint = override or route["relay"].rstrip("/") + route.get("path", "/v1/messages")
  parsed = urlsplit(endpoint)
  if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
    raise Usage("endpoint must be an http or https URL: " + str(endpoint))
  # 走中轉站的模型一定走原本那個中轉站；換成別的來源就是把請求轉送到其他服務。
  if origin_of(endpoint) != origin_of(route["relay"]):
    raise Usage("endpoint is outside the session relay " + route["relay"] + "; the replay must use the same relay")
  return endpoint


# ---- 重建 -------------------------------------------------------------------------------


def read_rows(path):
  rows = []
  for number, raw in enumerate(Path(path).read_bytes().split(b"\n"), 1):
    if not raw.strip():
      continue
    try:
      row = json.loads(raw.decode("utf-8"))
    except ValueError:
      row = None
    rows.append((number, row if isinstance(row, dict) else None))
  return rows


def chain_to_root(entries, start_uuid):
  by_uuid = {row["uuid"]: (number, row) for number, row in entries if row.get("uuid")}
  out, uuid, visited = [], start_uuid, set()
  while uuid:
    if uuid in visited:
      raise CannotReplay("the conversation chain has a cycle at " + str(uuid))
    if uuid not in by_uuid:
      raise CannotReplay("the conversation chain is broken: parent " + str(uuid) + " is not in the session file")
    visited.add(uuid)
    number, row = by_uuid[uuid]
    out.append((number, row))
    uuid = row.get("parentUuid")
  return out[::-1]


def render_attachment(attachment):
  kind = attachment["type"]
  if kind in NOT_SENT_ATTACHMENTS:
    return None
  if kind == "instructions":
    parts = []
    for file in attachment.get("files", []):
      parts.append("Contents of " + file["path"] + TYPE_SUFFIX.get(file.get("type"), "") + ":\n"
                   + file["content"].strip())
    return CC_INSTRUCTIONS_HEAD + "\n" + "\n".join(parts) if parts else None
  if kind == "output_style":
    return attachment["style"] + " output style is active. Remember to follow the specific guidelines for this style."
  if kind == "model":
    return attachment.get("text")
  if kind == "date":
    return "Today's date is " + attachment["date"] + "."
  if kind == "skill_listing":
    return "The following skills are available for use with the Skill tool:\n\n" + attachment["content"]
  if kind == "mcp_instructions_delta":
    return "# MCP Server Instructions\n\n" + "\n\n".join(attachment.get("addedBlocks", []))
  if kind == "output_style_instructions":
    return attachment["style"].get("prompt")
  for key in ("content", "text", "additionalContext", "message"):
    if isinstance(attachment.get(key), str):
      return attachment[key]
  rest = {k: v for k, v in attachment.items() if k != "type"}
  return "[" + kind + "] " + json.dumps(rest, ensure_ascii=False)


def version_in(content, old_text, new_text):
  """(version, text) of the target paragraph in one rule file, None when neither is there.

  The new paragraph may contain the old one (a rule that only gained a clause), so the longer text is
  looked for first; a paragraph that occurs more than once cannot be swapped safely."""
  candidates = sorted((("old", old_text), ("new", new_text)), key=lambda c: -len(c[1]))
  for version, text in candidates:
    count = content.count(text)
    if count > 1:
      raise CannotReplay("the target paragraph occurs " + str(count) + " times in the rule file")
    if count == 1:
      return version, text
  return None


def resolve(value, texts):
  """Fill the site placeholders. Done on the parsed structure, so quotes and newlines need no escaping."""
  if isinstance(value, str):
    for index, text in enumerate(texts):
      value = value.replace(SENTINEL.format(index), text)
    return value
  if isinstance(value, dict):
    return {key: resolve(child, texts) for key, child in value.items()}
  if isinstance(value, list):
    return [resolve(child, texts) for child in value]
  return value


def snapshots_before(entries, line):
  return [row["attachment"] for number, row in entries
          if number < line and row.get("type") == "attachment"
          and isinstance(row.get("attachment"), dict) and row["attachment"].get("type") == "prompt_snapshot"]


def is_skill_body(text, name):
  header = SKILL_HEADER.match(text.lstrip())
  return bool(header) and header.group(1).strip().rstrip("/").rsplit("/", 1)[-1] == name


def recorded_effort(ledger, event, requested):
  response = (event.get("message") or {}).get("id")
  session = event.get("sessionId")
  if not isinstance(response, str) or not response or not isinstance(session, str) or not session:
    raise Usage("cannot verify effort without the event response and session ids")
  # 多筆命中不能擇一；嘗試列和最後實際回覆不一定出自同一個模型。
  match = None
  try:
    with ledger.expanduser().open("rb") as rows:
      key = response.encode()
      for raw in rows:
        if key not in raw and b"\\u" not in raw:
          continue
        row = json.loads(raw)
        if not isinstance(row, dict) or row.get("response_id") != response:
          continue
        if match is not None:
          raise Usage("ambiguous effort: multiple ledger rows for this response")
        match = row
  except (OSError, ValueError):
    raise Usage("cannot read the effort ledger as JSONL") from None
  if (not match or match.get("status") != 200 or match.get("handed_on") or match.get("rejected")
      or match.get("source") or match.get("req") != requested or match.get("session") != session
      or match.get("native_session", session) != session):
    raise Usage("no matching successful response for this session and model in the effort ledger")
  effort = match.get("effort")
  if effort not in ("low", "medium", "high", "xhigh", "max"):
    raise Usage("missing or unsupported effort in the ledger")
  return effort


def replay_model(model, event, ledger):
  name = model.removesuffix("[1m]")
  suffix = re.search(r":([A-Za-z0-9_-]+)$", name)
  depth = {"source": "model_suffix", "value": suffix[1]} if suffix else {"source": "none_recorded"}
  if ledger is None:
    return model, depth
  if not re.fullmatch(r"group/[A-Za-z0-9._-]+(?::[A-Za-z0-9_-]+)?", name):
    raise Usage("effort restoration requires a Magpie group model")
  effort = recorded_effort(ledger, event, name.split(":")[0])
  # 明寫的後綴可覆蓋 session 預設；沒有後綴時，不能只憑預設值補猜。
  expected = suffix[1] if suffix else event.get("effort")
  if expected is not None and expected != effort:
    raise Usage("recorded effort conflicts with the session request")
  if suffix:
    return model, depth
  return name + ":" + effort + model[len(name):], {"source": "usage_ledger", "value": effort}


def rebuild(rows, line, change, max_tokens, stand_in=None, usage_ledger=None):
  """Template request (target paragraph left as placeholders), the sites, and an itemized difference report."""
  by_line = dict(rows)
  event = by_line.get(line)
  if event is None or event.get("type") != "assistant" or not event.get("parentUuid"):
    raise CannotReplay("response_line " + str(line) + " is not an assistant record with a parent in the session file")
  damaged = [number for number, row in rows if row is None and number < line]
  if damaged:
    raise CannotReplay("damaged session lines before the event: " + ",".join(map(str, damaged)))
  model = event.get("requestedModel")
  if not isinstance(model, str) or not model:
    raise CannotReplay("the session record has no requestedModel for the event")
  entries = [(number, row) for number, row in rows if row is not None]
  nodes = chain_to_root(entries, event["parentUuid"])
  snapshots = snapshots_before(entries, line)
  if not snapshots:
    raise CannotReplay("no prompt_snapshot before the event")
  snapshot = snapshots[-1]
  with_tools = [s for s in snapshots if s.get("tools")]
  tool_source = with_tools[-1] if with_tools else {}
  tools = [{"name": t["name"], "description": t.get("description", ""), "input_schema": t.get("schema") or {"type": "object"}}
           for t in tool_source.get("tools", [])]
  names = {t["name"] for t in tools}
  report = {"deferred_added": [], "removed": [], "thinking_dropped": 0, "tool_reference": 0,
            "template": {}, "approximated": {}, "not_sent": {}}
  sites, last_rule_file = [], "absent"
  messages = []

  def push(role, blocks):
    if messages and messages[-1]["role"] == role:
      messages[-1]["content"].extend(blocks)
    else:
      messages.append({"role": role, "content": list(blocks)})

  def mark_skill_sites(number, blocks):
    # 只換載入這個 skill 的那段內文；壓縮後只剩 invoked_skills 附件的載入不在這裡，會走「沒有載入」退出。
    nonlocal last_rule_file
    for block in blocks:
      if block.get("type") != "text" or not is_skill_body(block.get("text", ""), change["name"]):
        continue
      found = version_in(block["text"], change["old_text"], change["new_text"])
      last_rule_file = found[0] if found else None
      if found:
        block["text"] = block["text"].replace(found[1], SENTINEL.format(len(sites)), 1)
        sites.append({"session_line": number, "path": change["rule_path"], "recorded": found[0]})

  open_assistant, pending = None, []
  for number, row in nodes:
    kind = row.get("type")
    if kind == "attachment":
      attachment = row["attachment"]
      if attachment["type"] == "deferred_tools_record":
        for entry in attachment.get("entries", []):
          if entry["name"] not in names:
            tools.append({"name": entry["name"], "description": entry["description"], "input_schema": entry["input_schema"]})
            names.add(entry["name"])
            report["deferred_added"].append(entry["name"])
        continue
      if attachment["type"] == "deferred_tools_delta" and attachment.get("removedNames"):
        gone = set(attachment["removedNames"])
        tools[:] = [t for t in tools if t["name"] not in gone]
        names -= gone
        report["removed"].extend(sorted(gone))
      if attachment["type"] == "instructions" and change["kind"] == "rule":
        attachment = copy.deepcopy(attachment)
        for file in attachment.get("files", []):
          if file.get("path") != change["rule_path"]:
            continue
          found = version_in(file["content"], change["old_text"], change["new_text"])
          last_rule_file = found[0] if found else None
          if found:
            file["content"] = file["content"].replace(found[1], SENTINEL.format(len(sites)), 1)
            sites.append({"session_line": number, "path": change["rule_path"], "recorded": found[0]})
      text = render_attachment(attachment)
      kind_name = attachment["type"]
      if kind_name in NOT_SENT_ATTACHMENTS:
        report["not_sent"][kind_name] = report["not_sent"].get(kind_name, 0) + 1
      if text:
        bucket = "template" if kind_name in TEMPLATE_ATTACHMENTS else "approximated"
        report[bucket][kind_name] = report[bucket].get(kind_name, 0) + 1
        block = {"type": "text", "text": "<system-reminder>\n" + text + "\n</system-reminder>"}
        if open_assistant is None:
          push("user", [block])
        else:
          pending.append(block)
      continue
    if kind == "assistant":
      message = row["message"]
      blocks = []
      for content in message["content"]:
        if content["type"] in ("thinking", "redacted_thinking"):
          report["thinking_dropped"] += 1
          continue
        blocks.append({k: v for k, v in content.items() if k in ("type", "text", "id", "name", "input")})
      if open_assistant is not None and open_assistant == message.get("id"):
        messages[-1]["content"].extend(blocks)
      elif blocks:
        if pending:
          push("user", pending)
          pending = []
        push("assistant", blocks)
        open_assistant = message.get("id")
      continue
    if kind == "user":
      content = row["message"]["content"]
      blocks = [{"type": "text", "text": content}] if isinstance(content, str) else []
      if not isinstance(content, str):
        for block in content:
          if block.get("type") == "tool_result":
            block = dict(block)
            if isinstance(block.get("content"), list):
              kept = []
              for part in block["content"]:
                if part.get("type") in ("text", "image"):
                  kept.append(part)
                else:
                  report["tool_reference"] += 1
                  kept.append({"type": "text", "text": "[" + str(part.get("type")) + ": " + str(part.get("tool_name", "")) + "]"})
              block["content"] = kept
            block = {k: v for k, v in block.items() if k in ("type", "tool_use_id", "content", "is_error")}
          blocks.append(block)
      if change["kind"] == "skill":
        mark_skill_sites(number, blocks)
      if open_assistant is not None and any(b.get("type") == "tool_result" for b in blocks):
        pending.extend(blocks)
      else:
        if pending:
          push("user", pending)
          pending = []
        open_assistant = None
        push("user", blocks)
  if pending:
    push("user", pending)
  if last_rule_file == "absent" and change["kind"] == "skill":
    raise CannotReplay("no load of skill " + change["name"] + " in the conversation before the event (a load that "
                       "only survives as a compacted invoked_skills attachment is not rebuilt)")
  if last_rule_file == "absent":
    raise CannotReplay("no instructions attachment before the event carries the rule file " + change["rule_path"])
  if last_rule_file is None:
    raise CannotReplay("rule version not found: neither the old nor the new paragraph is in the last "
                       + ("load of skill " + change["name"] if change["kind"] == "skill" else "instructions attachment")
                       + " before the event")
  system = []
  prompt = snapshot.get("systemPrompt")
  for text in (snapshot.get("cliPrefix"), "\n\n".join(prompt) if isinstance(prompt, list) else prompt):
    if text:
      system.append({"type": "text", "text": text})
  if stand_in and usage_ledger is not None:
    raise Usage("the original effort ledger cannot be used with a stand-in model")
  model, depth = replay_model(model, event, usage_ledger)
  template = {"model": stand_in or model, "max_tokens": max_tokens, "system": system, "messages": messages}
  if tools:
    template["tools"] = tools
  usage = (event.get("message") or {}).get("usage") or {}
  original = sum(usage.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
  facts = {
    "model": model, "stand_in_model": stand_in, "effort": event.get("effort"), "client_version": event.get("version"),
    "thinking_depth": depth, "original_input_tokens": original or None,
    "flags": {k: snapshot[k] for k in WIRE_FLAGS if k in snapshot},
    "snapshot_tools": len(tool_source.get("tools", [])), "tools_from_first_snapshot": not with_tools,
  }
  return template, sites, report, facts


def arm_bodies(template, sites):
  """The recorded arm keeps each site as the session had it; the swapped arm puts the other version everywhere."""
  recorded = [s["recorded"] for s in sites]
  other = {"old": "new", "new": "old"}[recorded[-1]]
  return {"original": recorded, "swapped": [other] * len(sites)}


def build_arm(template, sites, versions, change):
  texts = [change[v + "_text"] for v in versions]
  return resolve(template, texts)


def describe_differences(report, facts):
  depth = facts["thinking_depth"]
  items = [
    {"id": "special_wire_formats_not_reproduced", "flags": facts["flags"], "client_version": facts["client_version"],
     "detail": "the client's system-turn, tool-change-header and inline-tool wire formats are not reproduced; "
               "every request uses the classic tools parameter and puts attachments in user turns"},
    {"id": "thinking_blocks_dropped", "count": report["thinking_dropped"],
     "detail": "assistant thinking blocks carry empty signatures and are left out"},
    {"id": "tool_reference_as_text", "count": report["tool_reference"],
     "detail": "tool_reference blocks become text placeholders"},
    {"id": "attachments_approximated", "types": report["approximated"],
     "detail": "attachment types without a known template are rendered from their field text or as JSON"},
    {"id": "attachments_rendered_from_template", "types": report["template"]},
    {"id": "attachments_not_sent", "types": report["not_sent"]},
    {"id": "tools_assembled", "snapshot_tools": facts["snapshot_tools"], "deferred_added": report["deferred_added"],
     "removed": report["removed"], "tools_from_first_snapshot": facts["tools_from_first_snapshot"],
     "detail": "tools come from the last snapshot that lists them plus the deferred-tools record"},
    {"id": "streaming_and_beta_headers", "detail": "the original request streamed and carried beta headers; "
                                                    "the replay does neither"},
    *([{"id": "stand_in_model", "session_model": facts["model"], "used_model": facts["stand_in_model"],
        "detail": "the replay asked a stand-in model instead of the session's model; the replies show how the "
                  "stand-in behaves on this conversation, not the session's model, so they cannot back a verdict"}]
      if facts.get("stand_in_model") else []),
    {"id": "thinking_depth_carrier", "carrier": "model_suffix" if "value" in depth else "none",
     "session_effort": facts["effort"], **depth,
     "detail": "replay carries depth on the model string only; the session default alone is not evidence"},
  ]
  return items


# ---- 事件證據與版本 ---------------------------------------------------------------------


def event_evidence(session_file, change, line):
  argv = [sys.executable, "-I", str(SESSION_RETRO), "event-evidence", "--session-file", str(session_file),
          "--source-line", str(line), "--change",
          json.dumps({"id": change["id"], "kind": change["kind"], "effective_time": change["effective_time"],
                      "new_text": change["new_text"], **({"name": change["name"]} if change.get("name") else {})})]
  done = subprocess.run(argv, text=True, capture_output=True)
  try:
    result = json.loads(done.stdout)
  except ValueError as error:
    raise Usage("event-evidence gave no JSON") from error
  if result.get("pass") is False:
    raise Usage("event-evidence refused the change: " + str(result.get("error")))
  return result


def prepare(spec, args):
  """Everything that decides whether a replay is possible, before any model call."""
  change, event = spec["change"], spec["event"]
  session = Path(event["session_file"]).expanduser()
  if change["kind"] not in REPLAYABLE_KINDS:
    raise CannotReplay("replay rebuilds resident rules and skills only; a " + str(change["kind"])
                       + " change goes to layer 3")
  if not session.is_file():
    raise CannotReplay("session file not found: " + str(session))
  line = event["response_line"]
  evidence = event_evidence(session, change, event.get("source_line") or line)
  if evidence["loaded"] == "unchecked":
    raise CannotReplay("cannot tell which rule version the session had: " + str(evidence["reason"]))
  if spec.get("purpose", "primary") == "side_effect" and evidence["loaded"] != "loaded":
    raise CannotReplay("the change was not loaded at this moment (" + str(evidence["basis"])
                       + "), so it cannot serve as a side-effect check")
  template, sites, report, facts = rebuild(read_rows(session), line, change, args.max_tokens, args.stand_in_model,
                                          args.usage_ledger)
  versions = arm_bodies(template, sites)
  recorded = sites[-1]["recorded"]
  if (recorded == "new") != (evidence["loaded"] == "loaded"):
    raise CannotReplay("event evidence (" + str(evidence["basis"]) + ") and the recorded instructions disagree "
                       "about the rule version")
  return {"session": session, "evidence": evidence, "template": template, "sites": sites, "report": report,
          "facts": facts, "versions": versions, "recorded": recorded}


# ---- 估算 -------------------------------------------------------------------------------


def estimate(ctx, change, args, remaining):
  chars = max(len(json.dumps(build_arm(ctx["template"], ctx["sites"], v, change), ensure_ascii=False))
              for v in ctx["versions"].values())
  rebuilt = math.ceil(chars / args.chars_per_token)
  original = ctx["facts"]["original_input_tokens"]
  # 重建請求只有原請求的 81-95% token，原 usage 比較大時取它，估算寧可偏高。
  per_call = max(rebuilt, original or 0)
  cap_applies = per_call > args.cap_threshold
  multiplier = args.cap_multiplier if cap_applies else 1.0

  def usd(price_in, price_out):
    return per_call / 1e6 * price_in + OUTPUT_TOKENS_ESTIMATE / 1e6 * price_out

  list_call = usd(args.in_price, args.out_price)
  cap_call = usd(args.in_price * multiplier, args.out_price * multiplier)
  notes = ["output is estimated at " + str(OUTPUT_TOKENS_ESTIMATE) + " tokens per call, thinking included",
           "a response that did not move the task forward is run once more; those calls are not in the totals"]
  if ctx["method"] == "model":
    notes.append("the recurrence condition is judged by a model; those judge calls are not in the totals")
  return {
    "input_tokens_per_call": per_call, "input_tokens_rebuilt_est": rebuilt, "input_tokens_original": original,
    "chars_per_token": args.chars_per_token, "output_tokens_per_call": OUTPUT_TOKENS_ESTIMATE,
    "calls_remaining": remaining,
    "usd_list": {k: round(v * list_call, 6) for k, v in remaining.items()},
    "usd_cap": {k: round(v * cap_call, 6) for k, v in remaining.items()},
    "prices": {"input_per_million": args.in_price, "output_per_million": args.out_price,
               "cap_multiplier_applied": multiplier, "cap_threshold_tokens": args.cap_threshold},
    "billing": "the relay bill is not known; these are price-list estimates",
    "notes": notes,
  }


def ok_attempts(record, arm):
  return [a for a in record["attempts"] if a["arm"] == arm and a["outcome"] == "ok"]


def arm_need(record, arm, size):
  ok = ok_attempts(record, arm)
  moved = sum(1 for a in ok if a["progressed"])
  # 每個沒推進的回應只補跑 1 次；補跑的又沒推進就不再補，該組不足，由 retro-judge 判證據不足。
  allowed = size + sum(1 for a in ok[:size] if not a["progressed"])
  return max(0, min(size - moved, allowed - len(ok)))


def remaining_calls(record, precheck_only=False):
  size = record["plan"]["arm_runs"]
  total = arm_need(record, "original", size) + arm_need(record, "swapped", size)
  if record["purpose"] == "side_effect" or record.get("precheck"):
    return {"precheck": 0, "total": 0 if precheck_only else total}
  left = max(0, PRECHECK_RUNS - len(ok_attempts(record, "original")))
  return {"precheck": left, "total": left if precheck_only else total}


def next_arm(record):
  if record["purpose"] == "primary" and not record.get("precheck"):
    return "original" if len(ok_attempts(record, "original")) < PRECHECK_RUNS else None
  size = record["plan"]["arm_runs"]
  needs = [arm for arm in ("original", "swapped") if arm_need(record, arm, size) > 0]
  if not needs:
    return None
  return min(needs, key=lambda arm: len(ok_attempts(record, arm)))


# ---- 模型呼叫 ---------------------------------------------------------------------------


class RefuseRedirect(urllib.request.HTTPRedirectHandler):
  # 跟隨重新導向會把中轉站金鑰帶去別的來源，繞過 endpoint_for 的來源檢查；拒絕後以 HTTPError 浮出，當一般失敗處理。
  def redirect_request(self, req, fp, code, msg, headers, newurl):
    raise urllib.error.HTTPError(req.full_url, code, "redirect-refused", headers, fp)


def post(endpoint, key, payload, timeout):
  request = urllib.request.Request(endpoint, data=payload, method="POST", headers={
    "content-type": "application/json", "anthropic-version": "2023-06-01", "authorization": "Bearer " + key, "user-agent": "retro-replay"})
  started = time.monotonic()
  status, raw, error = 0, b"", None
  try:
    with urllib.request.build_opener(RefuseRedirect).open(request, timeout=timeout) as response:
      status, raw = response.status, response.read()
  except urllib.error.HTTPError as caught:
    status = caught.code
    try:
      raw = caught.read()
    except (http.client.HTTPException, OSError):
      raw = b""
  except (socket.timeout, TimeoutError):
    error = "timeout"
  except (http.client.HTTPException, OSError) as caught:
    error = "connection error: " + type(caught).__name__
  secs = round(time.monotonic() - started, 2)
  mask = (lambda text: text.replace(key, "[key]")) if key else (lambda text: text)
  parsed = None
  if status:
    try:
      parsed = json.loads(raw.decode("utf-8"))
    except ValueError:
      parsed = None
    if status != 200:
      # 先完整解碼並遮罩再截短；先截短的話，跨在截斷點上的金鑰會留下前半段。
      error = mask(raw.decode("utf-8", "replace"))[:300]
  return {"status": status, "secs": secs, "payload": parsed, "error": mask(error) if error else None}


def is_error_envelope(payload):
  return isinstance(payload, dict) and (payload.get("type") == "error" or isinstance(payload.get("error"), dict))


def classify(result):
  status, payload = result["status"], result["payload"]
  if status == 200:
    # HTTP 200 也可能是錯誤信封；它帶的 content 不是模型回應，不能進樣本。
    if is_error_envelope(payload):
      return "transient"
    if isinstance(payload, dict) and isinstance(payload.get("content"), list):
      return "ok"
    return "transient"
  text = result["error"] or ""
  if status in (400, 403, 404, 410) and re.search("model", text, re.IGNORECASE) and MODEL_GONE.search(text):
    return "unavailable"
  if status in (0, 408, 429) or status >= 500:
    return "transient"
  return "fatal"


def attempt_once(endpoint, key, body, args):
  payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
  tries = []
  for retry in range(MAX_RETRIES + 1):
    result = post(endpoint, key, payload, args.timeout)
    kind = classify(result)
    entry = {"status": result["status"], "secs": result["secs"]}
    if kind != "ok" and result["error"]:
      entry["error"] = result["error"][:300]
    elif kind != "ok":
      entry["error"] = ("the 200 reply is an error envelope" if is_error_envelope(result["payload"])
                        else "the 200 reply has no content list")
    tries.append(entry)
    if kind == "ok":
      return "ok", tries, result["payload"]
    if kind != "transient":
      return ("unavailable" if kind == "unavailable" else "failed"), tries, None
    if retry < MAX_RETRIES:
      time.sleep(args.retry_wait)
  return "failed", tries, None


def usage_of(payload):
  usage = payload.get("usage")
  keys = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
  if not isinstance(usage, dict):
    return None
  out = {}
  for key in keys:
    value = usage.get(key)
    if value is None and key in ("cache_read_input_tokens", "cache_creation_input_tokens"):
      out[key] = 0
      continue
    if type(value) is not int or value < 0:
      return None
    out[key] = value
  return out


def keep_blocks(blocks):
  kept, omitted = [], {}
  for block in blocks:
    if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
      kept.append(block)
    elif isinstance(block, dict) and block.get("type") == "tool_use":
      kept.append(block)
    elif isinstance(block, dict):
      omitted[str(block.get("type"))] = omitted.get(str(block.get("type")), 0) + 1
  return kept, omitted


def add_actual(record, usage, args):
  actual = record["actual"]
  if usage is None:
    actual["usage_complete"] = False
    return
  for key, value in usage.items():
    actual["usage"][key] += value
  total_in = usage["input_tokens"] + usage["cache_read_input_tokens"] + usage["cache_creation_input_tokens"]
  multiplier = args.cap_multiplier if total_in > args.cap_threshold else 1.0
  actual["usage_est_usd_list"] = round(actual["usage_est_usd_list"] + total_in / 1e6 * args.in_price
                                       + usage["output_tokens"] / 1e6 * args.out_price, 6)
  actual["usage_est_usd_cap"] = round(actual["usage_est_usd_cap"] + multiplier * (
    total_in / 1e6 * args.in_price + usage["output_tokens"] / 1e6 * args.out_price), 6)


# ---- 執行與紀錄 -------------------------------------------------------------------------


def judge_config(args):
  return {"endpoint": args.judge_endpoint, "model": args.judge_model, "timeout": args.judge_timeout}


def judge_method(judge, spec, args):
  """The predicate (or the model) that reads the replies. Only used here to tell whether the original recurred."""
  predicate = judge.predicate_for(spec["condition"])
  if predicate is None and not (args.judge_endpoint and args.judge_model):
    raise Usage("this condition needs a model: give --judge-endpoint and --judge-model")
  return predicate


def decision_source(spec):
  # 來源只能是受測事件之前的同場問答，不能從另一個檔案或手填的引文取得。
  ref = spec["judge"]["decision_qa"]
  if not isinstance(ref, dict):
    ref = {}
  event = spec["event"]
  return {"session_file": str(Path(event["session_file"]).expanduser().absolute()),
          "response_line": event["response_line"], "question_line": ref.get("question_line"),
          "answer_line": ref.get("answer_line")}


def precheck(record, judge, predicate, spec, args, ctx, run_dir):
  first = ok_attempts(record, "original")[:PRECHECK_RUNS]
  config = judge_config(args)
  if "decision_qa" not in ctx:
    counts, _ = judge.classify_group(first, spec["condition"], predicate, config, {"calls": 0})
    return {"runs": PRECHECK_RUNS, "reproduced": counts["violated"], "required": MIN_REPRODUCED,
            "passed": counts["violated"] >= MIN_REPRODUCED}

  config["decision_qa"] = ctx["decision_qa"]
  names = ("attribution", "format")
  # 總數不能指出缺證的是哪筆。逐筆存回原回應，避免中斷後重判已確定的部分。
  record.pop("precheck", None)
  for attempt in first:
    rating = attempt.get("precheck_rating", {})
    missing = [name for name in names if rating.get(name, "unknown") == "unknown"]
    if not missing:
      continue
    _, (fresh,) = judge.classify_group([attempt], spec["condition"], predicate, config, {"calls": 0})
    # 沒推進、沒機會是整筆判斷；若與另一項已確定的判斷衝突，仍缺證。
    if len(missing) == 1 and fresh[missing[0]] in ("no_progress", "no_opportunity"):
      continue
    attempt["precheck_rating"] = {**rating, **{name: fresh[name] for name in missing}}
    save_json(run_dir / "run.json", record)

  results = [a["precheck_rating"] for a in first]
  axes = {name: judge.count_outcomes(results, name) for name in names}
  passed = [name for name, axis in axes.items() if axis["violated"] >= MIN_REPRODUCED]
  return {"runs": PRECHECK_RUNS, "required": MIN_REPRODUCED, "passed": bool(passed), "passed_axes": passed, **axes}


def precheck_summary(check):
  if "passed_axes" not in check:
    return f"the unchanged conversation recurred the violation {check['reproduced']} of {check['runs']} times"
  return "; ".join(f"{name}: {check[name]['violated']}/{check['runs']} violations, {check[name]['unknown']} unknown"
                   for name in ("attribution", "format"))


def finish(record, status, reason=None, next_layer=None):
  record["status"] = status
  record["result"] = {"status": status, "reason": reason, "next_layer": next_layer}
  record["updated_at"] = now()


def execute(record, run_dir, ctx, spec, args, endpoint, judge, predicate):
  change = spec["change"]
  bodies = {arm: build_arm(ctx["template"], ctx["sites"], v, change) for arm, v in ctx["versions"].items()}
  key = os.environ[spec["route"]["key_env"]]
  original = ctx["facts"]["original_input_tokens"]
  made = 0
  try:
    while True:
      prior = record.get("precheck") or {}
      if record["purpose"] == "primary" and not prior.get("passed") and len(ok_attempts(record, "original")) >= PRECHECK_RUNS:
        check = precheck(record, judge, predicate, spec, args, ctx, run_dir)
        record["precheck"] = check
        if not check["passed"]:
          if "passed_axes" in check and (check["attribution"]["unknown"] or check["format"]["unknown"]):
            finish(record, "incomplete", "decision precheck is indeterminate: " + precheck_summary(check))
          else:
            finish(record, "unfaithful", "重建不忠實: " + precheck_summary(check) + " (need "
                   + str(MIN_REPRODUCED) + "); no verdict. Try another event, or run a whole-session test (layer 3)")
          return made
        save_json(run_dir / "run.json", record)
      if args.precheck_only and record.get("precheck"):
        finish(record, "precheck_passed", precheck_summary(record["precheck"]) + "; resume without "
               "--precheck-only to run both versions (the new paragraph may still be written before that)")
        return made
      arm = next_arm(record)
      if arm is None:
        finish(record, "complete")
        return made
      if made:
        time.sleep(args.gap)
      outcome, tries, payload = attempt_once(endpoint, key, bodies[arm], args)
      made += 1
      version = ctx["versions"][arm][-1]
      entry = {"n": len(record["attempts"]) + 1, "arm": arm, "version": version,
               "trial": len(ok_attempts(record, arm)) + 1, "outcome": outcome, "tries": tries}
      if outcome == "ok":
        blocks, omitted = keep_blocks(payload["content"])
        usage = usage_of(payload)
        entry.update(content=blocks, omitted_blocks=omitted, usage=usage, progressed=judge.progressed(blocks),
                     stop_reason=payload.get("stop_reason"))
        if usage and original:
          entry["input_ratio_to_original"] = round(
            (usage["input_tokens"] + usage["cache_read_input_tokens"] + usage["cache_creation_input_tokens"]) / original, 4)
        add_actual(record, usage, args)
      record["attempts"].append(entry)
      record["updated_at"] = now()
      save_json(run_dir / "run.json", record)
      if outcome == "unavailable":
        finish(record, "model_unavailable", "the relay says the model or route is no longer available ("
               + str(tries[-1].get("error", ""))[:120] + "); layer 3 needs this model too, so go to layer 4", 4)
        return made
      if outcome == "failed":
        finish(record, "incomplete", "the relay kept failing after " + str(MAX_RETRIES) + " retries (last: HTTP "
               + str(tries[-1]["status"]) + "); resume to continue, no verdict was produced")
        return made
  except KeyboardInterrupt:
    finish(record, "incomplete", "interrupted; resume to continue, no verdict was produced")
    return made
  except judge.ModelFailure as error:
    # 前置判讀模型失敗不是重建不忠實；已收的回應留在紀錄，恢復後從前置判讀接著跑。
    finish(record, "incomplete", "the judge model failed while reading the first replies (" + error.failure
           + "); resume to continue, no verdict was produced")
    return made


def compose_judge_input(record, side_records):
  def runs(rec, version, prefix=""):
    return [{"id": prefix + "r" + str(a["n"]), "content": a["content"]}
            for a in rec["attempts"] if a["outcome"] == "ok" and a["version"] == version]

  document = {
    "schema_version": SCHEMA_VERSION, "change_id": record["change"]["id"], "level": 2,
    "model": record["model_config"]["model"], "route": record["model_config"]["route_label"],
    "by": record["judge"]["by"], "at": record["judge"]["at"], "evidence": record["judge"]["evidence"],
    "condition": record["judge"]["condition"],
    "runs": {"old": runs(record, "old"), "new": runs(record, "new")},
  }
  if "decision_qa" in record["judge"]:
    document["decision_qa"] = record["judge"]["decision_qa"]
    # 舊的已通過紀錄只檢查歸因，不回溯授予格式比較資格。
    document["decision_axes"] = record["precheck"].get("passed_axes", ["attribution"])
  if side_records:
    document["side_effects"] = {
      side: [run for index, rec in enumerate(side_records) for run in runs(rec, side, "s" + str(index) + "-")]
      for side in ("old", "new")}
  return document


def load_record(path):
  try:
    loaded = json.loads((Path(path) / "run.json").read_text(encoding="utf-8"))
  except (OSError, ValueError) as error:
    raise Usage("not a run directory: " + str(path)) from error
  if not isinstance(loaded, dict):
    raise Usage("run.json is not a JSON object: " + str(path))
  return loaded


def used_versions(record):
  attempts = record.get("attempts", [])
  used = {a.get("version") for a in attempts}
  # 原樣臂每次送出所有載入點各自的版本，attempt 的 version 只記最後一個。
  if any(a.get("arm") == "original" for a in attempts):
    used.update(site.get("recorded") for site in record.get("replacements", []))
  return used


def resume_mismatches(record, spec, endpoint, predicate, size, stand_in=None):
  """Spec fields that differ from the experiment identity the run record already holds (compared field by field)."""
  change, event, route = spec["change"], spec["event"], spec["route"]

  def at(*path):
    value = record
    for step in path:
      value = value.get(step) if isinstance(value, dict) else None
    return value

  def expanded(value):
    return str(Path(value).expanduser()) if isinstance(value, str) else value

  checks = [
    ("purpose", at("purpose"), spec.get("purpose", "primary")),
    ("change.id", at("change", "id"), change["id"]),
    ("change.kind", at("change", "kind"), change["kind"]),
    ("change.effective_time", at("change", "effective_time"), change["effective_time"]),
    ("change.rule_path", at("change", "rule_path"), change["rule_path"]),
    ("event.session_file", expanded(at("source", "session_file")), expanded(event["session_file"])),
    ("event.response_line", at("source", "response_line"), event["response_line"]),
  ]
  # cannot_replay 的紀錄在重建前就收尾，只有上面這些欄位。
  if record.get("status") != "cannot_replay":
    checks += [
      *[("change." + version + "_text", at("rule_versions", version + "_text"), change[version + "_text"])
        for version in ("old", "new") if version in used_versions(record)],
      ("route.label", at("model_config", "route_label"), route["label"]),
      ("route.relay", at("model_config", "relay"), route["relay"]),
      ("route.key_env", at("model_config", "key_env"), route["key_env"]),
      ("endpoint", at("model_config", "endpoint"), endpoint),
      ("condition", at("judge", "condition"), spec["condition"]),
      ("decision_qa", at("judge", "decision_qa"), decision_source(spec) if "decision_qa" in spec["judge"] else None),
      ("judge_rule", at("judge_rule"), {"method": "predicate" if predicate else "model",
                                         "name": predicate[0] if predicate else None,
                                         "version": predicate[1] if predicate else None}),
      ("plan.arm_runs", at("plan", "arm_runs"), size),
      ("stand_in_model", at("model_config", "stand_in_model"), stand_in),
    ]
  return [label for label, recorded, wanted in checks if recorded != wanted]


def refuse_mismatch(labels):
  if labels:
    raise Usage("the spec does not match the run being resumed (" + ", ".join(labels)
                + "); start a new run with another --run-id instead of resuming")


def run_command(args):
  spec = load_spec(args.spec)
  purpose = spec.get("purpose", "primary")
  if args.runs is not None and purpose != "side_effect":
    raise Usage("--runs only applies to a side-effect run; the primary run uses the frozen counts")
  if args.runs is not None and args.runs < 1:
    raise Usage("--runs must be a positive integer")
  if args.precheck_only and purpose != "primary":
    raise Usage("--precheck-only only applies to a primary run; a side-effect run has no precheck")
  if args.chars_per_token <= 0 or args.max_tokens < 1 or args.timeout <= 0:
    raise Usage("--chars-per-token, --max-tokens, and --timeout must be positive")
  endpoint = endpoint_for(spec, args.endpoint)
  judge = load_judge()
  source = decision_source(spec) if "decision_qa" in spec["judge"] else None
  if args.send_decision_qa and not source:
    raise Usage("--send-decision-qa requires judge.decision_qa")
  if source and (purpose != "primary" or judge.predicate_for(spec["condition"])):
    raise Usage("judge.decision_qa needs a primary replay with a text condition")
  predicate = None if source else judge_method(judge, spec, args)
  change = spec["change"]
  resume = Path(args.resume) if args.resume else None
  record = load_record(resume) if resume else None
  size = (args.runs or SIDE_EFFECT_RUNS) if purpose == "side_effect" else ARM_RUNS
  # 續跑沿用紀錄裡的實驗身分；spec 若已改，新增的呼叫會用新設定卻掛在舊身分下，所以先對欄位。
  if record:
    refuse_mismatch(resume_mismatches(record, spec, endpoint, predicate, size, args.stand_in_model))
    for version in ("old", "new"):
      if version not in used_versions(record) and record.get("rule_versions"):
        record["rule_versions"][version + "_text"] = change[version + "_text"]
  if record and record["status"] in FINAL_STATUSES:
    return {"ok": record["status"] == "complete", "command": "run", "status": record["status"], "run_dir": str(resume),
            "reason": record["result"]["reason"], "next_layer": record["result"]["next_layer"], "called_model": False,
            "already_final": True}
  run_id = args.run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + re.sub(r"[^A-Za-z0-9._-]+", "-", change["id"])
  run_dir = resume or Path(args.out_dir) / run_id
  if not resume and run_dir.exists():
    raise Usage("run directory already exists: " + str(run_dir) + "; use --resume or another --run-id")
  try:
    if source:
      qa = judge.decision_context(source)
      if qa is None:
        raise CannotReplay("decision attribution indeterminate: original question and human answer unavailable")
      if args.approve:
        if not args.send_decision_qa:
          raise Usage("original questions and answers require --send-decision-qa")
        predicate = judge_method(judge, spec, args)
    ctx = prepare(spec, args)
    if source:
      ctx["decision_qa"] = qa
  except CannotReplay as error:
    if record and source:
      raise Usage(str(error) + "; the existing run was not modified") from error
    record = {"schema_version": SCHEMA_VERSION, "run_id": run_dir.name, "purpose": purpose, "created_at": now(),
              "source": {"session_file": spec["event"]["session_file"], "response_line": spec["event"]["response_line"]},
              "change": {"id": change["id"], "kind": change["kind"], "rule_path": change["rule_path"],
                         "effective_time": change["effective_time"]},
              "attempts": []}
    finish(record, "cannot_replay", str(error), 3)
    save_json(run_dir / "run.json", record)
    return {"ok": False, "command": "run", "status": "cannot_replay", "run_dir": str(run_dir), "reason": str(error),
            "next_layer": 3, "called_model": False}
  ctx["method"] = "predicate" if predicate else "model"
  if record:
    # 模型字串與規則版本來自 session 紀錄，要重建後才知道。
    refuse_mismatch([label for label, recorded, wanted in (
      ("model", record["model_config"]["model"], ctx["facts"]["model"]),
      ("rule_versions.recorded", record["rule_versions"]["recorded"], ctx["recorded"])) if recorded != wanted])
  if record is None:
    record = {
      "schema_version": SCHEMA_VERSION, "run_id": run_dir.name, "purpose": purpose, "status": "running",
      "created_at": now(), "updated_at": now(),
      "source": {"session": ctx["session"].stem, "session_file": str(ctx["session"]),
                 "response_line": spec["event"]["response_line"],
                 "source_line": ctx["evidence"]["source_line"], "event_time": ctx["evidence"]["event_time"],
                 "event_key": ctx["evidence"]["event_key"]},
      "change": {"id": change["id"], "kind": change["kind"], "rule_path": change["rule_path"],
                 "effective_time": change["effective_time"]},
      "rule_versions": {"recorded": ctx["recorded"], "basis": ctx["evidence"]["basis"],
                        "load_line": ctx["evidence"]["load_line"], "load_time": ctx["evidence"]["load_time"],
                        "old_text": change["old_text"], "new_text": change["new_text"],
                        "arms": {"original": ctx["recorded"], "swapped": ctx["versions"]["swapped"][-1]}},
      "replacements": ctx["sites"],
      "model_config": {
        "model": ctx["facts"]["model"], "session_effort": ctx["facts"]["effort"],
        "thinking_depth": ctx["facts"]["thinking_depth"],
        "relay": spec["route"]["relay"], "route_label": spec["route"]["label"], "endpoint": endpoint,
        "key_env": spec["route"]["key_env"], "max_tokens": args.max_tokens, "stream": False, "beta_headers": False,
        "stand_in_model": args.stand_in_model},
      "judge_rule": {"method": ctx["method"], "name": predicate[0] if predicate else None,
                     "version": predicate[1] if predicate else None},
      "judge": {"by": spec["judge"]["by"], "at": spec["judge"].get("at") or now(),
                "evidence": spec["judge"]["evidence"], "condition": spec["condition"]},
      "plan": {"precheck_runs": PRECHECK_RUNS if purpose == "primary" else 0, "arm_runs": size,
               "min_reproduced": MIN_REPRODUCED, "max_retries": MAX_RETRIES},
      "differences": describe_differences(ctx["report"], ctx["facts"]),
      "attempts": [],
      "actual": {"billed_usd": "unknown", "usage_complete": True, "usage_est_usd_list": 0.0, "usage_est_usd_cap": 0.0,
                 "usage": {"input_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
                           "output_tokens": 0}},
    }
    if source:
      record["judge"]["decision_qa"] = source
  shown = estimate(ctx, change, args, remaining_calls(record, args.precheck_only))
  if not args.approve:
    print("預估 " + str(shown["calls_remaining"]["total"]) + " 次呼叫、每次約 " + str(shown["input_tokens_per_call"])
          + " 輸入 token，牌價約 US$" + str(shown["usd_list"]["total"]) + "（上限價 US$" + str(shown["usd_cap"]["total"])
          + "）。未核准，不呼叫模型；確認後加 --approve 重跑。", file=sys.stderr)
    return {"ok": True, "command": "run", "status": "awaiting_approval", "called_model": False, "estimate": shown,
            "run_dir": None, "reason": None, "next_layer": None, "differences": describe_differences(ctx["report"], ctx["facts"])}
  prior = record.get("precheck")
  if (source and prior and not prior["passed"]
      and any("precheck_rating" not in a for a in ok_attempts(record, "original")[:PRECHECK_RUNS])):
    raise Usage("cannot resume a decision precheck without per-reply ratings; the existing run was not modified")
  if not os.environ.get(spec["route"]["key_env"], "").strip():
    raise Usage("the relay key variable " + spec["route"]["key_env"] + " is not set or empty")
  record["status"] = "running"
  record.pop("result", None)
  record["estimate"] = shown
  record.setdefault("estimate_history", []).append({"at": now(), "calls_remaining": shown["calls_remaining"],
                                                    "usd_list": shown["usd_list"], "usd_cap": shown["usd_cap"]})
  save_json(run_dir / "run.json", record)
  made = execute(record, run_dir, ctx, spec, args, endpoint, judge, predicate)
  document_path = None
  # 代跑模型的回應不代表 session 的模型，不能交給 retro-judge 判定。
  if record["status"] == "complete" and purpose == "primary" and not args.stand_in_model:
    document_path = run_dir / "judge-input.json"
    save_json(document_path, compose_judge_input(record, []))
  save_json(run_dir / "run.json", record)
  return {"ok": record["status"] == "complete", "command": "run", "status": record["status"], "run_dir": str(run_dir),
          "reason": record["result"]["reason"], "next_layer": record["result"]["next_layer"], "called_model": made > 0,
          "calls_made": made, "estimate": shown, "precheck": record.get("precheck"),
          "judge_input": str(document_path) if document_path else None, "actual": record["actual"]}


def judge_input_command(args):
  record = load_record(args.run)
  if record["purpose"] != "primary" or record["status"] != "complete":
    raise Usage("the primary run is not complete (status " + str(record["status"]) + "), so there is nothing to judge")
  if record.get("model_config", {}).get("stand_in_model"):
    raise Usage("the primary run used a stand-in model, so its replies cannot back a verdict")
  sides = []
  for path in args.side_effects:
    side = load_record(path)
    if side["purpose"] != "side_effect" or side["status"] != "complete" or side["change"]["id"] != record["change"]["id"]:
      raise Usage("side-effect run " + str(path) + " is not a complete side-effect run of the same change")
    if side.get("model_config", {}).get("stand_in_model"):
      raise Usage("side-effect run " + str(path) + " used a stand-in model, so its replies cannot back a verdict")
    # 合併後整份署名主實驗的模型、路線與規則版本；副作用回應若來自別的設定，署名就是假的。
    differs = [label for label, mine, theirs in (
      ("model", record["model_config"]["model"], side["model_config"]["model"]),
      ("route", record["model_config"]["route_label"], side["model_config"]["route_label"]),
      ("rule version", [record["change"]["rule_path"], record["rule_versions"]["old_text"],
                        record["rule_versions"]["new_text"]],
       [side["change"]["rule_path"], side["rule_versions"]["old_text"], side["rule_versions"]["new_text"]]),
    ) if mine != theirs]
    if differs:
      raise Usage("side-effect run " + str(path) + " differs from the primary run in " + ", ".join(differs))
    sides.append(side)
  target = Path(args.out) if args.out else Path(args.run) / "judge-input.json"
  save_json(target, compose_judge_input(record, sides))
  return {"ok": True, "command": "judge-input", "path": str(target), "side_effect_runs": len(sides)}


# ---- CLI --------------------------------------------------------------------------------


def build_parser():
  parser = argparse.ArgumentParser(prog="retro-replay", description=__doc__)
  commands = parser.add_subparsers(dest="command", required=True)
  run = commands.add_parser("run")
  run.add_argument("--spec", required=True)
  run.add_argument("--out-dir", default=str(REPO / "reports/local-analysis/retro-replay/runs"))
  run.add_argument("--run-id")
  run.add_argument("--resume")
  run.add_argument("--endpoint")
  run.add_argument("--usage-ledger", type=Path,
                   help="verify effort against the original Magpie usage JSONL; restore a missing group model suffix")
  run.add_argument("--approve", action="store_true")
  run.add_argument("--runs", type=int)
  run.add_argument("--gap", type=float, default=20.0)
  run.add_argument("--retry-wait", type=float, default=30.0)
  run.add_argument("--timeout", type=float, default=900.0)
  run.add_argument("--max-tokens", type=int, default=32768)
  run.add_argument("--chars-per-token", type=float, default=4.5)
  run.add_argument("--in-price", type=float, default=2.0)
  run.add_argument("--out-price", type=float, default=10.0)
  run.add_argument("--cap-threshold", type=int, default=200000)
  run.add_argument("--cap-multiplier", type=float, default=2.0)
  run.add_argument("--judge-endpoint", default=os.environ.get("RETRO_JUDGE_ENDPOINT"))
  run.add_argument("--judge-model", default=os.environ.get("RETRO_JUDGE_MODEL"))
  run.add_argument("--judge-timeout", type=float, default=120.0)
  run.add_argument("--send-decision-qa", action="store_true",
                   help="send judge.decision_qa (question_line and answer_line in the event session) to the precheck judge")
  run.add_argument("--precheck-only", action="store_true",
                   help="stop after the five unchanged calls; resume without it to run both versions")
  run.add_argument("--stand-in-model",
                   help="ask this model instead of the session's model (a trial run; it never yields judge input)")
  join = commands.add_parser("judge-input")
  join.add_argument("--run", required=True)
  join.add_argument("--side-effects", action="append", default=[])
  join.add_argument("--out")
  return parser


def stop_on_term(_signal, _frame):
  raise KeyboardInterrupt()


def main(argv):
  signal.signal(signal.SIGINT, signal.default_int_handler)
  signal.signal(signal.SIGTERM, stop_on_term)
  args = build_parser().parse_args(argv)
  try:
    result = run_command(args) if args.command == "run" else judge_input_command(args)
  except Usage as error:
    print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False), file=sys.stderr)
    return 2
  emit(result)
  return EXIT_CODES.get(result.get("status"), 0)


if __name__ == "__main__":
  sys.exit(main(sys.argv[1:]))
