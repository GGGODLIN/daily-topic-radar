#!/usr/bin/env python3
"""correction_ledger.original_evidence 對規則載入來源的核對：instructions 與輸出風格。"""
import argparse
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("correction_ledger", HERE / "correction_ledger.py")
LEDGER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(LEDGER)
RETRO = LEDGER.retro_module()

STYLE = "/home/example/.claude/output-styles/Plain.md"
RULES = "/home/example/.claude/CLAUDE.md"


def style_row(stamp, prompt, name="Plain"):
  return {"type": "attachment", "timestamp": stamp,
          "attachment": {"type": "output_style_instructions", "style": {"name": name, "prompt": prompt}}}


def instructions_row(stamp, content):
  return {"type": "attachment", "timestamp": stamp,
          "attachment": {"type": "instructions", "files": [{"path": RULES, "content": content}]}}


class RuleSource(unittest.TestCase):
  def check(self, loads, source, line, quote):
    with tempfile.TemporaryDirectory() as tmp:
      session = Path(tmp) / "session.jsonl"
      action_at, human_at = "2026-01-01T00:10:00.000Z", "2026-01-01T00:11:00.000Z"
      rows = [*loads,
              {"type": "assistant", "timestamp": action_at, "sessionId": "session",
               "message": {"role": "assistant", "content": [{"type": "text", "text": "試判 S1"}]}},
              {"type": "user", "timestamp": human_at, "sessionId": "session", "promptSource": "typed",
               "message": {"role": "user", "content": "看不懂"}}]
      session.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
      stamp = RETRO.iso(RETRO.moment(action_at))
      candidate = {"source": str(session), "line": len(rows), "quote": "看不懂", "requirements": [],
                   "timestamp": RETRO.iso(RETRO.moment(human_at)),
                   "actions": [{"source_line": len(rows) - 1, "quote": "試判 S1", "timestamp": stamp}]}
      args = argparse.Namespace(requirement_line=line, requirement_quote=quote, rule_source=source,
                                verdict="verified", reason="fixture")
      return LEDGER.original_evidence(RETRO, candidate, args)

  def rejects(self, loads, source, line, quote):
    with self.assertRaisesRegex(ValueError, "no original prior requirement"):
      self.check(loads, source, line, quote)

  def test_output_style_load_is_evidence_for_its_own_file(self):
    found = self.check([style_row("2026-01-01T00:00:00.000Z", "先用白話交代結果")], STYLE, 1, "先用白話交代結果")
    self.assertEqual(found["requirement"]["rule_source"], STYLE)

  def test_superseded_output_style_load_is_rejected(self):
    loads = [style_row("2026-01-01T00:00:00.000Z", "先用白話交代結果"), style_row("2026-01-01T00:01:00.000Z", "改版")]
    self.rejects(loads, STYLE, 1, "先用白話交代結果")

  def test_another_style_or_a_plain_file_of_that_name_is_rejected(self):
    self.rejects([style_row("2026-01-01T00:00:00.000Z", "先用白話交代結果", name="Other")], STYLE, 1, "先用白話交代結果")
    self.rejects([style_row("2026-01-01T00:00:00.000Z", "先用白話交代結果")], "/home/example/.claude/rules/Plain.md", 1,
                 "先用白話交代結果")

  def test_instructions_source_ignores_a_later_output_style(self):
    loads = [instructions_row("2026-01-01T00:00:00.000Z", "數字附出處"), style_row("2026-01-01T00:01:00.000Z", "白話")]
    found = self.check(loads, RULES, 1, "數字附出處")
    self.assertEqual(found["requirement"]["source_line"], 1)
    rows = [(n, r, None) for n, r in enumerate(loads, 1)]
    self.assertEqual([n for n, _, _ in RETRO.rule_loads(rows, 9)], [1])


if __name__ == "__main__":
  unittest.main()
