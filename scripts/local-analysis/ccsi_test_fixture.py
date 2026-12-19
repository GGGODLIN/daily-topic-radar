"""Fake ccsi at the executable boundary for transcript-reader tests."""

import json
import os
import sys
from pathlib import Path

UNAVAILABLE = 'SD 卡不在，本週跳過：/Volumes/Test-Archive/claude-projects\n'


def ccsi_env(temp, *, root=None, paths=None, listing=0, recheck=0):
    temp = Path(temp).resolve()
    binary = temp / 'fake-ccsi'
    binary.write_text(f'#!{sys.executable}\n' + '''
import json
import os
import sys
from datetime import datetime
from pathlib import Path

args = sys.argv[1:]
config = json.loads(os.environ['FAKE_CCSI_CONFIG'])
with Path(config['log']).open('a', encoding='utf-8') as log:
    log.write(json.dumps(args) + '\\n')
refresh = '--refresh' in args
rc = config['listing'] if refresh else config['recheck']
if rc:
    print('ccsi: source unavailable: /Volumes/Test-Archive/claude-projects' if rc == 3 else 'index unavailable', file=sys.stderr)
    sys.exit(rc)
if refresh:
    paths = config['paths']
    if paths is None:
        root = Path(config['root'])
        since = datetime.fromisoformat(args[args.index('--since') + 1]).timestamp() if '--since' in args else None
        for parent, dirs, files in os.walk(root, followlinks=True):
            dirs[:] = [name for name in dirs if name != 'subagents']
            for name in sorted(files):
                path = Path(parent) / name
                if path.suffix == '.jsonl' and (since is None or not path.exists() or path.stat().st_mtime >= since):
                    print(path)
    else:
        print('\\n'.join(paths))
''', encoding='utf-8')
    binary.chmod(0o700)
    return {**os.environ, 'CCSI_BIN': str(binary), 'PYTHONDONTWRITEBYTECODE': '1',
            'FAKE_CCSI_CONFIG': json.dumps({'root': os.fspath(root) if root is not None else None,
                                            'paths': list(map(os.fspath, paths)) if paths is not None else None,
                                            'listing': listing, 'recheck': recheck,
                                            'log': str(temp / 'ccsi-calls.jsonl')})}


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
