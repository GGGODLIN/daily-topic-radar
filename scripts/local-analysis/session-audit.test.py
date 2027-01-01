#!/usr/bin/env python3
"""session-audit.py 的 CLI 行為測試。

跑法：python3 scripts/local-analysis/session-audit.test.py
假 provider 只在 localhost。不讀真實 transcript、keys 或 relay。
"""

import contextlib
import fcntl
import importlib.util
import io
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).with_name("session-audit.py")
ONE_PIXEL = (
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
SAFE_RELAY = """
openai-compatibility:
  - name: local-free
    base-url: http://127.0.0.1:9
    models:
      - name: demo-free
        alias: free
      - name: demo-smart
        alias: free-smart
"""
GROK_RELAY = """
openai-compatibility:
  - name: grok-owner
    base-url: http://127.0.0.1:9
    models:
      - name: grok-3
        alias: free
"""

# hash 時代的 state schema：migration 測試用它建舊庫，再確認新程式能原地升級並保住資料。
LEGACY_STATE_SCHEMA = """
CREATE TABLE sources (
  inode TEXT PRIMARY KEY,
  path TEXT NOT NULL,
  name TEXT NOT NULL,
  classification TEXT NOT NULL,
  included INTEGER NOT NULL,
  status TEXT NOT NULL,
  latest_complete INTEGER NOT NULL,
  generation INTEGER NOT NULL,
  file_size INTEGER,
  file_sha TEXT,
  doc_offset INTEGER NOT NULL DEFAULT 0,
  doc_sha TEXT,
  limitations TEXT NOT NULL DEFAULT '[]',
  excluded_thinking INTEGER NOT NULL DEFAULT 0,
  continuity TEXT NOT NULL DEFAULT '',
  session_id TEXT NOT NULL DEFAULT '',
  mtime REAL NOT NULL DEFAULT 0
);
CREATE TABLE segments (
  id INTEGER PRIMARY KEY,
  inode TEXT NOT NULL,
  generation INTEGER NOT NULL,
  doc_start INTEGER NOT NULL,
  doc_end INTEGER NOT NULL,
  source_sha TEXT NOT NULL,
  line INTEGER NOT NULL,
  block INTEGER NOT NULL,
  byte_offset INTEGER NOT NULL,
  role TEXT NOT NULL,
  record_type TEXT NOT NULL,
  record_uuid TEXT NOT NULL,
  tool_name TEXT NOT NULL,
  tool_use_id TEXT NOT NULL,
  status TEXT NOT NULL,
  limitations TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE model_replies (
  inode TEXT NOT NULL,
  generation INTEGER NOT NULL,
  doc_start INTEGER NOT NULL,
  doc_end INTEGER NOT NULL,
  source_sha TEXT NOT NULL,
  content TEXT NOT NULL,
  status TEXT NOT NULL,
  limitations TEXT NOT NULL DEFAULT '[]',
  PRIMARY KEY (inode, generation, doc_start, source_sha)
);
"""


def state_query(database, sql, params=(), fetch=None):
  db = sqlite3.connect(database)
  try:
    cursor = db.execute(sql, params)
    result = cursor.fetchall() if fetch == "all" else cursor.fetchone() if fetch == "one" else None
    db.commit()
    return result
  finally:
    db.close()


def openai(content, finish="stop"):
  return json.dumps(
    {"choices": [{"finish_reason": finish, "message": {"content": content}}]},
    ensure_ascii=False,
  )


def finding(quote, status="unresolved", observation="obs", recurrence=False, target="unknown", source_line=1):
  # source_line 是 JSONL 物理行，不是 helper 預設。quote 在別行就傳那個行號。
  return {
    "evidence": [{"source_line": source_line, "quote": quote}],
    "status": status,
    "independent_recurrence": recurrence,
    "target": target,
    "observation": observation,
    "check_direction": "核對原文這一句",
  }


def analysis(findings, limitations=None, rule_tags=None):
  body = {
    "continuity": "next",
    "findings": findings,
    "limitations": limitations or [],
  }
  if rule_tags is not None:
    body["rule_tags"] = rule_tags
  return openai(json.dumps(body, ensure_ascii=False))


def user_line(text, session_id="s1", cwd="/work/natural", **extra):
  record = {
    "type": "user",
    "sessionId": session_id,
    "cwd": cwd,
    "promptSource": "typed",
    "origin": {"kind": "human"},
    "timestamp": "2026-10-05T00:00:00.000Z",
    "message": {"role": "user", "content": text},
  }
  record.update(extra)
  return json.dumps(record, ensure_ascii=False) + "\n"


def write_jsonl(path, text, bind_session=True):
  path.parent.mkdir(parents=True, exist_ok=True)
  if bind_session:
    # 舊 fixture 隨意填 sessionId；有效來源現在必須對得上主檔與子 agent，負例用原樣寫入。
    parent = None
    for marker in ("subagents", "workflows"):
      if marker in path.parts:
        parent = Path(*path.parts[:path.parts.index(marker)]).with_suffix(".jsonl")
        break
    lines = []
    for line in text.splitlines():
      try:
        record = json.loads(line)
      except ValueError:
        lines.append(line)
        continue
      if isinstance(record, dict) and "sessionId" in record:
        record["sessionId"] = parent.stem if parent is not None else path.stem
        if record.get("type") == "user":
          record.setdefault("promptSource", "typed")
          record.setdefault("origin", {"kind": "human"})
        if parent is not None:
          record.update(agentId=path.stem.removeprefix("agent-"), isSidechain=True)
      lines.append(json.dumps(record, ensure_ascii=False))
    text = "\n".join(lines) + "\n"
  path.write_text(text)


def git(repo, *args, date=None):
  env = os.environ.copy()
  env.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"})
  if date:
    env["GIT_AUTHOR_DATE"] = date
    env["GIT_COMMITTER_DATE"] = date
  done = subprocess.run(
    ["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args],
    capture_output=True, text=True, env=env, check=True,
  )
  return done.stdout.strip()


def commit_rules(repo, files, date, message="rules"):
  # files: {相對路徑: 內容}；內容為 None 代表刪檔。
  repo.mkdir(parents=True, exist_ok=True)
  if not (repo / ".git").exists():
    git(repo, "init", "-q")
  for name, text in files.items():
    target = repo / name
    if text is None:
      target.unlink()
      continue
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
  git(repo, "add", "-A")
  git(repo, "commit", "-q", "-m", message, date=date)
  return git(repo, "rev-parse", "HEAD")


BASE_RULES = {
  "CLAUDE.md": "# 全域設定\n\n## 程式碼風格\n\n- BASE_RULE_FALLBACK 使用 ?? 而非 || 做 value fallback\n- BASE_RULE_INDENT 使用 2 空格縮排\n",
  "rules/common/alpha.md": "# Alpha\n\nALPHA_PARAGRAPH_RULE 這一段沒有清單，整段算一條。\n",
}


def system_text(body):
  return json.loads(body)["messages"][0]["content"]


def user_text(body):
  content = json.loads(body)["messages"][-1]["content"]
  return content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)


def label_for(body, marker):
  match = re.search(r"\[(R\d+)\][^\n]*" + re.escape(marker), system_text(body))
  return match.group(1) if match else None


def no_timestamp_line(text, session_id="s1"):
  record = json.loads(user_line(text, session_id=session_id))
  del record["timestamp"]
  return json.dumps(record, ensure_ascii=False) + "\n"


class Recorder(BaseHTTPRequestHandler):
  protocol_version = "HTTP/1.1"

  def log_message(self, fmt, *args):
    return

  def do_POST(self):
    length = int(self.headers.get("Content-Length") or "0")
    body = self.rfile.read(length)
    self.server.bodies.append(body)
    self.server.paths.append(self.path)
    self.server.auths.append(self.headers.get("Authorization"))
    if self.server.hold_first and not self.server.held_once:
      self.server.held_once = True
      self.server.got.set()
      self.server.release.wait(10)
    payload, code = self.server.reply(body)
    if payload is None:
      # 模擬上游讀完請求就斷線：client 在讀回應狀態行時收到 RemoteDisconnected，與讀逾時同一條未包裝路徑。
      self.close_connection = True
      return
    data = payload.encode() if isinstance(payload, str) else payload
    self.send_response(code)
    self.send_header("Content-Type", "application/json")
    self.send_header("Content-Length", str(len(data)))
    self.end_headers()
    self.wfile.write(data)


def serve(reply, hold=False):
  server = ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
  server.bodies = []
  server.paths = []
  server.auths = []
  server.reply = reply
  server.hold_first = hold
  server.held_once = False
  server.got = threading.Event()
  server.release = threading.Event()
  thread = threading.Thread(target=server.serve_forever, daemon=True)
  thread.start()
  server.thread = thread
  return server


def stop(server):
  server.shutdown()
  server.server_close()


class SessionAuditCliTest(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.root = Path(self.tmp.name)
    self.projects = self.root / "projects"
    self.state = self.root / "state"
    self.friction = self.root / "friction"
    self.projects.mkdir()
    self.friction.mkdir()
    self.relay = self.root / "relay.yaml"
    self.relay.write_text(SAFE_RELAY)
    self.keys = self.root / "keys.env"
    self.keys.write_text(
      "\n".join(
        [
          "CLIPROXY_BASE_URL=http://evil.example",
          "CLIPROXY_KEY_CC=unit-test-key",
          f"PWN={self.root / 'PWNED'}",
          "IGNORED=$(/usr/bin/touch " + str(self.root / "PWNED") + ")",
          "",
        ]
      )
    )
    self.rules_repo = self.root / "rules-repo"
    self.base_sha = commit_rules(self.rules_repo, BASE_RULES, "2026-09-01T00:00:00+00:00")
    self.env = os.environ.copy()
    # 預設 --rules-repo 是 ~/.claude；測試不得碰真實規則。
    self.env["HOME"] = str(self.root / "home")
    self.env.pop("CLAUDE_CODE_SESSION_ID", None)
    self.env.pop("ANTHROPIC_BASE_URL", None)
    self.env["ANTHROPIC_BASE_URL"] = "http://203.0.113.9/paid"

  def tearDown(self):
    self.tmp.cleanup()

  def flags(self, url, started_at="1970-01-01T00:00:00Z", extra=None):
    args = [
      "--projects",
      str(self.projects),
      "--state",
      str(self.state),
      "--relay-config",
      str(self.relay),
      "--keys-file",
      str(self.keys),
      "--friction-root",
      str(self.friction),
      "--relay-url",
      url,
      "--rules-repo",
      str(self.rules_repo),
      # promote 會讀累積庫的改動錨點；預設路徑是正式庫，測試一律指到不存在的臨時目錄。
      "--retro-store",
      str(self.root / "retro-store"),
      # fixture 剛寫完的檔一律算已關閉；寫入中跳過的行為由 throughput 測試單獨覆蓋。
      "--quiet-seconds",
      "0",
      # 測試不能打到本機真的 cline2api／cli2api 管理介面；健康度由 pools 測試用假服務單獨覆蓋。
      "--pool-health",
      "{}",
      # 測試不能打到本機真的 Magpie concurrency 端點；讓路檢查由 dual-lane 測試用假服務單獨覆蓋。
      "--concurrency-url",
      "",
    ]
    if started_at is not None:
      args.extend(["--started-at", started_at])
    if extra:
      args.extend(extra)
    return args

  def cli(self, args, stdin="", env=None, timeout=12):
    return subprocess.run(
      [sys.executable, str(SCRIPT), *args],
      input=stdin,
      text=True,
      capture_output=True,
      timeout=timeout,
      env=env or self.env,
      check=False,
    )

  def status(self, url):
    proc = self.cli(["status", *self.flags(url)])
    self.assertEqual(proc.returncode, 0, proc.stderr)
    return json.loads(proc.stdout)

  def source_named(self, status, name):
    rows = [row for row in status["sources"] if row["name"] == name]
    self.assertEqual(len(rows), 1, status)
    return rows[0]

  def test_enqueue_scan_run_status(self):
    path = self.projects / "work" / "s1.jsonl"
    write_jsonl(path, user_line("請看 QUOTE_HAPPY", session_id="s1"))
    server = serve(lambda body: (analysis([finding("QUOTE_HAPPY", observation="happy-obs")]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    hook = json.dumps(
      {
        "hook_event_name": "SessionEnd",
        "session_id": "s1",
        "transcript_path": str(path),
        "cwd": "/work/natural",
      }
    )
    queued = self.cli(["enqueue", *self.flags(url)], stdin=hook)
    self.assertEqual(queued.returncode, 0, queued.stderr)
    self.assertEqual(server.bodies, [])
    scanned = self.cli(["scan", *self.flags(url)])
    self.assertEqual(scanned.returncode, 0, scanned.stderr)
    ran = self.cli(["run", *self.flags(url)])
    self.assertEqual(ran.returncode, 0, ran.stderr)
    self.assertTrue(server.bodies)
    self.assertEqual(server.auths[0], "Bearer unit-test-key")
    self.assertNotIn("unit-test-key", server.bodies[0].decode())
    self.assertIn('"model": "free"', server.bodies[0].decode())
    self.assertNotIn(b"203.0.113.9", server.bodies[0])
    report = self.status(url)
    row = self.source_named(report, "s1.jsonl")
    self.assertTrue(row["included"])
    self.assertEqual(row["status"], "complete")
    self.assertTrue(row["latest_complete"])
    self.assertEqual(report["hints"], 1)
    self.assertEqual([item["observation"] for item in report["candidates"]], ["happy-obs"])
    self.assertFalse((self.root / "PWNED").exists())
    self.assertEqual(self.state.stat().st_mode & 0o777, 0o700)
    self.assertEqual((self.state / "state.sqlite").stat().st_mode & 0o777, 0o600)
    before = len(server.bodies)
    reported = self.cli(["report", *self.flags(url)])
    self.assertEqual(reported.returncode, 0, reported.stderr)
    self.assertIn("happy-obs", reported.stdout)
    self.assertIn("只呈概況，不另建摩擦H/M/L", reported.stdout)
    self.assertEqual(len(server.bodies), before)

  def test_missed_event_scanned_once_across_symlink(self):
    real = self.projects / "work" / "missed.jsonl"
    write_jsonl(real, user_line("MISSED_MARKER"))
    link = self.projects / "work" / "missed-link.jsonl"
    link.symlink_to(real)
    server = serve(lambda body: (analysis([finding("MISSED_MARKER")]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    report = self.status(url)
    included = [row for row in report["sources"] if row["included"]]
    self.assertEqual([row["name"] for row in included], ["missed.jsonl"])
    self.assertIn("MISSED_MARKER", b"".join(server.bodies).decode())
    self.assertEqual(report["hints"], 0)

  def test_resume_sees_appended_content(self):
    path = self.projects / "work" / "grow.jsonl"
    write_jsonl(path, user_line("QUOTE_OLD"))
    seen = []

    def reply(body):
      text = body.decode()
      seen.append(text)
      if "NEW_AFTER_MARKER" in text:
        # 追加列是第 2 行；spec 對照 user_line 一筆一行，不能沿用預設 source_line=1。
        return analysis([finding("NEW_AFTER_MARKER", observation="saw-new", source_line=2)]), 200
      return analysis([finding("QUOTE_OLD", observation="saw-old")]), 200

    server = serve(reply)
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    first = self.status(url)
    self.assertTrue(self.source_named(first, "grow.jsonl")["latest_complete"])
    self.assertTrue(first["segments"])
    with path.open("a") as handle:
      handle.write(user_line("NEW_AFTER_MARKER"))
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    self.assertTrue(any("NEW_AFTER_MARKER" in text for text in seen))
    second = self.status(url)
    self.assertTrue(self.source_named(second, "grow.jsonl")["latest_complete"])
    self.assertIn("saw-new", [item["observation"] for item in second["candidates"]])

  def test_update_during_run_is_not_latest_complete(self):
    path = self.projects / "work" / "race.jsonl"
    write_jsonl(path, user_line("QUOTE_RACE"))
    server = serve(lambda body: (analysis([finding("QUOTE_RACE")]), 200), hold=True)
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    proc = subprocess.Popen(
      [sys.executable, str(SCRIPT), "run", *self.flags(url)],
      text=True,
      stdout=subprocess.PIPE,
      stderr=subprocess.PIPE,
      env=self.env,
    )
    try:
      self.assertTrue(server.got.wait(5), "run 沒有打到 stub provider")
      with path.open("a") as handle:
        handle.write(user_line("APPENDED_DURING_RUN"))
      server.release.set()
      out, err = proc.communicate(timeout=8)
    finally:
      if proc.poll() is None:
        proc.kill()
    self.assertEqual(proc.returncode, 0, err)
    row = self.source_named(self.status(url), "race.jsonl")
    self.assertNotEqual(row["status"], "complete")
    self.assertFalse(row["latest_complete"])
    self.assertIn("APPENDED_DURING_RUN", path.read_text())
    self.assertNotIn("APPENDED_DURING_RUN", out)

  def test_analysis_reads_the_transcript_once(self):
    # 2026-10-26 正式環境：每段送出前後都整份重讀比對，834 MB 的 session 多塊同時在途，分析器各留副本，實測峰值 6.5 GB。
    path = self.projects / "work" / "once.jsonl"
    write_jsonl(path, user_line("QUOTE_ONCE"))
    server = serve(lambda body: (analysis([finding("QUOTE_ONCE")]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    spec = importlib.util.spec_from_file_location("analyzer_in_process", SCRIPT)
    analyzer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(analyzer)
    real_read = analyzer.read_source
    reads = []

    def counted(source):
      reads.append(source.name)
      return real_read(source)

    analyzer.read_source = counted
    self.assertEqual(analyzer.main(["run", *self.flags(url)]), 0)
    self.assertEqual(reads.count("once.jsonl"), 1)
    self.assertEqual(self.source_named(self.status(url), "once.jsonl")["status"], "complete")

  def test_scan_and_run_never_load_a_whole_transcript(self):
    # 2026-10-26：止血後每輪仍把 834 MB 原文整份讀進來（峰值 1.6 GB）；分類掃描與送審都要逐段讀。
    path = self.projects / "work" / "stream.jsonl"
    write_jsonl(path, user_line("QUOTE_STREAM"))
    server = serve(lambda body: (analysis([finding("QUOTE_STREAM")]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    spec = importlib.util.spec_from_file_location("analyzer_in_process", SCRIPT)
    analyzer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(analyzer)
    real_read_bytes = Path.read_bytes

    def refuse_transcripts(source):
      if source.suffix == ".jsonl":
        raise AssertionError(f"whole transcript read: {source.name}")
      return real_read_bytes(source)

    Path.read_bytes = refuse_transcripts
    try:
      self.assertEqual(analyzer.main(["run", *self.flags(url)]), 0)
    finally:
      Path.read_bytes = real_read_bytes
    self.assertEqual(self.source_named(self.status(url), "stream.jsonl")["status"], "complete")
    self.assertIn("QUOTE_STREAM", b"".join(server.bodies).decode())

  def test_streamed_transcript_matches_in_memory_lines(self):
    spec = importlib.util.spec_from_file_location("analyzer_in_process", SCRIPT)
    analyzer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(analyzer)
    # 小塊讀取才會讓換行落在塊邊界與塊中間；結尾沒有換行的最後一行也要照算。
    analyzer.TRANSCRIPT_CHUNK = 3
    data = b'{"a":1}\n\n{"b":"\xe4\xb8\xad"}\r\n' + b"x" * 5000 + b"\nlast-without-newline"
    path = self.projects / "raw.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    transcript = analyzer.Transcript(path)
    with path.open("ab") as handle:
      handle.write(b"\nAPPENDED_AFTER_OPEN\n")
    self.assertEqual(list(transcript.lines()), list(analyzer.iter_lines(data)))
    self.assertEqual(len(transcript), len(data))
    for end in (0, 5, len(data) // 2, len(data), len(data) + 100):
      self.assertEqual(analyzer.prefix_tail(transcript, end), analyzer.prefix_tail(data, end))

  def test_huge_tool_is_not_dropped(self):
    secret_key = (
      "-----BEGIN PRIVATE KEY-----\n"
      + ("A" * 20000)
      + "\nUNIQUEPRIVATELINE\n"
      + ("A" * 20000)
      + "\n-----END PRIVATE KEY-----\n"
    )
    tool = (
      "START_MARKER\n"
      + secret_key
      + "MIDDLE_VISIBLE\n"
      + ("B" * 30000)
      + "\nEND_MARKER\n"
      + "sk-ant-SUPERSECRETTOKENVALUE1234567890\n"
      + "session-audit-secret@example.com\n"
      + "Authorization: Bearer leak-me-please\n"
      + "Cookie: session=leakcookievalue\n"
      + "http://user:leakuserinfo@example.com/a\n"
      + "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.UNIQUEJWTTAIL99\n"
      + "+19998887766\n"
      + "MONGO_PASS=leakmongopass\n"
      + "DB_PWD=leakdbpwd\n"
      + "active_key=leakactivekey\n"
      + '{"active_key":"leakjsonactivekey","active_model":"SAFE_ACTIVE_MODEL"}\n'
      + '{"id":"iteracompute","key":"leakbareproviderkey9876543210","other":{"key":"SAFE_SHORT_KEY"},"journal":{"key":"v2:6aff68f7c98850ba050eddd34c6f596e"}}\n'
      + "{'id': 'iteracompute', 'key': 'leakpydictproviderkey1234567890', 'caller': {'key': 'magpie-caller-key'}}\n"
      + "• 初始密碼：leakiampass99\n"
      + '{"text":"• 初始密碼：leaknestediampass88\\n• 登入帳號：SAFE_IAM_USER","初始密碼":"leakcjkkeypass77"}\n'
      + "密碼長度：12_SAFE_LEN\n"
      + "PASS: VISIBLE_TEST_NAME\n"
    )
    record = {
      "type": "assistant",
      "sessionId": "huge",
      "message": {
        "role": "assistant",
        "content": [
          {
            "type": "tool_use",
            "id": "toolu_huge",
            "name": "Bash",
            "input": {"command": tool},
          }
        ],
      },
    }
    write_jsonl(self.projects / "work" / "huge.jsonl", user_line("檢查工具輸出", session_id="huge") + json.dumps(record) + "\n")
    server = serve(lambda body: (analysis([]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    sent = b"".join(server.bodies).decode()
    for marker in ("START_MARKER", "MIDDLE_VISIBLE", "END_MARKER", "toolu_huge", "VISIBLE_TEST_NAME", "SAFE_ACTIVE_MODEL", "SAFE_IAM_USER", "12_SAFE_LEN", "SAFE_SHORT_KEY", "v2:6aff68f7c98850ba050eddd34c6f596e", "magpie-caller-key"):
      self.assertIn(marker, sent)
    for secret in (
      "UNIQUEPRIVATELINE",
      "SUPERSECRETTOKENVALUE",
      "session-audit-secret@example.com",
      "leak-me-please",
      "leakcookievalue",
      "leakuserinfo",
      "UNIQUEJWTTAIL99",
      "19998887766",
      "BEGIN PRIVATE KEY",
      "leakmongopass",
      "leakdbpwd",
      "leakactivekey",
      "leakjsonactivekey",
      "leakbareproviderkey9876543210",
      "leakpydictproviderkey1234567890",
      "leakiampass99",
      "leaknestediampass88",
      "leakcjkkeypass77",
    ):
      self.assertNotIn(secret, sent)
    row = self.source_named(self.status(url), "huge.jsonl")
    self.assertEqual(row["status"], "complete")
    self.assertGreaterEqual(len(server.bodies), 2)

  def test_tool_use_result_kept_and_thinking_excluded(self):
    lines = [
      json.dumps(
        {
          "type": "assistant",
          "sessionId": "tools",
          "message": {
            "role": "assistant",
            "content": [
              {"type": "thinking", "thinking": "THINK_SECRET_SHOULD_NOT_LEAK"},
              {"type": "text", "text": "assistant says ASSIST_VISIBLE"},
              {
                "type": "tool_use",
                "id": "toolu_1",
                "name": "Bash",
                "input": {"command": "echo TOOL_INPUT_VISIBLE"},
              },
            ],
          },
        }
      ),
      json.dumps(
        {
          "type": "user",
          "sessionId": "tools",
          "message": {
            "role": "user",
            "content": [
              {
                "type": "tool_result",
                "tool_use_id": "toolu_1",
                "content": "TOOL_RESULT_VISIBLE QUOTE_TOOL",
              }
            ],
          },
        }
      ),
    ]
    write_jsonl(self.projects / "work" / "tools.jsonl", user_line("核對工具結果", session_id="tools") + "\n".join(lines) + "\n")
    # 真人輸入在第一行，QUOTE_TOOL 的 tool_result 現在位於第三行。
    server = serve(lambda body: (analysis([finding("QUOTE_TOOL", source_line=3)]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    sent = b"".join(server.bodies).decode()
    for marker in ("ASSIST_VISIBLE", "TOOL_INPUT_VISIBLE", "TOOL_RESULT_VISIBLE", "toolu_1"):
      self.assertIn(marker, sent)
    self.assertNotIn("THINK_SECRET_SHOULD_NOT_LEAK", sent)
    row = self.source_named(self.status(url), "tools.jsonl")
    self.assertGreaterEqual(row["excluded_thinking"], 1)

  def test_unreadable_media_partial_and_unredacted_image_stays_local(self):
    sentinel = self.root / "sentinel.bin"
    sentinel.write_text("SENTINEL_UNIQUE_BYTES")
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(0.2)
    self.addCleanup(listener.close)
    external = f"http://127.0.0.1:{listener.getsockname()[1]}/secret.png"
    partial = {
      "type": "user",
      "sessionId": "media",
      "message": {
        "role": "user",
        "content": [
          {"type": "text", "text": "QUOTE_PARTIAL"},
          {"type": "image", "source": {"type": "url", "url": external}},
          {"type": "image", "source": {"type": "file", "path": str(sentinel)}},
          {
            "type": "audio",
            "source": {"type": "base64", "media_type": "audio/wav", "data": "AAAA"},
          },
        ],
      },
    }
    image = {
      "type": "user",
      "sessionId": "image",
      "message": {
        "role": "user",
        "content": [
          {"type": "text", "text": "INLINE_IMAGE_SESSION"},
          {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": ONE_PIXEL},
          },
        ],
      },
    }
    write_jsonl(self.projects / "work" / "partial.jsonl", json.dumps(partial) + "\n")
    write_jsonl(self.projects / "work" / "image.jsonl", json.dumps(image) + "\n")

    def reply(body):
      text = body.decode()
      if "QUOTE_PARTIAL" in text:
        return analysis([finding("QUOTE_PARTIAL")]), 200
      if "INLINE_IMAGE_SESSION" in text or ONE_PIXEL in text:
        return analysis([finding("INLINE_IMAGE_SESSION")]), 200
      return analysis([]), 200

    server = serve(reply)
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    sent = b"".join(server.bodies).decode()
    self.assertNotIn(ONE_PIXEL, sent)
    self.assertIn("INLINE_IMAGE_SESSION", sent)
    self.assertNotIn("image_url", sent)
    self.assertNotIn("SENTINEL_UNIQUE_BYTES", sent)
    self.assertNotIn(external, sent)
    with self.assertRaises(TimeoutError):
      listener.accept()
    report = self.status(url)
    partial_row = self.source_named(report, "partial.jsonl")
    self.assertEqual(partial_row["status"], "partial")
    self.assertFalse(partial_row["latest_complete"])
    self.assertIn("unsupported_external_attachment", partial_row["limitations"])
    self.assertIn("unreadable_media", partial_row["limitations"])
    image_row = self.source_named(report, "image.jsonl")
    self.assertEqual(image_row["status"], "partial")
    self.assertFalse(image_row["latest_complete"])
    self.assertIn("media-not-sent", image_row["limitations"])
    self.assertIn("media-unredacted", image_row["limitations"])

  def test_upstream_drop_does_not_crash_run(self):
    # 免費腿讀逾時／斷線時，urllib 不會包成 URLError；沒接住就整輪 run 當掉、其他來源也不分析。
    write_jsonl(self.projects / "work" / "drop.jsonl", user_line("MARKER_DROP"))
    write_jsonl(self.projects / "work" / "fine.jsonl", user_line("MARKER_FINE"))
    server = serve(lambda body: (None, 0) if b"MARKER_DROP" in body else (analysis([]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    ran = self.cli(["run", *self.flags(url)])
    self.assertEqual(ran.returncode, 0, ran.stderr)
    self.assertNotIn("Traceback", ran.stderr)
    report = self.status(url)
    self.assertNotEqual(self.source_named(report, "drop.jsonl")["status"], "complete")
    self.assertEqual(self.source_named(report, "fine.jsonl")["status"], "complete")

  def test_model_format_and_http_error_not_complete(self):
    for name, marker in (
      ("http.jsonl", "MARKER_HTTP"),
      ("bad.jsonl", "MARKER_BADJSON"),
      ("missing.jsonl", "MARKER_MISSING"),
      ("length.jsonl", "MARKER_LENGTH"),
    ):
      write_jsonl(self.projects / "work" / name, user_line(marker))

    def reply(body):
      text = body.decode()
      if "MARKER_HTTP" in text:
        return "UPSTREAM_SECRET_BODY", 500
      if "MARKER_BADJSON" in text:
        return openai("this is not json"), 200
      if "MARKER_MISSING" in text:
        return openai(json.dumps({"continuity": ""})), 200
      if "MARKER_LENGTH" in text:
        return (
          openai(
            json.dumps({"continuity": "x", "findings": [], "limitations": []}),
            "length",
          ),
          200,
        )
      return analysis([]), 200

    server = serve(reply)
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    ran = self.cli(["run", *self.flags(url)])
    self.assertEqual(ran.returncode, 0, ran.stderr)
    self.assertNotIn("UPSTREAM_SECRET_BODY", ran.stderr)
    report = self.status(url)
    for name in ("http.jsonl", "bad.jsonl", "missing.jsonl", "length.jsonl"):
      row = self.source_named(report, name)
      self.assertNotEqual(row["status"], "complete", name)
      self.assertFalse(row["latest_complete"], name)

  def test_resolved_not_candidate_unresolved_is(self):
    write_jsonl(
      self.projects / "work" / "judge.jsonl",
      user_line("QUOTE_UNRESOLVED and QUOTE_RESOLVED and QUOTE_RESOLVED_AGAIN"),
    )

    def reply(body):
      return (
        analysis(
          [
            finding("QUOTE_UNRESOLVED", "unresolved", "still-broken", False),
            finding("QUOTE_RESOLVED", "resolved", "fixed-once", False),
            finding("QUOTE_RESOLVED_AGAIN", "resolved", "fixed-recurred", True),
          ]
        ),
        200,
      )

    server = serve(reply)
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    report = self.status(url)
    observations = [item["observation"] for item in report["candidates"]]
    self.assertIn("still-broken", observations)
    self.assertIn("fixed-recurred", observations)
    self.assertNotIn("fixed-once", observations)

  def test_child_workflow_inherits_natural_parent(self):
    write_jsonl(
      self.projects / "work" / "natural-1.jsonl",
      user_line("bench research BENCH_RESEARCH_MAIN", session_id="natural-1"),
    )
    write_jsonl(
      self.projects / "work" / "natural-1" / "subagents" / "agent-a.jsonl",
      user_line("CHILD_SUB_MARKER bench", session_id="agent-a"),
    )
    write_jsonl(
      self.projects / "work" / "natural-1" / "workflows" / "wf-a.jsonl",
      user_line("CHILD_WF_MARKER", session_id="wf-a"),
    )
    write_jsonl(
      self.projects / "work" / "syn-1.jsonl",
      user_line("SYN_PARENT", session_id="syn-1", synthetic=True),
    )
    write_jsonl(
      self.projects / "work" / "syn-1" / "subagents" / "agent-b.jsonl",
      user_line("CHILD_OF_SYNTH", session_id="agent-b"),
    )

    def reply(body):
      text = body.decode()
      for quote in ("BENCH_RESEARCH_MAIN", "CHILD_SUB_MARKER", "CHILD_WF_MARKER"):
        if quote in text:
          return analysis([finding(quote)]), 200
      return analysis([]), 200

    server = serve(reply)
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    sent = b"".join(server.bodies).decode()
    for marker in ("BENCH_RESEARCH_MAIN", "CHILD_SUB_MARKER", "CHILD_WF_MARKER"):
      self.assertIn(marker, sent)
    self.assertNotIn("CHILD_OF_SYNTH", sent)
    self.assertNotIn("SYN_PARENT", sent)
    report = self.status(url)
    self.assertTrue(self.source_named(report, "natural-1.jsonl")["included"])
    self.assertTrue(self.source_named(report, "agent-a.jsonl")["included"])
    self.assertTrue(self.source_named(report, "wf-a.jsonl")["included"])
    synthetic = self.source_named(report, "syn-1.jsonl")
    child = self.source_named(report, "agent-b.jsonl")
    self.assertFalse(synthetic["included"])
    self.assertEqual(synthetic["classification"], "synthetic")
    self.assertFalse(child["included"])
    self.assertEqual(child["classification"], "synthetic")

  def test_synthetic_self_and_probe_classification(self):
    write_jsonl(
      self.projects / "eval-roots" / "case.jsonl",
      user_line("EVAL_ROOT_MARKER", session_id="eval-1"),
    )
    write_jsonl(
      self.projects / "work" / "self-session-id.jsonl",
      user_line("SELF_MARKER", session_id="self-session-id"),
    )
    write_jsonl(
      self.projects / "work" / "probe.jsonl",
      user_line("PROBE_CWD_KEEP", session_id="probe-1", cwd="/tmp/probe-lab/not-eval"),
    )
    write_jsonl(
      self.projects / "work" / "bench.jsonl",
      user_line("this is a bench run BENCH_MAIN_KEEP", session_id="bench-1"),
    )
    env = self.env.copy()
    env["CLAUDE_CODE_SESSION_ID"] = "self-session-id"

    def reply(body):
      text = body.decode()
      for quote in ("PROBE_CWD_KEEP", "BENCH_MAIN_KEEP", "SELF_MARKER"):
        if quote in text:
          return analysis([finding(quote)]), 200
      return analysis([]), 200

    server = serve(reply)
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["scan", *self.flags(url)], env=env).returncode, 0)
    ambient = self.status(url)
    self.assertNotEqual(self.source_named(ambient, "self-session-id.jsonl")["classification"], "self")
    self.assertTrue(self.source_named(ambient, "self-session-id.jsonl")["included"])
    self.assertEqual(self.cli(["run", *self.flags(url, extra=["--self-session", "self-session-id"])], env=env).returncode, 0)
    sent = b"".join(server.bodies).decode()
    self.assertIn("PROBE_CWD_KEEP", sent)
    self.assertIn("BENCH_MAIN_KEEP", sent)
    self.assertNotIn("EVAL_ROOT_MARKER", sent)
    self.assertNotIn("SELF_MARKER", sent)
    report = self.status(url)
    self.assertEqual(self.source_named(report, "case.jsonl")["classification"], "synthetic")
    self.assertFalse(self.source_named(report, "case.jsonl")["included"])
    self.assertEqual(self.source_named(report, "self-session-id.jsonl")["classification"], "self")
    self.assertFalse(self.source_named(report, "self-session-id.jsonl")["included"])
    self.assertEqual(self.source_named(report, "probe.jsonl")["classification"], "human-main")
    self.assertTrue(self.source_named(report, "probe.jsonl")["included"])
    self.assertTrue(self.source_named(report, "bench.jsonl")["included"])

  def test_skill_up_project_dir_is_synthetic_with_children(self):
    skill_up = self.projects / "-private-var-folders-ab-cd-T-skill-up-3"
    write_jsonl(
      skill_up / "su-1.jsonl",
      user_line("SKILL_UP_MAIN", session_id="su-1", cwd="/private/var/folders/ab/cd/T/skill-up-3"),
    )
    write_jsonl(
      skill_up / "su-1" / "subagents" / "agent-su.jsonl",
      user_line("SKILL_UP_SUB", session_id="agent-su"),
    )
    write_jsonl(
      skill_up / "su-1" / "workflows" / "wf-su.jsonl",
      user_line("SKILL_UP_WF", session_id="wf-su"),
    )
    write_jsonl(
      self.projects / "-private-var-folders-ab-cd-T-other-lab" / "tmp-1.jsonl",
      user_line("TMP_OTHER_KEEP", session_id="tmp-1", cwd="/private/var/folders/ab/cd/T/other-lab"),
    )
    write_jsonl(
      self.projects / "eval-roots" / "case.jsonl",
      user_line("EVAL_ROOT_MARKER", session_id="eval-1"),
    )
    write_jsonl(
      self.projects / "work" / "flagged.jsonl",
      user_line("FLAGGED_MARKER", session_id="flagged-1", synthetic=True),
    )
    server = serve(lambda body: (analysis([]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    sent = b"".join(server.bodies).decode()
    for marker in ("SKILL_UP_MAIN", "SKILL_UP_SUB", "SKILL_UP_WF", "EVAL_ROOT_MARKER", "FLAGGED_MARKER"):
      self.assertNotIn(marker, sent)
    self.assertIn("TMP_OTHER_KEEP", sent)
    report = self.status(url)
    for name in ("su-1.jsonl", "agent-su.jsonl", "wf-su.jsonl", "case.jsonl", "flagged.jsonl"):
      row = self.source_named(report, name)
      self.assertEqual(row["classification"], "synthetic", name)
      self.assertFalse(row["included"], name)
    other = self.source_named(report, "tmp-1.jsonl")
    self.assertEqual(other["classification"], "human-main")
    self.assertTrue(other["included"])

  def test_source_bytes_unchanged_after_read(self):
    path = self.projects / "work" / "hash.jsonl"
    write_jsonl(path, user_line("QUOTE_HASH"))
    original = path.read_bytes()
    server = serve(lambda body: (analysis([finding("QUOTE_HASH")]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    for command in ("enqueue", "scan", "run", "status", "report"):
      stdin = ""
      if command == "enqueue":
        stdin = json.dumps({"hook_event_name": "SessionEnd", "session_id": "s1"})
      proc = self.cli([command, *self.flags(url)], stdin=stdin)
      self.assertEqual(proc.returncode, 0, proc.stderr)
    self.assertEqual(path.read_bytes(), original)

  def test_state_symlink_hardlink_fifo_refuse_without_hanging(self):
    real = self.root / "real-state"
    real.mkdir()
    link = self.root / "link-state"
    link.symlink_to(real)
    base = [
      "--projects",
      str(self.projects),
      "--relay-config",
      str(self.relay),
      "--keys-file",
      str(self.keys),
      "--friction-root",
      str(self.friction),
      "--relay-url",
      "http://127.0.0.1:9",
    ]
    try:
      linked = self.cli(["enqueue", "--state", str(link), *base], stdin="{}", timeout=3)
    except subprocess.TimeoutExpired:
      self.fail("symlink state hung")
    self.assertNotEqual(linked.returncode, 0)
    self.assertIn("state-symlink", linked.stderr)
    self.assertEqual(list(real.iterdir()), [])

    fifo = self.root / "state-fifo"
    os.mkfifo(fifo)
    try:
      fifo_proc = self.cli(["scan", "--state", str(fifo), *base], timeout=3)
    except subprocess.TimeoutExpired:
      self.fail("fifo state hung")
    self.assertNotEqual(fifo_proc.returncode, 0)
    self.assertIn("state-fifo", fifo_proc.stderr)

    hard = self.root / "hard-state"
    hard.mkdir()
    db = hard / "state.sqlite"
    db.write_text("original-bytes")
    os.link(db, hard / "state.sqlite.link")
    try:
      hard_proc = self.cli(["scan", "--state", str(hard), *base], timeout=3)
    except subprocess.TimeoutExpired:
      self.fail("hardlink state hung")
    self.assertNotEqual(hard_proc.returncode, 0)
    self.assertIn("state-hardlink", hard_proc.stderr)
    self.assertEqual(db.read_text(), "original-bytes")

  def test_forbidden_alias_fail_closed(self):
    self.relay.write_text(GROK_RELAY)
    write_jsonl(self.projects / "work" / "blocked.jsonl", user_line("QUOTE_BLOCKED"))
    server = serve(lambda body: (analysis([finding("QUOTE_BLOCKED")]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    ran = self.cli(["run", *self.flags(url)])
    self.assertEqual(ran.returncode, 0, ran.stderr)
    self.assertEqual(server.bodies, [])
    self.assertIn("alias-forbidden", ran.stdout + ran.stderr)
    row = self.source_named(self.status(url), "blocked.jsonl")
    self.assertNotEqual(row["status"], "complete")
    self.assertFalse(row["latest_complete"])

  def test_promote_appends_without_rewriting_or_following_model_path(self):
    target = self.root / "do-not-create" / "friction-log.md"
    write_jsonl(self.projects / "work" / "promo.jsonl", user_line("QUOTE_PROMOTE"))
    friction = self.friction / "workflow-general.md"
    original = "\n".join(
      [
        "# 摩擦",
        "",
        "## 待折",
        "",
        "- 2026-01-01 old pending item",
        "",
        "## 休眠",
        "",
        "## 已折／已否決",
        "",
        "- 2026-01-02 old closed item",
        "",
      ]
    )
    friction.write_text(original)

    def reply(body):
      return (
        analysis(
          [
            finding(
              "QUOTE_PROMOTE",
              "unresolved",
              "needs-check",
              False,
              str(target),
            )
          ]
        ),
        200,
      )

    server = serve(reply)
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    promoted = self.cli(["promote", *self.flags(url)])
    self.assertEqual(promoted.returncode, 0, promoted.stderr)
    updated = friction.read_text()
    self.assertIn("- 2026-01-01 old pending item", updated)
    self.assertIn("- 2026-01-02 old closed item", updated)
    self.assertIn("signal_type=agent-observation", updated)
    self.assertIn("target=unknown", updated)
    self.assertIn("flags=speculation", updated)
    self.assertNotIn(str(target), updated)
    self.assertFalse(target.exists())
    old_lines = original.splitlines()
    cursor = 0
    for line in updated.splitlines():
      if cursor < len(old_lines) and line == old_lines[cursor]:
        cursor += 1
    self.assertEqual(cursor, len(old_lines))

    expires = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
    locked = original.replace(
      "## 待折\n",
      "## 待折\n"
      "<!-- friction-review-lock:v1 session=other "
      f"claimed_at=2026-10-05T00:00:00Z expires_at={expires} -->\n",
    )
    friction.write_text(locked)
    refused = self.cli(["promote", *self.flags(url)])
    self.assertNotEqual(refused.returncode, 0)
    self.assertEqual(friction.read_text(), locked)

  def test_scan_append_clears_latest_and_keeps_segments(self):
    path = self.projects / "work" / "grow.jsonl"
    write_jsonl(path, user_line("QUOTE_SCAN_OLD"))
    server = serve(lambda body: (analysis([finding("QUOTE_SCAN_OLD")]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    before = self.status(url)
    segment_keys = [(item["record_uuid"], item["doc_start"]) for item in before["segments"]]
    self.assertTrue(segment_keys)
    self.assertTrue(self.source_named(before, "grow.jsonl")["latest_complete"])
    with path.open("a") as handle:
      handle.write(user_line("QUOTE_SCAN_NEW"))
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    after = self.status(url)
    row = self.source_named(after, "grow.jsonl")
    self.assertEqual(row["status"], "pending")
    self.assertFalse(row["latest_complete"])
    self.assertTrue(any((item["record_uuid"], item["doc_start"]) in segment_keys for item in after["segments"]))

  def test_rewritten_prefix_restarts_generation_without_digests(self):
    path = self.projects / "work" / "rewrite.jsonl"
    write_jsonl(path, user_line("QUOTE_REWRITE_OLD"))
    server = serve(lambda body: (analysis([]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    status = self.status(url)
    before = self.source_named(status, "rewrite.jsonl")
    self.assertEqual(before["generation"], 1)
    self.assertTrue(before["latest_complete"])
    self.assertEqual(before["source_size"], path.stat().st_size)
    self.assertNotIn("source_sha", before)
    self.assertTrue(status["segments"])
    self.assertTrue(all("source_sha" not in item for item in status["segments"]))
    # 同一個 inode、同樣長度，只有已分析的前綴內容變了：這是改寫不是續寫，要從頭算第二代。
    write_jsonl(path, user_line("QUOTE_REWRITE_NEW"))
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    after = self.source_named(self.status(url), "rewrite.jsonl")
    self.assertEqual(after["generation"], 2)
    self.assertTrue(after["latest_complete"])
    self.assertIn(b"QUOTE_REWRITE_NEW", server.bodies[-1])

  def test_session_slim_keeps_progress_and_continues_after_append(self):
    path = self.projects / "work" / "slim.jsonl"
    blob = json.dumps({"type": "api-request-blob", "hash": "h", "message": {"role": "user", "content": "R" * 20000}})
    image_copy = {"type": "image", "file": {"base64": "A" * 9000, "type": "image/png"}}
    write_jsonl(
      path,
      user_line("QUOTE_SLIM_ONE") + blob + "\n" + user_line("QUOTE_SLIM_TWO", toolUseResult=image_copy) + user_line("QUOTE_SLIM_THREE"),
    )
    server = serve(lambda body: (analysis([]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    before = self.source_named(self.status(url), "slim.jsonl")
    self.assertEqual(before["generation"], 1)
    size = path.stat().st_size
    slim = subprocess.run(
      [sys.executable, str(SCRIPT.with_name("session-slim.py")), str(path), "--state", str(self.state), "--no-compress"],
      text=True, capture_output=True, timeout=30, env=self.env, check=False,
    )
    self.assertEqual(slim.returncode, 0, slim.stdout + slim.stderr)
    self.assertLess(path.stat().st_size, size - 25000)
    self.assertEqual(path.read_text().count("\n"), 4)
    sent = len(server.bodies)
    # 原始檔變短、每筆 offset 都變了；進度換算過，session-audit 不能從頭重送，也不能換代。
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    after = self.source_named(self.status(url), "slim.jsonl")
    self.assertEqual(after["generation"], 1)
    self.assertFalse(any(b"QUOTE_SLIM_ONE" in body for body in server.bodies[sent:]))
    with path.open("a") as handle:
      handle.write(user_line("QUOTE_SLIM_FOUR"))
    sent = len(server.bodies)
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    grown = self.source_named(self.status(url), "slim.jsonl")
    self.assertEqual(grown["generation"], 1)
    fresh = b"".join(server.bodies[sent:])
    self.assertIn(b"QUOTE_SLIM_FOUR", fresh)
    self.assertNotIn(b"QUOTE_SLIM_ONE", fresh)

  def test_legacy_rows_without_prefix_tails_are_trusted_once(self):
    path = self.projects / "work" / "legacy.jsonl"
    write_jsonl(path, user_line("QUOTE_LEGACY_FIRST"))
    server = serve(lambda body: (analysis([]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    self.assertEqual(len(server.bodies), 1)
    database = self.state / "state.sqlite"
    # hash 時代留下的列：知道分析到哪裡，但沒有前綴尾段可比。
    state_query(database, "UPDATE sources SET file_tail = NULL, doc_tail = NULL, file_mtime_ns = NULL")
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    self.assertEqual(len(server.bodies), 1, "an unchanged legacy source is not re-sent")
    with path.open("a") as handle:
      handle.write(user_line("QUOTE_LEGACY_SECOND"))
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    self.assertEqual(len(server.bodies), 2)
    self.assertIn(b"QUOTE_LEGACY_SECOND", server.bodies[-1])
    self.assertNotIn(b"QUOTE_LEGACY_FIRST", server.bodies[-1], "the legacy prefix is trusted; only the appended part is sent")
    row = self.source_named(self.status(url), "legacy.jsonl")
    self.assertEqual(row["generation"], 1)
    self.assertTrue(row["latest_complete"])
    recorded = state_query(database, "SELECT file_tail, doc_tail, file_mtime_ns FROM sources", fetch="one")
    self.assertTrue(all(value is not None for value in recorded), recorded)

  def test_old_state_schema_is_migrated_in_place(self):
    self.state.mkdir()
    database = self.state / "state.sqlite"
    db = sqlite3.connect(database)
    db.executescript(LEGACY_STATE_SCHEMA)
    db.execute(
      "INSERT INTO sources (inode, path, name, classification, included, status, latest_complete, generation,"
      " file_size, file_sha, doc_offset, doc_sha) VALUES ('7:7', '/gone/a.jsonl', 'a.jsonl', 'human-main', 1,"
      " 'complete', 1, 1, 10, 'legacy-file-digest', 10, 'legacy-doc-digest')"
    )
    db.execute(
      "INSERT INTO segments (inode, generation, doc_start, doc_end, source_sha, line, block, byte_offset, role,"
      " record_type, record_uuid, tool_name, tool_use_id, status, limitations)"
      " VALUES ('7:7', 1, 0, 10, 'legacy-segment-digest', 1, 0, 0, 'user', 'user', 'rec-1', '', '', 'analyzed', '[]')"
    )
    db.execute(
      "INSERT INTO model_replies (inode, generation, doc_start, doc_end, source_sha, content, status)"
      " VALUES ('7:7', 1, 0, 10, 'legacy-file-digest', 'kept body', 'parsed')"
    )
    db.commit()
    db.close()
    server = serve(lambda body: (analysis([]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    columns = {
      table: [row[1] for row in state_query(database, f"PRAGMA table_info({table})", fetch="all")]
      for table in ("sources", "segments", "model_replies")
    }
    self.assertNotIn("file_sha", columns["sources"])
    self.assertNotIn("doc_sha", columns["sources"])
    for column in ("file_tail", "doc_tail", "file_mtime_ns"):
      self.assertIn(column, columns["sources"])
    self.assertNotIn("source_sha", columns["segments"])
    self.assertNotIn("source_sha", columns["model_replies"])
    self.assertEqual(
      state_query(database, "SELECT file_size, doc_offset, generation FROM sources WHERE inode = '7'", fetch="one"),
      (10, 10, 1),
    )
    self.assertEqual(state_query(database, "SELECT record_uuid FROM segments", fetch="one"), ("rec-1",))
    self.assertEqual(state_query(database, "SELECT content, status FROM model_replies", fetch="one"), ("kept body", "parsed"))

  def test_source_key_does_not_carry_the_device_number(self):
    # macOS 每次開機重編 st_dev；鍵帶著它時，2026-10-16 重開機後 4,453 份已分析的檔被當成新檔重排。
    path = self.projects / "work" / "reboot.jsonl"
    write_jsonl(path, user_line("QUOTE_REBOOT"))
    server = serve(lambda body: (analysis([]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    database = self.state / "state.sqlite"
    key = str(path.stat().st_ino)
    self.assertEqual(state_query(database, "SELECT inode FROM sources", fetch="all"), [(key,)])
    self.assertEqual(state_query(database, "SELECT inode FROM scan_cache", fetch="all"), [(key,)])

  def test_rows_split_by_an_old_device_number_merge_back_without_resending(self):
    # 修正前的庫在重開機後：舊鍵被標 missing，同一檔以新鍵從頭排隊。升級要併回一列、保住已分析的水位。
    path = self.projects / "work" / "split.jsonl"
    write_jsonl(path, user_line("QUOTE_SPLIT"))
    server = serve(lambda body: (analysis([]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    self.assertEqual(len(server.bodies), 1)
    database = self.state / "state.sqlite"
    key = str(path.stat().st_ino)
    analyzed = state_query(
      database, "SELECT doc_offset, file_size, limitations FROM sources WHERE inode = ?", (key,), fetch="one"
    )
    self.assertGreater(analyzed[0], 0)
    db = sqlite3.connect(database)
    for table in (
      "sources", "findings", "segments", "model_replies", "rule_sessions", "rule_coverage", "rule_tags",
      "history_members", "doc_blocks", "secret_exposures",
    ):
      db.execute(f"UPDATE {table} SET inode = ? WHERE inode = ?", (f"111:{key}", key))
    db.execute("UPDATE sources SET status = 'missing', latest_complete = 0, limitations = '[\"missing\"]'")
    db.execute(
      "INSERT INTO sources (inode, path, name, classification, included, status, latest_complete, generation, mtime, session_id)"
      " SELECT ?, path, name, classification, included, 'pending', 0, 1, mtime, session_id FROM sources",
      (f"222:{key}",),
    )
    db.execute(
      "INSERT INTO findings (inode, generation, status, independent_recurrence, target, observation, check_direction, quote,"
      " source_line) VALUES (?, 1, 'unresolved', 0, 'unknown', 'rerun copy', 'x', 'q', 1)",
      (f"222:{key}",),
    )
    db.execute("UPDATE scan_cache SET inode = ?", (f"222:{key}",))
    db.execute("PRAGMA user_version = 0")
    db.commit()
    db.close()
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    self.assertEqual(
      state_query(database, "SELECT inode, status, doc_offset, file_size, limitations FROM sources", fetch="all"),
      [(key, "pending", analyzed[0], analyzed[1], analyzed[2])],
    )
    self.assertEqual(state_query(database, "SELECT COUNT(*) FROM findings", fetch="one"), (0,), "the re-run copy is dropped")
    self.assertGreater(state_query(database, "SELECT COUNT(*) FROM segments WHERE inode = ?", (key,), fetch="one")[0], 0)
    self.assertEqual(state_query(database, "SELECT inode FROM scan_cache", fetch="all"), [(key,)])
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    self.assertEqual(len(server.bodies), 1, "an already analyzed transcript is not sent again")
    row = self.source_named(self.status(url), "split.jsonl")
    self.assertEqual(row["status"], "complete")
    self.assertTrue(row["latest_complete"])

  def test_scan_cache_entries_drop_the_legacy_digest(self):
    path = self.projects / "work" / "cached.jsonl"
    write_jsonl(path, user_line("QUOTE_CACHE"))
    server = serve(lambda body: (analysis([]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    database = self.state / "state.sqlite"
    rows = state_query(database, "SELECT inode, entry FROM scan_cache", fetch="all")
    self.assertEqual(len(rows), 1, rows)
    for inode, entry in rows:
      data = json.loads(entry)
      data["sha"] = "legacy-whole-file-digest"
      state_query(database, "UPDATE scan_cache SET entry = ? WHERE inode = ?", (json.dumps(data), inode))
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    entries = [json.loads(row[0]) for row in state_query(database, "SELECT entry FROM scan_cache", fetch="all")]
    self.assertEqual([entry.get("size") for entry in entries], [path.stat().st_size])
    self.assertTrue(all("sha" not in entry for entry in entries), entries)

  def test_roles_tools_and_visible_attachment_not_dropped(self):
    role_lines = [
      {"type": "user", "uuid": "rec-user", "sessionId": "role", "message": {"role": "user", "content": "SAME_SENTENCE"}},
      {
        "type": "assistant",
        "uuid": "rec-assistant",
        "sessionId": "role",
        "message": {
          "role": "assistant",
          "content": [
            {"type": "text", "text": "SAME_SENTENCE"},
            {"type": "tool_use", "id": "toolu_read", "name": "Read", "input": {"file_path": "/tmp/same.txt"}},
          ],
        },
      },
      {
        "type": "user",
        "sessionId": "role",
        "message": {
          "role": "user",
          "content": [
            {"type": "tool_result", "tool_use_id": "toolu_read", "is_error": True, "content": "RESULT_ERR_MARKER"}
          ],
        },
      },
    ]
    write_jsonl(
      self.projects / "work" / "role.jsonl",
      "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in role_lines),
    )
    write_jsonl(
      self.projects / "work" / "vis.jsonl",
      user_line("核對附件與 hook 內容", session_id="vis") + "\n".join(
        [
          json.dumps(
            {
              "type": "attachment",
              "sessionId": "vis",
              "attachment": {
                "stdout": "VISIBLE_ATTACH_STDOUT",
                "text": "VISIBLE_ATTACH_TEXT",
                "command": "echo VISIBLE_ATTACH_CMD",
              },
            }
          ),
          json.dumps(
            {
              "type": "system",
              "sessionId": "vis",
              "hookAdditionalContext": "VISIBLE_SYS_HOOK",
              "content": "VISIBLE_SYS_CONTENT",
            }
          ),
          json.dumps(
            {
              "type": "assistant",
              "sessionId": "vis",
              "message": {
                "role": "assistant",
                "content": [
                  {
                    "type": "tool_use",
                    "id": "toolu_cookie",
                    "name": "Bash",
                    "input": {"Cookie": "JSONCOOKIESECRET", "authorization": "Bearer leakauthjson"},
                  }
                ],
              },
            }
          ),
        ]
      )
      + "\n",
    )
    write_jsonl(
      self.projects / "work" / "sdk.jsonl",
      user_line("SDK_MARKER", session_id="sdk", promptSource="sdk"),
    )
    server = serve(lambda body: (analysis([]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    sent = b"".join(server.bodies).decode()
    self.assertGreaterEqual(sent.count("SAME_SENTENCE"), 2)
    self.assertIn("role=user", sent)
    self.assertIn("role=assistant", sent)
    self.assertIn("Read", sent)
    self.assertIn("toolu_read", sent)
    self.assertIn("RESULT_ERR_MARKER", sent)
    self.assertIn("is_error=true", sent)
    self.assertIn("VISIBLE_ATTACH_STDOUT", sent)
    self.assertIn("VISIBLE_ATTACH_TEXT", sent)
    self.assertIn("VISIBLE_ATTACH_CMD", sent)
    self.assertIn("VISIBLE_SYS_HOOK", sent)
    self.assertIn("VISIBLE_SYS_CONTENT", sent)
    self.assertNotIn("JSONCOOKIESECRET", sent)
    self.assertNotIn("leakauthjson", sent)
    report = self.status(url)
    self.assertEqual(self.source_named(report, "sdk.jsonl")["classification"], "unknown")
    self.assertFalse(self.source_named(report, "sdk.jsonl")["included"])
    self.assertNotIn("SDK_MARKER", sent)
    role_segments = [item for item in report["segments"] if item["name"] == "role.jsonl"]
    self.assertTrue(any(item["tool_use_id"] == "toolu_read" and item["doc_end"] > item["doc_start"] for item in role_segments))

  def test_old_fragment_cap_and_no_silent_age(self):
    old = self.projects / "work" / "old.jsonl"
    write_jsonl(old, user_line("OLD_FRAG_MARK\n" + ("y" * 60000), session_id="old-session"))
    os.utime(old, (1_700_000_000, 1_700_000_000))
    write_jsonl(self.projects / "work" / "new.jsonl", user_line("NEW_ONLY_MARKER", session_id="new-session"))
    server = serve(lambda body: (analysis([]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    ran = self.cli(["run", *self.flags(url, started_at="2026-01-01T00:00:00Z")])
    self.assertEqual(ran.returncode, 0, ran.stderr)
    kinds = []
    for body in server.bodies:
      text = body.decode("utf-8", "replace")
      if "NEW_ONLY_MARKER" in text:
        kinds.append("new")
      elif "OLD_FRAG_MARK" in text:
        kinds.append("old")
    self.assertEqual(kinds[0], "new")
    self.assertEqual(kinds.count("old"), 1)
    server.bodies.clear()
    self.assertEqual(self.cli(["run", *self.flags(url, started_at="2026-01-01T00:00:00Z")]).returncode, 0)
    # doc_offset>0 的 old 下輪仍只 1 fragment，不能升成 new。
    self.assertEqual(len(server.bodies), 1)
    self.assertNotEqual(self.source_named(self.status(url), "old.jsonl")["status"], "complete")
    fresh = self.projects / "work" / "ancient-small.jsonl"
    write_jsonl(fresh, user_line("ANCIENT_STILL_NEW\n" + ("z" * 20000) + "\nANCIENT_STILL_END"))
    os.utime(fresh, (1_700_000_000, 1_700_000_000))
    server.bodies.clear()
    self.assertEqual(self.cli(["run", *self.flags(url, started_at=None)]).returncode, 0)
    joined = b"".join(server.bodies)
    self.assertIn(b"ANCIENT_STILL_NEW", joined)
    self.assertIn(b"ANCIENT_STILL_END", joined)

  def test_context_error_shrinks_without_skipping(self):
    write_jsonl(
      self.projects / "work" / "http.jsonl",
      user_line("HTTP_START_MARKER " + ("q" * 12000) + " HTTP_END_MARKER"),
    )
    seen = []

    def reply(body):
      seen.append(body)
      if len(body) > 9000:
        return "too-big", 413
      return analysis([]), 200

    server = serve(reply)
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    self.assertTrue(any(len(body) > 9000 for body in seen))
    ok = [body for body in seen if len(body) <= 9000]
    self.assertTrue(any(b"HTTP_START_MARKER" in body for body in ok))
    self.assertTrue(any(b"HTTP_END_MARKER" in body for body in ok))
    self.assertLess(len(ok[0]), len(seen[0]))
    self.assertTrue(self.source_named(self.status(url), "http.jsonl")["latest_complete"])

  def test_enqueue_returns_while_run_holds_http(self):
    write_jsonl(self.projects / "work" / "lock.jsonl", user_line("LOCK_MARKER"))
    server = serve(lambda body: (analysis([finding("LOCK_MARKER")]), 200), hold=True)
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    proc = subprocess.Popen(
      [sys.executable, str(SCRIPT), "run", *self.flags(url)],
      text=True,
      stdout=subprocess.PIPE,
      stderr=subprocess.PIPE,
      env=self.env,
    )
    try:
      self.assertTrue(server.got.wait(8))
      started = time.monotonic()
      queued = self.cli(
        ["enqueue", *self.flags(url)],
        stdin=json.dumps({"hook_event_name": "SessionEnd", "session_id": "s1"}),
        timeout=3,
      )
      self.assertLess(time.monotonic() - started, 3)
      self.assertEqual(queued.returncode, 0, queued.stderr)
    finally:
      server.release.set()
      proc.communicate(timeout=8)

  def test_images_are_per_chunk_and_unmatched_media_is_partial(self):
    red = "IMGA_" + ("A" * 40)
    other = "IMGB_" + ("B" * 40)
    huge = "IMGHUGE_" + ("H" * 30000)
    records = [
      {
        "type": "user",
        "sessionId": "img",
        "message": {
          "role": "user",
          "content": [
            {"type": "text", "text": "IMAGE_A_TEXT"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": red}},
          ],
        },
      },
      {"type": "user", "sessionId": "img", "message": {"role": "user", "content": "PAD_MARK\n" + ("p" * 20000)}},
      {
        "type": "user",
        "sessionId": "img",
        "message": {
          "role": "user",
          "content": [
            {"type": "text", "text": "IMAGE_B_TEXT"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": other}},
          ],
        },
      },
    ]
    write_jsonl(
      self.projects / "work" / "img.jsonl",
      "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in records),
    )
    write_jsonl(
      self.projects / "work" / "hugeimg.jsonl",
      json.dumps(
        {
          "type": "user",
          "sessionId": "hugeimg",
          "message": {
            "role": "user",
            "content": [
              {"type": "text", "text": "HUGE_IMAGE_TEXT"},
              {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": huge}},
            ],
          },
        }
      )
      + "\n",
    )

    def reply(body):
      text = body.decode("utf-8", "replace")
      if "IMAGE_A_TEXT" in text or "IMAGE_B_TEXT" in text or "HUGE_IMAGE_TEXT" in text:
        return (
          analysis_with_media(
            [{"source_line": 1, "block": 1, "readable": True, "image_id": "1:1"}]
          ),
          200,
        )
      return analysis([]), 200

    server = serve(reply)
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    first = next(body.decode("utf-8", "replace") for body in server.bodies if "IMAGE_A_TEXT" in body.decode())
    self.assertNotIn("IMGA_", first)
    self.assertNotIn("IMGB_", first)
    self.assertTrue(any("IMAGE_B_TEXT" in body.decode() for body in server.bodies))
    self.assertNotIn("image_url", b"".join(server.bodies).decode())
    report = self.status(url)
    image_row = self.source_named(report, "img.jsonl")
    self.assertEqual(image_row["status"], "partial")
    self.assertIn("media-not-sent", image_row["limitations"])
    self.assertIn("media-unredacted", image_row["limitations"])
    huge_row = self.source_named(report, "hugeimg.jsonl")
    self.assertEqual(huge_row["status"], "partial")
    self.assertTrue("media-not-sent" in huge_row["limitations"] or "media-not-read" in huge_row["limitations"])
    self.assertNotIn("IMGHUGE_", b"".join(server.bodies).decode())

  def test_promote_uses_real_source_ref_and_skips_duplicates(self):
    write_jsonl(self.projects / "work" / "sess-real.jsonl", user_line("QUOTE_PROMOTE_REAL", session_id="sess-real"))
    friction = self.friction / "workflow-general.md"
    friction.write_text("# 摩擦\n\n## 待折\n\n- old\n\n## 已折／已否決\n\n- closed\n")
    server = serve(lambda body: (analysis([finding("QUOTE_PROMOTE_REAL", observation="needs-real")]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    first = self.cli(["promote", *self.flags(url)])
    self.assertEqual(first.returncode, 0, first.stderr)
    text = friction.read_text()
    self.assertIn("source_ref=session:sess-real#1", text)
    self.assertNotIn("source_ref=session:candidate#0", text)
    second = self.cli(["promote", *self.flags(url)])
    self.assertEqual(second.returncode, 0, second.stderr)
    self.assertEqual(friction.read_text().count("source_ref=session:sess-real#1"), 1)

  def test_promote_skips_findings_the_analyzer_could_not_judge(self):
    write_jsonl(self.projects / "work" / "sure.jsonl", user_line("QUOTE_UNSURE QUOTE_SURE", session_id="sure"))
    friction = self.friction / "workflow-general.md"
    friction.write_text("# 摩擦\n\n## 待折\n\n- old\n\n## 已折／已否決\n\n- closed\n")
    server = serve(lambda body: (analysis([
      finding("QUOTE_UNSURE", "uncertain", "obs-unsure"),
      finding("QUOTE_SURE", "unresolved", "obs-sure"),
    ]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    self.assertEqual(self.cli(["promote", *self.flags(url)]).returncode, 0)
    text = friction.read_text()
    self.assertIn("obs-sure", text)
    self.assertNotIn("obs-unsure", text)

  def credential_session(self, name, printed, authored=""):
    tool_use = {"type": "assistant", "sessionId": name, "message": {"role": "assistant", "content": [
      {"type": "text", "text": authored or "讀設定"},
      {"type": "tool_use", "id": "toolu_env", "name": "Bash", "input": {"command": "cat .dev.env"}},
    ]}}
    result = {"type": "user", "sessionId": name, "message": {"role": "user", "content": [
      {"type": "tool_result", "tool_use_id": "toolu_env", "content": printed},
    ]}}
    write_jsonl(
      self.projects / "work" / f"{name}.jsonl",
      user_line("讀設定檔", session_id=name) + json.dumps(tool_use) + "\n" + json.dumps(result) + "\n",
    )
    friction = self.friction / "workflow-general.md"
    friction.write_text("# 摩擦\n\n## 待折\n\n- old\n\n## 已折／已否決\n\n- closed\n")
    server = serve(lambda body: (analysis([]), 200))
    self.addCleanup(stop, server)
    return friction, f"http://127.0.0.1:{server.server_address[1]}"

  def test_credential_printed_by_a_tool_is_recorded_by_name_without_its_value(self):
    friction, url = self.credential_session("leak", "HOST=db.local\nMONGO_PASS=s3cretValue99\n")
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    self.assertEqual(self.cli(["promote", *self.flags(url)]).returncode, 0)
    self.assertEqual(self.cli(["promote", *self.flags(url)]).returncode, 0)
    text = friction.read_text()
    self.assertNotIn("s3cretValue99", text)
    entries = [line for line in text.splitlines() if "MONGO_PASS" in line]
    self.assertEqual(len(entries), 1, text)
    self.assertIn("session:leak#3", entries[0])

  def session_end_from_another_process(self, url):
    # 入列是另一個行程：分析器握著寫鎖時它要排隊、提交後才寫進去；只等 1 秒，讓排隊中的分析器能繼續跑到提交。
    proc = subprocess.Popen(
      [sys.executable, str(SCRIPT), "enqueue", *self.flags(url)],
      stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env,
    )
    proc.stdin.write(json.dumps({"hook_event_name": "SessionEnd", "session_id": "other"}))
    proc.stdin.close()
    with contextlib.suppress(subprocess.TimeoutExpired):
      proc.wait(1)
    return proc

  def assert_session_end_landed(self, queued):
    self.assertEqual(len(queued), 1)
    self.assertEqual(queued[0].wait(30), 0, queued[0].stderr.read())

  def test_session_end_written_between_two_prepared_sources_does_not_crash_the_run(self):
    # 2026-10-09 正式環境：同一輪補位時，SessionEnd 入列在兩個來源之間寫了一筆，下一個來源記憑證名稱時整輪當掉（database is locked）。
    _, url = self.credential_session("leak", "MONGO_PASS=s3cretValue99\n")
    leak = self.projects / "work" / "leak.jsonl"
    os.utime(leak, (time.time() - 60, time.time() - 60))
    plain = self.projects / "work" / "plain.jsonl"
    write_jsonl(plain, user_line("PLAIN_WORK", session_id="plain"))
    # 第一次讀的來源會在記規則版本時提交；只有讀過又追加的來源才走到沒有提交的那條路。
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    for path, session_id, age in ((leak, "leak", 60), (plain, "plain", 0)):
      with path.open("a") as handle:
        handle.write(user_line(f"APPENDED_{session_id}", session_id=session_id))
      os.utime(path, (time.time() - age, time.time() - age))
    spec = importlib.util.spec_from_file_location("analyzer_in_process", SCRIPT)
    analyzer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(analyzer)
    real_read = analyzer.read_source
    queued = []

    def read_then_session_end(path):
      if path.name == "leak.jsonl" and not queued:
        queued.append(self.session_end_from_another_process(url))
      return real_read(path)

    analyzer.read_source = read_then_session_end
    self.assertEqual(analyzer.main(["run", *self.flags(url)]), 0)
    self.assert_session_end_landed(queued)
    status = self.status(url)
    self.assertEqual(self.source_named(status, "plain.jsonl")["status"], "complete")
    self.assertEqual(self.source_named(status, "leak.jsonl")["status"], "complete")

  def test_session_end_written_while_a_reply_without_findings_is_stored_does_not_crash_the_run(self):
    # 2026-10-10 正式環境：回件沒有發現時，寫回件那一步撞上剛好提交的 SessionEnd 入列，整輪當掉（database is locked）。
    write_jsonl(self.projects / "work" / "plain.jsonl", user_line("PLAIN_WORK", session_id="plain"))
    server = serve(lambda body: (analysis([]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    spec = importlib.util.spec_from_file_location("analyzer_in_process", SCRIPT)
    analyzer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(analyzer)
    real_store, real_redact = analyzer.store_findings, analyzer.redact_text
    stored, queued = [], []

    def store_and_remember(*args, **kwargs):
      stored.append(True)
      return real_store(*args, **kwargs)

    # 寫完（空的）發現後、寫回件前，第一次遮罩接續摘要時讓 SessionEnd 入列提交一筆。
    def redact_after_session_end(text):
      if stored and not queued:
        queued.append(self.session_end_from_another_process(url))
      return real_redact(text)

    analyzer.store_findings, analyzer.redact_text = store_and_remember, redact_after_session_end
    self.assertEqual(analyzer.main(["run", *self.flags(url)]), 0)
    self.assert_session_end_landed(queued)
    self.assertEqual(self.source_named(self.status(url), "plain.jsonl")["status"], "complete")

  def test_placeholders_and_agent_written_credentials_are_not_recorded(self):
    friction, url = self.credential_session(
      "clean",
      "API_KEY=$API_KEY\nDB_PASSWORD=<your-password>\nTOKEN=[REDACTED]\n"
      "PASS: test_login_flow_works\ntoken: documented-example-value\n",
      authored="範例：export SERVICE_PASSWORD=hunter2hunter2",
    )
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    self.assertEqual(self.cli(["promote", *self.flags(url)]).returncode, 0)
    text = friction.read_text()
    for name in ("API_KEY", "DB_PASSWORD", "TOKEN", "SERVICE_PASSWORD", "PASS", "token"):
      self.assertNotIn(name, text)

  RULE_FRICTION = (
    "# 摩擦\n\n## 待折\n\n- 2026-01-01 old pending item\n\n"
    "## 休眠\n\n## 已折／已否決\n\n- 2026-01-02 old closed item\n"
  )
  ALPHA_TARGET = "rule:rules/common/alpha.md#Alpha"

  def violation_provider(self, names, verdicts=None):
    # 每個 name 一個 session；規則編號每次請求不同，沿用 tagging_provider 從 system 文字找。
    verdicts = verdicts or {}
    for index, name in enumerate(names, 1):
      write_jsonl(
        self.projects / "work" / f"{name.lower()}.jsonl",
        user_line(f"{name} 違規對話", session_id=name.lower(), timestamp=f"2026-10-0{index}T10:00:00.000Z"),
      )
    return self.tagging_provider(
      [(name, "ALPHA_PARAGRAPH_RULE", verdicts.get(name, "violated"), name) for name in names]
    )

  def run_then_promote(self, url, expect=0):
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    promoted = self.cli(["promote", *self.flags(url)])
    self.assertEqual(promoted.returncode, expect, promoted.stderr)
    return promoted

  def friction_sections(self, text):
    sections = {}
    title = ""
    for line in text.splitlines():
      if line.startswith("## "):
        title = line
        sections[title] = []
      else:
        sections.setdefault(title, []).append(line)
    return sections

  def rule_entry_lines(self, text, target=None):
    target = target or self.ALPHA_TARGET
    pending = self.friction_sections(text)["## 待折"]
    # target 尾端是 @<規則 identity>；這裡只認檔＋標題前綴，identity 由各測試另驗。
    return [line for line in pending if line.startswith("- ") and re.search(rf"target={re.escape(target)}@[0-9a-f]{{16}};", line)]

  def mixed_provider(self):
    # 同一段既有一般 finding（QUOTE_FIND）也有規則違規（QUOTE_VIOL）。
    def reply(body):
      label = label_for(body, "ALPHA_PARAGRAPH_RULE")
      tags = [{"rule": label, "verdict": "violated", "source_line": 1, "quote": "QUOTE_VIOL"}] if label else []
      return analysis([finding("QUOTE_FIND", observation="plain-finding")], rule_tags=tags), 200

    server = serve(reply)
    return server, f"http://127.0.0.1:{server.server_address[1]}"

  def test_rule_three_violations_make_one_entry_with_three_sublines(self):
    friction = self.friction / "workflow-general.md"
    friction.write_text(self.RULE_FRICTION)
    server, url = self.violation_provider(
      ["VIOL_A", "VIOL_B", "VIOL_C", "VIOL_D"], verdicts={"VIOL_D": "applied"}
    )
    self.addCleanup(stop, server)
    promoted = json.loads(self.run_then_promote(url).stdout)
    self.assertEqual((promoted["rule_entries"], promoted["rule_sublines"]), (1, 3), promoted)
    text = friction.read_text()
    pending = self.friction_sections(text)["## 待折"]
    entries = self.rule_entry_lines(text)
    self.assertEqual(len(entries), 1, text)
    entry = entries[0]
    for expected in ("signal_type=agent-observation", "flags=speculation", 'feedback_quote="VIOL_A"', "source_ref=rule:rules/common/alpha.md#Alpha@"):
      self.assertIn(expected, entry)
    self.assertIn("ALPHA_PARAGRAPH_RULE", entry)
    at = pending.index(entry)
    sublines = pending[at + 1 : at + 4]
    self.assertEqual(len(sublines), 3, pending)
    for name, line in zip(("viol_a", "viol_b", "viol_c"), sublines, strict=True):
      self.assertTrue(line.startswith("  - source_ref=session:" + name + "#1:"), line)
      self.assertIn('quote="VIOL_' + name[-1].upper() + '"', line)
      self.assertIn("conversation_time=2026-10-0", line)
      self.assertRegex(line, r"rules_commit=[0-9a-f]{40}")
    self.assertNotIn("viol_d", text, "applied 標記不進摩擦檔")

  def test_rule_entry_still_pending_only_gets_new_sublines(self):
    friction = self.friction / "workflow-general.md"
    friction.write_text(self.RULE_FRICTION)
    server, url = self.violation_provider(["VIOL_A", "VIOL_B", "VIOL_C"])
    self.addCleanup(stop, server)
    (self.projects / "work" / "viol_c.jsonl").rename(self.root / "viol_c.hold")
    self.run_then_promote(url)
    first = friction.read_text()
    entry = self.rule_entry_lines(first)[0]
    self.assertEqual(len([line for line in first.splitlines() if line.startswith("  - source_ref=")]), 2)
    (self.root / "viol_c.hold").rename(self.projects / "work" / "viol_c.jsonl")
    promoted = json.loads(self.run_then_promote(url).stdout)
    self.assertEqual((promoted["rule_entries"], promoted["rule_sublines"]), (0, 1), promoted)
    second = friction.read_text()
    self.assertEqual(self.rule_entry_lines(second), [entry], "首行一字不變、不另開條目")
    self.assertEqual(len([line for line in second.splitlines() if line.startswith("  - source_ref=")]), 3)
    lines = second.splitlines()
    at = lines.index(entry)
    self.assertEqual([line.split("#1:")[0].split("session:")[1] for line in lines[at + 1 : at + 4]], ["viol_a", "viol_b", "viol_c"])
    old_lines = first.splitlines()
    cursor = 0
    for line in lines:
      if cursor < len(old_lines) and line == old_lines[cursor]:
        cursor += 1
    self.assertEqual(cursor, len(old_lines), "舊行都還在且順序不變")

  def test_rule_entry_moved_out_of_pending_opens_new_entry_with_last_disposal(self):
    friction = self.friction / "workflow-general.md"
    friction.write_text(self.RULE_FRICTION)
    server, url = self.violation_provider(["VIOL_A"])
    self.addCleanup(stop, server)
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    # 已折段的舊行要帶同一條規則的完整 target（含 identity），才算同一條規則再犯。
    rule_id = self.status(url)["rules"]["tags"][0]["rule"]
    target = f"{self.ALPHA_TARGET}@{rule_id}"
    moved = (
      "- 2026-09-30 [proposal_source=user@s1; user_decision=rejected@2026-10-01T00:00:00Z; implementation=N-A] "
      f"[source_ref={target}; signal_type=agent-observation; target={target}; "
      'feedback_quote="x"; why="y"; flags=speculation] 常駐規則違規（session-audit 自動彙整，次數見下方子行）'
    )
    friction.write_text(self.RULE_FRICTION + moved + "\n")
    promoted = json.loads(self.cli(["promote", *self.flags(url)]).stdout)
    self.assertEqual((promoted["rule_entries"], promoted["rule_sublines"]), (1, 1), promoted)
    text = friction.read_text()
    entries = self.rule_entry_lines(text)
    self.assertEqual(len(entries), 1, text)
    # 首行 2026-09-30 是捕捉日；拍板日在 user_decision。
    self.assertTrue(entries[0].endswith("（上次處置：已折／已否決 2026-10-01）"), entries[0])
    self.assertIn(moved, text.splitlines(), "已折段的舊行不動")

  def test_single_rule_violation_still_creates_entry(self):
    friction = self.friction / "workflow-general.md"
    friction.write_text(self.RULE_FRICTION)
    server, url = self.violation_provider(["VIOL_A"])
    self.addCleanup(stop, server)
    promoted = json.loads(self.run_then_promote(url).stdout)
    self.assertEqual((promoted["appended"], promoted["rule_entries"], promoted["rule_sublines"]), (0, 1, 1), promoted)
    text = friction.read_text()
    self.assertEqual(len(self.rule_entry_lines(text)), 1)
    self.assertNotIn("上次處置", text)

  def test_rules_sharing_a_heading_get_separate_entries(self):
    # 同一標題下常有十幾條規則；合成一條就看不出違反哪條，why 也只會是第一條的原文。
    friction = self.friction / "workflow-general.md"
    friction.write_text(self.RULE_FRICTION)
    for index, name in enumerate(("VIOL_FB", "VIOL_IN"), 1):
      write_jsonl(
        self.projects / "work" / f"{name.lower()}.jsonl",
        user_line(f"{name} 違規對話", session_id=name.lower(), timestamp=f"2026-10-0{index}T10:00:00.000Z"),
      )
    server, url = self.tagging_provider(
      [("VIOL_FB", "BASE_RULE_FALLBACK", "violated", "VIOL_FB"), ("VIOL_IN", "BASE_RULE_INDENT", "violated", "VIOL_IN")]
    )
    promoted = json.loads(self.run_then_promote(url).stdout)
    self.assertEqual((promoted["rule_entries"], promoted["rule_sublines"]), (2, 2), promoted)
    pending = self.friction_sections(friction.read_text())["## 待折"]
    entries = [line for line in pending if line.startswith("- ") and "常駐規則違規" in line]
    self.assertEqual(len(entries), 2, pending)
    fallback = next(line for line in entries if 'feedback_quote="VIOL_FB"' in line)
    indent = next(line for line in entries if 'feedback_quote="VIOL_IN"' in line)
    self.assertIn("BASE_RULE_FALLBACK", fallback)
    self.assertNotIn("BASE_RULE_INDENT", fallback)
    self.assertIn("BASE_RULE_INDENT", indent)
    self.assertNotEqual(
      re.search(r"target=([^;]+);", fallback).group(1), re.search(r"target=([^;]+);", indent).group(1)
    )

  def test_rule_subline_source_ref_never_repeats(self):
    friction = self.friction / "workflow-general.md"
    friction.write_text(self.RULE_FRICTION)
    server, url = self.violation_provider(["VIOL_A", "VIOL_B"])
    self.addCleanup(stop, server)
    self.run_then_promote(url)
    once = friction.read_text()
    again = json.loads(self.cli(["promote", *self.flags(url)]).stdout)
    self.assertEqual((again["rule_entries"], again["rule_sublines"]), (0, 0), again)
    self.assertEqual(friction.read_text(), once)
    # 同一 source_ref 已出現在檔案任何位置（這裡是休眠段的舊行）也不追加。
    refs = {tag["quote"]: tag["source_ref"] for tag in self.status(url)["rules"]["tags"]}
    seeded = self.RULE_FRICTION.replace("## 休眠\n", f"## 休眠\n\n- 2026-09-01 [source_ref={refs['VIOL_A']}; target=unknown] 舊\n")
    friction.write_text(seeded)
    self.cli(["promote", *self.flags(url)])
    text = friction.read_text()
    self.assertEqual(text.count(refs["VIOL_A"]), 1)
    self.assertEqual(text.count(refs["VIOL_B"]), 1)

  def test_rule_promote_refused_when_locked_and_leaves_nothing(self):
    friction = self.friction / "workflow-general.md"
    server, url = self.violation_provider(["VIOL_A", "VIOL_B"])
    self.addCleanup(stop, server)
    friction.write_text(self.RULE_FRICTION)
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    locked = self.RULE_FRICTION.replace(
      "## 待折\n",
      "## 待折\n<!-- friction-review-lock:v1 session=other "
      "claimed_at=2026-10-05T00:00:00Z expires_at=2099-10-06T00:00:00Z -->\n",
    )
    friction.write_text(locked)
    refused = self.cli(["promote", *self.flags(url)])
    self.assertNotEqual(refused.returncode, 0)
    self.assertEqual(friction.read_text(), locked)
    friction.write_text(self.RULE_FRICTION)
    holder = os.open(self.friction / ".workflow-general.md.friction-review.lock", os.O_CREAT | os.O_RDWR, 0o600)
    self.addCleanup(os.close, holder)
    fcntl.flock(holder, fcntl.LOCK_EX)
    busy = self.cli(["promote", *self.flags(url)])
    fcntl.flock(holder, fcntl.LOCK_UN)
    self.assertEqual(busy.returncode, 3, busy.stderr)
    self.assertEqual(friction.read_text(), self.RULE_FRICTION, "被鎖時整次拒寫，不留半套")

  def test_entry_quoting_the_lock_marker_does_not_block_promote(self):
    # 2026-10-07 正式環境：一條發現引用了 session 原文裡的鎖標記，之後每輪 promote 都判成 lock-malformed。
    friction = self.friction / "workflow-general.md"
    server, url = self.violation_provider(["VIOL_A"])
    self.addCleanup(stop, server)
    quoting = self.RULE_FRICTION.replace(
      "## 待折\n",
      "## 待折\n- 2026-10-06 [source_ref=session:x] 第 4 行留著 `friction-review-lock:v1 session=7c97a30b…`（已到期）\n",
    )
    friction.write_text(quoting)
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    promoted = self.cli(["promote", *self.flags(url)])
    self.assertEqual(promoted.returncode, 0, promoted.stderr)
    self.assertIn("VIOL_A", friction.read_text())

  def test_rule_sublines_do_not_count_as_pending_items(self):
    friction = self.friction / "workflow-general.md"
    friction.write_text(self.RULE_FRICTION)
    server, url = self.violation_provider(["VIOL_A", "VIOL_B", "VIOL_C"])
    self.addCleanup(stop, server)
    self.run_then_promote(url)
    pending = self.friction_sections(friction.read_text())["## 待折"]
    # 摩擦待折掃描（trial-review.sh）的口徑：待折段內以 "- " 開頭的行才算一項。
    self.assertEqual(len([line for line in pending if line.startswith("- ")]), 2, pending)
    self.assertEqual(len([line for line in pending if line.startswith("  - ")]), 3, pending)

  def test_candidate_only_promote_output_has_no_rule_keys(self):
    friction = self.friction / "workflow-general.md"
    friction.write_text(self.RULE_FRICTION)
    write_jsonl(self.projects / "work" / "only.jsonl", user_line("QUOTE_ONLY", session_id="only"))
    server = serve(lambda body: (analysis([finding("QUOTE_ONLY")]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    promoted = self.run_then_promote(url)
    self.assertEqual(promoted.stdout.strip(), json.dumps({"command": "promote", "appended": 1}))

  def test_rule_entries_do_not_change_session_candidate_rows(self):
    friction = self.friction / "workflow-general.md"
    friction.write_text(self.RULE_FRICTION)
    write_jsonl(self.projects / "work" / "mixed.jsonl", user_line("QUOTE_FIND QUOTE_VIOL", session_id="mixed"))
    server, url = self.mixed_provider()
    self.addCleanup(stop, server)
    promoted = self.run_then_promote(url)
    self.assertEqual(json.loads(promoted.stdout)["appended"], 1)
    text = friction.read_text()
    candidate = [line for line in text.splitlines() if "plain-finding" in line]
    self.assertEqual(len(candidate), 1)
    self.assertRegex(
      candidate[0],
      r'^- \d{4}-\d{2}-\d{2} \[source_ref=session:mixed#1:[0-9a-f]{16}; signal_type=agent-observation; '
      r'target=unknown; feedback_quote="QUOTE_FIND"; why="unknown"; flags=speculation\] plain-finding 核對原文這一句$',
    )
    self.assertEqual(len(self.rule_entry_lines(text)), 1)
    self.assertEqual(promoted.stdout.strip(), json.dumps({"command": "promote", "appended": 1, "rule_entries": 1, "rule_sublines": 1}))

  def test_daily_writes_out_without_creating_state(self):
    out_dir = self.root / "daily-out"
    env = self.env.copy()
    env["SESSION_AUDIT_STATE"] = str(self.root / "missing-state")
    env["SESSION_AUDIT_OUT_DIR"] = str(out_dir)
    env["LOCAL_ANALYSIS_DATE"] = "2026-10-05"
    script = Path(__file__).with_name("session-audit-daily.sh")
    direct = subprocess.run(["bash", str(script)], text=True, capture_output=True, env=env, check=False)
    self.assertEqual(direct.returncode, 0, direct.stderr)
    out_file = out_dir / "2026-10-05-session-audit.md"
    self.assertTrue(out_file.is_file())
    self.assertGreater(out_file.stat().st_size, 0)
    self.assertIn("只呈概況，不另建摩擦H/M/L", out_file.read_text())
    self.assertFalse((self.root / "missing-state").exists())
    runner = Path(__file__).with_name("run-shell-channel.sh")
    ran = subprocess.run(
      ["bash", str(runner), str(script), str(out_file), "2026-10-05", "true"],
      text=True,
      capture_output=True,
      env=env,
      check=False,
    )
    self.assertEqual(ran.returncode, 0, ran.stderr)
    self.assertTrue(Path(str(out_file) + ".complete").is_file())

  def test_deleted_source_does_not_abort_the_rest(self):
    write_jsonl(self.projects / "work" / "gone.jsonl", user_line("GONE_MARKER"))
    write_jsonl(self.projects / "work" / "keep.jsonl", user_line("KEEP_MARKER"))
    server = serve(lambda body: (analysis([finding("KEEP_MARKER")]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    (self.projects / "work" / "gone.jsonl").unlink()
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    report = self.status(url)
    gone = self.source_named(report, "gone.jsonl")
    self.assertEqual(gone["status"], "missing")
    self.assertFalse(gone["latest_complete"])
    self.assertEqual(self.source_named(report, "keep.jsonl")["status"], "complete")
    self.assertIn("KEEP_MARKER", b"".join(server.bodies).decode())

  # ---- Ticket 05：規則標記＋規則版本＋最小狀態 ----

  def tagging_provider(self, plan):
    # plan: [(session_marker, rule_marker, verdict, quote)]；規則編號每次請求不同，所以從 system 文字找。
    def reply(body):
      tags = []
      for session_marker, rule_marker, verdict, quote in plan:
        if session_marker not in user_text(body):
          continue
        label = label_for(body, rule_marker)
        if label:
          tags.append({"rule": label, "verdict": verdict, "source_line": 1, "quote": quote})
      return analysis([], rule_tags=tags), 200

    server = serve(reply)
    self.addCleanup(stop, server)
    return server, f"http://127.0.0.1:{server.server_address[1]}"

  def two_version_repo(self):
    revised = dict(BASE_RULES)
    revised["CLAUDE.md"] = BASE_RULES["CLAUDE.md"].replace(
      "BASE_RULE_INDENT 使用 2 空格縮排", "NEW_RULE_INDENT 使用 4 空格縮排"
    )
    new_sha = commit_rules(self.rules_repo, revised, "2026-10-03T00:00:00+00:00")
    return self.base_sha, new_sha

  def tags_by_quote(self, status):
    return {tag["quote"]: tag for tag in status["rules"]["tags"]}

  def test_rule_version_follows_conversation_time(self):
    old_sha, new_sha = self.two_version_repo()
    write_jsonl(self.projects / "work" / "old.jsonl", user_line("SESSION_OLD 舊對話", session_id="old", timestamp="2026-09-20T10:00:00.000Z"))
    write_jsonl(self.projects / "work" / "new.jsonl", user_line("SESSION_NEW 新對話", session_id="new", timestamp="2026-10-04T10:00:00.000Z"))
    server, url = self.tagging_provider([
      ("SESSION_OLD", "BASE_RULE_INDENT", "applied", "SESSION_OLD"),
      ("SESSION_NEW", "NEW_RULE_INDENT", "violated", "SESSION_NEW"),
    ])
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    old_bodies = [system_text(body) for body in server.bodies if "SESSION_OLD" in user_text(body)]
    new_bodies = [system_text(body) for body in server.bodies if "SESSION_NEW" in user_text(body)]
    self.assertTrue(old_bodies and new_bodies)
    self.assertIn("BASE_RULE_INDENT", old_bodies[0])
    self.assertNotIn("NEW_RULE_INDENT", old_bodies[0])
    self.assertIn("NEW_RULE_INDENT", new_bodies[0])
    self.assertNotIn("BASE_RULE_INDENT", new_bodies[0])
    # applied 只留在 last_seen（最小狀態），violated 另有逐筆標記。
    status = self.status(url)
    seen = {item["commit"]: item for item in status["rules"]["last_seen"]}
    self.assertEqual(seen[old_sha]["verdict"], "applied")
    self.assertEqual(seen[new_sha]["verdict"], "violated")
    self.assertNotEqual(seen[old_sha]["rule"], seen[new_sha]["rule"])
    tags = self.tags_by_quote(status)
    self.assertEqual(list(tags), ["SESSION_NEW"])
    self.assertEqual(tags["SESSION_NEW"]["commit"], new_sha)

  def test_rule_scope_is_claude_md_plus_rules_common_files(self):
    files = dict(BASE_RULES)
    files["rules/common/beta.md"] = (
      "# Beta\n\n## 細則\n\n"
      "- BETA_COMMON_RULE 第一行\n  縮排續行 BETA_CONTINUATION\n"
      "- BETA_SECOND 第二條\n\n"
      "1. NUMBERED_RULE 編號條目\n"
    )
    files["rules/common/notes.txt"] = "- TXT_NOT_RULE\n"
    files["rules/other/gamma.md"] = "- OTHER_DIR_RULE\n"
    files["rules/common/sub/delta.md"] = "- NESTED_RULE\n"
    commit_rules(self.rules_repo, files, "2026-10-03T00:00:00+00:00")
    write_jsonl(self.projects / "work" / "s1.jsonl", user_line("SESSION_SCOPE 內容", timestamp="2026-10-04T10:00:00.000Z"))
    server, url = self.tagging_provider([
      ("SESSION_SCOPE", "BASE_RULE_FALLBACK", "applied", "SESSION_SCOPE"),
    ])
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    system = system_text(server.bodies[0])
    for present in ("BASE_RULE_FALLBACK", "ALPHA_PARAGRAPH_RULE", "BETA_COMMON_RULE", "BETA_CONTINUATION", "BETA_SECOND", "NUMBERED_RULE"):
      self.assertIn(present, system)
    for absent in ("TXT_NOT_RULE", "OTHER_DIR_RULE", "NESTED_RULE"):
      self.assertNotIn(absent, system)
    labels = {label_for(server.bodies[0], name) for name in ("BETA_COMMON_RULE", "BETA_SECOND", "NUMBERED_RULE", "ALPHA_PARAGRAPH_RULE")}
    self.assertNotIn(None, labels)
    self.assertEqual(len(labels), 4, "每個清單項與無清單段落各自一條規則")
    self.assertRegex(system, r"BETA_COMMON_RULE 第一行\n  縮排續行 BETA_CONTINUATION")
    tag = self.status(url)["rules"]["last_seen"][0]
    self.assertEqual(tag["path"], "CLAUDE.md")
    self.assertEqual(tag["heading"], "全域設定 > 程式碼風格")

  def test_rule_version_unavailable_is_unanalyzed_and_never_uses_current(self):
    # 一份沒有 timestamp；一份早於規則 repo 的第一個 commit（2026-09-01）。
    write_jsonl(self.projects / "work" / "nostamp.jsonl", no_timestamp_line("NOSTAMP_QUOTE 沒有時間", session_id="nostamp"))
    write_jsonl(self.projects / "work" / "early.jsonl", user_line("EARLY_QUOTE 很早的對話", session_id="early", timestamp="2026-08-01T10:00:00.000Z"))

    def reply(body):
      quote = "NOSTAMP_QUOTE" if "NOSTAMP_QUOTE" in user_text(body) else "EARLY_QUOTE"
      # 模型照樣回標記；沒送規則的請求，這些標記都不能收。
      return analysis([finding(quote, observation=f"obs-{quote}")], rule_tags=[{"rule": "R1", "verdict": "violated", "source_line": 1, "quote": quote}]), 200

    server = serve(reply)
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    self.assertEqual(len(server.bodies), 2)
    for body in server.bodies:
      self.assertNotIn("BASE_RULE_FALLBACK", system_text(body))
      self.assertNotIn("ALPHA_PARAGRAPH_RULE", system_text(body))
      self.assertEqual(json.loads(body)["max_tokens"], 32768)
    report = self.status(url)
    for name in ("nostamp.jsonl", "early.jsonl"):
      row = self.source_named(report, name)
      self.assertIn("rules-version-unavailable", row["limitations"])
      self.assertEqual(row["status"], "complete")
    self.assertEqual(report["rules"]["tags"], [])
    self.assertEqual(report["rules"]["weekly_segments"], [])
    self.assertEqual(sorted(item["observation"] for item in report["candidates"]), ["obs-EARLY_QUOTE", "obs-NOSTAMP_QUOTE"])
    sessions = {item["name"]: item for item in report["rules"]["sessions"]}
    self.assertTrue(sessions["nostamp.jsonl"]["unavailable"])
    self.assertTrue(sessions["early.jsonl"]["unavailable"])
    self.assertIsNone(sessions["early.jsonl"]["commit"])

  def test_rule_version_unavailable_when_git_fails(self):
    write_jsonl(self.projects / "work" / "s1.jsonl", user_line("GITFAIL_QUOTE", timestamp="2026-10-04T10:00:00.000Z"))
    not_git = self.root / "not-git"
    not_git.mkdir()
    server = serve(lambda body: (analysis([finding("GITFAIL_QUOTE", observation="still-analyzed")]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    flags = self.flags(url)
    flags[flags.index("--rules-repo") + 1] = str(not_git)
    self.assertEqual(self.cli(["run", *flags]).returncode, 0)
    self.assertNotIn("BASE_RULE", system_text(server.bodies[0]))
    report = self.status(url)
    row = self.source_named(report, "s1.jsonl")
    self.assertIn("rules-version-unavailable", row["limitations"])
    self.assertEqual(row["status"], "complete")
    self.assertEqual([item["observation"] for item in report["candidates"]], ["still-analyzed"])

  def test_invalid_rule_tags_are_dropped_without_touching_findings(self):
    write_jsonl(self.projects / "work" / "s1.jsonl", user_line("VALID_QUOTE 與別的字", timestamp="2026-10-04T10:00:00.000Z"))

    def reply(body):
      label = label_for(body, "BASE_RULE_INDENT")
      tags = [
        {"rule": label, "verdict": "applied", "source_line": 1, "quote": "VALID_QUOTE"},
        {"rule": "R999", "verdict": "violated", "source_line": 1, "quote": "VALID_QUOTE"},
        {"rule": label, "verdict": "maybe", "source_line": 1, "quote": "VALID_QUOTE"},
        {"rule": label, "verdict": "violated", "source_line": 1, "quote": "NOT_IN_TRANSCRIPT"},
        {"rule": label, "verdict": "violated", "source_line": 7, "quote": "VALID_QUOTE"},
        "not-an-object",
      ]
      return analysis([finding("VALID_QUOTE", observation="kept-finding")], rule_tags=tags), 200

    server = serve(reply)
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    report = self.status(url)
    self.assertEqual(report["rules"]["tags"], [], "applied 不留逐筆標記")
    self.assertEqual([item["verdict"] for item in report["rules"]["last_seen"]], ["applied"])
    self.assertEqual([item["observation"] for item in report["candidates"]], ["kept-finding"])
    self.assertEqual(self.source_named(report, "s1.jsonl")["status"], "complete")

  def test_tool_use_description_is_exempt_from_human_zh_rule_while_final_reply_still_flags(self):
    commit_rules(
      self.rules_repo,
      {"CLAUDE.md": "# 全域設定\n\n## 語言偏好\n\n- 回應請使用繁體中文，背景任務通知喚醒後的進度回報與等待說明也一樣\n"},
      "2026-09-02T00:00:00+00:00",
    )
    rows = (
      user_line("請檢查設定", timestamp="2026-10-04T10:00:00.000Z")
      + json.dumps({
        "type": "assistant",
        "sessionId": "s1",
        "timestamp": "2026-10-04T10:00:01.000Z",
        "message": {
          "role": "assistant",
          "content": [
            {"type": "tool_use", "id": "tu_1", "name": "Bash", "input": {"command": "ls", "description": "Check whether the turn-start event exposes the model"}},
          ],
        },
      }, ensure_ascii=False) + "\n"
      + json.dumps({
        "type": "assistant",
        "sessionId": "s1",
        "timestamp": "2026-10-04T10:00:02.000Z",
        "message": {
          "role": "assistant",
          "content": [{"type": "text", "text": "All tasks completed successfully without issues."}],
        },
      }, ensure_ascii=False) + "\n"
    )
    write_jsonl(self.projects / "work" / "s1.jsonl", rows)

    def reply(body):
      zh_label = label_for(body, "回應請使用繁體中文")
      tags = [
        {"rule": zh_label, "verdict": "violated", "source_line": 2, "quote": "Check whether the turn-start event exposes the model"},
        {"rule": zh_label, "verdict": "violated", "source_line": 3, "quote": "All tasks completed successfully"},
      ]
      return analysis([], rule_tags=tags), 200

    server = serve(reply)
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    report = self.status(url)
    self.assertEqual(report["rules"]["weekly_segments"], [{"week": "2026-W40", "segments": 1}])
    quotes = [item["quote"] for item in report["rules"]["tags"]]
    self.assertEqual(quotes, ["All tasks completed successfully"])

  def test_failed_segments_do_not_count_toward_weekly_coverage(self):
    stamp = {"now": "2026-10-05T10:00:00.000Z", "old": "2026-09-20T10:00:00.000Z"}
    for name, marker in (("ok-now", "OK_NOW"), ("ok-old", "OK_OLD"), ("http", "HTTP_FAIL"), ("badjson", "BAD_JSON"), ("trunc", "TRUNCATED")):
      write_jsonl(
        self.projects / "work" / f"{name}.jsonl",
        user_line(f"{marker} 內容", session_id=name, timestamp=stamp["old"] if name == "ok-old" else stamp["now"]),
      )

    def reply(body):
      text = user_text(body)
      if "HTTP_FAIL" in text:
        return "{}", 500
      if "BAD_JSON" in text:
        return openai("這不是 JSON"), 200
      if "TRUNCATED" in text:
        return openai("{\"continuity\":", finish="length"), 200
      return analysis([], rule_tags=[]), 200

    server = serve(reply)
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    report = self.status(url)
    self.assertEqual(
      report["rules"]["weekly_segments"],
      [{"week": "2026-W38", "segments": 1}, {"week": "2026-W41", "segments": 1}],
    )
    self.assertEqual(self.source_named(report, "http.jsonl")["status"], "failed")
    self.assertEqual(self.source_named(report, "badjson.jsonl")["status"], "partial")
    self.assertEqual(self.source_named(report, "trunc.jsonl")["status"], "failed")

  def test_rules_request_appends_to_unchanged_prompt_with_output_reserve(self):
    spec = importlib.util.spec_from_file_location("session_audit_module", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    write_jsonl(self.projects / "work" / "s1.jsonl", user_line("PROMPT_QUOTE", timestamp="2026-10-04T10:00:00.000Z"))
    server = serve(lambda body: (analysis([finding("PROMPT_QUOTE", observation="plain-finding")], rule_tags=[]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    payload = json.loads(server.bodies[0])
    system = payload["messages"][0]["content"]
    self.assertTrue(system.startswith(module.SYSTEM_PROMPT))
    self.assertGreater(len(system), len(module.SYSTEM_PROMPT))
    self.assertIn("只做 agent-observation", system)
    self.assertIn("[R1]", system)
    self.assertEqual(payload["max_tokens"], 32768)
    self.assertEqual([item["observation"] for item in self.status(url)["candidates"]], ["plain-finding"])

  def test_status_and_report_expose_rule_state(self):
    old_sha, new_sha = self.two_version_repo()
    write_jsonl(self.projects / "work" / "old.jsonl", user_line("SESSION_OLD 舊對話", session_id="old", timestamp="2026-09-20T10:00:00.000Z"))
    write_jsonl(self.projects / "work" / "new.jsonl", user_line("SESSION_NEW 新對話", session_id="new", timestamp="2026-10-04T10:00:00.000Z"))
    server, url = self.tagging_provider([
      ("SESSION_OLD", "ALPHA_PARAGRAPH_RULE", "applied", "SESSION_OLD"),
      ("SESSION_NEW", "ALPHA_PARAGRAPH_RULE", "violated", "SESSION_NEW"),
    ])
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    report = self.status(url)
    rules = report["rules"]
    self.assertEqual(len(rules["last_seen"]), 1, "兩次遇到的是同一條未改寫規則")
    seen = rules["last_seen"][0]
    self.assertEqual(seen["last_seen"], "2026-10-04T10:00:00Z")
    self.assertEqual(seen["commit"], new_sha)
    self.assertEqual(seen["path"], "rules/common/alpha.md")
    self.assertEqual(rules["weekly_segments"], [{"week": "2026-W38", "segments": 1}, {"week": "2026-W40", "segments": 1}])
    commits = {item["name"]: item["commit"] for item in rules["sessions"]}
    self.assertEqual(commits, {"old.jsonl": old_sha, "new.jsonl": new_sha})
    before = len(server.bodies)
    text = self.cli(["report", *self.flags(url)]).stdout
    self.assertEqual(len(server.bodies), before)
    for expected in ("2026-W38", "2026-W40", old_sha, new_sha):
      self.assertIn(expected, text)


  # ---- Ticket 07：零使用候選清單 ----

  ZERO_USE_HEADING = "## 🪦 零使用規則候選"
  WEEK_STAMPS = {
    "W37": "2026-09-08T10:00:00.000Z",
    "W38": "2026-09-15T10:00:00.000Z",
    "W39": "2026-09-22T10:00:00.000Z",
    "W40": "2026-09-29T10:00:00.000Z",
    "W41": "2026-10-06T10:00:00.000Z",
  }

  def commit_zero_rules(self, files, date="2026-09-02T00:00:00+00:00"):
    return commit_rules(self.rules_repo, files, date)

  def zero_week_session(self, week, marker=None, stamp=None):
    marker = marker or f"ZW_{week}"
    write_jsonl(
      self.projects / "work" / f"{marker}.jsonl",
      user_line(f"{marker} 內容", session_id=marker, timestamp=stamp or self.WEEK_STAMPS[week]),
    )
    return marker

  def zero_use(self, extra=None, state=None):
    args = ["zero-use", "--state", str(state or self.state), "--rules-repo", str(self.rules_repo),
            "--retro-store", str(self.root / "retro-store"), *(extra or [])]
    proc = self.cli(args)
    self.assertEqual(proc.returncode, 0, proc.stderr)
    return proc.stdout

  def zero_items(self, text):
    return [line for line in text.splitlines() if line.startswith("- ")]

  def item_for(self, text, marker):
    found = [line for line in self.zero_items(text) if marker in line]
    self.assertEqual(len(found), 1, f"{marker} 應剛好出現在一個候選項目：\n{text}")
    return found[0]

  ZERO_RULES = {
    "CLAUDE.md": (
      "# 全域設定\n\n## 零使用測試\n\n"
      "- ZU_NEVER 從未被模型回報的規則\n"
      "- ZU_OLD 很久以前遇到過的規則\n"
      "- ZU_VIOLATED 中間被違反過的規則\n"
      "- ZU_RECENT 最新一週遇到的規則\n"
    ),
    "rules/common/alpha.md": None,
  }

  def test_zero_use_lists_rules_quiet_for_four_covered_weeks(self):
    sha = self.commit_zero_rules(self.ZERO_RULES)
    plan = [
      (self.zero_week_session("W37"), "ZU_OLD", "applied", "ZW_W37"),
      (self.zero_week_session("W38"), "NO_SUCH_RULE_MARKER", "applied", "ZW_W38"),
      (self.zero_week_session("W39"), "ZU_VIOLATED", "violated", "ZW_W39"),
      (self.zero_week_session("W40"), "NO_SUCH_RULE_MARKER", "applied", "ZW_W40"),
      (self.zero_week_session("W41"), "ZU_RECENT", "applied", "ZW_W41"),
    ]
    server, url = self.tagging_provider(plan)
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    before = len(server.bodies)
    text = self.zero_use()
    self.assertEqual(len(server.bodies), before, "zero-use 唯讀，不呼叫模型")
    lines = text.splitlines()
    self.assertEqual(lines[0], f"{self.ZERO_USE_HEADING}（2）")
    self.assertEqual(
      lines[1],
      "連續 4 個有覆蓋的週沒遇到場合；觀察範圍內未見場合的候選，不是已證明的死碼",
    )
    self.assertEqual(len(self.zero_items(text)), 2, text)
    never = self.item_for(text, "ZU_NEVER")
    old = self.item_for(text, "ZU_OLD")
    for absent in ("ZU_VIOLATED", "ZU_RECENT"):
      self.assertNotIn(absent, text)
    # 從未被回報過的規則也依名冊列入；觀察期間是連續計數走過的週。
    self.assertIn("2026-W37～2026-W41", never)
    self.assertIn("開始觀察後未見", never)
    self.assertIn("2026-W38～2026-W41", old)
    self.assertIn("2026-09-08T10:00:00Z", old)
    self.assertNotIn("開始觀察後未見", old)
    for item in (never, old):
      self.assertIn(sha[:12], item)
      self.assertIn("CLAUDE.md > 全域設定 > 零使用測試", item)
      self.assertRegex(item, r"`[0-9a-f]{16}`")
      for banned in ("死碼", "沒用"):
        self.assertNotIn(banned, item)
    tag = next(t for t in self.status(url)["rules"]["last_seen"] if t["last_seen"].startswith("2026-09-08"))
    self.assertIn(f"`{tag['rule']}`", old)

  def retro_zero_use(self, reviews, observations=(), anchors=(), incomplete=()):
    """只用 Retro 判讀跑 zero-use；累積庫的回件用固定 payload 代替，其餘（規則 repo、git）都是真的。"""
    spec = importlib.util.spec_from_file_location("session_audit_retro_zero", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    payload = json.dumps({"anchors": list(anchors), "observations": [[row] for row in observations],
                          "incomplete_batches": list(incomplete), "rule_reviews": reviews})
    real = module.subprocess.run

    def run(command, *args, **kwargs):
      if any(str(part).endswith("retro-store.py") for part in command):
        return subprocess.CompletedProcess(command, 0, payload, "")
      return real(command, *args, **kwargs)

    out = io.StringIO()
    argv = ["session-audit.py", "zero-use", "--state", str(self.root / "no-state"), "--rules-repo", str(self.rules_repo)]
    with mock.patch.object(module.subprocess, "run", run), mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(out):
      self.assertIn(module.main(), (0, None))
    return out.getvalue()

  def retro_reviews(self, sha, weeks=("W38", "W39", "W40", "W41"), used=("ZU_RECENT",)):
    spec = importlib.util.spec_from_file_location("session_audit_labels", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    labels = module.load_rules(str(self.rules_repo), sha)["labels"]
    tags = [label for label, rule in labels.items() if any(marker in rule["text"] for marker in used)]
    self.assertEqual(len(tags), len(used))
    return [{"status": "checked", "commit": sha, "conversation_time": self.WEEK_STAMPS[week], "session": f"s-{week}-{n}",
             "unit": f"u-{week}-{n}", "opportunities": tags} for week in weeks for n in (1, 2)]

  def test_zero_use_retro_unknown_review_drops_only_itself(self):
    sha = self.commit_zero_rules(self.ZERO_RULES)
    reviews = self.retro_reviews(sha)
    unknown = [{**reviews[0], "status": "unknown", "session": "bad", "unit": "bad"},
               {**reviews[2], "opportunities": ["R999"], "session": "bad2", "unit": "bad2"}]
    text = self.retro_zero_use([*reviews, *unknown])
    never = self.item_for(text, "ZU_NEVER")
    self.assertNotIn("ZU_RECENT", text)
    self.assertIn("2026-W38～2026-W41（4 週）", never)
    self.assertIn("查了 8 場", never)
    self.assertIn("判讀不明已扣除：2026-W38 1 筆、2026-W39 1 筆", text)

  def test_zero_use_retro_week_with_only_unknown_reviews_still_breaks_the_streak(self):
    sha = self.commit_zero_rules(self.ZERO_RULES)
    reviews = [{**row, "status": "unknown"} if row["conversation_time"] == self.WEEK_STAMPS["W39"] else row
               for row in self.retro_reviews(sha, weeks=("W37", "W38", "W39", "W40", "W41"))]
    self.assertEqual(self.zero_items(self.retro_zero_use(reviews)), [])

  def test_zero_use_retro_unmatched_observation_blocks_only_its_own_rule(self):
    sha = self.commit_zero_rules(self.ZERO_RULES)
    reviews = self.retro_reviews(sha)
    baseline = self.zero_items(self.retro_zero_use(reviews))
    never = next(line for line in (self.rules_repo / "CLAUDE.md").read_text(encoding="utf-8").splitlines() if "ZU_NEVER" in line)

    def case(quote):
      anchor = {"change_id": "c1", "path": str(self.rules_repo / "CLAUDE.md"), "quote": quote, "effective_at": "2026-09-01T00:00:00Z"}
      row = {"change_id": "c1", "observation_id": "o1", "id": "observation:o1", "event_time": self.WEEK_STAMPS["W40"]}
      return self.retro_zero_use(reviews, [row] * 3, [anchor])

    rewritten = case("- 早就改寫掉的舊條文")
    self.assertEqual(self.zero_items(rewritten), baseline)
    self.assertIn("對不到現行規則、已略過的 Retro 觀察：3 筆", rewritten)
    fragment = case(never[never.index("ZU_NEVER"):][:8])
    self.assertEqual(self.zero_items(fragment), [line for line in baseline if "ZU_NEVER" not in line])

  def test_zero_use_retro_unreadable_or_half_ingested_store_lists_nothing(self):
    sha = self.commit_zero_rules(self.ZERO_RULES)
    text = self.retro_zero_use(self.retro_reviews(sha), incomplete=["run-1"])
    self.assertEqual(self.zero_items(text), [])
    self.assertIn("needs_review：incomplete-retro-batch", text)

  def test_zero_use_gap_week_restarts_the_count_without_stitching(self):
    self.commit_zero_rules(self.ZERO_RULES)
    for week in ("W37", "W38", "W40", "W41"):
      self.zero_week_session(week)
    self.zero_week_session("W39", marker="ZW_FAIL_W39")

    def reply(body):
      if "ZW_FAIL_W39" in user_text(body):
        return "{}", 500
      return analysis([], rule_tags=[]), 200

    server = serve(reply)
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    self.assertEqual(
      self.status(url)["rules"]["weekly_segments"],
      [{"week": f"2026-W{n}", "segments": 1} for n in (37, 38, 40, 41)],
    )
    text = self.zero_use()
    self.assertEqual(text.splitlines()[0], f"{self.ZERO_USE_HEADING}（0）")
    self.assertIn("本週沒有候選", text)
    self.assertEqual(self.zero_items(text), [])

  def test_zero_use_rewritten_or_added_rule_restarts_from_zero(self):
    sha_a = self.commit_zero_rules({
      "CLAUDE.md": "# 全域設定\n\n- ZU_STABLE 不變的規則\n- ZU_REWRITE_V1 舊文字\n",
      "rules/common/alpha.md": None,
    })
    sha_b = self.commit_zero_rules({
      "CLAUDE.md": "# 全域設定\n\n- ZU_STABLE 不變的規則\n- ZU_REWRITE_V2 新文字\n- ZU_ADDED 新增的規則\n",
    }, date="2026-09-29T00:00:00+00:00")
    for week in ("W37", "W38", "W39", "W40", "W41"):
      self.zero_week_session(week)
    server = serve(lambda body: (analysis([], rule_tags=[]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    text = self.zero_use()
    self.assertEqual(text.splitlines()[0], f"{self.ZERO_USE_HEADING}（1）")
    stable = self.item_for(text, "ZU_STABLE")
    for absent in ("ZU_REWRITE_V1", "ZU_REWRITE_V2", "ZU_ADDED"):
      self.assertNotIn(absent, text)
    # 觀察期間跨過兩個規則版本，判斷用 commit 全列。
    self.assertIn(sha_a[:12], stable)
    self.assertIn(sha_b[:12], stable)
    self.assertIn("2026-W37～2026-W41", stable)

  def test_zero_use_missing_or_empty_state_is_an_empty_list(self):
    text = self.zero_use(state=self.root / "no-such-state")
    self.assertEqual(text.splitlines()[0], f"{self.ZERO_USE_HEADING}（0）")
    self.assertIn("本週沒有候選", text)
    self.assertFalse((self.root / "no-such-state").exists(), "唯讀指令不建 state")
    server = serve(lambda body: (analysis([], rule_tags=[]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    empty = self.zero_use()
    self.assertEqual(empty.splitlines()[0], f"{self.ZERO_USE_HEADING}（0）")
    self.assertIn("本週沒有候選", empty)

  def test_orphan_sublines_of_another_rule_are_not_counted_as_this_rules(self):
    friction = self.friction / "workflow-general.md"
    friction.write_text(self.RULE_FRICTION)
    server, url = self.violation_provider(["VIOL_B1", "VIOL_B2"])
    self.addCleanup(stop, server)
    hold = self.root / "viol_b2.hold"
    (self.projects / "work" / "viol_b2.jsonl").rename(hold)
    self.run_then_promote(url)
    first = friction.read_text().splitlines()
    entry = self.rule_entry_lines("\n".join(first))[0]
    target = re.search(r"; target=(rule:[^;]+);", entry).group(1)
    # 另一條規則的首行被 helper 搬走後，它的縮排子行會留在這個條目後面。
    foreign = "rule:rules/common/alpha.md#Alpha@aaaaaaaaaaaaaaaa"
    orphans = [
      f'  - source_ref=session:orphan{n}#1:{n:016x}; target={foreign}; quote="ORPHAN_{n}"; '
      f"conversation_time=2026-09-01T00:00:00Z; rules_commit={'0' * 40}"
      for n in (1, 2)
    ]
    at = first.index(entry)
    first[at + 2 : at + 2] = orphans
    friction.write_text("\n".join(first) + "\n")
    hold.rename(self.projects / "work" / "viol_b2.jsonl")
    promoted = json.loads(self.run_then_promote(url).stdout)
    self.assertEqual((promoted["rule_entries"], promoted["rule_sublines"]), (0, 1), promoted)
    lines = friction.read_text().splitlines()
    at = lines.index(entry)
    self.assertEqual(lines[at + 3 : at + 5], orphans, "別條規則的孤兒子行一字不變，且仍在新子行之後")
    self.assertIn("session:viol_b2#1:", lines[at + 2], "新子行接在自己的最後一個子行後")
    self.assertRegex(lines[at + 1], r"^  - source_ref=session:viol_b1#1:[0-9a-f]{16}; target=")
    self.assertRegex(
      lines[at + 2],
      r"^  - source_ref=session:viol_b2#1:[0-9a-f]{16}; target=" + re.escape(target) + r"; quote=",
    )

  MIXED_RULES = (
    "# 全域設定\n\n## 混合段落\n\n"
    "PARA_ONE 第一段第一行\nPARA_ONE_TAIL 第一段第二行\n\n"
    "PARA_TWO 第二段\n\n"
    "| TABLE_HEAD | 欄 |\n|---|---|\n| TABLE_ROW | 值 |\n\n"
    "```\nFENCED_CODE_TEXT\n```\n\n"
    "- LIST_ITEM_X 清單項\n"
  )

  def test_paragraphs_and_tables_under_a_heading_with_list_items_are_rules(self):
    self.commit_zero_rules({"CLAUDE.md": self.MIXED_RULES, "rules/common/alpha.md": None})
    for week in ("W38", "W39", "W40", "W41"):
      self.zero_week_session(week)
    server = serve(lambda body: (analysis([], rule_tags=[]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    system = system_text(server.bodies[0])
    labels = {marker: label_for(server.bodies[0], marker) for marker in ("PARA_ONE ", "PARA_TWO", "TABLE_HEAD", "LIST_ITEM_X")}
    self.assertNotIn(None, labels.values(), labels)
    self.assertEqual(len(set(labels.values())), 4, "段落、段落、表格、清單項各自一條")
    self.assertIn("PARA_ONE 第一段第一行\nPARA_ONE_TAIL 第一段第二行", system)
    self.assertRegex(system, r"\[R\d+\] \| TABLE_HEAD \| 欄 \|\n\|---\|---\|\n\| TABLE_ROW \| 值 \|")
    self.assertNotIn("FENCED_CODE_TEXT", system, "fenced code 不當規則")
    text = self.zero_use()
    for marker in ("PARA_ONE ", "PARA_TWO", "TABLE_HEAD", "LIST_ITEM_X"):
      self.item_for(text, marker)
    self.assertNotIn("FENCED_CODE_TEXT", text)

  def test_zero_use_inherits_legacy_merged_last_seen_for_split_subbullets(self):
    nested = (
      "# 全域設定\n\n## 工作紀律\n\n"
      "- 宣稱對位總則（hard rule，附出處）：\n"
      "  - ZU_SUB_A 第一子條\n"
      "  - ZU_SUB_B 第二子條\n"
    )
    commit_id = self.commit_zero_rules({"CLAUDE.md": nested, "rules/common/alpha.md": None})
    for week in ("W38", "W39", "W40", "W41"):
      self.zero_week_session(week)
    server = serve(lambda body: (analysis([], rule_tags=[]), 200))
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    # 拆子項前尚未見過任何紀錄 → 4 週覆蓋後兩個子項都進零使用清單
    before_seed = self.zero_use()
    self.item_for(before_seed, "ZU_SUB_A")
    self.item_for(before_seed, "ZU_SUB_B")
    # 模擬歷史資料庫在 W41 曾以舊版合併 rule_id 記錄過 last_seen → 子項繼承後不誤判為 4 週零使用
    spec = importlib.util.spec_from_file_location("sa_legacy_zu", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    loaded = mod.load_rules(str(self.rules_repo), commit_id)
    legacy_id = next(iter(loaded["legacy_labels"].keys()))
    conn = mod.connect(self.state, write=True)
    try:
      conn.execute(
        "INSERT OR REPLACE INTO rule_last_seen (rule_id, verdict, conversation_time, commit_sha, rule_path, rule_heading) VALUES (?, 'applied', ?, ?, 'CLAUDE.md', '全域設定 > 工作紀律')",
        (legacy_id, "2026-10-06T10:00:00Z", commit_id),
      )
      conn.commit()
    finally:
      conn.close()
    after_seed = self.zero_use()
    self.assertNotIn("ZU_SUB_A", after_seed)
    self.assertNotIn("ZU_SUB_B", after_seed)

  def test_response_without_rule_tags_list_is_not_coverage(self):
    for name, marker in (("miss", "RT_MISSING"), ("bad", "RT_NOTLIST"), ("empty", "RT_EMPTY")):
      write_jsonl(
        self.projects / "work" / f"{name}.jsonl",
        user_line(f"{marker} 內容", session_id=name, timestamp="2026-10-05T10:00:00.000Z"),
      )

    def reply(body):
      text = user_text(body)
      if "RT_MISSING" in text:
        return analysis([finding("RT_MISSING", observation="obs-missing")]), 200
      if "RT_NOTLIST" in text:
        broken = {"continuity": "next", "findings": [finding("RT_NOTLIST", observation="obs-notlist")], "limitations": [], "rule_tags": "none"}
        return openai(json.dumps(broken, ensure_ascii=False)), 200
      return analysis([finding("RT_EMPTY", observation="obs-empty")], rule_tags=[]), 200

    server = serve(reply)
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    report = self.status(url)
    self.assertEqual(report["rules"]["weekly_segments"], [{"week": "2026-W41", "segments": 1}], "只有回了 rule_tags 清單（含空清單）的段算覆蓋")
    self.assertEqual(sorted(item["observation"] for item in report["candidates"]), ["obs-empty", "obs-missing", "obs-notlist"])
    for name in ("miss.jsonl", "bad.jsonl"):
      row = self.source_named(report, name)
      self.assertIn("rule-tags-missing", row["limitations"])
      self.assertEqual(row["status"], "complete")
    self.assertNotIn("rule-tags-missing", self.source_named(report, "empty.jsonl")["limitations"])

  def test_context_error_with_rules_drops_the_rules_block_before_shrinking(self):
    write_jsonl(self.projects / "work" / "s1.jsonl", user_line("CTX_QUOTE 內容", timestamp="2026-10-04T10:00:00.000Z"))

    def reply(body):
      if "<rules>" in system_text(body):
        return "{}", 413
      tags = [{"rule": "R1", "verdict": "violated", "source_line": 1, "quote": "CTX_QUOTE"}]
      return analysis([finding("CTX_QUOTE", observation="kept")], rule_tags=tags), 200

    server = serve(reply)
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    self.assertEqual(len(server.bodies), 2, "帶規則 413 後只重送一次")
    self.assertEqual(user_text(server.bodies[0]), user_text(server.bodies[1]), "先拿掉規則區塊，transcript 不縮")
    self.assertEqual(json.loads(server.bodies[1])["max_tokens"], 32768)
    report = self.status(url)
    row = self.source_named(report, "s1.jsonl")
    self.assertEqual(row["status"], "complete")
    self.assertIn("rules-dropped-context", row["limitations"])
    self.assertEqual([item["observation"] for item in report["candidates"]], ["kept"])
    self.assertEqual(report["rules"]["weekly_segments"], [], "拿掉規則的段不算覆蓋")
    self.assertEqual((report["rules"]["tags"], report["rules"]["last_seen"]), ([], []), "不收這段的 rule_tags")

  def test_transient_git_failure_is_not_persisted_and_new_segments_retry(self):
    # 暫時失敗不寫成永久，但已完成的 session 不整份重送（spec：歷史回填策略不另訂）；之後追加的段才重新取規則。
    path = self.projects / "work" / "s1.jsonl"
    write_jsonl(path, user_line("GIT_RETRY 內容", timestamp="2026-10-04T10:00:00.000Z"))

    def reply(body):
      label = label_for(body, "BASE_RULE_INDENT")
      quote = "GIT_LATER" if "GIT_LATER" in user_text(body) else "GIT_RETRY"
      line = 2 if quote == "GIT_LATER" else 1
      tags = [{"rule": label, "verdict": "applied", "source_line": line, "quote": quote}] if label else []
      return analysis([finding(quote, observation=quote.lower(), source_line=line)], rule_tags=tags), 200

    server = serve(reply)
    self.addCleanup(stop, server)
    url = f"http://127.0.0.1:{server.server_address[1]}"
    broken = self.flags(url)
    broken[broken.index("--rules-repo") + 1] = str(self.root / "no-such-repo")
    self.assertEqual(self.cli(["run", *broken]).returncode, 0)
    first = self.status(url)
    self.assertIn("rules-version-unavailable", self.source_named(first, "s1.jsonl")["limitations"])
    self.assertEqual(first["rules"]["sessions"], [], "git 暫時失敗不寫進 rule_sessions")
    sent = len(server.bodies)
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    self.assertEqual(len(server.bodies), sent, "已完成的 session 不整份重送")
    self.assertEqual(self.status(url)["rules"]["weekly_segments"], [])
    with path.open("a") as handle:
      handle.write(user_line("GIT_LATER 追加", timestamp="2026-10-04T11:00:00.000Z"))
    self.assertEqual(self.cli(["scan", *self.flags(url)]).returncode, 0)
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    later = self.status(url)
    session = later["rules"]["sessions"][0]
    self.assertEqual((session["commit"], session["unavailable"]), (self.base_sha, None))
    self.assertEqual([item["verdict"] for item in later["rules"]["last_seen"]], ["applied"])
    self.assertEqual(later["rules"]["weekly_segments"], [{"week": "2026-W40", "segments": 1}])

  def test_last_disposal_date_is_the_decision_date_not_the_capture_date(self):
    friction = self.friction / "workflow-general.md"
    friction.write_text(self.RULE_FRICTION)
    names = ("VIOL_AL", "VIOL_FB", "VIOL_IN")
    for index, name in enumerate(names, 1):
      write_jsonl(
        self.projects / "work" / f"{name.lower()}.jsonl",
        user_line(f"{name} 違規對話", session_id=name.lower(), timestamp=f"2026-10-0{index}T10:00:00.000Z"),
      )
    server, url = self.tagging_provider([
      ("VIOL_AL", "ALPHA_PARAGRAPH_RULE", "violated", "VIOL_AL"),
      ("VIOL_FB", "BASE_RULE_FALLBACK", "violated", "VIOL_FB"),
      ("VIOL_IN", "BASE_RULE_INDENT", "violated", "VIOL_IN"),
    ])
    self.assertEqual(self.cli(["run", *self.flags(url)]).returncode, 0)
    targets = {tag["quote"]: f"rule:{tag['path']}#{tag['heading']}@{tag['rule']}" for tag in self.status(url)["rules"]["tags"]}

    def old_line(target, head, tail=""):
      return (
        f"- {head}[source_ref={target}; signal_type=agent-observation; target={target}; "
        f'feedback_quote="x"; why="y"; flags=speculation] 常駐規則違規（session-audit 自動彙整，次數見下方子行）{tail}'
      )

    decided = "2026-10-06 [proposal_source=user@s1; user_decision=rejected@2026-11-20T08:00:00Z; implementation=N-A] "
    seeded = self.RULE_FRICTION.replace(
      "## 休眠\n", "## 休眠\n\n" + old_line(targets["VIOL_FB"], "2026-10-01 ", " [dormant since=2026-11-02; wake-when=需使用者主動重提]") + "\n"
    )
    seeded += old_line(targets["VIOL_AL"], decided) + "\n" + old_line(targets["VIOL_IN"], "2026-09-30 ") + "\n"
    friction.write_text(seeded)
    self.assertEqual(self.cli(["promote", *self.flags(url)]).returncode, 0)
    pending = self.friction_sections(friction.read_text())["## 待折"]

    def fresh(quote):
      found = [line for line in pending if line.startswith("- ") and f"target={targets[quote]};" in line]
      self.assertEqual(len(found), 1, pending)
      return found[0]

    self.assertTrue(fresh("VIOL_AL").endswith("（上次處置：已折／已否決 2026-11-20）"), fresh("VIOL_AL"))
    self.assertTrue(fresh("VIOL_FB").endswith("（上次處置：休眠 2026-11-02）"), fresh("VIOL_FB"))
    self.assertTrue(fresh("VIOL_IN").endswith("（上次處置：已折／已否決 2026-09-30（捕捉日））"), fresh("VIOL_IN"))

  def test_redact_text_covers_url_query_keys_vendor_tokens_and_cjk_paren_passwords(self):
    spec = importlib.util.spec_from_file_location("session_audit_mod", str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    fake_url_key = "synth9876543210abcdef1234567890"
    fake_resend = "re_AbCdEf12_34567890abcdefghijkLMNOP"
    fake_paren_pw = "SynthPass998877"
    fake_webhook_tok = "0TJdBG9pPFyG2pZokdWgnrRPylHpBdW9BGY14GbjjJzxDu_zHJjJDQboUntshJorFS99"
    fake_oauth_code = "ac_SynthOAuthCode9876543210abcdef1234567890"
    fake_oauth_state = "st_SynthOAuthState9876543210abcdef"
    fake_vapid_priv = "vapid_SynthPrivateKey9876543210abcdef1234567890"
    fake_mgmt_key = "mgmt_SynthManagementKey9876543210abcdef"
    fake_mfa_pos = "654321"
    fake_mfa_flag = "987654"
    fake_zoom_pwd = "ZoomPwd9876543210abcdef123456"
    fake_ax_render_val = "SynthRenderPaypalSecret998877"
    fake_ax_nvp_pw = "SynthNvpSoapPass112233"
    fake_ax_nvp_sig = "SynthNvpSoapSig445566778899"
    fake_bedrock_key = "ABSKQmVkcm9ja1N5bnRoZXRpY0tleTk5ODg3NzY2NTU0NDMzMjIxMQ=="
    fake_bedrock_env = "SynthBedrockBearerToken9876543210abcdef"
    fake_ax_cjk_key = "SynthAxCjkApiKey887766554433"
    fake_encoded_state = "encState_Synth9876543210abcdef123456"
    fake_tl_key = "tl-9876543210abcdef1234567890abcdef12345678"
    fake_b64_modal = "bW9kYWwgdG9rZW4gc2V0IC0tdG9rZW4taWQgYWstU3ludGhJZDk5IC0tdG9rZW4tc2VjcmV0IGFzLVN5bnRoU2VjcmV0OTk="
    fake_html_state = "htmlAmpState_Synth9876543210abcdef"
    fake_pct_json_state = "%7B%22token%22%3A%22pctJsonStateSynth9876543210%22%7D"
    fake_pct_email = "synth.oauth.user%40gmail.com"
    fake_two_seg_jwt = "eyJhbGciOiJub25lIn0.eyJzdWIiOiJzeW50aC11c2VyLTAxIiwic2Vzc2lvbiI6IlN5bnRoVHdvU2VnSnd0OTkifQ"
    ax_sample = (
      "\t\t249 text Key\n"
      "\t\t250 text field (settable) Key, Value: PAYPAL_SECRET\n"
      "\t251 cell\n"
      "\t\t252 text Value\n"
      "\t\t253 container\n"
      f"\t\t\t254 text entry area (settable) Value, Value: {fake_ax_render_val}\n"
      "\t\t260 text field (settable) Key, Value: SAFE_PUBLIC_URL\n"
      "\t\t\t264 text entry area (settable) Value, Value: https://safe.example.com\n"
      "\t153 text NVP/SOAP Sandbox API credentials\n"
      "\t154 text Username\n"
      "\t155 text SAFE_SANDBOX_API_USER\n"
      "\t157 text Password\n"
      f"\t158 text {fake_ax_nvp_pw}\n"
      "\t160 text Signature\n"
      f"\t161 text {fake_ax_nvp_sig}\n"
      "+ \t197 heading API 金鑰, Value: 2\n"
      "+ \t198 container\n"
      f"+ \t\t199 text {fake_ax_cjk_key}\n"
    )
    sample = (
      f"open http://127.0.0.1:8318/?k={fake_url_key} and "
      f"https://zoom.us/j/99887766?pwd={fake_zoom_pwd} and "
      f"https://discord.com/api/webhooks/1566086967630762033/{fake_webhook_tok} and "
      f"http://localhost:1455/auth/callback?code={fake_oauth_code}&scope=openid&state={fake_oauth_state} and "
      f"https://github.com/login?return_to=%2Flogin%2Foauth%3Fclient_id%3D5cce%26state%3D{fake_encoded_state}%26skip%3Dtrue and "
      f"https://accounts.google.com/o/oauth2/auth?client_id=123&amp;state={fake_html_state}&amp;scope=email and "
      f"https://accounts.google.com/o/oauth2/auth?login_hint={fake_pct_email}&state={fake_pct_json_state}&redirect_uri=http://localhost and "
      f"262 text {fake_tl_key} and B64_MODAL:{fake_b64_modal} and session_jwt={fake_two_seg_jwt} and "
      f"AWS_BEARER_TOKEN_BEDROCK={fake_bedrock_env} and bare {fake_bedrock_key} and "
      f"COLLIE_VAPID_PRIVATE={fake_vapid_priv} and "
      f"CLIPROXY_MANAGEMENT_KEY={fake_mgmt_key} and "
      f'{{"vapid_private":"{fake_vapid_priv}","vapid_public":"SAFE_VAPID_PUB","management_key":"{fake_mgmt_key}"}} and '
      f"'vapid_private':'{fake_vapid_priv}' and 'management_key':'{fake_mgmt_key}' and "
      f"~/.claude/scripts/aws-mfa-refresh.sh {fake_mfa_pos} and /demo/aws-mfa-session.sh {fake_mfa_pos} and --token-code {fake_mfa_flag} and "
      f"send via {fake_resend} with 登入密碼（`{fake_paren_pw}`）\n"
      + ax_sample
      + "while keeping 密碼（含英文大小寫與數字） and is_private=false and ?k=short1 and ?code=200&state=open and ?client_id=abc123def456ghi789jkl012 untouched"
    )
    redacted = mod.redact_text(sample)
    self.assertFalse(fake_url_key in redacted, "url query token was not redacted")
    self.assertFalse(fake_zoom_pwd in redacted, "zoom pwd query param was not redacted")
    self.assertFalse(fake_ax_render_val in redacted, "render ax tree secret value was not redacted")
    self.assertFalse(fake_ax_nvp_pw in redacted, "nvp ax tree password was not redacted")
    self.assertFalse(fake_ax_nvp_sig in redacted, "nvp ax tree signature was not redacted")
    self.assertFalse(fake_bedrock_key in redacted, "bedrock ABSK token was not redacted")
    self.assertFalse(fake_bedrock_env in redacted, "AWS_BEARER_TOKEN_BEDROCK env was not redacted")
    self.assertFalse(fake_ax_cjk_key in redacted, "ax diff cjk API key was not redacted")
    self.assertFalse(fake_encoded_state in redacted, "percent-encoded oauth state was not redacted")
    self.assertFalse(fake_tl_key in redacted, "tl- token lab key was not redacted")
    self.assertFalse(fake_b64_modal in redacted, "base64 modal token command was not redacted")
    self.assertFalse(fake_html_state in redacted, "html-escaped &amp;state= was not redacted")
    self.assertFalse("pctJsonStateSynth9876543210" in redacted, "percent-encoded JSON state= was not redacted")
    self.assertFalse("synth.oauth.user" in redacted, "percent-encoded %40 email was not redacted")
    self.assertFalse("U2VnSnd0OTkifQ" in redacted, "two-segment JWT was not redacted")
    self.assertIn("%26state%3D[REDACTED]%26skip%3Dtrue", redacted)
    self.assertIn("&amp;state=[REDACTED]&amp;scope=email", redacted)
    self.assertIn("login_hint=[EMAIL]&state=[REDACTED]&redirect_uri=", redacted)
    self.assertIn("AWS_BEARER_TOKEN_BEDROCK=[REDACTED]", redacted)
    self.assertIn("+ \t\t199 text [REDACTED]", redacted)
    self.assertIn("AWS_BEARER_TOKEN_BEDROCK", mod.credential_names(f"AWS_BEARER_TOKEN_BEDROCK={fake_bedrock_env}"))
    self.assertIn("https://zoom.us/j/99887766?pwd=[REDACTED]", redacted)
    self.assertIn("250 text field (settable) Key, Value: PAYPAL_SECRET", redacted)
    self.assertIn("254 text entry area (settable) Value, Value: [REDACTED]", redacted)
    self.assertIn("264 text entry area (settable) Value, Value: https://safe.example.com", redacted)
    self.assertIn("155 text SAFE_SANDBOX_API_USER", redacted)
    self.assertIn("158 text [REDACTED]", redacted)
    self.assertIn("161 text [REDACTED]", redacted)

    # Read line-number prefixes (arrow and tab), standalone JSON string, JSON-wrapped Read output, and Key->Value form
    read_arrow_ax = "\n".join(
      f"  {idx + 1}→{ln}" for idx, ln in enumerate(ax_sample.rstrip("\n").split("\n"))
    )
    read_tab_ax = "\n".join(
      f"     {idx + 1}\t{ln}" for idx, ln in enumerate(ax_sample.rstrip("\n").split("\n"))
    )
    standalone_json_ax = json.dumps(ax_sample, ensure_ascii=False)
    json_obj_read_ax = json.dumps(
      {"tool_output": read_arrow_ax, "win_path": r"C:\new\test_folder"},
      ensure_ascii=False,
    )
    for variant_name, payload in (
      ("read-arrow", read_arrow_ax),
      ("read-tab", read_tab_ax),
      ("standalone-json-str", standalone_json_ax),
      ("json-obj-read-arrow", json_obj_read_ax),
    ):
      with self.subTest(ax_variant=variant_name):
        out = mod.redact_text(payload)
        self.assertFalse(fake_ax_render_val in out, f"{variant_name}: Key->Value secret leaked")
        self.assertFalse(fake_ax_nvp_pw in out, f"{variant_name}: Password leaked")
        self.assertFalse(fake_ax_nvp_sig in out, f"{variant_name}: Signature leaked")
        self.assertFalse(fake_ax_cjk_key in out, f"{variant_name}: CJK API key leaked")
        self.assertIn("SAFE_SANDBOX_API_USER", out)
        self.assertIn("https://safe.example.com", out)
        self.assertEqual(mod.redact_text(out), out, f"{variant_name}: redaction must be idempotent")
    self.assertIn("  1→\t\t249 text Key", mod.redact_text(read_arrow_ax))
    self.assertIn("     1\t\t\t249 text Key", mod.redact_text(read_tab_ax))
    parsed_standalone = json.loads(mod.redact_text(standalone_json_ax))
    self.assertIsInstance(parsed_standalone, str)
    self.assertIn("158 text [REDACTED]", parsed_standalone)
    parsed_obj = json.loads(mod.redact_text(json_obj_read_ax))
    self.assertEqual(parsed_obj["win_path"], r"C:\new\test_folder")
    self.assertFalse(fake_webhook_tok in redacted, "discord webhook path token was not redacted")
    self.assertFalse(fake_oauth_code in redacted, "oauth callback code was not redacted")
    self.assertFalse(fake_oauth_state in redacted, "oauth callback state was not redacted")
    self.assertFalse(fake_vapid_priv in redacted, "vapid private key was not redacted")
    self.assertFalse(fake_mgmt_key in redacted, "management key was not redacted")
    self.assertFalse(fake_mfa_pos in redacted, "aws-mfa-refresh positional code was not redacted")
    self.assertFalse(fake_mfa_flag in redacted, "--token-code flag code was not redacted")
    self.assertFalse(fake_resend in redacted, "vendor token was not redacted")
    self.assertFalse(fake_paren_pw in redacted, "cjk paren password was not redacted")
    self.assertIn("~/.claude/scripts/aws-mfa-refresh.sh [REDACTED]", redacted)
    self.assertIn("/demo/aws-mfa-session.sh [REDACTED]", redacted)
    self.assertIn("--token-code [REDACTED]", redacted)
    self.assertIn("http://127.0.0.1:8318/?k=[REDACTED]", redacted)
    self.assertIn("https://discord.com/api/webhooks/1566086967630762033/[WEBHOOK_REDACTED]", redacted)
    self.assertIn("http://localhost:1455/auth/callback?code=[REDACTED]&scope=openid&state=[REDACTED]", redacted)
    self.assertIn("COLLIE_VAPID_PRIVATE=[REDACTED]", redacted)
    self.assertIn("CLIPROXY_MANAGEMENT_KEY=[REDACTED]", redacted)
    self.assertIn('"vapid_private": "[REDACTED]"', redacted)
    self.assertIn('"vapid_public": "SAFE_VAPID_PUB"', redacted)
    self.assertIn('"management_key": "[REDACTED]"', redacted)
    self.assertIn("'vapid_private':'[REDACTED]'", redacted)
    self.assertIn("'management_key':'[REDACTED]'", redacted)
    self.assertIn("is_private=false", redacted)
    self.assertIn("COLLIE_VAPID_PRIVATE", mod.credential_names(f"COLLIE_VAPID_PRIVATE={fake_vapid_priv}"))
    self.assertIn("CLIPROXY_MANAGEMENT_KEY", mod.credential_names(f"CLIPROXY_MANAGEMENT_KEY={fake_mgmt_key}"))
    redacted_obj = mod.redact_obj({"COLLIE_VAPID_PRIVATE": fake_vapid_priv, "management_key": fake_mgmt_key, "is_private": "false"})
    self.assertEqual(redacted_obj["COLLIE_VAPID_PRIVATE"], "[REDACTED]")
    self.assertEqual(redacted_obj["management_key"], "[REDACTED]")
    self.assertEqual(redacted_obj["is_private"], "false")
    self.assertIn("登入密碼（[REDACTED]）", redacted)
    self.assertIn("密碼（含英文大小寫與數字）", redacted)
    self.assertIn("?k=short1", redacted)
    self.assertIn("?code=200&state=open", redacted)
    self.assertIn("?client_id=abc123def456ghi789jkl012", redacted)

  def test_redaction_p12_new_leaks_and_p6_tightened_exemptions(self):
    spec = importlib.util.spec_from_file_location("session_audit_mod_p12_p6", str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    otp_cn_nextline = "839201"
    otp_en_nextline = "G-741852"
    slash_pw_spaced = "SlashPassSpaced99!"
    slash_pw_tight = "SlashPassTight88#"
    slash_pw_prefix = "PrefixCredPass77$"
    tw_mobile_compact = "0912345678"
    tw_mobile_json = "0987654321"
    plain_pipe_pw = "LeftHalfPw|RightHalfPw"
    table_cell_pw = "TableCellSecret55"
    db_pass_bool_pw = "True"
    recovery_num_tok = "87654321"
    spaced_header_jwt = "eyAiYWxnIjogIkhTMjU2In0.eyJzdWIiOiJzeW50aCJ9.SpacedJwtSigTail99"
    newline_header_jwt = "ewogICJhbGciOiAiSFMyNTYiCn0.eyJzdWIiOiJzeW50aCJ9.NewlineJwtSigTail88"

    payload = "\n".join([
      f"您的登入驗證碼是：\n  {otp_cn_nextline}",
      f"Verification code:\n> `{otp_en_nextline}`",
      f"測試人員：tester@example.com / {slash_pw_spaced}（帳密請妥善保管）",
      f"登入資訊：owner@example.com/{slash_pw_tight} 密碼勿外流",
      f"帳密：admin_user / {slash_pw_prefix}",
      f"聯絡方式 Phone: {tw_mobile_compact}，備註正常",
      json.dumps({
        "phone": tw_mobile_json,
        "prior_composition_pass": True,
        "validation_pass": False,
        "DB_PASS": True,
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "64000",
        "input_tokens": 158458398,
        "RECOVERY_TOKENS": recovery_num_tok,
        "MAX_OUTPUT_TOKENS_PIN": "012345",
      }, ensure_ascii=False),
      f"密碼：{plain_pipe_pw}",
      f"|帳號|初始密碼：{table_cell_pw}|狀態正常|",
      f"DB_PASS={db_pass_bool_pw} must_pass=True prior_composition_pass=false max_output_tokens=32768",
      f"jwt1={spaced_header_jwt} jwt2={newline_header_jwt}",
      "dotted=scripts.local_analysis.SessionRetroTests",
      "prs=282 286 287",
      'svg=<svg viewBox="0 0 282 286"><path d="M 091 234 567 L 02-2345-6789 415-555-0199"/></svg>',
      "data_svg=data:image/svg+xml;utf8,<svg><path d='M10 20L02-2345-6789'/></svg>",
      "safe_url=https://user@example.com/password_reset and two_emails=a@example.com / b@example.com（帳密通知對象）",
    ])

    out = mod.redact_text(payload)
    # Idempotence across double redact_text pass
    self.assertEqual(mod.redact_text(out), out, "redact_text must remain idempotent")

    # P12 leaks must be redacted (using assertFalse without echoing full text)
    self.assertFalse(otp_cn_nextline in out, "next-line CJK OTP leaked")
    self.assertFalse(otp_en_nextline in out, "next-line English OTP leaked")
    self.assertFalse(slash_pw_spaced in out, "spaced email/password pair leaked")
    self.assertFalse(slash_pw_tight in out, "tight email/password pair leaked")
    self.assertFalse(slash_pw_prefix in out, "帳密 prefix pair leaked")
    self.assertFalse(tw_mobile_compact in out, "labeled compact Taiwan mobile leaked")
    self.assertFalse(tw_mobile_json in out, "JSON phone compact Taiwan mobile leaked")
    self.assertIn("[EMAIL] / [REDACTED]（帳密請妥善保管）", out)
    self.assertIn("[EMAIL]/[REDACTED] 密碼勿外流", out)
    self.assertIn("帳密：admin_user / [REDACTED]", out)
    self.assertIn("Phone: [PHONE]", out)

    # P6 tightened boundaries: counterexamples from advisor review MUST still be redacted
    self.assertFalse("LeftHalfPw" in out, "left half of plain pipe password leaked")
    self.assertFalse("RightHalfPw" in out, "right half of plain pipe password leaked")
    self.assertFalse(table_cell_pw in out, "Markdown table cell password leaked")
    self.assertIn("|帳號|初始密碼：[REDACTED]|狀態正常|", out)
    self.assertIn("DB_PASS=[REDACTED]", out)
    self.assertFalse(recovery_num_tok in out, "numeric RECOVERY_TOKENS leaked")
    self.assertFalse("SpacedJwtSigTail99" in out, "eyAi JWT signature leaked")
    self.assertFalse("NewlineJwtSigTail88" in out, "ew JWT signature leaked")
    self.assertFalse('"012345"' in out, "leading-zero PIN-shaped token string was not redacted")

    # P6 legitimate non-secrets MUST remain readable
    self.assertIn('"prior_composition_pass": true', out)
    self.assertIn('"validation_pass": false', out)
    self.assertIn('"DB_PASS": "[REDACTED]"', out)
    self.assertIn('"CLAUDE_CODE_MAX_OUTPUT_TOKENS": "64000"', out)
    self.assertIn('"input_tokens": 158458398', out)
    self.assertIn("must_pass=True", out)
    self.assertIn("prior_composition_pass=false", out)
    self.assertIn("max_output_tokens=32768", out)
    self.assertIn("dotted=scripts.local_analysis.SessionRetroTests", out)
    self.assertIn("prs=282 286 287", out)
    self.assertIn('viewBox="0 0 282 286"', out)
    self.assertIn('d="M 091 234 567 L 02-2345-6789 415-555-0199"', out)
    self.assertIn("[EMAIL] / [EMAIL]（帳密通知對象）", out)
    self.assertEqual(mod.credential_names("CLAUDE_CODE_MAX_OUTPUT_TOKEN=10000000"), set())
    self.assertIn("RECOVERY_TOKEN", mod.credential_names("RECOVERY_TOKEN=87654321"))

  def test_redaction_p13_backtick_slash_and_p14_artifact_sk_param(self):
    spec = importlib.util.spec_from_file_location("session_audit_mod_p13_p14", str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    backtick_pw = "SynthBacktickPw99!"
    premasked_pw = "SynthPremaskedPw88#"
    slack_sk = "Synthet1cShareKey22Chr"
    amp_sk = "Synthet1cAmpShare22Key"
    md_sk = "Synthet1cMdShare22KeyX"
    caller_key_id = "a1b2c3d4e5f60718293a4b5c"

    payload = "\n".join([
      f"- AMD SSO & LabLab：`tester@example.com` / `{backtick_pw}`（憑證見 `~/.config/amd/credentials.json`）",
      f"- 預遮信箱：`[EMAIL]` / `{premasked_pw}`（帳密備份）",
      json.dumps({
        "ok": True,
        "messages": [
          {"text": f"看這份 <https://claude.ai/artifact/demo-doc?sk={slack_sk}|https://claude.ai/artifact/demo-doc>"},
        ],
      }, ensure_ascii=False),
      f"html=https://claude.ai/artifact/demo-doc?tab=1&amp;sk={amp_sk}&amp;mode=view",
      f"md=[開啟文件](https://claude.ai/artifact/demo-doc?sk={md_sk})",
      "short=https://example.com/search?sk=zh&code=200",
      json.dumps({"callerKey": caller_key_id, "callerKeyName": "machine-cpa-key-2"}),
    ])

    out = mod.redact_text(payload)
    self.assertEqual(mod.redact_text(out), out, "redact_text must remain idempotent")
    self.assertFalse(backtick_pw in out, "backtick email/password pair leaked")
    self.assertFalse(premasked_pw in out, "premasked backtick email/password pair leaked")
    self.assertFalse(slack_sk in out, "Slack <url|label> artifact sk param leaked")
    self.assertFalse(amp_sk in out, "HTML-escaped &amp;sk= param leaked")
    self.assertFalse(md_sk in out, "Markdown link sk= param leaked")
    self.assertIn("`[EMAIL]` / [REDACTED]", out)
    self.assertIn("?sk=[REDACTED]|https://claude.ai/artifact/demo-doc>", out)
    self.assertIn("&amp;sk=[REDACTED]&amp;mode=view", out)
    self.assertIn("?sk=[REDACTED])", out)
    self.assertIn("?sk=zh&code=200", out)
    self.assertIn(f'"callerKey": "{caller_key_id}"', out)
    self.assertIn('"callerKeyName": "machine-cpa-key-2"', out)
    self.assertIn("URL_KEY_PARAM", mod.credential_names(f"https://claude.ai/artifact/demo?sk={slack_sk}"))

  def test_redaction_masks_url_params_whose_names_contain_token_key_or_secret(self):
    # 2026-12-04 retro P2：查 Team ID 時 LCU 附帶的無障礙樹把管理入口連結的 `?apiToken=` 真值帶進分析副本；
    # 參數名單只認 token／access_token 等固定名，駝峰的 apiToken 整條漏遮。
    spec = importlib.util.spec_from_file_location("session_audit_mod_url_param_names", str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    ax_token = "SynthAxPortal7Token4Value"
    refresh = "Synth9RefreshTokenValue22"
    client_secret = "Synth8ClientSecretValue33"
    header_key = "Synth7HeaderApiKeyValue44"
    ax_row = f"\t\t\t\t\t205 link Description: Configure, Value: adminportal42.example.sh/init?apiToken={ax_token}\n\t\t\t\t206 container"

    for label, text in (
      ("AX row with real newlines", ax_row),
      ("AX row escaped inside a JSON string", ax_row.replace("\t", "\\t").replace("\n", "\\n")),
    ):
      out = mod.redact_text(text)
      self.assertNotIn(ax_token, out, f"{label}: apiToken query value leaked")
      self.assertIn("init?apiToken=[REDACTED]", out, label)
      self.assertEqual(mod.redact_text(out), out, f"{label}: redact_text must remain idempotent")

    others = mod.redact_text("\n".join([
      f"https://auth.example.com/cb?state=ok&refreshToken={refresh}",
      f"https://api.example.com/v1?client_secret={client_secret}&page=2",
      f"https://api.example.com/v1?x-api-key={header_key}",
    ]))
    for secret in (refresh, client_secret, header_key):
      self.assertNotIn(secret, others)
    self.assertIn("&page=2", others)
    self.assertIn("URL_KEY_PARAM", mod.credential_names(f"https://x.example.com/init?apiToken={ax_token}"))

    kept = "https://example.com/search?keyword=hello&tokenCount=12&apiToken=short1"
    self.assertEqual(mod.redact_text(kept), kept, "short or non-secret-shaped values stay readable")

  def test_redaction_keeps_cut_off_emoji_escapes_encodable(self):
    spec = importlib.util.spec_from_file_location("session_audit_mod_cut_emoji", str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    cut = json.dumps({"label": "flag \ud83c", "password": "hunter2-Example-9"})
    ax = json.dumps("text flag \ud83c\npassword=hunter2-Example-9")
    for name, sample in (("object", cut), ("string literal", ax)):
      with self.subTest(name):
        out = mod.redact_text(sample)
        self.assertNotIn("hunter2-Example-9", out)
        out.encode("utf-8")
        self.assertIn("\\ud83c", out)
        self.assertEqual(mod.redact_text(out), out)

  def test_redaction_keeps_non_literal_assignments_and_stays_on_one_line(self):
    spec = importlib.util.spec_from_file_location("session_audit_mod_assign_values", str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    kept = [
      "GH_TOKEN=$(gh auth token -u GGGODLIN) gh pr view 12",
      "export API_TOKEN=${API_TOKEN:-unset}",
      "def fetch(page_token: str, limit: int) -> dict:",
      "def refresh(access_token: Optional[str] = None):",
      "if page_token:\n    resp = fetch(page_token)",
      "token = os.environ.get('GH_TOKEN')",
      "const token = await getAccessToken();",
      "const token=await getAccessToken();",
      "let secret = new SecretBox();",
      "remote_token: git@github.com:GGGODLIN/claude-config.git",
      'api_key = "00000000-0000-0000-0000-000000000000"',
      "typeof row.pass === 'boolean'",
      "cookies = [c for c in ctx2.cookies()]",
      "typeof data.refresh_token === 'string'",
      "typeof value.bot_token === 'string'",
      "pub token: Option<String>,",
      'if [ -n "${ANTHROPIC_AUTH_TOKEN:-}" ]; then echo ok; fi',
    ]
    for text in kept:
      self.assertEqual(mod.redact_text(text), text, "non-secret assignment value was masked")
    for bare_secret, expected in [
      ('api_key = "await"', "api_key=[REDACTED]"),
      ("DB_PASS=new", "DB_PASS=[REDACTED]"),
      ("DB_PASS=await;", "DB_PASS=[REDACTED];"),
      ("api_key=void", "api_key=[REDACTED]"),
      ("DB_PASS=None", "DB_PASS=[REDACTED]"),
      ("DB_PASSWORD=set-Q7w9x2m4k8p1", "DB_PASSWORD=[REDACTED]"),
      ("DB_PASS=Any!secret123", "DB_PASS=[REDACTED]"),
    ]:
      self.assertEqual(mod.redact_text(bare_secret), expected, f"bare secret leaked: {bare_secret}")

    # No vendor prefix, so only the assignment rule can catch it.
    unknown_secret = "Synth" + "Q7w" * 8
    for text in [
      f"SERVICE_TOKEN={unknown_secret}",
      f'api_key: "{unknown_secret}"',
      f"password = '{unknown_secret}'",
      f"client = Client(api_key={unknown_secret})",
    ]:
      self.assertFalse(unknown_secret in mod.redact_text(text), "assignment secret leaked")
    self.assertEqual(
      mod.redact_text(f"client = Client(api_key={unknown_secret})"), "client = Client(api_key=[REDACTED])"
    )
    # A value on the next line is out of the assignment rule's reach; a vendor prefix is still caught.
    vendor = "ghp_" + "A1b2" * 9
    self.assertFalse(vendor in mod.redact_text(f"secret_token:\n  {vendor}"), "vendor token on next line leaked")

  def test_redaction_masks_positional_browser_secrets_sms_otp_mail_otp_and_ax_inline_keys(self):
    spec = importlib.util.spec_from_file_location("session_audit_mod_p1_p2_p3", str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # P1: positional browser setValue passwords in signup/login context, while keeping non-secret setValue readable
    pw1 = "Synth!E2b2026#Xy9z"
    pw2 = "Synth!Ovh2026#Qw8r"
    p1_obj = {
      "name": "mcp__lcu__js",
      "input": {
        "title": "Submitting E2B email signup",
        "code": (
          'await tabE2B.setValue(11, "user@example.com");\n'
          'await tabE2B.setValue(13, "Jane Doe");\n'
          f'await tabE2B.setValue(16, "{pw1}");\n'
          'await tabE2B.setValue(20, "https://example.com/callback");'
        ),
      },
    }
    p1_out = mod.redact_obj(p1_obj)
    p1_code = p1_out["input"]["code"]
    self.assertNotIn(pw1, p1_code, "P1 positional signup password leaked via redact_obj")
    self.assertIn('setValue(16, "[REDACTED]")', p1_code)
    self.assertIn('setValue(13, "Jane Doe")', p1_code, "non-secret name setValue was over-redacted")
    self.assertIn('setValue(20, "https://example.com/callback")', p1_code, "URL setValue was over-redacted")

    p1_text = f'await tabOVH.setValue(11, "[EMAIL]");\nawait tabOVH.setValue(14, "{pw2}");'
    p1_text_out = mod.redact_text(p1_text)
    self.assertNotIn(pw2, p1_text_out, "P1 positional password leaked via redact_text")
    self.assertEqual(mod.redact_text(p1_text_out), p1_text_out, "P1 redaction must be idempotent")

    # Positive control: non-auth setValue must stay intact
    benign_set = 'await tabSearch.setValue(5, "hello-world-query");'
    self.assertEqual(mod.redact_text(benign_set), benign_set)

    # P2: SMS polling STATUS_OK:<digits>, OTP_CODE: <digits>, and follow-up browser typeText OTP
    otp_sms = "739204"
    p2_poll = f"[0s] STATUS_OK:{otp_sms}\nOTP_CODE: {otp_sms}"
    p2_poll_out = mod.redact_text(p2_poll)
    self.assertNotIn(otp_sms, p2_poll_out, "P2 SMS poll OTP leaked")
    self.assertIn("STATUS_OK:[REDACTED]", p2_poll_out)
    self.assertIn("OTP_CODE: [REDACTED]", p2_poll_out)
    self.assertEqual(mod.redact_text(p2_poll_out), p2_poll_out, "P2 poll redaction must be idempotent")

    p2_type_obj = {
      "name": "mcp__lcu__js",
      "input": {
        "title": "Entering OTP verification code on example.com/login",
        "code": f'await tabLogin.typeText(268, "{otp_sms}");\nawait tabLogin.typeText(270, "notes");',
      },
    }
    p2_type_out = mod.redact_obj(p2_type_obj)["input"]["code"]
    self.assertNotIn(otp_sms, p2_type_out, "P2 browser typeText OTP leaked")
    self.assertIn('typeText(268, "[REDACTED]")', p2_type_out)
    self.assertIn('typeText(270, "notes")', p2_type_out, "non-OTP typeText was over-redacted")

    # Positive control: non-OTP numeric input outside auth/OTP context stays intact
    benign_num = 'await tabCalc.typeText(12, "202601");'
    self.assertEqual(mod.redact_text(benign_num), benign_num)

    # P3a: email verification code prose shapes (code before verb, code after "when prompted:", code after "is ")
    mail_code_1 = "482915"
    mail_code_2 = "615830"
    p3_mail = "\n".join([
      f"FOUND: 1a1f46f5 {mail_code_1} is your verification code | Enter the following verification code when prompted: {mail_code_1}",
      f"1a1f9640 | Nous Research | Your one-time code is {mail_code_2}. This code expires in 10 minutes.",
    ])
    p3_mail_out = mod.redact_text(p3_mail)
    self.assertNotIn(mail_code_1, p3_mail_out, "P3 Cartesia-shape mail OTP leaked")
    self.assertNotIn(mail_code_2, p3_mail_out, "P3 Nous-shape mail OTP leaked")
    self.assertIn("[REDACTED] is your verification code", p3_mail_out)
    self.assertIn("verification code when prompted: [REDACTED]", p3_mail_out)
    self.assertIn("Your one-time code is [REDACTED].", p3_mail_out)
    self.assertEqual(mod.redact_text(p3_mail_out), p3_mail_out, "P3 mail redaction must be idempotent")

    # P3b: AX inline named secret text field (both bare and quoted, with trailing ID metadata, plus JSON-escaped)
    ax_secret = "sk_car_SYNTHETIC9999999999999999999"
    p3_ax = "\n".join([
      "\t\t\t\t16 text CARTESIA_API_KEY",
      f"\t\t\t\t17 text field CARTESIA_API_KEY, Value: {ax_secret}, ID: key",
      '\t\t\t\t18 text field DISPLAY_NAME, Value: "My Demo Key", ID: name',
    ])
    p3_ax_out = mod.redact_text(p3_ax)
    self.assertNotIn(ax_secret, p3_ax_out, "P3 AX inline API key leaked")
    self.assertIn("17 text field CARTESIA_API_KEY, Value: [REDACTED], ID: key", p3_ax_out)
    self.assertIn('18 text field DISPLAY_NAME, Value: "My Demo Key", ID: name', p3_ax_out, "non-secret AX field was over-redacted")
    self.assertEqual(mod.redact_text(p3_ax_out), p3_ax_out, "P3 AX redaction must be idempotent")

    # Also verify JSON-escaped tool_result text block shape (as seen in session-retro.py export)
    p3_ax_json = json.dumps({"type": "tool_result", "content": [{"type": "text", "text": p3_ax}]}, ensure_ascii=False)
    p3_ax_json_out = mod.redact_text(p3_ax_json)
    self.assertNotIn(ax_secret, p3_ax_json_out, "P3 JSON-wrapped AX inline API key leaked")
    self.assertIn("Value: [REDACTED], ID: key", p3_ax_json_out)

    # 2026-11-21 Level-1 re-verification fixes: 1-arg typeText OTP, CJK phone copula (是/為), JP multiline OTP, CJK AX API Token, backtick all_pass=True
    p2_one_arg = f"STATUS_OK:{otp_sms}\nOTP_CODE: {otp_sms}\nawait tab.typeText('{otp_sms}')"
    p2_one_arg_out = mod.redact_text(p2_one_arg)
    self.assertNotIn(otp_sms, p2_one_arg_out, "1-arg typeText OTP leaked in redact_text")
    self.assertIn("typeText('[REDACTED]')", p2_one_arg_out)
    p2_one_arg_obj = mod.redact_obj({"title": "Enter SMS verification code", "code": f"await tab.typeText('{otp_sms}')"})
    self.assertNotIn(otp_sms, p2_one_arg_obj["code"], "1-arg typeText OTP leaked in redact_obj")
    self.assertEqual(mod.redact_text("await tab.typeText('202601')"), "await tab.typeText('202601')")

    cjk_phone = "0912345678"
    self.assertEqual(mod.redact_text(f"我的手機號碼是 {cjk_phone}"), "我的手機號碼是 [PHONE]")
    self.assertEqual(mod.redact_text(f"明示聯絡手機號碼為 {cjk_phone}"), "明示聯絡手機號碼為 [PHONE]")
    jp_otp = "482913"
    jp_out = mod.redact_text(f"認証コードを入力して続行してください:\n{jp_otp}")
    self.assertNotIn(jp_otp, jp_out, "Japanese multiline OTP leaked")
    self.assertIn("[REDACTED]", jp_out)

    cjk_ax_tok = "tok_live_DemoSecretValue99887766"
    cjk_ax_out = mod.redact_text(f"12 text 您的 API Token\n13 text {cjk_ax_tok}")
    self.assertNotIn(cjk_ax_tok, cjk_ax_out, "CJK multiline AX API Token leaked")
    self.assertIn("13 text [REDACTED]", cjk_ax_out)

    backtick_pass = "quality_check exit0 `all_pass=True` hard-fail 全 PASS"
    self.assertEqual(mod.redact_text(backtick_pass), backtick_pass, "backtick all_pass=True was over-redacted")
    for kept_count in ("設 `max_tokens=4096`，39 個檔案", "max_tokens=4096，後文還在", "`max_tokens: 4096`。下一句"):
      self.assertEqual(mod.redact_text(kept_count), kept_count, "token count before CJK punctuation was over-redacted")
    self.assertEqual(
      mod.redact_text("`max_tokens=4096`，DB_PASS=DemoSecret99"), "`max_tokens=4096`，DB_PASS=[REDACTED]",
    )
    for not_a_count in ("max_tokens=4096DemoSecret99，後文", "`DB_PASS=4096`，後文", "api_token=DemoSecret99，後文"):
      self.assertNotIn("4096", mod.redact_text(not_a_count))
      self.assertNotIn("DemoSecret99", mod.redact_text(not_a_count))
    backtick_secret = "check `DB_PASS=True` and `DB_PASS=DemoSecret99`"
    backtick_secret_out = mod.redact_text(backtick_secret)
    self.assertEqual(backtick_secret_out, "check `DB_PASS=[REDACTED]` and `DB_PASS=[REDACTED]`")

  def test_redaction_otp_keyword_window_show_once_rows_and_code_expression_values(self):
    spec = importlib.util.spec_from_file_location("session_audit_mod_otp_window", str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    code = "482913"
    # 2026-11-22 回顧：逐句型列舉漏掉的郵件驗證碼寫法（冒號、插字、中日文無空白），以及正文第二次出現的同一碼。
    mail_cases = [
      f"Your Devin login code - {code} || Enter this code in the original window to log in to Devin. {code} This code expires in 5",
      f"您的驗證碼是{code}。此驗證碼將在 10 分鐘後過期。",
      f"**Your one-time code for your account is {code}** — _Articul8_",
      f"Your one-time code is: {code} This code expires in 10 minutes",
      f"SNIPPET: Your one-time code for your account is {code} As requested, here is your one-time code to sign up: {code} If you did",
      f"Your verification code is {code}.",
      f"輸入此臨時驗證程式碼以繼續：{code}",
      f"输入此临时验证代码以继续：{code}",
      f"この一時検証コードを入力して続行してください: {code}",
      f"{'\t' * 16}123 文字 輸入此臨時驗證程式碼以繼續：\n{'\t' * 16}124 文字 {code}",
      f"{'\t' * 70}123 文字 輸入此臨時驗證程式碼以繼續：\n{'\t' * 70}124 文字 {code}",
    ]
    for text in mail_cases:
      out = mod.redact_text(text)
      self.assertNotIn(code, out, f"mail OTP leaked: {text[:40]}")
      self.assertEqual(mod.redact_text(out), out, "OTP redaction must be idempotent")
      obj_out = json.dumps(mod.redact_obj({"type": "tool_result", "content": text}), ensure_ascii=False)
      self.assertNotIn(code, obj_out, f"mail OTP leaked through redact_obj: {text[:40]}")
    straddle = "驗證碼" + "x" * 50 + "**1234567890** group"
    self.assertEqual(mod.redact_text(straddle), straddle, "a long number crossing the window edge must not be cut into a code")
    for keep in ("verification code feature since v1.2026.5", "login code in /tmp/482913-x/file"):
      self.assertEqual(mod.redact_text(keep), keep, "version numbers and paths after an OTP keyword must stay")

    show_once_key = "ory_pat_KfwbQmXcPLRTzQaM7XP4BcRvoNVCaHB8XtRDp6sKjN3x.MFkoA59RqtJKLTV42GWHzbuT8bbtxKaV37HkFzVnL4"
    show_once_out = mod.redact_text(f"\t\t\t\t\t94 text {show_once_key} Copy it now. You won’t see it again.\n\t\t\t\t\t95 button 已复制。")
    self.assertNotIn(show_once_key[:20], show_once_out, "unlabeled show-once API key leaked")
    self.assertIn("94 text [REDACTED] Copy it now.", show_once_out)
    self.assertIn("95 button 已复制。", show_once_out)

    # 2026-11-28 Inferway：「只顯示一次」標題獨佔一列，金鑰在下一列，同列規則與具名標籤都沒命中。
    split_key = "iwk_" + "Q7mZ2xR9pL4vT8nB3cK6wY1dF5hJ0sGaE2uN7oP4qI9tX3zV6bM8rC1yW5eA0kD7fS2jH4"
    split_out = mod.redact_text(
      "\t\t\t11 text Your new key Default key has been created.\n"
      "\t\t\t12 text PLAINTEXT KEY (SHOWN ONCE)\n"
      f"\t\t\t18 text {split_key}\n"
      "\t\t\t19 button Copy"
    )
    self.assertNotIn(split_key[:20], split_out, "show-once key on the row after its heading leaked")
    self.assertIn("18 text [REDACTED]", split_out)
    self.assertIn("12 text PLAINTEXT KEY (SHOWN ONCE)", split_out)
    self.assertIn("19 button Copy", split_out)
    # 沒有「金鑰／token」字樣的一次性提示（例如活動名額只顯示一次）不開窗，下一列的 ID 保留。
    keep_after = "\t\t\t12 text Offer shown once per visit\n\t\t\t13 text build_20261128_a1b2c3d4"
    self.assertEqual(mod.redact_text(keep_after), keep_after, "a show-once notice without a key noun must not redact the next row")
    # 對抗審查找到的版型：提示措辭不同、中間夾狀態或欄名列、金鑰在第 4 列或放在 Value 欄。
    for heading, between in (
      ("Make sure to copy your API key now", ""),
      ("Your key is only displayed once", ""),
      ("Your key will not be shown again", ""),
      ("這把金鑰離開此頁後就看不到了", ""),
      ("APIキー（この画面に一度だけ表示されます）", ""),
      ("PLAINTEXT KEY (SHOWN ONCE)", "\t\t\t13 container\n\t\t\t14 button Copy\n\t\t\t15 button Download\n"),
      ("PLAINTEXT KEY (SHOWN ONCE)", "\t\t\t13 text Success!\n"),
      ("PLAINTEXT KEY (SHOWN ONCE)", "\t\t\t13 text Key\n"),
    ):
      variant = mod.redact_text(f"\t\t\t12 text {heading}\n{between}\t\t\t18 text {split_key}\n\t\t\t19 button Copy")
      self.assertNotIn(split_key[:20], variant, f"show-once key leaked after {heading!r} / {between!r}")
      self.assertNotIn("text [REDACTED]\n\t\t\t18", variant, "a status or label row between heading and key must stay")
    field_variant = mod.redact_text(f"\t\t\t12 text PLAINTEXT KEY (SHOWN ONCE)\n\t\t\t18 text field, Value: {split_key}")
    self.assertNotIn(split_key[:20], field_variant, "show-once key in an unnamed Value field leaked")
    # 金鑰旁的公開資訊（ID、名稱、前綴、日期、檔名、按鍵、版本、短 SHA）不是憑證，不能被一次性提示連帶遮掉。
    for heading, label, public in (
      ("PLAINTEXT KEY (SHOWN ONCE)", "Key ID", "kid_demo_42a9"),
      ("Your key is shown only once after creation.", "Key name", "production-sync"),
      ("PLAINTEXT KEY (SHOWN ONCE)", "Key prefix", "demo9f2a"),
      ("API key (shown once)", "Created date", "2026-11-28"),
      ("The API key is shown only once. Keep a local backup named:", "File", "credentials.example.json"),
      ("The shortcut key is shown once keyboard navigation is enabled.", "Default shortcut", "Backspace"),
      ("The key is shown once on the confirmation screen.", "Introduced in version", "v2.14.10"),
      ("The access token is shown once after rotation.", "See the public change below.", "d34db33f9a8c"),
    ):
      page = f"\t\t\t12 text {heading}\n\t\t\t13 text {label}\n\t\t\t18 text {public}"
      self.assertEqual(mod.redact_text(page), page, f"public value {public!r} under a show-once heading was redacted")

    # 程式碼值不是憑證；布林與 None 仍照遮（2026-11-21 拍板 DB_PASS=True 必遮）。
    for keep in (
      "resolve_secret = lambda ref: ref",
      "token = args[idx]",
      "eval 'BIVIA_API_KEY=\"$(tr -d \"\\r\\n\" < ~/.config/articul8/bivia-api-key)\"'",
    ):
      self.assertEqual(mod.redact_text(keep), keep, f"code expression over-redacted: {keep}")
    self.assertEqual(mod.redact_text("in_token = False"), "in_token=[REDACTED]")
    self.assertEqual(mod.redact_text("DB_PASS=None"), "DB_PASS=[REDACTED]")
    self.assertEqual(mod.redact_text("PASSWORD=hunter2"), "PASSWORD=[REDACTED]")

    # 2026-11-22 實作審查（Codex／Gemini）抓到的缺口。
    for leak, secret in (
      ("DB_PASS='$MySecret123!'", "MySecret123"),
      ('PASSWORD="$argon2id$v=19$m=65536$abcdefgh"', "argon2id"),
      ('TOKEN="$(cmd --password=RealPass123)"', "RealPass123"),
      ('API_KEY="$a8f3k92x"', "a8f3k92x"),
      ('TOKEN="$(cli login --password=\'RealPass123\')"', "RealPass123"),
      ('TOKEN="$(cli login --token \'RealPass123\')"', "RealPass123"),
      ("TOKEN=\"$(cli login --password=\\'RealPass123\\')\"", "RealPass123"),
    ):
      self.assertNotIn(secret, mod.redact_text(leak), f"literal secret leaked: {leak}")
    for keep in (
      'REGRESS_API_KEY="$CLIPROXY_KEY_ADMIN"',
      'RELAY_TOKEN="$relay_token"',
      'TOKEN="${GH_TOKEN}"',
      'TOKEN="$serviceToken"',
      '`client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])`',
      'TOKEN="${BITBUCKET_API_TOKEN:-$(grep x ~/.zshrc | cut -d= -f2)}"',
      'client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])',
      "`token = args[idx]`",
      'token = cfg["auth"]["token"]',
    ):
      self.assertEqual(mod.redact_text(keep), keep, f"code expression over-redacted: {keep}")
    for text in (
      f"Your Devin Login Code | Thu, 29 Oct 2026 Your code {code} expires",
      f"Your one-time code is:{code}",
      f"驗證碼#{code}",
    ):
      out = mod.redact_text(text)
      self.assertNotIn(code, out, f"OTP leaked: {text}")
      self.assertEqual(mod.redact_text(out), out, f"OTP redaction must be idempotent: {text}")
    split_mail = mod.redact_obj({
      "subject": f"Your Devin login code - {code}",
      "body": "Enter this code in the original window." + "x" * 80 + f" {code} expires",
    })
    self.assertNotIn(code, json.dumps(split_mail, ensure_ascii=False), "OTP in a separate body field leaked")
    prose = "Copy it now: see release-notes-2026-11-22-abcdefgh.md"
    self.assertEqual(mod.redact_text(prose), prose, "show-once rule must stay on AX rows")
    b64_out = mod.redact_text("\t\t94 text AbCd12+/EfGh34==IjKl56MnOp78 Copy it now.")
    self.assertIn("94 text [REDACTED] Copy it now.", b64_out)
    for row in (
      "+ 94 text ory_pat_KfwbQmXcPLRTzQaM7XP4BcRvoNVCaHB8Xt Copy it now.",
      "94 text /KfwbQmXcPLRTzQaM7XP4BcRvoNVCaHB8Xt+ab== Copy it now.",
    ):
      self.assertNotIn("KfwbQmXcPLRTzQaM7XP4", mod.redact_text(row), f"show-once key leaked: {row[:20]}")

  def test_redaction_prose_key_uuid_and_meeting_passcode_labels(self):
    spec = importlib.util.spec_from_file_location("session_audit_mod_key_uuid", str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # 2026-11-24 retro P3：散文裡 `KEY:<uuid>` 的完整舊 API 金鑰留在分析副本（結構化 api_key 欄位原本就會遮）。
    key = "1b2c3d4e-0000-4abc-8def-1234567890ab"
    for leak in (f"請撤銷舊的 `KEY:{key}`", f"api key {key} is invalid", f"API_KEY = {key}"):
      out = mod.redact_text(leak)
      self.assertNotIn(key, out, f"prose key leaked: {leak}")
      self.assertEqual(mod.redact_text(out), out, "key redaction must be idempotent")
    # session UUID 是跨輪對帳鍵，`key id` 是識別碼不是金鑰，都不能被遮。
    for keep in (f"session {key} 的 key 事件", f"key id {key}", f"resume --session {key}"):
      self.assertEqual(mod.redact_text(keep), keep, f"non-secret UUID over-redacted: {keep}")
    # 2026-11-24 retro P4：會議邀請正文的通行碼；只遮標籤緊鄰的值，會議 ID 不能被當成通行碼。
    code = "482913"
    for leak in (f"會議 ID: 812 3456 7890\n通行碼: {code}", f"Meeting ID: 812 3456 7890\nPasscode: {code}"):
      out = mod.redact_text(leak)
      self.assertNotIn(code, out, f"meeting passcode leaked: {leak!r}")
      self.assertIn("812 3456 7890", out, "meeting ID must stay readable")

  def test_redaction_oauth_bare_access_refresh(self):
    spec = importlib.util.spec_from_file_location("session_audit_mod_oauth_bare", str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # 2026-12-08 retro P1：Cline 設定診斷印出 OAuth 物件，欄名是裸 access／refresh（不是 refresh_token），值原樣進分析副本。
    access = "eyJhbGciOiJIUzI1NiJ9.AbCd1234efGH5678ijKL"
    refresh = "rt_9f8E7d6C5b4A3z2Y1x0WvUt"
    leak = '{"type":"oauth","access":"%s","refresh":"%s","expires":1765190400}' % (access, refresh)
    out = mod.redact_text(leak)
    for secret in (access, refresh):
      self.assertNotIn(secret, out, f"bare OAuth value leaked in text: {out!r}")
    self.assertIn("1765190400", out, "non-secret expiry must stay readable")
    self.assertEqual(mod.redact_text(out), out, "redaction must be idempotent")
    obj = mod.redact_obj({"cline": {"access": access, "refresh": refresh, "expires": 1765190400}})
    self.assertNotIn(access, json.dumps(obj))
    self.assertNotIn(refresh, json.dumps(obj))
    self.assertEqual(obj["cline"]["expires"], 1765190400)
    # 一般叫 access／refresh 的設定欄位沒有亂碼狀長值，不能被誤遮。
    for keep in ('{"access":"read-write"}', '"access": "public"', '{"refresh":"every 30 minutes"}',
                 '{"access":"2026-12-08T10:00:00Z"}', '{"refresh":"daily"}'):
      self.assertEqual(mod.redact_text(keep), keep, f"ordinary access/refresh field over-redacted: {keep}")
    kept = mod.redact_obj({"access": "read-write", "refresh": "daily", "permissions": {"access": "public"}})
    self.assertEqual(kept, {"access": "read-write", "refresh": "daily", "permissions": {"access": "public"}})

  def test_redaction_ax_app_secret_and_diff_row(self):
    spec = importlib.util.spec_from_file_location("session_audit_mod_ax_app_secret", str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # 2026-12-08 retro P2：Lark 後台的「App Secret」標籤沒被認出；按「顯示」後只回 AX 差異，值在 `~` 變動列、標籤在前一次回件。
    secret = "Q7w9E2r4T6y8U0i1O3p5A7s9D1f3G5h7"
    labeled = f"\t\t41 text App Secret\n\t\t\t42 image\n\t\t43 container\n\t\t\t44 text {secret}\n\t\t\t45 image"
    header = ("The following is a diff from the previous accessibility tree with ~ and + representing "
              "changed and added elements, respectively.\nRemoved element IDs: 46\n")
    diff = header + f"~\t\t\t\t44 text {secret}\n+\t\t\t\t50 text Copied"
    for leak in (labeled, diff):
      out = mod.redact_text(leak)
      self.assertNotIn(secret, out, f"AX secret leaked: {leak!r}")
      self.assertEqual(mod.redact_text(out), out, "redaction must be idempotent")
    self.assertIn("50 text Copied", mod.redact_text(diff))
    # 一般變動列（短字、時間、含空白的句子）與沒有標籤的一般 AX 列不能被誤遮。
    keep_diff = header + "~\t\t12 text Saved changes\n~\t\t13 text 2026-12-08T10:00:00Z\n~\t\t14 text release-notes-v2"
    self.assertEqual(mod.redact_text(keep_diff), keep_diff)
    plain = f"\t\t43 text Request ID\n\t\t44 text build-{secret[:8]}"
    self.assertEqual(mod.redact_text(plain), plain)

  def test_redaction_generic_vendor_sk_key(self):
    spec = importlib.util.spec_from_file_location("session_audit_mod_vendor_sk", str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # 2026-11-27 retro P4：新手引導頁的 `sk-<廠商>-` 金鑰在頁面文字與寫檔字面值兩處原樣進分析副本（1f9c7f76:998、1007）。
    key = "sk-acmefish-Q7w9E2r4T6y8U0i1O3p5A7s9D1f3G5h7"
    for leak, secret in (
      (f"15 text Set up AcmeFish for yourself. My API key is {key}.", key),
      (f"p=os.path.expanduser(\"~/.config/acmefish/api-key\")\nopen(p,\"w\").write(\"{key}\")", key),
      (f"先使用{key}", key),
      ("Received sk-acme-Ab1-CD2efghijklmnopqrstuv.", "CD2efghijklmnopqrstuv"),
      # OpenRouter 的廠商段只有兩個字母。
      ("key is sk-or-v1-" + "0a1b2c3d" * 8, "0a1b2c3d" * 8),
      ("echo sk-or-v1-" + "0a1b2c3d" * 8 + " | pbcopy", "0a1b2c3d" * 8),
    ):
      out = mod.redact_text(leak)
      self.assertNotIn(secret, out, f"vendor key leaked: {leak!r}")
      self.assertEqual(mod.redact_text(out), out, "redaction must be idempotent")
    # 分支名、路徑與一般連字詞沒有亂碼狀的長段，不能被當成金鑰。
    for keep in (
      "git switch fix-sk-video-super-resolution-weights",
      "git switch feature/sk-video-super-resolution-v2026",
      "See /srv/docs/sk-video-super-resolution-v2026/README.md.",
      "sk-video-super-resolution-v2026 is the model folder",
      "pip install scikit-learn sk-video",
      "sk-or-something-with-plain-words-only",
      "task-force-alpha-2026-11-27-meeting-notes",
    ):
      self.assertEqual(mod.redact_text(keep), keep, f"non-secret over-redacted: {keep!r}")
    # 信箱別名裡的 sk- 段不能先被遮掉，否則信箱變不成 [EMAIL]，後面的「帳號 / 密碼」規則就看不到密碼。
    out = mod.redact_text("alice+sk-build-deadbeef0123456789abcdef@example.com / DemoPass9!x 密碼勿外流")
    self.assertNotIn("DemoPass9!x", out)
    started = time.monotonic()
    mod.redact_text("sk-abc-" * 40000)
    mod.redact_text("x sk-abcd-" + "a1" * 100000 + "/")
    self.assertLess(time.monotonic() - started, 2.0, "vendor sk scan must stay linear")

  def test_redaction_copula_password_compact_mobile_and_plural_token_keys(self):
    spec = importlib.util.spec_from_file_location("session_audit_mod_c8_step7", str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # 2026-11-25 retro c8 第 6 步：「密碼是：`…`」多一個「是」就整段原樣進分析副本（1930f2b6:340 真實發生）。
    pw = "Zx9QwErTy7UiOp3AsDfG"
    for leak in (f"帳號 admin，密碼是：`{pw}`", f"初始密碼為：{pw}", f"|帳號|密碼是：{pw}|"):
      out = mod.redact_text(leak)
      self.assertNotIn(pw, out, f"copula password leaked: {leak}")
      self.assertEqual(mod.redact_text(out), out, "redaction must be idempotent")
    for keep in ("密碼是對的，可以登入", "忘記密碼是常見問題"):
      self.assertEqual(mod.redact_text(keep), keep, f"prose over-redacted: {keep}")
    # 手機號碼包在反引號或 Markdown 表格儲存格裡（c3764a38:56、c3764a38:2549、67ee0046:4562）。
    mobile = "0912345678"
    for leak in (
      f"手機：`{mobile}`",
      f"手機／WhatsApp（`{mobile}`）、三組個人信箱",
      f"| 手機／WhatsApp | `{mobile}` / `[PHONE]` | 明示授權 |",
      f"| 王小明 | {mobile} |",
    ):
      out = mod.redact_text(leak)
      self.assertNotIn(mobile, out, f"compact mobile leaked: {leak}")
      self.assertEqual(mod.redact_text(out), out, "redaction must be idempotent")
    for keep in ("build 09123456789 finished", "id=x0912345678", "v0912345678"):
      self.assertEqual(mod.redact_text(keep), keep, f"non-mobile digits over-redacted: {keep}")
    # 複數 *_TOKENS 鍵在物件路徑與 KEY=value 純文字都漏（retro prepare 走 redact_obj）；token 計數欄位維持可讀。
    code = "87654321"
    self.assertEqual(mod.redact_obj({"RECOVERY_TOKENS": code})["RECOVERY_TOKENS"], "[REDACTED]")
    self.assertEqual(mod.redact_obj({"a": {"RECOVERY_TOKENS": int(code)}})["a"]["RECOVERY_TOKENS"], "[REDACTED]")
    self.assertNotIn(code, mod.redact_text(f"RECOVERY_TOKENS={code}"))
    kept = mod.redact_obj({"input_tokens": 158458398, "max_tokens": "32768", "cache_read_input_tokens": 12})
    self.assertEqual(kept, {"input_tokens": 158458398, "max_tokens": "32768", "cache_read_input_tokens": 12})

  def test_redaction_preserves_agent_usage_footer(self):
    spec = importlib.util.spec_from_file_location("session_audit_mod_agent_usage", str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # 2026-11-30 retro c6 第 7 步：*_TOKENS 規則把每則子代理回報尾端的計數也遮掉；只放行已知計數欄位名，數字救援碼照遮。
    usage = "<usage>subagent_tokens: 123456\ntool_uses: 2\nduration_ms: 654321</usage>"
    result = {"type": "tool_result", "tool_use_id": "call_demo", "content": [{"type": "text", "text": f"Task finished.\n\n{usage}"}]}
    row = {"type": "user", "message": {"role": "user", "content": [result]}}
    document, *_ = mod.build_document((json.dumps(row) + "\n").encode("utf-8"))
    self.assertIn(usage, document)
    self.assertEqual(mod.redact_text("subagent_tokens=123456"), "subagent_tokens=123456")
    self.assertEqual(mod.redact_obj({"subagent_tokens": 123456}), {"subagent_tokens": 123456})
    self.assertNotIn("87654321", mod.redact_text("RECOVERY_TOKENS=87654321"))
    self.assertEqual(mod.redact_obj({"subagent_tokens": "Zx9QwErTy7"})["subagent_tokens"], "[REDACTED]")

  def test_redaction_double_quoted_secret_flags_inside_command_substitution(self):
    spec = importlib.util.spec_from_file_location("session_audit_mod_dq_flags", str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # 2026-11-24 retro 第 6 步：單引號值會遮，雙引號（含程式字串裡的 \"）卻原樣送出去。
    for leak, secret in (
      ('DB_PASSWORD="$(mysql-cli --password "Zx9FakePassw0rdQ7" status)"', "Zx9FakePassw0rdQ7"),
      ('API_TOKEN="$(fakecli --token="FakeTok3nValue12345678" get)"', "FakeTok3nValue12345678"),
      ('TOKEN="$(cli login --password=\\"RealPass123\\")"', "RealPass123"),
      ('TOKEN="$(cli login --secret \\"RealPass123\\" --verbose)"', "RealPass123"),
    ):
      self.assertNotIn(secret, mod.redact_text(leak), f"literal secret leaked: {leak}")
    for keep in (
      'TOKEN="$(cli login --password "$DB_PASS")"',
      'TOKEN="$(cli login --token="${API_TOKEN}")"',
    ):
      self.assertEqual(mod.redact_text(keep), keep, f"variable reference over-redacted: {keep}")
    # 同日第 7 步追加：`$(...)` 外的命令列旗標原本一律不遮（單引號、雙引號、無引號都漏）。
    for leak, secret in (
      ("mysql-cli --password 'Zx9FakePassw0rdQ7' status", "Zx9FakePassw0rdQ7"),
      ('mysql-cli --password "Zx9FakePassw0rdQ7" status', "Zx9FakePassw0rdQ7"),
      ("fakecli --token=FakeTok3nValue12345678 get", "FakeTok3nValue12345678"),
      ("vault login -token FakeTok3nValue12345678", "FakeTok3nValue12345678"),
      ("cli --api-key sk-FakeKeyValue1234 run", "sk-FakeKeyValue1234"),
    ):
      self.assertNotIn(secret, mod.redact_text(leak), f"literal secret leaked: {leak}")
    for keep in (
      "cli --token $API_TOKEN get",
      "cli --password-stdin < pw.txt",
      "llm --token-count 5",
      "cli --password <your-password>",
      "cli --password - < pw.txt",
      "cli --token --verbose",
      "說明：`--token` 旗標要放最後",
      "gcloud get gcp-secret name",
      "cli --token [REDACTED]",
    ):
      self.assertEqual(mod.redact_text(keep), keep, f"non-secret flag over-redacted: {keep}")

  def test_redaction_fast_paths_preserve_cross_part_otp_and_edge_parity(self):
    spec = importlib.util.spec_from_file_location("session_audit_fast_mod", str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # 跨段瀏覽器輸入：前段有 login/verification 語境、後段只有 page.typeText，全文第二輪不得略過以免外洩驗證碼。
    p = self.projects / "work" / "cross_part_otp.jsonl"
    write_jsonl(
      p,
      user_line("Check the login verification email I received.")
      + json.dumps({"type": "assistant", "uuid": "a1", "message": {"role": "assistant", "content": [{"type": "text", "text": "Running page.typeText(3, '482913') now."}]}})
      + "\n",
    )
    doc = mod.build_document(mod.Transcript(p))[0]
    self.assertNotIn("482913", doc)
    self.assertIn("page.typeText(3, '[REDACTED]')", doc)
    # 跨窗口邊界的 10 位長數字（例如 QQ 群號）不得因 endpos 截斷被誤遮前段。
    qq_edge = "verification code " + ("x" * 55) + "1234567890"
    self.assertIn("1234567890", mod.redact_text(qq_edge))
    # Unicode 大小寫與 UUID 緊鄰電話／SVG 保護／行尾表達式賦值／CJK＋emoji 邊界。
    self.assertNotIn("hunter2secret99", mod.redact_text('{"paſsword":"hunter2secret99"}'))
    self.assertNotIn("sk_test_1234567890abcdef", mod.redact_text("APİ_KEY=sk_test_1234567890abcdef"))
    self.assertEqual(
      mod.redact_text("12345678-1234-1234-1234-123456789abc+886912345678"),
      "12345678-1234-1234-1234-123456789abc[PHONE]",
    )
    svg = '<svg><path d="M0912345678 10" /> data:image/svg+xml,+886912345678</svg>'
    self.assertEqual(mod.redact_text(svg), svg)
    self.assertEqual(mod.redact_text("TOKEN=await fetchToken()"), "TOKEN=await fetchToken()")
    self.assertNotIn("MySecret99!", mod.redact_text("🔐 初始密碼：MySecret99!"))

  def test_redaction_truncated_and_escaped_json_token_fields(self):
    spec = importlib.util.spec_from_file_location("session_audit_mod_truncated_json", str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # 2026-12-02 retro P2：診斷印 `json.dumps(認證物件)[:600]`（192e79d4:114），父物件內序列化的 refresh token 因 JSON 被截斷解析失敗而原樣留下。
    refresh = "rt_" + "Zq9" * 14
    access = "at_" + "Xy7" * 10
    inner = json.dumps({"access_token": access, "refresh_token": refresh, "expires_at": 1767225600})
    parent = json.dumps(
      {"type": "oauth", "label": "primary", "mode": "chat", "refresh": inner, "history": ["y" * 200, "z" * 200, "w" * 200]}
    )
    self.assertGreater(len(parent), 600)
    self.assertLess(parent.index(refresh) + len(refresh), 600)
    self.assertNotIn(refresh, mod.redact_text(parent), "complete parent object must stay masked")
    cut_after_token = parent[:600]
    cut_mid_token = parent[: parent.index(refresh) + 20]
    for leak in (
      cut_after_token,
      cut_mid_token,
      f"inference:invoke {cut_after_token}",
      '{"refresh_token": "' + refresh,
      "{'access_token': '" + access,
      '\\"refresh_token\\": \\"' + refresh + '\\", \\"mode',
    ):
      out = mod.redact_text(leak)
      self.assertNotIn(refresh[:20], out, f"truncated token leaked: {leak[-80:]!r}")
      self.assertNotIn(access[:20], out, f"truncated token leaked: {leak[-80:]!r}")
      self.assertEqual(mod.redact_text(out), out, "redaction must be idempotent")
    for keep in (
      '{\\"label\\": \\"primary\\", \\"mode\\": \\"chat\\", \\"priority\\": 1',
      '"input_tokens": 1200, "mode": "chat',
      '\\"model\\": \\"gpt-6.2-sol\\", \\"token_count\\": \\"1200\\"',
    ):
      self.assertEqual(mod.redact_text(keep), keep, f"non-secret over-redacted: {keep!r}")
    started = time.monotonic()
    mod.redact_text('\\"token\\": \\"' * 50000)
    mod.redact_text('{"refresh_token": "' + "a" * 200000)
    self.assertLess(time.monotonic() - started, 2.0, "truncated JSON scan must stay linear")

  def test_redaction_payment_card_fields_and_grouped_card_numbers(self):
    spec = importlib.util.spec_from_file_location("session_audit_mod_payment_cards", str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # 2026-12-02 retro P1：代填地址時讀完整付款頁 AX，已填的卡號、有效期、安全碼三欄原樣進分析副本（d565a679:445）。數字是公開測試卡號。
    visa, mastercard, amex = "4242 4242 4242 4242", "5555 5555 5555 4444", "3782 822463 10005"
    ax = (
      f"\t\t\t12 text field (settable) Description: 卡號, Value: {visa}, ID: payment-numberInput\n"
      "\t\t\t13 text field (settable) Description: 有效期 (月/年), Value: 12 / 29, ID: payment-expiryInput\n"
      "\t\t\t14 text field (settable) Description: 安全碼, Value: 737, ID: payment-cvcInput\n"
      "\t\t\t15 image 信用卡或簽帳卡 CVC/CVV\n"
    )
    out = mod.redact_text(ax)
    for secret in (visa, "12 / 29", "737"):
      self.assertNotIn(secret, out)
    self.assertIn("ID: payment-numberInput", out)
    self.assertIn("15 image 信用卡或簽帳卡 CVC/CVV", out)
    self.assertEqual(mod.redact_text(out), out, "redaction must be idempotent")
    # 同一段 AX 包在工具回件 JSON 字串裡（轉錄的實際形狀）。
    wrapped = json.dumps({"type": "tool_result", "content": ax}, ensure_ascii=False)
    out = mod.redact_text(wrapped)
    for secret in (visa, "12 / 29", "737"):
      self.assertNotIn(secret, out)
    for leak, secret in (
      (f"21 textbox Description: Card number, Value: {mastercard}", mastercard),
      ("22 textbox Description: Expiration date, Value: 04 / 30, Placeholder: MM / YY", "04 / 30"),
      ("23 textbox Description: Security code, Value: 9876", "9876"),
      ("24 textbox Description: CVC, Value: 321, ID: cardCvc", "321"),
      ("25 text field (settable) Value: 4000056655665556, ID: cardnumber", "4000056655665556"),
      ("26 text field (settable) Value: 654, ID: payment-cvcInput", "654"),
      (f"刷卡 {visa.replace(' ', '-')} 已授權", visa.replace(" ", "-")),
      (f"Amex {amex} charged", amex),
    ):
      out = mod.redact_text(leak)
      self.assertNotIn(secret, out, f"card data leaked: {leak!r}")
      self.assertEqual(mod.redact_text(out), out, "redaction must be idempotent")
    for keep in (
      "order 4242 4242 4242 4241 shipped",
      "Description: 地址, Value: 台北市信義路 5 段 7 號, ID: shipping-address",
      "Description: Card number, ID: payment-numberInput",
      "build 2026-1202-0930-1500 ok",
    ):
      self.assertNotIn("[CARD]", mod.redact_text(keep), f"non-card over-redacted: {keep!r}")
      self.assertNotIn("[REDACTED]", mod.redact_text(keep), f"non-card over-redacted: {keep!r}")
    started = time.monotonic()
    mod.redact_text("Description: 卡號, Value: " + "4" * 200000)
    mod.redact_text("4242 " * 50000)
    self.assertLess(time.monotonic() - started, 2.0, "payment scan must stay linear")

  def test_redaction_known_gaps_from_step6_rejudge(self):
    spec = importlib.util.spec_from_file_location("session_audit_mod_step6_gaps", str(SCRIPT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # 2026-12-02 retro 第 6 步重判：下列非秘密內容仍被誤遮（真實再犯去識別後的形狀）。這裡斷言現行行為，
    # 修好時會轉紅，屆時改成斷言原文保留。
    self.assertEqual(
      mod.redact_text("function sample(token: string): string {\n  return token;\n}"),
      "function sample(token=[REDACTED] string {\n  return token;\n}",
    )
    self.assertEqual(
      mod.redact_text("const token = count < 8 ? '--small' : '--large'"),
      "const token=[REDACTED] < 8 ? '--small' : '--large'",
    )
    self.assertEqual(
      mod.redact_text("42\t+  footer_scan_pass = False\n43\t+  footer_scan_pass = True").count("footer_scan_pass=[REDACTED]"),
      2,
    )
    self.assertIn('"render_pass": "[REDACTED]"', mod.redact_obj({"content": '{\n  "render_pass": true\n}'})["content"])
    out = mod.redact_text("（`DEMO_MAX_TOKENS=4096`，來源：測試設定）")
    self.assertEqual(out, "（`DEMO_MAX_TOKENS=4096`，來源：測試設定）")
    # 真正的憑證值仍要遮，缺口不能靠放寬這些規則來補。
    self.assertEqual(mod.redact_text("TOKEN=D3moCredential42"), "TOKEN=[REDACTED]")
    self.assertEqual(mod.redact_text("RECOVERY_TOKENS=58294173"), "RECOVERY_TOKENS=[REDACTED]")
    # 在地化郵件驗證碼落在下一個 AX 列：2f0afc7 補上後現行會遮（原改動 4a1f8db 漏掉）。
    tree = "\t\t\t20 text 輸入驗證程式碼：\n\t\t\t21 text 582941\n\t\t\t22 text 帳戶說明"
    text = mod.redact_obj({"type": "tool_result", "content": [{"type": "text", "text": tree}]})["content"][0]["text"]
    self.assertIn("21 text [REDACTED]", text)
    self.assertIn("22 text 帳戶說明", text)


def analysis_with_media(media):
  return openai(
    json.dumps(
      {"continuity": "next", "findings": [], "limitations": [], "media": media},
      ensure_ascii=False,
    )
  )


if __name__ == "__main__":
  unittest.main(verbosity=2)
