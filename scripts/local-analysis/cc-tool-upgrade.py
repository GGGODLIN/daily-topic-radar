#!/usr/bin/env python3
"""小更新直接升級：每日本機分析用。

  plan      讀 cc-tool-updates-daily.sh 的結果，分成 auto（可直接升）、wait（先等，不用問）、ask（要問使用者）
  apply     升 plan 裡 auto 的項目；動手前重查一次，升完核對版本與啟動，壞了退回舊版
  rollback  把某個工具退回這支程式上次升級前的版本

能不能自動升由這裡的固定條件決定，呼叫端只能把 auto 改成要問（發行說明寫到不相容、自動同意條款、收費、多拿權限時），
不能把 ask 或 wait 改成 auto。2026-12-17～31 的題目裡，使用者對小更新每次都選升，所以改成升完再告知（2027-01-01 使用者選 a）。

不保證：新版能啟動但某個功能壞掉，這裡看不出來；發布滿 7 天不等於安全。
測試：python3 cc-tool-upgrade.test.py
"""
import argparse
import datetime
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tomllib
import urllib.request
from pathlib import Path

LISTER = Path(__file__).with_name("cc-tool-updates-daily.sh")
STATE = Path(os.environ.get("CCTOOL_UPGRADE_STATE") or Path.home() / ".local/state/cc-tool-upgrade")
MIN_AGE_DAYS = 7
MAX_BUSY_RUNS = 3
UV_TOOLS = Path.home() / ".local/share/uv/tools"
BREW = "/opt/homebrew"
INTERPRETER = re.compile(r"node|bun|deno|(ba|z|da)?sh|python[\d.]*|ruby|perl|env")
BREW_ENV = {"HOMEBREW_NO_AUTO_UPDATE": "1", "HOMEBREW_NO_INSTALL_CLEANUP": "1", "HOMEBREW_NO_ENV_HINTS": "1",
            "HOMEBREW_NO_AUTOREMOVE": "1", "HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK": "1"}


def run(cmd, timeout=60, env=None):
  """Return (exit code, combined output); a timeout kills the whole process group and counts as failure."""
  try:
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, errors="replace", env={**os.environ, **(env or {})}, start_new_session=True)
  except OSError as error:
    return 127, str(error)
  try:
    out, _ = proc.communicate(timeout=timeout)
    return proc.returncode, out
  except subprocess.TimeoutExpired:
    os.killpg(proc.pid, signal.SIGKILL)
    proc.communicate()
    return 124, "timeout"


def now():
  return datetime.datetime.now(datetime.timezone.utc)


def parse_time(text):
  return datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))


def old_enough(published):
  return published is not None and now() - published >= datetime.timedelta(days=MIN_AGE_DAYS)


def numbers(version):
  match = re.fullmatch(r"v?(\d+)\.(\d+)(?:\.(\d+))?(?:_(\d+))?", (version or "").strip())
  return tuple(int(part or 0) for part in match.groups()) if match else None


def jump_problem(current, latest):
  """Why this version jump needs a person, or None when it is an ordinary small step."""
  old, new = numbers(current), numbers(latest)
  if old is None or new is None:
    return f"版本號不是一般格式（{current}→{latest}）"
  if new <= old:
    return "沒有比現在新"
  if new[0] != old[0]:
    return f"跳大版本（{current}→{latest}）"
  if new[1] - old[1] > 1:
    return f"一次跳 {new[1] - old[1]} 個小版本（{current}→{latest}）"
  return None


# ---- each install method: where it lives, when a version was published, how to install one ----

def npm_paths(item):
  root = Path(item["active_install"])
  return root, root.parent.parent / "bin" / "npm", root / item["source"]


def npm_bins(item):
  _, npm, package = npm_paths(item)
  try:
    raw = json.loads((package / "package.json").read_text()).get("bin") or {}
  except (OSError, ValueError):
    return []
  names = [item["source"].rsplit("/", 1)[-1]] if isinstance(raw, str) else list(raw)
  return [str(npm.parent / name) for name in names]


def npm_published(item, version):
  code, out = run([str(npm_paths(item)[1]), "view", item["source"], "time", "--json"])
  try:
    return parse_time(json.loads(out)[version]) if code == 0 else None
  except (ValueError, KeyError, TypeError):
    return None


def npm_current(item):
  try:
    return json.loads((npm_paths(item)[2] / "package.json").read_text())["version"]
  except (OSError, ValueError, KeyError):
    return None


