#!/usr/bin/env python3
"""session-audit 的規則違反只讀查詢，以及寫入摩擦檔前的管道分工。

跑法：python3 scripts/local-analysis/session-audit-rule-query.test.py
資料庫 schema 與規則身分由 session-audit 自己產生（見 session-audit-rule-fixture.py），列內容逐筆手寫。
不讀正式 state、摩擦檔或累積庫。
"""

import contextlib
import importlib.util
import io
import json
import os
import random
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).parent
AUDIT = HERE / "session-audit.py"
STORE = HERE / "retro-store.py"

_spec = importlib.util.spec_from_file_location("rule_fixture", HERE / "session-audit-rule-fixture.py")
fixture_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fixture_module)

EFFECTIVE = "2026-10-10T00:00:00Z"

RULES = {
  "CLAUDE.md": (
    "# 全域設定\n\n## 程式碼風格\n\n"
    "- ALPHA_RULE 使用 ?? 而非 || 做 value fallback\n"
    "- BETA_RULE 使用 2 空格縮排\n"
  ),
  "rules/common/search.md": "# Search\n\n- GAMMA_RULE 大目錄搜尋要排除目錄\n",
}


def epoch(stamp):
  return datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()


def stamps(day, count):
  # 同一天內每行相隔一小時。
  return [f"2026-10-{day:02d}T{hour:02d}:00:00Z" for hour in range(1, count + 1)]


class QueryBase(unittest.TestCase):
  def setUp(self):
    self.tmp = tempfile.TemporaryDirectory()
    self.addCleanup(self.tmp.cleanup)
    self.root = Path(self.tmp.name)
    self.fx = fixture_module.RuleFixture(self.root)
    self.c0 = self.fx.commit_rules(RULES, "2026-09-01T00:00:00+00:00")
    self.env = os.environ.copy()
    self.env["HOME"] = str(self.root / "home")

  def audit(self, *args, code=0):
    done = subprocess.run(
      [sys.executable, str(AUDIT), *map(str, args)], capture_output=True, text=True, env=self.env
    )
    self.assertEqual(done.returncode, code, done.stdout + done.stderr)
    return done

  def query(self, path, quote, since=EFFECTIVE, code=0):
    done = self.audit(
      "rule-violations", "--state", self.fx.state, "--rules-repo", self.fx.rules_repo, "--retro-store", self.root / "no-retro-store",
      "--rule-path", path, "--rule-quote", quote, "--since", since, code=code,
    )
    return json.loads(done.stdout) if code == 0 else done.stderr


def audit_module():
  spec = importlib.util.spec_from_file_location("session_audit_under_test", AUDIT)
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


class RetroEvidenceScopeTest(QueryBase):
  """對不到現行規則的 Retro 觀察，不得連累其他規則。"""

  ALPHA = "- ALPHA_RULE 使用 ?? 而非 || 做 value fallback"
  BETA = "- BETA_RULE 使用 2 空格縮排"

  def anchor(self, change, quote):
    return {"change_id": change, "path": str(self.fx.rules_repo / "CLAUDE.md"), "quote": quote, "effective_at": EFFECTIVE}

  def seen(self, change, number, session):
    return [{
      "id": f"observation:{change}-{number}", "observation_id": f"{change}-{number}", "change_id": change,
      "event_time": f"2026-10-12T0{number}:00:00Z", "event_key": f"call-{change}-{number}", "session": session,
      "loaded": "loaded", "basis": "instructions_attachment", "outcome": "recurrence",
      "evidence": {"session": session, "source_line": number, "quote": "原文"},
    }]

  def ask(self, quote, anchors, observations, incomplete=()):
    module = audit_module()
    payload = json.dumps({"anchors": anchors, "observations": observations, "incomplete_batches": list(incomplete)})
    real = module.subprocess.run

    def run(command, *args, **kwargs):
      if any(str(part).endswith("retro-store.py") for part in command):
        return subprocess.CompletedProcess(command, 0, payload, "")
      return real(command, *args, **kwargs)

    out = io.StringIO()
    argv = ["session-audit.py", "rule-violations", "--state", str(self.root / "no-state"), "--rules-repo", str(self.fx.rules_repo),
            "--rule-path", str(self.fx.rules_repo / "CLAUDE.md"), "--rule-quote", quote, "--since", EFFECTIVE]
    with mock.patch.object(module.subprocess, "run", run), mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(out):
      self.assertIn(module.main(), (0, None))
    return json.loads(out.getvalue())

  def alpha(self):
    return [self.anchor("alpha", self.ALPHA)], [self.seen("alpha", n, f"s{n}") for n in (1, 2, 3)]

  def test_observations_of_a_rewritten_rule_do_not_block_other_rules(self):
    anchors, seen = self.alpha()
    anchors.append(self.anchor("old", "- 早就改寫掉的舊條文"))
    seen += [self.seen("old", 4, "s4"), self.seen("no-anchor", 5, "s5")]
    out = self.ask(self.ALPHA, anchors, seen)
    self.assertEqual((out["status"], out["violating_sessions"]), ("partial", 3))
    self.assertEqual(out["retro_evidence"]["problems"], [])
    self.assertEqual(out["skipped_observations"], 2)

  def test_fragment_observations_hold_back_only_the_rule_they_touch(self):
    anchors, seen = self.alpha()
    anchors.append(self.anchor("piece", "BETA_RULE 使用"))
    seen.append(self.seen("piece", 4, "s4"))
    self.assertEqual(self.ask(self.ALPHA, anchors, seen)["status"], "partial")
    beta = self.ask(self.BETA, anchors, seen)
    self.assertEqual((beta["status"], beta["violating_sessions"]), ("needs_review", None))
    self.assertEqual(beta["retro_evidence"]["problems"], ["unresolved-rule-observation:piece-4"])

  def test_fragment_observations_from_before_the_change_are_ignored(self):
    anchors, seen = self.alpha()
    anchors.append(self.anchor("piece", "ALPHA_RULE 使用"))
    seen.append([{**self.seen("piece", 4, "s4")[0], "event_time": "2026-10-01T00:00:00Z"}])
    self.assertEqual(self.ask(self.ALPHA, anchors, seen)["status"], "partial")

  def test_half_ingested_store_still_needs_review(self):
    out = self.ask(self.ALPHA, *self.alpha(), incomplete=["run-1"])
    self.assertEqual((out["status"], out["violating_sessions"]), ("needs_review", None))


