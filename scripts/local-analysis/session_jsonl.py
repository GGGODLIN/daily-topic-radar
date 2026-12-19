"""Shared helpers for Claude session JSONL discovery and UTC timestamp parsing."""

import datetime as dt
import os
import sys
from functools import cache
from pathlib import Path


def dedupe_codex_rollouts(paths):
    """Keep one path per Codex rollout basename; leave Claude paths untouched."""
    mirror = Path.home() / ".claude/projects/codex"
    mirror_roots = (mirror, mirror.resolve())

    def priority(path):
        # The original can have events not yet copied by rsync. A vanished original cannot win.
        return path.is_file(), not any(path.is_relative_to(root) for root in mirror_roots)

    result = []
    positions = {}
    for path in paths:
        candidate = Path(path)
        name = candidate.name
        if name.startswith("rollout-") and name.endswith(".jsonl"):
            if name in positions:
                position = positions[name]
                if priority(candidate) > priority(Path(result[position])):
                    result[position] = path
                continue
            positions[name] = len(result)
        result.append(path)
    return result


def transcript_relative_paths(paths, root):
    """Yield each listed path and its relative spelling under root, if it belongs there."""
    root = root.absolute()
    resolved_root = root.resolve()
    resolve = cache(Path.resolve)
    for path in paths:
        for spelling in (root, resolved_root):
            if path.is_relative_to(spelling):
                yield path, path.relative_to(spelling)
                break
        else:
            # Match the root itself through a ccsi alias, preserving the component depth below it.
            alias = next((parent for parent in path.parents if resolve(parent) == resolved_root), None)
            yield path, path.relative_to(alias) if alias is not None else None


def project_transcript_paths(paths, root, *, include_other_roots):
    """Keep the project/file layout within the known source and trust ccsi for other sources."""
    for path, relative in transcript_relative_paths(paths, root):
        if relative is not None:
            if len(relative.parts) == 2:
                yield path
        elif include_other_roots:
            yield path


def transcript_skip_notice(stderr):
    prefix = "ccsi: source unavailable: "
    sources = [line.removeprefix(prefix) for line in stderr.splitlines() if line.startswith(prefix)]
    return "SD 卡不在，本週跳過" + ("：" + "、".join(sources) if sources else "") + "\n"


def parse_iso_utc(ts):
    """Parse an ISO-8601 timestamp string and normalize aware values to UTC.

    Preserves naive datetimes as naive; returns None on non-string, blank,
    malformed, or out-of-range inputs.
    """
    if not isinstance(ts, str) or not (s := ts.strip()):
        return None
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    try:
        d = dt.datetime.fromisoformat(s)
        if d.tzinfo is not None:
            d = d.astimezone(dt.timezone.utc)
    except (ValueError, OverflowError):
        return None
    return d


def discover_session_jsonl_files(root, cutoff=None, *, check_dir_first):
    """Return sorted .jsonl paths under root, skipping subagents directories.

    Sorted component-wise via p.split(os.sep), the same order as sorting the
    equivalent Path objects.
    When check_dir_first is False, cutoff=None skips stat(), .jsonl
    stat/is_dir errors are isolated, and entries named "subagents" skip is_dir().
    When check_dir_first is True, is_dir(follow_symlinks=False) gates every
    entry before stat(follow_symlinks=True) and st_mtime >= cutoff (passing
    cutoff=None raises TypeError whenever a .jsonl entry's stat() succeeds).
    """
    root_s = os.fspath(root)
    if "/subagents/" in (root_s + "/"):
        return []
    found = []
    stack = [root_s]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    name = entry.name
                    is_jsonl = name.endswith(".jsonl")
                    if check_dir_first:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if name == "subagents":
                                    continue
                                stack.append(entry.path)
                        except OSError:
                            continue
                        if is_jsonl:
                            try:
                                st = entry.stat(follow_symlinks=True)
                            except OSError:
                                continue
                            if st.st_mtime >= cutoff:
                                found.append(entry.path)
                    else:
                        if is_jsonl:
                            try:
                                # 檔案可能在游標所記錄的同一秒內追加資料，等於游標時也要重掃。
                                if cutoff is None or entry.stat().st_mtime >= cutoff:
                                    found.append(entry.path)
                            except OSError:
                                pass
                        elif name == "subagents":
                            continue
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(entry.path)
                        except OSError:
                            pass
        except OSError:
            continue
    found.sort(key=lambda p: p.split(os.sep))
    return found


if __name__ == "__main__":
    paths = os.fsdecode(sys.stdin.buffer.read()).split("\n")
    sys.stdout.buffer.writelines(os.fsencode(path) + b"\n" for path in dedupe_codex_rollouts(filter(None, paths)))