def npm_install(item, version):
  npm = npm_paths(item)[1]
  return run([str(npm), "install", "-g", f"{item['source']}@{version}"], 600, {"PATH": f"{npm.parent}:{os.environ['PATH']}"})


def uv_receipt(item):
  """The one requirement this tool was installed with; None when it carries extra packages or a custom source."""
  try:
    tool = tomllib.loads((UV_TOOLS / item["name"] / "uv-receipt.toml").read_text())["tool"]
  except (OSError, ValueError, KeyError):
    return None
  needs = tool.get("requirements") or []
  if len(needs) != 1 or set(needs[0]) - {"name", "extras", "specifier"} or set(tool) - {"requirements", "entrypoints"}:
    return None
  return {"requirement": needs[0], "bins": [entry["install-path"] for entry in tool.get("entrypoints") or []]}


def pypi_releases(package):
  try:
    with urllib.request.urlopen(f"https://pypi.org/pypi/{package}/json", timeout=20) as response:
      releases = json.load(response)["releases"]
  except (OSError, ValueError, KeyError):
    return {}
  return {version: min(parse_time(entry["upload_time_iso_8601"]) for entry in files)
          for version, files in releases.items() if files and not all(entry.get("yanked") for entry in files)}


def uv_current(item):
  for meta in glob.glob(str(UV_TOOLS / item["name"] / "lib/python*/site-packages/*.dist-info/METADATA")):
    text = Path(meta).read_text(errors="replace")
    name, version = (re.search(rf"(?m)^{key}: (\S+)", text) for key in ("Name", "Version"))
    if name and version and re.sub(r"[-_.]+", "-", name[1]).lower() == re.sub(r"[-_.]+", "-", item["name"]).lower():
      return version[1]
  return None


def uv_install(item, version):
  need = uv_receipt(item)["requirement"]
  extras = f"[{','.join(need['extras'])}]" if need.get("extras") else ""
  return run(["uv", "tool", "install", "--force", f"{need['name']}{extras}=={version}"], 600)


def formula(item):
  return item["source"].rsplit("/", 1)[-1]


def brew_kegs(item):
  folder = Path(BREW) / "Cellar" / formula(item)
  return sorted(path.name for path in folder.iterdir() if path.is_dir()) if folder.is_dir() else []


def brew_current(item):
  link = Path(BREW) / "opt" / formula(item)
  return os.path.basename(os.path.realpath(link)) if link.exists() else None


def brew_bins(item):
  folder = Path(BREW) / "opt" / formula(item) / "bin"
  return [str(path) for path in sorted(folder.iterdir())] if folder.is_dir() else []


def brew_published(item, _version):
  name = formula(item)
  code, out = run([f"{BREW}/bin/brew", "info", "--json=v2", name], env=BREW_ENV)
  try:
    info = json.loads(out)["formulae"][0]
    if code or info.get("tap") != "homebrew/core":
      return None
    path = info["ruby_source_path"]
  except (ValueError, KeyError, IndexError):
    return None
  code, out = run(["gh", "api", f"repos/Homebrew/homebrew-core/commits?path={path}&per_page=1", "--jq", ".[0].commit.committer.date"])
  try:
    return parse_time(out.strip()) if code == 0 else None
  except ValueError:
    return None


def brew_alone(item):
  """Upgrading shared libraries has broken unrelated programs before, so only a formula that moves by itself qualifies."""
  code, out = run([f"{BREW}/bin/brew", "upgrade", "--dry-run", "--formula", item["source"]], 120, BREW_ENV)
  moved = re.findall(r"(?m)^(\S+) \S+ -> \S+", out)
  return code == 0 and [name.rsplit("/", 1)[-1] for name in moved] == [formula(item)] and "dependent" not in out.lower()


def brew_install(item, version):
  brew = f"{BREW}/bin/brew"
  if version not in brew_kegs(item):
    return run([brew, "upgrade", "--formula", item["source"]], 900, BREW_ENV)
  # Going back: the old keg is still on disk; drop the newer one, then link the old one again.
  code, out = run([brew, "unlink", formula(item)], 120, BREW_ENV)
  for keg in [name for name in brew_kegs(item) if name != version]:
    shutil.rmtree(Path(BREW) / "Cellar" / formula(item) / keg)
  code, more = run([brew, "link", "--overwrite", formula(item)], 120, BREW_ENV)
  return code, out + more