class SinglePassLookupTest(unittest.TestCase):
  """每場只讀一次段落的寫法，要和原本逐列子查詢的結果逐筆相同。"""

  def setUp(self):
    self.audit = audit_module()

  def test_segment_lookups_match_the_correlated_sql(self):
    rng = random.Random(20261225)
    for _ in range(40):
      db = sqlite3.connect(":memory:")
      self.addCleanup(db.close)
      db.row_factory = sqlite3.Row
      db.execute("CREATE TABLE segments (inode TEXT, generation INTEGER, doc_start INTEGER, line INTEGER, role TEXT, tool_use_id TEXT)")
      db.execute("CREATE TABLE windows (inode TEXT, generation INTEGER, doc_start INTEGER, doc_end INTEGER)")
      db.execute("CREATE TABLE tags (inode TEXT, generation INTEGER, source_line INTEGER)")
      pick = lambda: (rng.choice("ab"), rng.randrange(2))
      db.executemany("INSERT INTO segments VALUES (?,?,?,?,?,?)", [
        (*pick(), rng.randrange(60), rng.randrange(1, 15), rng.choice(["assistant", "user"]), rng.choice(["", "-", "t1", "t2", "t3"]))
        for _ in range(rng.randrange(50))])
      db.executemany("INSERT INTO windows VALUES (?,?,?,?)", [
        (*pick(), start := rng.randrange(60), start + rng.randrange(25)) for _ in range(12)])
      db.executemany("INSERT INTO tags VALUES (?,?,?)", [(*pick(), rng.randrange(1, 16)) for _ in range(12)])
      windows = db.execute("""SELECT *, (SELECT MAX(line) FROM segments s WHERE s.inode = w.inode AND s.generation = w.generation
        AND s.doc_start >= w.doc_start AND s.doc_start < w.doc_end) AS expected FROM windows w""").fetchall()
      self.assertEqual(self.audit.window_last_lines(db, windows), [row["expected"] for row in windows])
      tags = db.execute("""SELECT *, (SELECT GROUP_CONCAT(DISTINCT s.tool_use_id) FROM segments s WHERE s.inode = t.inode
          AND s.generation = t.generation AND s.line = t.source_line AND s.tool_use_id NOT IN ('', '-')) AS ids,
        (SELECT MIN(a.line) FROM segments a WHERE a.inode = t.inode AND a.generation = t.generation AND a.role = 'assistant'
          AND a.tool_use_id NOT IN ('', '-') AND a.tool_use_id IN (SELECT c.tool_use_id FROM segments c WHERE c.inode = t.inode
            AND c.generation = t.generation AND c.line = t.source_line) HAVING COUNT(DISTINCT a.line) = 1) AS call_line
        FROM tags t""").fetchall()
      expected = [(sorted(row["ids"].split(",")) if row["ids"] else [], row["call_line"]) for row in tags]
      self.assertEqual(self.audit.cited_calls(db, tags), expected)

  def test_line_times_take_the_nearest_readable_timestamp(self):
    def reference(lines, wanted):
      moments = []
      for line in lines:
        try:
          obj = json.loads(line)
        except ValueError:
          obj = None
        moments.append(self.audit.parse_time(obj.get("timestamp")) if isinstance(obj, dict) else None)
      found = {}
      for number in set(wanted):
        if number > len(lines):
          continue
        before = [m for m in moments[:number] if m is not None]
        after = [m for m in moments[number:] if m is not None]
        if before or after:
          found[number] = before[-1] if before else after[0]
      return found

    rng = random.Random(7)
    self.audit.TIMESTAMP_LINES_HELD = 3
    with tempfile.TemporaryDirectory() as folder:
      path = Path(folder) / "session.jsonl"
      for _ in range(200):
        lines = []
        for n in range(rng.randrange(1, 25)):
          stamp = f"2026-10-11T{n % 24:02d}:00:00Z"
          lines.append(rng.choice([
            json.dumps({"timestamp": stamp}), json.dumps({"timestamp": None}), json.dumps({"timestamp": "bad"}),
            '{"timestamp": broken', json.dumps({"nested": {"timestamp": stamp}}), json.dumps(["timestamp"]), "{}"]))
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        wanted = [rng.randrange(1, len(lines) + 3) for _ in range(rng.randrange(1, 6))]
        self.assertEqual(self.audit.line_times(path, wanted), reference(lines, wanted), (lines, wanted))


ALPHA_QUOTE = "ALPHA_RULE 使用 ?? 而非 || 做 value fallback"
BETA_QUOTE = "BETA_RULE 使用 2 空格縮排"


