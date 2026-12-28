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
      body = bg.request_body("gpt-6.3-astra", "shared", "prompt", files, "high", "8h")
      sent = retro.sent_text(body)
      for path in files:
        self.assertIn(Path(path).read_text(encoding="utf-8"), sent)
      self.assertEqual(body["input"][0]["content"][0]["prompt_cache_breakpoint"], {"mode": "explicit"})
      self.assertEqual(body["background_options"], {"completion_window": "8h"})
      self.assertTrue(body["background"])
      self.assertEqual(body["model"], "gpt-6.3-astra")
      self.assertNotIn("background_options", bg.request_body("gpt-6.3-astra", "shared", "prompt", files, "high", "soonest"))

  def test_only_the_confirmed_model_effort_and_window_can_be_sent(self):
    def plan(read):
      return {"models": {"read": read}, "efforts": {"read": "high"}}

    for model in retro.BACKGROUND_MODELS:
      confirmed = plan(f"openai-background/{model}:high[8h]")
      self.assertEqual(retro.background_model(confirmed, "8h"), model)
      with self.assertRaises(retro.Invalid):
        retro.background_model(confirmed, "2h")
      with self.assertRaises(retro.Invalid):
        retro.background_model(plan(f"openai-background/{model}:max[8h]"), "8h")
    for read in ("openai-background/other-model:high[8h]", "group/gpt-astra:high[1m]"):
      with self.assertRaises(retro.Invalid):
        retro.background_model(plan(read), "8h")

  def test_repair_request_sends_the_failed_report_errors_and_every_page(self):
    with tempfile.TemporaryDirectory() as tmp:
      page = Path(tmp) / "p01.txt"
      page.write_text("[line=1 timestamp=t window user]\nhello\n\nEND_PAGE", encoding="utf-8")
      report = Path(tmp) / "s01-u01.json"
      report.write_text('{"unit": "s01-u01", "findings": []}', encoding="utf-8")
      prompt = bg.repair_prompt("seat prompt", ["quote is not a contiguous source block match (source_line=1)"])
      body = bg.request_body("gpt-6.3-astra", "shared", prompt, [str(page), str(report)], "high", "soonest")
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


  def reply_run(self, tmp, reply):
    out = Path(tmp).resolve() / "bg"
    page = Path(tmp).resolve() / "p01.txt"
    page.write_text("[line=1] hello\nEND_PAGE", encoding="utf-8")
    item = {"unit": "s01-u01", "session": "s", "report_path": str(Path(tmp).resolve() / "reports/s01-u01.json")}
    request = out / "requests/s01-u01.json"
    bg.save(request, bg.request_body("gpt-6.3-astra", "shared", "prompt", [str(page)], "high", "8h"))
    state = {"s01-u01": {"attempt": "a", "status": "queued", "window": "8h", "request_path": str(request)}}
    response = {"id": "resp_1", "status": "completed", "usage": {},
                "output": [{"type": "message", "content": [{"type": "output_text", "text": reply}]}]}
    bg.finish(out, retro, item, response, [str(page)], state)
    return out, item, state

  def test_broken_json_reply_is_kept_as_the_returned_report_so_it_can_be_repaired(self):
    broken = '{"unit": "s01-u01", "session": "s", "findings": [".replace}'
    with tempfile.TemporaryDirectory() as tmp:
      out, item, state = self.reply_run(tmp, broken)
      self.assertEqual(Path(item["report_path"]).read_text(encoding="utf-8"), broken)
      self.assertEqual(state["s01-u01"]["status"], "completed")
      agent = retro.background_agent(out / "bg-receipt-s01-u01.json")
      self.assertEqual([op["name"] for op in agent["operations"]], ["Read", "Write"])

  def test_reply_for_another_unit_is_still_held_for_inspection(self):
    with tempfile.TemporaryDirectory() as tmp:
      out, item, state = self.reply_run(tmp, '{"unit": "s09-u09", "session": "s", "status": "complete"}')
      self.assertEqual(state["s01-u01"]["status"], "receipt-needs-inspection")
      self.assertFalse(Path(item["report_path"]).exists())
      self.assertFalse((out / "bg-receipt-s01-u01.json").exists())

  def test_repair_sends_only_confirmed_failures_and_leaves_units_awaiting_readback(self):
    items = [{"unit": unit} for unit in ("s01-u01", "s02-u01", "s03-u01")]
    dispatches = {"s01-u01": {"kind": "confirmed-retry"}, "s02-u01": {"kind": "background-readback"},
                  "s03-u01": {"kind": "confirmed-retry"}}
    errors = {"s01-u01": ["quote"], "s02-u01": ["no report"]}
    self.assertEqual([item["unit"] for item in bg.repair_items(items, dispatches, errors)], ["s01-u01"])

if __name__ == "__main__":
  unittest.main(verbosity=2)
