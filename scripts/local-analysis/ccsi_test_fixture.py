#!/usr/bin/env python3
"""Fake ccsi at the executable boundary for local-analysis tests."""

from datetime import datetime
import json
import os
import sys
from pathlib import Path

SOURCE = '/Volumes/SD-Archive/claude-projects'
UNAVAILABLE = f'SD 卡不在，本週跳過：{SOURCE}\n'


def ccsi_env(temp, *, root=None, paths=None, listing=0, recheck=0):
    env = {key: value for key, value in os.environ.items() if not key.startswith('CCSI_FIXTURE_')}
    env.update(CCSI_BIN=str(Path(__file__).resolve()), PYTHONDONTWRITEBYTECODE='1',
               CCSI_FIXTURE_LIST_RC=str(listing), CCSI_FIXTURE_CHECK_RC=str(recheck),
               CCSI_FIXTURE_LOG=str(Path(temp).resolve() / 'ccsi-calls.jsonl'))
    if paths is not None:
        env['CCSI_FIXTURE_PATHS'] = '\n'.join(map(os.fspath, paths))
    elif root is not None:
        env['CCSI_FIXTURE_ROOT'] = os.fspath(root)
    return env


def listed_paths(args, env):
    if 'CCSI_FIXTURE_VENDOR_PATHS' in env:
        vendors = {args[i + 1] for i, arg in enumerate(args) if arg == '--vendor'}
        yield from (path for vendor, path in json.loads(env['CCSI_FIXTURE_VENDOR_PATHS'])
                    if not vendors or vendor in vendors)
    elif 'CCSI_FIXTURE_PATHS' in env:
        yield from env['CCSI_FIXTURE_PATHS'].splitlines()
    else:
        root = Path(env['CCSI_FIXTURE_ROOT'])
        since = datetime.fromisoformat(args[args.index('--since') + 1]).timestamp() if '--since' in args else None
        include = '--subagents' in args and args[args.index('--subagents') + 1] == 'include'
        for parent, dirs, files in os.walk(root, followlinks=True):
            dirs[:] = sorted(name for name in dirs if include or name != 'subagents')
            for name in sorted(files):
                path = Path(parent) / name
                # A broken symlink stands in for a path ccsi indexed before it disappeared.
                if path.suffix == '.jsonl' and (since is None or not path.exists() or path.stat().st_mtime >= since):
                    yield path


def main(args, env):
    if log := env.get('CCSI_FIXTURE_LOG'):
        with open(log, 'a', encoding='utf-8') as stream:
            print(json.dumps(args), file=stream)
    phase = 'LIST' if '--refresh' in args else 'CHECK'
    rc = int(env.get(f'CCSI_FIXTURE_{phase}_RC', '0'))
    if rc == 3:
        if phase == 'LIST':
            print('index: failed=7', file=sys.stderr)
        print(f'ccsi: source unavailable: {SOURCE}', file=sys.stderr)
    elif rc:
        print('ccsi: simulated index failure', file=sys.stderr)
    elif phase == 'LIST':
        for path in listed_paths(args, env):
            print(path)
    return rc


def ccsi_calls(temp):
    log = Path(temp) / 'ccsi-calls.jsonl'
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def query(since=None):
    args = ['--vendor', 'cc']
    if since is not None:
        args += ['--since', since]
    return args + ['--subagents', 'exclude']


def expected_calls(since=None):
    return [['ls', '--refresh', '--strict', *query(since)], ['ls', '--strict', *query(since)]]


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:], os.environ))