class RuleQueryTest(QueryBase):
  def test_counts_distinct_sessions_with_pointers_and_coverage(self):
    fx, c0 = self.fx, self.c0
    fx.add_session("s1", stamps(11, 2), c0, [("ALPHA_RULE", 2, "ALPHA_VIOL_S1")], mtime=epoch("2026-10-11T03:00:00Z"))
    fx.add_session("s2", stamps(12, 3), c0, [("ALPHA_RULE", 1, "ALPHA_VIOL_S2A"), ("ALPHA_RULE", 3, "ALPHA_VIOL_S2B")], mtime=epoch("2026-10-12T05:00:00Z"))
    fx.add_session("s3", stamps(13, 1), c0, [("BETA_RULE", 1, "BETA_VIOL_S3")], mtime=epoch("2026-10-13T02:00:00Z"))
    fx.add_session("s4", stamps(14, 1), c0, [], mtime=epoch("2026-10-14T02:00:00Z"))
    # 絕對路徑（累積庫的錨點長這樣）與相對路徑要得到同一個答案。
    out = self.query(str(fx.rules_repo / "CLAUDE.md"), ALPHA_QUOTE)
    self.assertEqual(out["command"], "rule-violations")
    self.assertTrue(out["found"])
    self.assertEqual(out["status"], "analyzed")
    self.assertEqual(out["violating_sessions"], 2)
    pointers = [(item["session_id"], item["line"], item["event_time"], item["quote"]) for item in out["violations"]]
    self.assertEqual(
      pointers,
      [
        ("s1", 2, "2026-10-11T02:00:00Z", "ALPHA_VIOL_S1"),
        ("s2", 1, "2026-10-12T01:00:00Z", "ALPHA_VIOL_S2A"),
        ("s2", 3, "2026-10-12T03:00:00Z", "ALPHA_VIOL_S2B"),
      ],
    )
    for item in out["violations"]:
      self.assertRegex(item["source_ref"], rf"^session:{item['session_id']}#{item['line']}:[0-9a-f]{{16}}$")
    self.assertEqual(out["coverage"], {"sessions": 4, "latest": "2026-10-14T01:00:00Z"})
    again = self.query("CLAUDE.md", ALPHA_QUOTE)
    self.assertEqual(again, out)

  def test_other_rules_under_the_same_heading_are_not_counted(self):
    fx, c0 = self.fx, self.c0
    fx.add_session("a1", stamps(11, 1), c0, [("ALPHA_RULE", 1, "ALPHA_VIOL")], mtime=epoch("2026-10-11T03:00:00Z"))
    fx.add_session("b1", stamps(12, 1), c0, [("BETA_RULE", 1, "BETA_VIOL_1")], mtime=epoch("2026-10-12T03:00:00Z"))
    fx.add_session("b2", stamps(13, 1), c0, [("BETA_RULE", 1, "BETA_VIOL_2")], mtime=epoch("2026-10-13T03:00:00Z"))
    alpha = self.query("CLAUDE.md", ALPHA_QUOTE)
    beta = self.query("CLAUDE.md", BETA_QUOTE)
    self.assertEqual([item["quote"] for item in alpha["violations"]], ["ALPHA_VIOL"])
    # 對照：同一條查詢對另一條規則，回的是另一條規則自己的違反。
    self.assertEqual([item["quote"] for item in beta["violations"]], ["BETA_VIOL_1", "BETA_VIOL_2"])
    self.assertEqual((alpha["violating_sessions"], beta["violating_sessions"]), (1, 2))

  def test_filters_by_each_violation_event_time_not_session_start(self):
    fx, c0 = self.fx, self.c0
    # 長 session：從生效前開始，第 2 行（生效前）與第 4 行（生效後）各違反一次，只該算第 4 行。
    fx.add_session(
      "long", ["2026-09-30T01:00:00Z", "2026-10-05T01:00:00Z", "2026-10-12T01:00:00Z", "2026-10-15T01:00:00Z"], c0,
      [("ALPHA_RULE", 2, "ALPHA_BEFORE"), ("ALPHA_RULE", 4, "ALPHA_AFTER")], mtime=epoch("2026-10-15T02:00:00Z"),
    )
    # 整場都在生效前：不算，也不算覆蓋。
    fx.add_session("early", ["2026-10-01T01:00:00Z", "2026-10-02T01:00:00Z"], c0, [("ALPHA_RULE", 1, "ALPHA_EARLY")], mtime=epoch("2026-10-03T00:00:00Z"))
    # 對照：生效後才開始的 session 照算。
    fx.add_session("late", stamps(16, 1), c0, [("ALPHA_RULE", 1, "ALPHA_LATE")], mtime=epoch("2026-10-16T02:00:00Z"))
    out = self.query("CLAUDE.md", ALPHA_QUOTE)
    self.assertEqual([item["quote"] for item in out["violations"]], ["ALPHA_AFTER", "ALPHA_LATE"])
    self.assertEqual(out["violating_sessions"], 2)
    self.assertEqual(out["coverage"]["sessions"], 2)
    # 起始時間移到 10-14：長 session 第 4 行仍在，生效後的 late 也在；移到 10-16T00：只剩 late。
    self.assertEqual(self.query("CLAUDE.md", ALPHA_QUOTE, since="2026-10-16T00:00:00Z")["violating_sessions"], 1)

  def test_zero_coverage_says_not_analyzed_instead_of_zero_violations(self):
    fx, c0 = self.fx, self.c0
    fx.add_session("s1", stamps(11, 1), c0, [], mtime=epoch("2026-10-11T03:00:00Z"))
    silent = self.query("CLAUDE.md", ALPHA_QUOTE, since="2027-01-01T00:00:00Z")
    self.assertTrue(silent["found"])
    self.assertEqual(silent["status"], "not_analyzed")
    self.assertEqual(silent["label"], "尚未分析")
    self.assertIsNone(silent["violating_sessions"])
    self.assertEqual(silent["coverage"], {"sessions": 0, "latest": None})
    # 對照：有覆蓋、沒有違反，是真的零違反。
    covered = self.query("CLAUDE.md", ALPHA_QUOTE)
    self.assertEqual(covered["status"], "analyzed")
    self.assertEqual(covered["violating_sessions"], 0)
    self.assertEqual(covered["violations"], [])
    self.assertEqual(covered["coverage"]["sessions"], 1)
  def test_file_touched_after_since_but_analyzed_only_before_since_is_not_coverage(self):
    fx, c0 = self.fx, self.c0
    # 事件全在生效前、檔案 mtime 卻晚於生效日：規則分析覆蓋的是舊內容，不能當成生效後的覆蓋。
    fx.add_session("old-events", ["2026-10-01T01:00:00Z", "2026-10-01T02:00:00Z"], c0, [], mtime=epoch("2026-10-12T03:00:00Z"))
    out = self.query("CLAUDE.md", ALPHA_QUOTE)
    self.assertEqual(out["status"], "not_analyzed")
    self.assertIsNone(out["violating_sessions"])
    self.assertEqual(out["coverage"], {"sessions": 0, "latest": None})

  def test_appended_segment_without_rule_tags_does_not_make_old_coverage_count(self):
    fx, c0 = self.fx, self.c0
    # 10-01 的舊段落完成規則分析；追加的 10-15 段落回覆缺 rule_tags，所以沒有覆蓋列。
    fx.add_session(
      "appended", ["2026-10-01T01:00:00Z", "2026-10-01T02:00:00Z", "2026-10-15T01:00:00Z"], c0, [],
      covered=2, mtime=epoch("2026-10-15T02:00:00Z"),
    )
    out = self.query("CLAUDE.md", ALPHA_QUOTE)
    self.assertEqual(out["status"], "not_analyzed")
    self.assertEqual(out["coverage"], {"sessions": 0, "latest": None})
    # 對照：同一份資料以 10-01 為起點，舊段落的覆蓋就算數，最新覆蓋時間是舊段落最後一行。
    earlier = self.query("CLAUDE.md", ALPHA_QUOTE, since="2026-10-01T00:00:00Z")
    self.assertEqual(earlier["status"], "analyzed")
    self.assertEqual(earlier["coverage"], {"sessions": 1, "latest": "2026-10-01T02:00:00Z"})

  def test_coverage_counts_sessions_not_source_files(self):
    fx, c0 = self.fx, self.c0
    fx.add_session("main", stamps(11, 2), c0, [("ALPHA_RULE", 1, "ALPHA_MAIN")], mtime=epoch("2026-10-11T03:00:00Z"))
    fx.add_session(
      "main/subagents/agent-one", stamps(12, 2), c0, [("ALPHA_RULE", 2, "ALPHA_SUB")],
      mtime=epoch("2026-10-12T03:00:00Z"), session_id="main",
    )
    out = self.query("CLAUDE.md", ALPHA_QUOTE)
    self.assertEqual(out["violating_sessions"], 1)
    self.assertEqual(out["coverage"]["sessions"], 1)
    self.assertEqual(out["coverage"]["latest"], "2026-10-12T02:00:00Z")

  def test_sessions_that_loaded_a_version_without_the_paragraph_are_not_coverage(self):
    fx = self.fx
    old = fx.commit_rules({"CLAUDE.md": "# 全域設定\n\n## 程式碼風格\n\n- OLD_RULE 舊規則\n"}, "2026-09-02T00:00:00+00:00")
    new = fx.commit_rules(RULES, "2026-10-09T00:00:00+00:00")
    fx.add_session("old-version", stamps(11, 1), old, [], mtime=epoch("2026-10-11T03:00:00Z"))
    fx.add_session("new-version", stamps(12, 1), new, [], mtime=epoch("2026-10-12T03:00:00Z"))
    out = self.query("CLAUDE.md", ALPHA_QUOTE)
    self.assertEqual(out["coverage"], {"sessions": 1, "latest": "2026-10-12T01:00:00Z"})
    self.assertEqual(out["violating_sessions"], 0)

  def test_paragraph_edited_since_reports_not_found_not_zero(self):
    fx, c0 = self.fx, self.c0
    fx.add_session("s1", stamps(11, 1), c0, [("ALPHA_RULE", 1, "ALPHA_VIOL")], mtime=epoch("2026-10-11T03:00:00Z"))
    edited = RULES["CLAUDE.md"].replace("使用 ?? 而非 ||", "一律使用 ?? 取代 ||")
    fx.commit_rules({"CLAUDE.md": edited}, "2026-10-12T00:00:00+00:00")
    gone = self.query("CLAUDE.md", ALPHA_QUOTE)
    self.assertFalse(gone["found"])
    self.assertEqual(gone["reason"], "rule-not-found")
    self.assertNotIn("violating_sessions", gone)
    self.assertNotIn("violations", gone)
    # 對照：沒被改的 BETA 在同一個 repo 查得到。
    fx.add_session("s2", stamps(13, 1), c0, [("BETA_RULE", 1, "BETA_VIOL")], mtime=epoch("2026-10-13T03:00:00Z"))
    kept = self.query("CLAUDE.md", BETA_QUOTE)
    self.assertTrue(kept["found"])
    self.assertEqual(kept["violating_sessions"], 1)
    # 路徑不對也是找不到，不是零。
    self.assertEqual(self.query("rules/common/search.md", BETA_QUOTE)["reason"], "rule-not-found")

  def test_output_never_carries_the_audit_rule_identity(self):
    fx, c0 = self.fx, self.c0
    fx.add_session("s1", stamps(11, 1), c0, [("ALPHA_RULE", 1, "ALPHA_VIOL")], mtime=epoch("2026-10-11T03:00:00Z"))
    rule_id = fx.rule_at(c0, "ALPHA_RULE")["id"]
    done = self.audit(
      "rule-violations", "--state", fx.state, "--rules-repo", fx.rules_repo, "--retro-store", self.root / "no-retro-store",
      "--rule-path", "CLAUDE.md", "--rule-quote", ALPHA_QUOTE, "--since", EFFECTIVE,
    )
    self.assertFalse(rule_id in done.stdout, "輸出不帶 session-audit 的規則 id")
    self.assertTrue("ALPHA_VIOL" in done.stdout, "對照：輸出確實帶了這筆違反")

  def test_violation_whose_event_time_cannot_be_read_is_counted_apart_not_by_session_start(self):
    fx, c0 = self.fx, self.c0
    gone = fx.add_session("gone", stamps(12, 1), c0, [("ALPHA_RULE", 1, "ALPHA_GONE")], mtime=epoch("2026-10-12T03:00:00Z"))
    fx.add_session("here", stamps(13, 1), c0, [("ALPHA_RULE", 1, "ALPHA_HERE")], mtime=epoch("2026-10-13T03:00:00Z"))
    gone.unlink()
    out = self.query("CLAUDE.md", ALPHA_QUOTE)
    self.assertEqual([item["quote"] for item in out["violations"]], ["ALPHA_HERE"])
    self.assertEqual((out["violating_sessions"], out["unresolved_time"]), (1, 1))

  def test_quote_matching_two_rules_is_ambiguous_not_a_guess(self):
    out = self.query("CLAUDE.md", "使用")
    self.assertFalse(out["found"])
    self.assertEqual(out["reason"], "rule-ambiguous")
    # 對照：能唯一對上的原文照常解析。
    self.assertTrue(self.query("CLAUDE.md", "ALPHA_RULE")["found"])

  def test_colon_parent_splits_subbullets_and_resolves_legacy_merged_rule_id(self):
    fx = self.fx
    nested_md = (
      "# 全域設定\n\n## 工作紀律\n\n"
      "- 宣稱與證據層級對位（hard rule，不要只說「做好了」）：\n"
      "  - SUB_ONE 說「完成」同句附枚舉指令\n"
      "  - SUB_TWO 給出具體數字附計算方式或出處\n"
      "  - SUB_THREE 敘述機制附實測證據\n"
      "- **分類標題僅作群組**：\n"
      "  - CAT_PERSONAL 個人倉庫直推\n"
      "  - CAT_WORK 公司倉庫先問\n"
      "- 上游貢獻公開前先走三步（非冒號結尾程序不拆子項）\n"
      "  1. STEP_BUNDLE 先打包\n"
      "  2. STEP_REVIEW 再送審\n"
    )
    c_nested = fx.commit_rules({"CLAUDE.md": nested_md}, "2026-10-08T00:00:00+00:00")
    loaded = fx.audit.load_rules(str(fx.rules_repo), c_nested)
    texts = [r["text"] for r in loaded["labels"].values()]
    self.assertTrue(any(t.startswith("- 宣稱與證據層級對位（hard rule") for t in texts))
    sub_rules = [r for r in loaded["labels"].values() if "[宣稱與證據層級對位]" in r["text"]]
    self.assertEqual(len(sub_rules), 3)
    self.assertEqual(len({r["id"] for r in sub_rules}), 3)
    # 純群組標題不另外生出空殼母規則，只生出帶前綴的兩個子項
    cat_rules = [r for r in loaded["labels"].values() if "[分類標題僅作群組]" in r["text"]]
    self.assertEqual(len(cat_rules), 2)
    self.assertFalse(any(t == "- **分類標題僅作群組**：" for t in texts))
    # 非冒號結尾的多步程序保持合併為單一規則
    proc_rules = [r for r in loaded["labels"].values() if "STEP_BUNDLE" in r["text"]]
    self.assertEqual(len(proc_rules), 1)
    self.assertIn("STEP_REVIEW", proc_rules[0]["text"])

    # 各子項違反獨立計數，且帶縮排原行引文也能對回該子項
    fx.add_session("s-sub1", stamps(11, 1), c_nested, [("SUB_ONE", 1, "HIT_SUB_ONE")], mtime=epoch("2026-10-11T03:00:00Z"))
    fx.add_session("s-sub2", stamps(12, 1), c_nested, [("SUB_TWO", 1, "HIT_SUB_TWO")], mtime=epoch("2026-10-12T03:00:00Z"))
    q1 = self.query("CLAUDE.md", "  - SUB_ONE 說「完成」同句附枚舉指令")
    q2 = self.query("CLAUDE.md", "SUB_TWO 給出具體數字附計算方式或出處")
    self.assertEqual([v["quote"] for v in q1["violations"]], ["HIT_SUB_ONE"])
    self.assertEqual([v["quote"] for v in q2["violations"]], ["HIT_SUB_TWO"])

    # 歷史資料庫中殘留舊版合併 rule_id 時，rule_text 與 apply_rule_violations 仍能查回原文而不退回 unknown
    self.assertEqual(len(loaded["legacy_labels"]), 2)
    legacy_claim = next(r for r in loaded["legacy_labels"].values() if "SUB_ONE" in r["text"])
    self.assertNotIn(legacy_claim["id"], {r["id"] for r in loaded["labels"].values()})
    resolved_old = fx.audit.rule_text(fx.rules_repo, {"commit_sha": c_nested, "rule_id": legacy_claim["id"]})
    self.assertIn("SUB_THREE", resolved_old)
    resolved_new = fx.audit.rule_text(fx.rules_repo, {"commit_sha": c_nested, "rule_id": sub_rules[1]["id"]})
    self.assertIn("[宣稱與證據層級對位] SUB_TWO", resolved_new)
    _merged_doc, fresh_lines, entries_n, _sub_n = fx.audit.apply_rule_violations(
      "## 待折\n",
      [{
        "rule_path": "CLAUDE.md",
        "rule_heading": "全域設定 > 工作紀律",
        "rule_id": legacy_claim["id"],
        "source_ref": "session:legacy#1:0000000000000001",
        "quote": "LEGACY_VIOL_QUOTE",
        "conversation_time": "2026-10-11T01:00:00Z",
        "commit_sha": c_nested,
      }],
      fx.rules_repo,
      "2026-11-14",
    )
    self.assertEqual(entries_n, 1)
    self.assertNotIn('why="unknown"', fresh_lines[0])
    self.assertIn("宣稱與證據層級對位", fresh_lines[0])

  def test_rules_instruction_declares_language_path_and_batch_menu_exemptions(self):
    text = self.fx.audit.RULES_INSTRUCTION
    self.assertIn("中途伴隨工具呼叫的英文過場短句與 subagent 內部過場均豁免繁體中文要求", text)
    self.assertNotIn("此判讀不豁免其他仍適用的語言", text)
    for token in ("遠端／容器內路徑", "已刪除路徑", "私鑰與內部狀態檔", "self-closeout", "/daily-local", "/retro-workflow"):
      self.assertIn(token, text)
    self.assertIn("此判讀不豁免工具操作或程式碼規則", text)