METHODS = {
  "npm-g": {"bins": npm_bins, "published": npm_published, "current": npm_current, "install": npm_install,
            "marks": lambda item: [f"/node_modules/{item['source']}/"]},
  "uv-tool": {"bins": lambda item: (uv_receipt(item) or {"bins": []})["bins"],
              "published": lambda item, version: pypi_releases(item["source"]).get(version),
              "current": uv_current, "install": uv_install, "marks": lambda item: [f"/uv/tools/{item['name']}/"]},
  "brew": {"bins": brew_bins, "published": brew_published, "current": brew_current, "install": brew_install,
           "marks": lambda item: [f"/Cellar/{formula(item)}/", f"/opt/{formula(item)}/"]},
}


def users_of(item):
  """Command lines of running processes that belong to this tool; None when the process list cannot be read."""
  code, out = run(["ps", "-axww", "-o", "pid=,command="], 20)
  if code or not out.strip():
    return None
  method = METHODS[item["manager"]]
  marks, names = method["marks"](item), {os.path.basename(path) for path in method["bins"](item)}
  found = []
  for line in out.splitlines():
    pid, _, command = line.strip().partition(" ")
    if not pid.isdigit() or int(pid) in (os.getpid(), os.getppid()):
      continue
    tokens = command.split()
    # A script runs as `node /path/bin/tool`; `grep tool` only mentions the name, so look past token one for interpreters only.
    heads = tokens[:2] if tokens and INTERPRETER.fullmatch(os.path.basename(tokens[0]).lstrip("-")) else tokens[:1]
    if {os.path.basename(token) for token in heads} & names or any(mark in token for token in heads for mark in marks):
      found.append(command[:120])
  return found


def smoke(item):
  """Which of the tool's commands answer `--version`; servers are left alone because starting one has side effects."""
  result = {}
  for path in METHODS[item["manager"]]["bins"](item)[:8]:
    if re.search(r"(mcp|server|daemon|d)$", os.path.basename(path)) and len(METHODS[item["manager"]]["bins"](item)) > 1:
      continue
    result[os.path.basename(path)] = run([path, "--version"], 30)[0] == 0
  return result


# ---- decide ----

def aged_target(item):
  """PyPI has no waiting period of its own, so step back to the newest version that has been out long enough."""
  if item["manager"] != "uv-tool":
    return item["latest"]
  current = numbers(item["current"])
  ready = [version for version, day in pypi_releases(item["source"]).items()
           if numbers(version) and current and numbers(version) > current and old_enough(day)]
  return max(ready, key=numbers) if ready else None


def log_lines():
  try:
    return [json.loads(line) for line in (STATE / "log.jsonl").read_text().splitlines()]
  except (OSError, ValueError):
    return []


def turned_back(name, version):
  """This exact version was already undone here, by the user or because it did not start; wait for the next one."""
  return any(line["name"] == name and ((line["action"] == "rollback" and line["old"] == version) or
                                       (line["action"] == "failed" and line["new"] == version)) for line in log_lines())


def judge(item, busy_runs, newest=None):
  """Return (group, reason, target version). `newest` is the latest release still inside npm's waiting period."""
  note = item.get("upgrade_note") or ""
  if "自行升級" in note or "自動升級" in note:
    return "wait", "工具會自己更新", None
  if note:
    return "ask", f"有特別的升級步驟：{note[:120]}", None
  if item["manager"] not in METHODS:
    return "ask", {"git-fork": "你自己改過的版本，要合併"}.get(item["manager"], f"安裝方式 {item['manager']} 不自動升"), None
  if item["manager"] == "npm-g" and not npm_paths(item)[1].exists():
    return "ask", "找不到管這個工具的 npm", None
  if item["manager"] == "uv-tool" and uv_receipt(item) is None:
    return "ask", "安裝時帶了額外參數，直接升會弄丟", None
  target = aged_target(item)
  if target is None:
    return "wait", f"發布未滿 {MIN_AGE_DAYS} 天", None
  if turned_back(item["name"], target):
    return "wait", f"{target} 退回過，等下一版", target
  problem = jump_problem(item["current"], target)
  if problem:
    return "ask", problem, target
  new, later = numbers(target), numbers(newest)
  if new[2] == 0 and new[1] != numbers(item["current"])[1] and later and later[:2] == new[:2] and later > new:
    return "wait", f"{target} 剛出就有修補版 {newest}，等修補版滿 {MIN_AGE_DAYS} 天", target
  published = METHODS[item["manager"]]["published"](item, target)
  if published is None:
    return "ask", "查不到發布日期", target
  if not old_enough(published):
    return "wait", f"發布未滿 {MIN_AGE_DAYS} 天", target
  if item["manager"] == "brew" and not brew_alone(item):
    return "ask", "會連帶更動其他套件", target
  users = users_of(item)
  if users is None:
    return "wait", "讀不到執行中的程式，不確定有沒有人在用", target
  if users:
    if busy_runs + 1 >= MAX_BUSY_RUNS:
      return "ask", f"連續 {busy_runs + 1} 次都有人在用，要不要找時間升", target
    return "wait", "正在使用中，下次再試", target
  return "auto", "", target


