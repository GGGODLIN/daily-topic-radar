import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load(name, file):
  spec = importlib.util.spec_from_file_location(name, HERE / file)
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


bg = load("retro_bg_read", "retro-bg-read.py")
retro = load("session_retro", "session-retro.py")


class BackgroundReading(unittest.TestCase):
  def test_slim_tracking_keeps_only_changed_issues_without_session_lists(self):
    full = {"changes": [{"id": "c1", "issue_id": "i1", "condition": "x"}],
            "issues": [{"id": "i1", "change_ids": ["c1"], "source_sessions": ["a", "b"], "title": "kept"},
                       {"id": "i2", "change_ids": [], "source_sessions": ["c"], "title": "dropped"}]}
    slim = bg.slim_tracking(full)
    self.assertEqual(slim["changes"], full["changes"])
    self.assertEqual(slim["issues"], [{"id": "i1", "change_ids": ["c1"], "title": "kept", "source_session_count": 2}])

  def test_request_body_sends_every_file_whole_where_the_validator_looks(self):
    with tempfile.TemporaryDirectory() as tmp:
      files = []
      for name, text in (("p01.txt", "[line=1 timestamp=t window user]\nhello\n\nEND_PAGE"), ("idx.txt", "請求\n")):
        path = Path(tmp) / name
        path.write_text(text, encoding="utf-8")
        files.append(str(path))
      body = bg.request_body("shared", "prompt", files, "high", "8h")
      sent = retro.sent_text(body)
      for path in files:
        self.assertIn(Path(path).read_text(encoding="utf-8"), sent)
      self.assertEqual(body["input"][0]["content"][0]["prompt_cache_breakpoint"], {"mode": "explicit"})
      self.assertEqual(body["background_options"], {"completion_window": "8h"})
      self.assertTrue(body["background"])
      self.assertNotIn("background_options", bg.request_body("shared", "prompt", files, "high", "soonest"))

  def test_repair_request_sends_the_failed_report_errors_and_every_page(self):
    with tempfile.TemporaryDirectory() as tmp:
      page = Path(tmp) / "p01.txt"
      page.write_text("[line=1 timestamp=t window user]\nhello\n\nEND_PAGE", encoding="utf-8")
      report = Path(tmp) / "s01-u01.json"
      report.write_text('{"unit": "s01-u01", "findings": []}', encoding="utf-8")
      prompt = bg.repair_prompt("seat prompt", ["quote is not a contiguous source block match (source_line=1)"])
      body = bg.request_body("shared", prompt, [str(page), str(report)], "high", "soonest")
      sent = retro.sent_text(body)
      self.assertIn(report.read_text(encoding="utf-8"), sent)
      self.assertIn(page.read_text(encoding="utf-8"), sent)
      self.assertIn("source_line=1", sent)
      self.assertLess(sent.index("seat prompt"), sent.index("source_line=1"))

  def test_model_reply_with_fence_or_prose_parses_to_the_same_report(self):
    report = {"session": "s", "unit": "s01-u01", "findings": []}
    text = json.dumps(report, ensure_ascii=False)
    for reply in (text, "```json\n" + text + "\n```", "報告如下：\n" + text + "\n以上"):
      response = {"output": [{"type": "message", "content": [{"type": "output_text", "text": reply}]}]}
      self.assertEqual(retro.model_json(retro.model_output_text(response)), report)


if __name__ == "__main__":
  unittest.main(verbosity=2)