class StoreBase(QueryBase):
  """累積庫只透過 retro-store CLI 建；規則錨點用 backfill 補在改動上，路徑指向臨時規則 repo 的真檔。"""

  def setUp(self):
    super().setUp()
    self.store = self.root / "retro-store"
    self.serial = 0
    packet = self.write_json(
      "packet.json",
      {
        "schema_version": 1,
        "run": {"id": "run-1", "source": "fixture", "status": "complete", "cutoff": EFFECTIVE},
        "issues": [{"id": "issue-1", "title": "Rules are ignored", "related_to": []}],
        "discoveries": [],
        "events": [],
      },
    )
    self.retro("ingest", "--packet", packet, "--apply")
    self.retro(
      "decide", "--issue", "issue-1", "--action", "approve", "--source", self.human("approve it", "2026-10-09T00:00:00Z"),
      "--line", 1, "--quote", "approve it", "--apply",
    )

  def write_json(self, name, value):
    path = self.root / name
    path.write_text(json.dumps(value, ensure_ascii=False))
    return path

  def human(self, text, at):
    self.serial += 1
    path = self.root / f"human-{self.serial}.jsonl"
    path.write_text(json.dumps({
      "type": "user", "timestamp": at, "uuid": f"human-{self.serial}",
      "message": {"role": "user", "content": text},
    }, ensure_ascii=False) + "\n")
    return path

  def retro(self, *args, code=0):
    done = subprocess.run(
      [sys.executable, "-I", str(STORE), "--store", str(self.store), *map(str, args)], capture_output=True, text=True
    )
    self.assertEqual(done.returncode, code, done.stdout + done.stderr)
    return json.loads(done.stdout if code == 0 else done.stderr)

  def anchored_change(self, change_id, path, marker, effective_at=EFFECTIVE, kind="always_on_rule"):
    note = self.root / f"{change_id}.txt"
    note.write_text(f"condition for {change_id}\n")
    self.retro(
      "change", "--issue", "issue-1", "--id", change_id, "--effective-at", effective_at, "--source", note,
      "--line", 1, "--quote", f"condition for {change_id}", "--condition", "kept", "--apply",
    )
    full = self.fx.rules_repo / path
    line = self.fx.line_of(path, marker)
    quote = full.read_text().splitlines()[line - 1].lstrip("- ").strip()
    self.retro(
      "backfill", "--change", change_id, "--kind", kind, "--source", full, "--line", line, "--quote", quote, "--apply",
    )
    return {"path": str(full), "line": line, "quote": quote}

  def summary(self):
    return self.retro(
      "list", "--summary", "--audit-state", self.fx.state, "--rules-repo", self.fx.rules_repo
    )["pending_decisions"]

  def hooked(self):
    return {item["rule"]["quote"]: item for item in self.summary()["make_hook"]}

  def violate(self, rule_marker, names, day, quote_prefix=None):
    # 每個名稱一場，各自只在 day 這天違反一次；回傳該規則的所有引文。
    quotes = []
    for index, name in enumerate(names):
      quote = f"{quote_prefix or rule_marker}_{name}"
      self.fx.add_session(
        name, stamps(day, 2), self.c0, [(rule_marker, 1, quote)], mtime=epoch(f"2026-10-{day:02d}T05:00:00Z")
      )
      quotes.append(quote)
    return quotes