def release_notes(item, target):
  repo = None
  if item["manager"] == "npm-g":
    code, out = run([str(npm_paths(item)[1]), "view", item["source"], "repository.url"])
    repo = out if code == 0 else None
  elif item["manager"] == "uv-tool":
    try:
      with urllib.request.urlopen(f"https://pypi.org/pypi/{item['source']}/json", timeout=20) as response:
        repo = " ".join((json.load(response)["info"].get("project_urls") or {}).values())
    except (OSError, ValueError, KeyError):
      repo = None
  else:
    code, out = run([f"{BREW}/bin/brew", "info", "--json=v2", item["source"]], env=BREW_ENV)
    repo = out if code == 0 else None
  match = re.search(r"github\.com[/:]([\w.-]+/[\w.-]+?)(?:\.git|[/#\s\"']|$)", repo or "")
  if not match:
    return {"url": None, "text": ""}
  low, high, texts = numbers(item["current"]), numbers(target), []
  for page in range(1, 5):
    code, out = run(["gh", "api", f"repos/{match[1]}/releases?per_page=100&page={page}"])
    try:
      releases = json.loads(out) if code == 0 else []
    except ValueError:
      releases = []
    versions = [version for release in releases if (version := release_version(release))]
    texts += [(release["tag_name"], release.get("body") or "") for release in releases
              if (version := release_version(release)) and low < version <= high]
    # Newest first: once a page reaches the installed version, older pages have nothing to add.
    if len(releases) < 100 or any(version <= low for version in versions):
      break
  return {"url": f"https://github.com/{match[1]}/releases", "text": digest(texts)}


def release_version(release):
  tag = re.search(r"(?:^|[a-z]+-|[@/])v?(\d+\.\d+(?:\.\d+)?)$", release.get("tag_name") or "")
  return numbers(tag[1]) if tag and not release.get("prerelease") else None


RISK = re.compile(r"breaking|incompatib|no longer|removed?\b|deprecat|migrat|default|consent|terms|licen[cs]e|agree|auto[- ]?accept|automatically"
                  r"|permission|sudo|privilege|sandbox|approval|telemetry|billing|charge|paid|subscription", re.IGNORECASE)


def digest(texts):
  """Risky lines from the whole text first, so a long changelog cannot push them out of view; then the opening of each release."""
  risky = [f"- [{tag}] {line.strip()[:300]}" for tag, body in texts for line in body.splitlines() if RISK.search(line)]
  parts = (["## 可能要留意的句子（整份撈出）\n" + "\n".join(risky[:40])] if risky else []) + [f"## {tag}\n{body[:1500]}" for tag, body in texts]
  return "\n\n".join(parts)[:12000]


def load(path, default):
  try:
    return json.loads(path.read_text())
  except (OSError, ValueError):
    return default


def save(path, value):
  STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
  path.write_text(json.dumps(value, ensure_ascii=False, indent=1))


def plan(args):
  if args.updates:
    listing = json.loads(Path(args.updates).read_text())
  else:
    code, out = run(["bash", str(LISTER), "--json"], 300)
    if code:
      print(f"更新清單跑不出來（exit {code}）", file=sys.stderr)
      return 2
    listing = json.loads(out)
  busy, today = load(STATE / "busy.json", {}), datetime.date.today().isoformat()
  groups = {"auto": [], "wait": [], "ask": []}
  newest = {entry["name"]: entry["version"] for entry in listing.get("release_pending") or []}
  for item in listing["updates"]:
    seen = busy.get(item["name"], {"runs": 0, "date": ""})
    earlier = seen["runs"] - (seen["date"] == today)
    group, reason, target = judge(item, max(earlier, 0), newest.get(item["name"]))
    entry = {"name": item["name"], "manager": item["manager"], "current": item["current"], "target": target, "reason": reason, "item": item}
    if "使用中" in reason or "有人在用" in reason:
      busy[item["name"]] = {"runs": max(earlier, 0) + 1, "date": today}
    else:
      busy.pop(item["name"], None)
    if group == "auto":
      entry["notes"] = release_notes(item, target)
    groups[group].append(entry)
  save(STATE / "busy.json", busy)
  save(STATE / "plan.json", {"made": now().isoformat(), **groups})
  print(json.dumps({group: [{key: value for key, value in entry.items() if key != "item"} for entry in entries]
                    for group, entries in groups.items()}, ensure_ascii=False, indent=1))
  return 0


