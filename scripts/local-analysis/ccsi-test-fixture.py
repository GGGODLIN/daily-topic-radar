#!/usr/bin/env python3
"""Offline ccsi seam for local-analysis CLI tests."""

import datetime as dt
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
log = os.environ.get("CCSI_FIXTURE_LOG")
if log:
    with open(log, "a", encoding="utf-8") as f:
        print(json.dumps(args), file=f)

phase = "LIST" if "--refresh" in args else "CHECK"
rc = int(os.environ.get(f"CCSI_FIXTURE_{phase}_RC", "0"))
if rc == 3:
    if phase == "LIST":
        print("index: failed=7", file=sys.stderr)
    print("ccsi: source unavailable: /Volumes/SD-Archive/claude-projects", file=sys.stderr)
elif rc:
    print("ccsi: simulated index failure", file=sys.stderr)
if rc:
    sys.exit(rc)

if "CCSI_FIXTURE_VENDOR_PATHS" in os.environ:
    vendors = {args[i + 1] for i, arg in enumerate(args) if arg == "--vendor"}
    for vendor, path in json.loads(os.environ["CCSI_FIXTURE_VENDOR_PATHS"]):
        if not vendors or vendor in vendors:
            print(path)
elif "CCSI_FIXTURE_PATHS" in os.environ:
    print(os.environ["CCSI_FIXTURE_PATHS"], end="\n")
else:
    root = Path(os.environ["CCSI_FIXTURE_ROOT"])
    since = dt.datetime.fromisoformat(args[args.index("--since") + 1]).timestamp() if "--since" in args else float("-inf")
    include = args[args.index("--subagents") + 1] == "include"
    for path in sorted(root.rglob("*.jsonl")):
        if path.is_file() and path.stat().st_mtime >= since and (include or "subagents" not in path.parts):
            print(path)