class MakeHookProposalTest(StoreBase):
  def test_three_sessions_after_the_change_propose_a_hook_and_two_do_not(self):
    alpha = self.anchored_change("c-alpha", "CLAUDE.md", "ALPHA_RULE")
    beta = self.anchored_change("c-beta", "CLAUDE.md", "BETA_RULE")
    alpha_quotes = self.violate("ALPHA_RULE", ["a1", "a2", "a3"], 12)
    self.violate("BETA_RULE", ["b1", "b2"], 13)
    before = (self.store / "records.jsonl").read_bytes()
    listed = self.hooked()
    self.assertEqual(set(listed), {alpha["quote"]})
    item = listed[alpha["quote"]]
    self.assertEqual(item["rule"], {"path": alpha["path"], "quote": alpha["quote"]})
    self.assertEqual(item["change_id"], "c-alpha")
    self.assertEqual((item["violating_sessions"], item["since"]), (3, EFFECTIVE))
    pointers = [entry["source_ref"] for entry in item["evidence"]]
    self.assertGreaterEqual(len(pointers), 3)
    for quote in alpha_quotes:
      self.assertTrue(any(entry["quote"] == quote for entry in item["evidence"]), quote)
    for entry in item["evidence"]:
      self.assertRegex(entry["source_ref"], r"^session:a[123]#1:[0-9a-f]{16}$")
    # 只提出，不自動建立任何東西：累積庫位元組不變，也沒有提議決策。
    self.assertEqual((self.store / "records.jsonl").read_bytes(), before)
    self.assertEqual([row for row in self.rows() if row["type"] == "proposal_decision"], [])
    # 對照：第 3 場進來，BETA 才被提出。
    self.violate("BETA_RULE", ["b3"], 14)
    self.assertEqual(set(self.hooked()), {alpha["quote"], beta["quote"]})

  def rows(self):
    return [json.loads(line) for line in (self.store / "records.jsonl").read_text().splitlines() if line.strip()]

  def test_rejection_restarts_the_count_from_the_rejection_time(self):
    alpha = self.anchored_change("c-alpha", "CLAUDE.md", "ALPHA_RULE")
    self.violate("ALPHA_RULE", ["a1", "a2", "a3"], 12)
    self.assertEqual(set(self.hooked()), {alpha["quote"]})
    rejected_at = "2026-10-14T00:00:00Z"
    self.retro(
      "proposal", "--kind", "make_hook", "--decision", "rejected", "--rule-path", alpha["path"],
      "--rule-line", alpha["line"], "--rule-quote", alpha["quote"],
      "--source", self.human("no hook for that", rejected_at), "--line", 1, "--quote", "no hook for that", "--apply",
    )
    self.assertEqual(self.hooked(), {}, "拒絕前的 3 場不再算")
    # 拒絕之後只有 2 場（其中一場是拒絕前就開始的長 session，違反發生在拒絕之後）。
    self.violate("ALPHA_RULE", ["a4"], 15)
    self.fx.add_session(
      "long", ["2026-10-13T01:00:00Z", "2026-10-16T01:00:00Z"], self.c0, [("ALPHA_RULE", 2, "ALPHA_AFTER_REJECT")],
      mtime=epoch("2026-10-16T02:00:00Z"),
    )
    self.assertEqual(self.hooked(), {}, "拒絕後 2 場不提")
    # 第 3 場進來：從拒絕時間重算，剛好滿 3。
    self.fx.add_session("a5", stamps(17, 2), self.c0, [("ALPHA_RULE", 1, "ALPHA_A5")], mtime=epoch("2026-10-17T05:00:00Z"))
    again = self.hooked()
    self.assertEqual(set(again), {alpha["quote"]})
    self.assertEqual((again[alpha["quote"]]["violating_sessions"], again[alpha["quote"]]["since"]), (3, rejected_at))

  def test_a_hook_proposal_the_user_accepted_leaves_the_list(self):
    alpha = self.anchored_change("c-alpha", "CLAUDE.md", "ALPHA_RULE")
    self.violate("ALPHA_RULE", ["a1", "a2", "a3"], 12)
    self.assertEqual(set(self.hooked()), {alpha["quote"]})
    self.retro(
      "proposal", "--kind", "make_hook", "--decision", "accepted", "--rule-path", alpha["path"],
      "--rule-line", alpha["line"], "--rule-quote", alpha["quote"],
      "--source", self.human("yes make the hook", "2026-10-14T00:00:00Z"), "--line", 1, "--quote", "yes make the hook", "--apply",
    )
    self.assertEqual(self.hooked(), {})

  def test_without_audit_flags_the_list_says_the_query_did_not_run(self):
    self.anchored_change("c-alpha", "CLAUDE.md", "ALPHA_RULE")
    plain = self.retro("list", "--summary")["pending_decisions"]
    self.assertEqual(plain["make_hook"], [])
    self.assertEqual(plain["make_hook_unchecked"], [{"reason": "audit-state-not-given"}])
    # 對照：給了旗標且有分析過的 session，這個欄位變成空清單（沒有查不到的項目）。
    self.fx.add_session("s1", stamps(11, 1), self.c0, [], mtime=epoch("2026-10-11T03:00:00Z"))
    self.assertEqual(self.summary()["make_hook_unchecked"], [])

  def test_rule_that_cannot_be_resolved_or_has_no_coverage_is_listed_as_unchecked_not_dropped(self):
    gone = self.anchored_change("c-beta", "CLAUDE.md", "BETA_RULE")
    gamma = self.anchored_change("c-gamma", "rules/common/search.md", "GAMMA_RULE")
    # BETA 之後被改寫；GAMMA 還沒有任何 session 分析過。
    self.fx.commit_rules({"CLAUDE.md": RULES["CLAUDE.md"].replace("使用 2 空格縮排", "一律縮排 2 格")}, "2026-10-12T00:00:00+00:00")
    unchecked = {item["rule"]["quote"]: item["reason"] for item in self.summary()["make_hook_unchecked"]}
    self.assertEqual(unchecked, {gone["quote"]: "rule-not-found", gamma["quote"]: "not-analyzed"})
    self.assertEqual(self.summary()["make_hook"], [])
    # 對照：GAMMA 有 session 分析過、只是沒違反，就不再是未查項目，也不是提議。
    self.fx.add_session("s1", stamps(13, 1), self.c0, [], mtime=epoch("2026-10-13T03:00:00Z"))
    after = {item["rule"]["quote"]: item["reason"] for item in self.summary()["make_hook_unchecked"]}
    self.assertEqual(after, {gone["quote"]: "rule-not-found"})
    self.assertEqual(self.summary()["make_hook"], [])