def record(**fields):
  STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
  with open(STATE / "log.jsonl", "a", encoding="utf-8") as log:
    log.write(json.dumps({"ts": now().isoformat(timespec="seconds"), **fields}, ensure_ascii=False) + "\n")


def move(item, version):
  """Install one version and check it: right version on disk, and every command that worked before still answers."""
  method, before = METHODS[item["manager"]], smoke(item)
  code, out = method["install"](item, version)
  if code:
    return f"安裝失敗（exit {code}）：{out.strip()[-300:]}"
  if method["current"](item) != version:
    return f"裝完讀回 {method['current'](item)}，不是 {version}"
  after = smoke(item)
  broken = [name for name, worked in before.items() if worked and not after.get(name)]
  return f"啟動不了：{'、'.join(broken)}" if broken else None


def apply(args):
  made = load(STATE / "plan.json", None)
  if not made or now() - parse_time(made["made"]) > datetime.timedelta(hours=12):
    print("沒有 12 小時內的 plan，先跑 plan", file=sys.stderr)
    return 2
  ready, failed = {entry["name"]: entry for entry in made["auto"]}, 0
  for name in args.names:
    entry = ready.get(name)
    if not entry:
      print(f"✗ {name}：不在可直接升的清單裡，沒動")
      failed += 1
      continue
    item, target, method = entry["item"], entry["target"], METHODS[entry["manager"]]
    old = method["current"](item)
    if old != entry["current"]:
      print(f"– {name}：現在是 {old}，跟 plan 時不同，沒動")
      continue
    users = users_of(item)
    if users is None or users:
      print(f"– {name}：正在使用中，沒動，下次再試")
      continue
    problem = move(item, target)
    if problem is None:
      record(action="upgrade", name=name, manager=entry["manager"], old=old, new=target, item=item)
      print(f"✓ {name} {old}→{target}")
      continue
    failed += 1
    back = None if method["current"](item) == old and not problem.startswith("啟動不了") else move(item, old)
    state = "已退回舊版" if back is None and method["current"](item) == old else f"退回也失敗，現在是 {method['current'](item)}：{back}"
    record(action="failed", name=name, manager=entry["manager"], old=old, new=target, problem=problem, result=state)
    print(f"✗ {name} {old}→{target}：{problem}；{state}")
  return 1 if failed else 0


def rollback(args):
  last = next((line for line in reversed(log_lines()) if line["name"] == args.name and line["action"] in ("upgrade", "rollback")), None)
  if not last or last["action"] == "rollback":
    print(f"✗ {args.name}：沒有可退的升級紀錄")
    return 2
  if users_of(last["item"]) and not args.force:
    print(f"✗ {args.name}：正在使用中；確定要退就加 --force")
    return 1
  problem = move(last["item"], last["old"])
  if problem:
    print(f"✗ {args.name}：退回失敗，{problem}")
    return 1
  record(action="rollback", name=args.name, manager=last["manager"], old=last["new"], new=last["old"])
  print(f"✓ {args.name} 已退回 {last['old']}")
  return 0


def main():
  parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  commands = parser.add_subparsers(dest="command", required=True)
  sub = commands.add_parser("plan", help="分類今天的更新，不動任何工具")
  sub.add_argument("--updates", help="已有的 cc-tool-updates-daily.sh --json 輸出檔；不給就現跑（約 1 分鐘）")
  sub.set_defaults(func=plan)
  sub = commands.add_parser("apply", help="升 plan 裡 auto 的項目")
  sub.add_argument("names", nargs="+")
  sub.set_defaults(func=apply)
  sub = commands.add_parser("rollback", help="退回上次升級前的版本")
  sub.add_argument("name")
  sub.add_argument("--force", action="store_true", help="正在使用中也退")
  sub.set_defaults(func=rollback)
  args = parser.parse_args()
  return args.func(args)


if __name__ == "__main__":
  sys.exit(main())
