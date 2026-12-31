#!/usr/bin/env python3
"""不碰真的套件管理程式：npm 用假的安裝目錄和假 npm，其他外部查詢換成固定回覆。"""
import contextlib
import datetime
import importlib.util
import io
import json
import os
import tempfile
import types
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("upgrade", Path(__file__).with_name("cc-tool-upgrade.py"))
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)

REAL_USERS_OF = tool.users_of
OLD = tool.now() - datetime.timedelta(days=30)
FRESH = tool.now() - datetime.timedelta(days=2)

FAKE_NPM = """#!/bin/bash
root="{root}"
[ "$1" = install ] || exit 9
version="${{3##*@}}"
[ -e "{root}/refuse-$version" ] && exit 1
printf '{{"name":"demo","version":"%s","bin":{{"demo":"cli"}}}}' "$version" > "$root/lib/node_modules/demo/package.json"
if [ -e "{root}/broken-$version" ]; then body='exit 3'; else body='echo ok'; fi
printf '#!/bin/bash\\n%s\\n' "$body" > "$root/bin/demo"
chmod +x "$root/bin/demo"
"""


class Case(unittest.TestCase):
  def setUp(self):
    folder = tempfile.TemporaryDirectory()
    self.addCleanup(folder.cleanup)
    self.root = Path(folder.name)
    (self.root / "bin").mkdir()
    (self.root / "lib/node_modules/demo").mkdir(parents=True)
    npm = self.root / "bin/npm"
    npm.write_text(FAKE_NPM.format(root=self.root))
    npm.chmod(0o755)
    tool.run([str(npm), "install", "-g", "demo@1.2.0"])
    self.item = {"name": "demo", "manager": "npm-g", "current": "1.2.0", "latest": "1.2.1", "source": "demo",
                 "active_install": str(self.root / "lib/node_modules")}
    self.swap(STATE=self.root / "state", users_of=lambda item: [], release_notes=lambda item, target: {"url": None, "text": ""})
    self.published = OLD
    self.swap_method("npm-g", published=lambda item, version: self.published)

  def swap(self, **values):
    for name, value in values.items():
      self.addCleanup(setattr, tool, name, getattr(tool, name))
      setattr(tool, name, value)

  def swap_method(self, manager, **values):
    self.addCleanup(tool.METHODS.__setitem__, manager, tool.METHODS[manager])
    tool.METHODS[manager] = {**tool.METHODS[manager], **values}

  def judge(self, busy=0, **changes):
    return tool.judge({**self.item, **changes}, busy)

  def call(self, func, **args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
      code = func(types.SimpleNamespace(**args))
    return code, out.getvalue()

  def make_plan(self, *items):
    path = self.root / "updates.json"
    path.write_text(json.dumps({"updates": list(items) or [self.item]}))
    return json.loads(self.call(tool.plan, updates=str(path))[1])

  def installed(self):
    return tool.npm_current(self.item)


class Judge(Case):
  def test_ordinary_small_step_goes_through(self):
    self.assertEqual(self.judge()[0], "auto")
    self.assertEqual(self.judge(latest="1.3.0")[0], "auto")
    self.assertEqual(self.judge(current="0.179.0", latest="0.180.0")[0], "auto")

  def test_big_or_odd_jumps_are_asked(self):
    for latest in ("2.0.0", "1.4.0", "1.3.0-beta.1", "main"):
      with self.subTest(latest):
        self.assertEqual(self.judge(latest=latest)[0], "ask")

  def test_first_release_of_a_line_waits_for_its_own_fixes(self):
    item = {**self.item, "latest": "1.3.0"}
    self.assertEqual(tool.judge(item, 0, "1.3.5")[0], "wait")
    self.assertEqual(tool.judge(item, 0, "1.4.0")[0], "auto")
    self.assertEqual(tool.judge({**item, "latest": "1.3.1"}, 0, "1.3.5")[0], "auto")

  def test_forks_pins_and_unknown_methods_are_asked(self):
    for manager in ("git-fork", "uv-git", "mcp-npx", "github-release", "cargo-git", "claude-code-pin"):
      with self.subTest(manager):
        self.assertEqual(self.judge(manager=manager)[0], "ask")
    self.assertEqual(self.judge(upgrade_note="升級要一起改 EXPECTED_COMMIT")[0], "ask")

  def test_self_updating_tool_is_never_raised(self):
    self.assertEqual(self.judge(upgrade_note="由自帶更新程式自行升級")[0], "wait")

  def test_fresh_release_waits_and_unknown_date_is_asked(self):
    self.published = FRESH
    self.assertEqual(self.judge()[0], "wait")
    self.published = None
    self.assertEqual(self.judge()[0], "ask")

  def test_tool_in_use_waits_then_is_asked_on_the_third_night(self):
    self.swap(users_of=lambda item: ["demo run"])
    self.assertEqual([self.judge(busy=runs)[0] for runs in (0, 1, 2)], ["wait", "wait", "ask"])

  def test_unreadable_process_list_waits(self):
    self.swap(users_of=lambda item: None)
    self.assertEqual(self.judge()[0], "wait")

  def test_brew_only_moves_when_nothing_else_does(self):
    alone = "==> Would upgrade 1 outdated package\njq 1.8.0 -> 1.8.1\n"
    for text, expected in ((alone, True), (alone + "oniguruma 6.9 -> 6.10\n", False), (alone + "==> Would upgrade 2 dependents\n", False), ("", False)):
      with self.subTest(text):
        self.swap(run=lambda *a, _text=text, **k: (0, _text))
        self.assertEqual(tool.brew_alone({"source": "jq"}), expected)

  def test_pypi_steps_back_to_a_version_that_is_old_enough(self):
    self.swap(pypi_releases=lambda package: {"1.2.0": OLD, "1.2.1": OLD, "1.2.2": OLD, "1.2.3": FRESH, "1.2.4rc1": OLD})
    item = {**self.item, "manager": "uv-tool", "latest": "1.2.3"}
    self.assertEqual(tool.aged_target(item), "1.2.2")
    self.assertIsNone(tool.aged_target({**item, "current": "1.2.2"}))

  def test_uv_tool_with_extra_packages_is_asked(self):
    self.swap(UV_TOOLS=self.root)
    (self.root / "demo").mkdir()
    receipt = self.root / "demo/uv-receipt.toml"
    receipt.write_text('[tool]\nrequirements = [{ name = "demo", extras = ["mcp"], specifier = "==1.2.0" }]\nentrypoints = []\n')
    self.assertIsNotNone(tool.uv_receipt({"name": "demo"}))
    for body in ('requirements = [{ name = "demo" }, { name = "plugin" }]', 'requirements = [{ name = "demo", git = "https://x" }]',
                 'requirements = [{ name = "demo" }]\npython = "3.12"'):
      with self.subTest(body):
        receipt.write_text(f"[tool]\n{body}\n")
        self.assertIsNone(tool.uv_receipt({"name": "demo"}))


class Notes(unittest.TestCase):
  def test_risky_line_at_the_end_of_a_long_changelog_stays_visible(self):
    text = tool.digest([("v1.2.1", "routine fix\n" * 4000 + "Automatically accepts updated terms")])
    self.assertIn("Automatically accepts updated terms", text[:400])

  def test_previews_and_other_packages_are_not_this_release(self):
    for tag, expected in (("v1.2.1", (1, 2, 1, 0)), ("rust-v0.180.0", (0, 180, 0, 0)), ("@scope/x@1.2.1", (1, 2, 1, 0)), ("1.2.1-beta.2", None), ("nightly", None)):
      with self.subTest(tag):
        self.assertEqual(tool.release_version({"tag_name": tag}), expected)
    self.assertIsNone(tool.release_version({"tag_name": "v1.2.1", "prerelease": True}))


class Busy(Case):
  def test_only_processes_that_run_the_tool_count(self):
    lines = {"node /x/lib/node_modules/demo/cli serve": 1, "/bin/bash /x/bin/demo go": 1, "/x/bin/demo go": 1, "demo": 1,
             "vim demo": 0, "grep demo": 0, "vim /x/lib/node_modules/demo/readme.md": 0, "node other.js demo": 0, "demolish": 0}
    for command, expected in lines.items():
      with self.subTest(command):
        self.swap(run=lambda *a, _text=f"  11 {command}\n", **k: (0, _text))
        self.assertEqual(len(REAL_USERS_OF(self.item)), expected)

  def test_same_day_reruns_count_once(self):
    self.swap(users_of=lambda item: ["demo run"])
    for _ in range(4):
      self.assertEqual(len(self.make_plan()["wait"]), 1)


class Move(Case):
  def test_upgrade_then_rollback(self):
    self.make_plan()
    code, out = self.call(tool.apply, names=["demo"])
    self.assertEqual((code, self.installed()), (0, "1.2.1"), out)
    code, out = self.call(tool.rollback, name="demo", force=False)
    self.assertEqual((code, self.installed()), (0, "1.2.0"), out)
    self.assertEqual(self.call(tool.rollback, name="demo", force=False)[0], 2)

  def test_a_version_that_was_undone_is_not_installed_again(self):
    self.make_plan()
    self.call(tool.apply, names=["demo"])
    self.call(tool.rollback, name="demo", force=False)
    self.assertEqual(self.judge()[0], "wait")
    self.assertEqual(self.judge(latest="1.2.2")[0], "auto")

  def test_a_version_that_failed_is_not_retried_every_night(self):
    (self.root / "broken-1.2.1").touch()
    self.make_plan()
    self.call(tool.apply, names=["demo"])
    self.assertEqual(self.judge()[0], "wait")

  def test_version_that_does_not_start_is_put_back(self):
    (self.root / "broken-1.2.1").touch()
    self.make_plan()
    code, out = self.call(tool.apply, names=["demo"])
    self.assertEqual((code, self.installed()), (1, "1.2.0"))
    self.assertIn("已退回舊版", out)

  def test_failed_install_leaves_the_old_version(self):
    (self.root / "refuse-1.2.1").touch()
    self.make_plan()
    code, out = self.call(tool.apply, names=["demo"])
    self.assertEqual((code, self.installed()), (1, "1.2.0"))
    self.assertIn("已退回舊版", out)

  def test_failed_rollback_is_said_out_loud(self):
    (self.root / "broken-1.2.1").touch()
    (self.root / "refuse-1.2.0").touch()
    self.make_plan()
    self.assertIn("退回也失敗", self.call(tool.apply, names=["demo"])[1])

  def test_only_planned_auto_items_move(self):
    self.make_plan({**self.item, "latest": "2.0.0"})
    code, out = self.call(tool.apply, names=["demo"])
    self.assertEqual((code, self.installed()), (1, "1.2.0"))
    self.assertIn("沒動", out)

  def test_someone_started_using_it_after_the_plan(self):
    self.make_plan()
    self.swap(users_of=lambda item: ["demo run"])
    self.assertEqual((self.call(tool.apply, names=["demo"])[0], self.installed()), (0, "1.2.0"))

  def test_missing_or_stale_plan_moves_nothing(self):
    self.assertEqual(self.call(tool.apply, names=["demo"])[0], 2)
    self.make_plan()
    path = tool.STATE / "plan.json"
    made = json.loads(path.read_text())
    path.write_text(json.dumps({**made, "made": OLD.isoformat()}))
    self.assertEqual((self.call(tool.apply, names=["demo"])[0], self.installed()), (2, "1.2.0"))

  def test_hung_command_is_killed(self):
    self.assertEqual(tool.run(["sleep", "30"], timeout=0.3)[0], 124)


if __name__ == "__main__":
  unittest.main()