class FrictionRoutingTest(StoreBase):
  FRICTION = "# 摩擦\n\n## 待折\n\n- 2026-01-01 old pending item\n\n## 休眠\n\n## 已折／已否決\n\n- 2026-01-02 old closed item\n"

  def promote(self, store=None):
    friction = self.root / "friction"
    friction.mkdir(exist_ok=True)
    target = friction / "workflow-general.md"
    if not target.exists():
      target.write_text(self.FRICTION)
    done = self.audit(
      "promote", "--state", self.fx.state, "--friction-root", friction, "--rules-repo", self.fx.rules_repo,
      "--retro-store", store or self.store,
    )
    return json.loads(done.stdout), target.read_text()

  def seed(self):
    # 同一標題下兩條規則各 3 場違反；只有 ALPHA 做過改動。
    self.violate("ALPHA_RULE", ["a1", "a2", "a3"], 12)
    self.violate("BETA_RULE", ["b1", "b2", "b3"], 13)

  def test_rules_with_a_change_anchor_are_skipped_and_others_are_written(self):
    alpha = self.anchored_change("c-alpha", "CLAUDE.md", "ALPHA_RULE")
    self.seed()
    out, text = self.promote()
    self.assertEqual((out["rule_entries"], out["rule_sublines"]), (1, 3), out)
    self.assertTrue("BETA_RULE" in text)
    self.assertTrue("BETA_RULE_b1" in text)
    self.assertFalse("ALPHA_RULE" in text, "有改動錨點的規則不進摩擦檔")
    # 同一條規則不會同時在兩邊：它在待決定清單。
    self.assertEqual(set(self.hooked()), {alpha["quote"]})
    # 對照：沒有任何改動錨點時，同一份資料兩條規則都寫進去。
    fresh = self.root / "empty-store"
    friction_before = self.root / "friction" / "workflow-general.md"
    friction_before.write_text(self.FRICTION)
    out2, text2 = self.promote(store=fresh)
    self.assertEqual((out2["rule_entries"], out2["rule_sublines"]), (2, 6), out2)
    self.assertTrue("ALPHA_RULE" in text2 and "BETA_RULE" in text2)

  def test_existing_friction_entries_stay_put_and_get_no_new_sublines_for_skipped_rules(self):
    self.anchored_change("c-alpha", "CLAUDE.md", "ALPHA_RULE")
    self.seed()
    first, _ = self.promote(store=self.root / "empty-store")
    self.assertEqual(first["rule_entries"], 2)
    friction = self.root / "friction" / "workflow-general.md"
    before = friction.read_text()
    self.violate("ALPHA_RULE", ["a4"], 14)
    self.violate("BETA_RULE", ["b4"], 14)
    out, after = self.promote()
    # ALPHA 現在有改動錨點：不再追加，舊條目與舊子行原樣留著；BETA 照常追加一條子行。
    self.assertEqual((out["rule_entries"], out["rule_sublines"]), (0, 1), out)
    old = before.splitlines()
    cursor = 0
    for line in after.splitlines():
      if cursor < len(old) and line == old[cursor]:
        cursor += 1
    self.assertEqual(cursor, len(old), "舊行都還在且順序不變")
    self.assertTrue("ALPHA_RULE_a1" in after and not "ALPHA_RULE_a4" in after)
    self.assertTrue("BETA_RULE_b4" in after)

  def test_unreadable_store_withholds_rule_entries_instead_of_writing_them_twice(self):
    self.anchored_change("c-alpha", "CLAUDE.md", "ALPHA_RULE")
    self.seed()
    (self.store / "records.jsonl").write_text("not json\n")
    out, text = self.promote()
    self.assertEqual(out["rules_withheld"], "retro-store-unreadable")
    self.assertFalse("ALPHA_RULE" in text or "BETA_RULE" in text)
    # 對照：庫正常時同一份資料會寫入規則條目。
    (self.store / "records.jsonl").unlink()
    out2, text2 = self.promote(store=self.root / "empty-store")
    self.assertNotIn("rules_withheld", out2)
    self.assertTrue("BETA_RULE" in text2)


class LoadRulesBatchRegressionTest(unittest.TestCase):
  def _load_module(self):
    import importlib.util

    spec = importlib.util.spec_from_file_location("session_audit_mod", str(AUDIT))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

  def test_historical_rosters_respects_git_timeout_on_hanging_cat_file(self):
    import shutil
    import tempfile
    import time

    mod = self._load_module()
    real_git = shutil.which("git")
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      repo = root / "repo"
      (repo / "rules/common").mkdir(parents=True)
      subprocess.run([real_git, "init", "-q", str(repo)], check=True)
      subprocess.run([real_git, "-C", str(repo), "config", "user.email", "t@t.t"], check=True)
      subprocess.run([real_git, "-C", str(repo), "config", "user.name", "t"], check=True)
      (repo / "CLAUDE.md").write_text("# Root\n- Always verify things properly\n")
      subprocess.run([real_git, "-C", str(repo), "add", "."], check=True)
      subprocess.run([real_git, "-C", str(repo), "commit", "-q", "-m", "c1"], check=True)
      sha = subprocess.check_output([real_git, "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
      shim_dir = root / "shim"
      shim_dir.mkdir()
      shim = shim_dir / "git"
      shim.write_text(f'#!/bin/bash\nfor a in "$@"; do if [ "$a" = "cat-file" ] || [ "$a" = "ls-tree" ]; then sleep 20; fi; done\nexec "{real_git}" "$@"\n')
      shim.chmod(0o755)
      old_path = os.environ.get("PATH", "")
      old_timeout = mod.GIT_TIMEOUT_SECONDS
      try:
        os.environ["PATH"] = f"{shim_dir}:{old_path}"
        mod.GIT_TIMEOUT_SECONDS = 1
        t0 = time.monotonic()
        rows = list(mod.historical_rule_rosters(str(repo), [sha]))
        elapsed = time.monotonic() - t0
      finally:
        os.environ["PATH"] = old_path
        mod.GIT_TIMEOUT_SECONDS = old_timeout
      self.assertLess(elapsed, 6.0)
      self.assertEqual(rows, [(sha, None)])

  def test_subdir_rules_repo_does_not_silently_read_parent_root_claude_md(self):
    import tempfile

    mod = self._load_module()
    with tempfile.TemporaryDirectory() as td:
      repo = Path(td) / "repo"
      (repo / "nested/rules/common").mkdir(parents=True)
      subprocess.run(["git", "init", "-q", str(repo)], check=True)
      subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t.t"], check=True)
      subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
      (repo / "CLAUDE.md").write_text("# Root\n- Root only rule\n")
      (repo / "nested/rules/common/n.md").write_text("# N\n- Nested rule\n")
      subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
      subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "c1"], check=True)
      sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
      self.assertIsNone(mod.load_rules(str(repo / "nested"), sha))

  def test_loaded_rosters_do_not_alias_mutable_dicts_across_commits(self):
    import tempfile

    mod = self._load_module()
    with tempfile.TemporaryDirectory() as td:
      repo = Path(td) / "repo"
      (repo / "rules/common").mkdir(parents=True)
      subprocess.run(["git", "init", "-q", str(repo)], check=True)
      subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t.t"], check=True)
      subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
      (repo / "CLAUDE.md").write_text("# Root\n- Always verify things properly\n")
      subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
      subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "c1"], check=True)
      sha1 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
      (repo / "bump.txt").write_text("2\n")
      subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
      subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "c2"], check=True)
      sha2 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
      r1 = mod.load_rules(str(repo), sha1)
      r2 = mod.load_rules(str(repo), sha2)
      first_id = next(iter(r1["by_id"]))
      r1["by_id"][first_id]["__mutated__"] = True
      self.assertNotIn("__mutated__", r2["by_id"][first_id])

  def test_streaming_status_preserves_types_empty_state_arg_and_sql_truthy(self):
    import sqlite3
    import tempfile

    mod = self._load_module()
    with tempfile.TemporaryDirectory() as td:
      st = Path(td) / "state"
      st.mkdir()
      conn = mod.connect(st, write=True)
      with conn:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(sources)")]
        row = {
          "inode": 1, "generation": 1, "path": "/a.jsonl", "name": "a.jsonl", "session_id": "s1",
          "mtime_ns": 1, "status": "complete", "included": 1, "classification": "human-main",
          "latest_complete": 1, "limitations": "[]", "excluded_thinking": 0,
        }
        vals = [row.get(c, 0 if c in ("device", "size", "file_size", "doc_offset", "mtime_ns", "included", "latest_complete", "excluded_thinking", "prefix_bytes", "generation", "inode") else "") for c in cols]
        conn.execute(f"INSERT INTO sources ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals)
        conn.execute(
          "INSERT INTO segments (inode, generation, line, block, byte_offset, doc_start, doc_end, role, record_type, record_uuid, tool_use_id, tool_name, status, limitations) "
          "VALUES (1, 1, '12abc', 0, 1.5, 0, 5, 'user', 'text', 'u1', '', '', 'parsed', '[]')"
        )
        conn.execute(
          "INSERT INTO findings (inode, generation, source_line, status, observation, target, independent_recurrence, quote, check_direction, issue_ref, lane) "
          "VALUES (1, 1, 7, 'unresolved', 'obs', 'tgt', 0, 'legacy-quote', 'dir', 0, 'primary')"
        )
      expected = mod.snapshot(conn)
      conn.close()

      # Streaming status must match in-memory snapshot() byte-for-byte and keep REAL/TEXT values intact.
      res = subprocess.run([sys.executable, str(AUDIT), "--state", str(st), "status"], capture_output=True, text=True, check=True)
      parsed = json.loads(res.stdout)
      self.assertEqual(parsed, expected)
      self.assertEqual(parsed["segments"][0]["line"], "12abc")
      self.assertEqual(parsed["segments"][0]["offset"], 1.5)
      # _sql_truthy treats INTEGER 0 issue_ref as falsy, so report still rebuilds legacy quote reference.
      rep = subprocess.run([sys.executable, str(AUDIT), "--state", str(st), "report"], capture_output=True, text=True, check=True)
      self.assertIn("candidate unresolved obs", rep.stdout)

      # --state "" resolves to cwd (Path("") == Path(".")), matching baseline.
      res_empty = subprocess.run([sys.executable, str(AUDIT), "--state", "", "status", "--summary-only"], cwd=str(st), capture_output=True, text=True, check=True)
      self.assertEqual(json.loads(res_empty.stdout)["source_counts"]["total"], 1)


if __name__ == "__main__":
  unittest.main()
