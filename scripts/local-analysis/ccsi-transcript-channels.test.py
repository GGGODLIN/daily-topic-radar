import base64
import json
import os
from datetime import datetime
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
SCRIPTS = {
    'M6': 'distill-extract.sh', 'M7': 'distill-errors.sh',
    'M8': 'evidence-level-sample.mjs', 'M9': 'recap-daily.sh',
    'M10': 'rba-verify-sample.sh',
}
DATE = '2026-08-14'
WINDOW_START = '2026-08-13T12:00:00Z'
MISSING = 'cc: /Volumes/Test Archive/claude-projects'
SKIP = f'SD 卡不在，本週跳過 {MISSING}\n'
NORMAL_REPORT = '# Daily Recap fixture\n\n## 2026-08-14\n\n正文。'
FAKE_CCSI = '''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
argv = sys.argv[1:]
assert argv[0] == 'ls', argv
with open(os.environ['CALLS'], 'a') as log:
    log.write(json.dumps(argv) + '\\n')
refresh = '--refresh' in argv
python_check = not refresh and argv.index('--since') < argv.index('--subagents')
code = int(os.environ['REFRESH_STATUS' if refresh else 'PYTHON_CHECK_STATUS' if python_check else 'CHECK_STATUS'])
if code:
    print((os.environ['PYTHON_MISSING'] if python_check else os.environ['MISSING']) if code == 3 else 'fixture: index unavailable', file=sys.stderr)
if refresh:
    # Even a faulty producer that emitted a partial list must not advance state on failure.
    vendors = {argv[i + 1] for i, arg in enumerate(argv) if arg == '--vendor'}
    if 'VENDOR_PATHS' in os.environ:
        for vendor, name in json.loads(os.environ['VENDOR_PATHS']):
            if vendor in vendors:
                print(name)
    else:
        print(os.environ['TRANSCRIPTS'], end='')
raise SystemExit(code)
'''


class Channels(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.home = self.base / 'home'
        self.repo = self.home / 'code/social-info'
        self.out = self.repo / 'reports/local-analysis'
        self.out.mkdir(parents=True)
        self.bin = self.base / 'bin'
        self.bin.mkdir()
        self.executable(self.bin / 'ccsi', FAKE_CCSI)
        local_scripts = self.home / '.claude/scripts'
        local_scripts.mkdir(parents=True)
        (local_scripts / 'extract-errors.py').write_text(
            "import sys\nassert 'fixture intent' in sys.stdin.read()\n"
            "print('[2026-08-14] [error] fixture failure')\nprint('{\"errors_found\": 1}')\n"
        )
        self.scripts = self.repo / 'scripts/local-analysis'
        self.scripts.mkdir(parents=True)
        for name in ('recap-user-batches.py', 'session_jsonl.py'):
            shutil.copyfile(HERE / name, self.scripts / name)
        self.project = self.home / '.claude/projects/fixture with spaces'
        self.project.mkdir(parents=True)
        self.archived = self.base / 'archive with spaces/project/fixture.jsonl'
        self.archived.parent.mkdir(parents=True)
        rows = [
            {'type': 'user', 'timestamp': '2026-08-14T01:00:00.000Z', 'message': {'content': 'fixture intent'}},
            {'type': 'assistant', 'timestamp': '2026-08-14T02:00:00.000Z', 'sessionId': 'fixture', 'message': {
                'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': 'fixture answer ' * 100},
                {'type': 'tool_use', 'name': 'Skill', 'input': {'skill': 'research-before-answer'}}],
            }},
            {'type': 'assistant', 'timestamp': '2026-08-15T02:00:00.000Z', 'sessionId': 'outside-window', 'message': {
                'stop_reason': 'end_turn', 'content': [{'type': 'text', 'text': 'outside window ' * 20}],
            }},
        ]
        self.archived.write_text('\n'.join(map(json.dumps, rows)) + '\n')
        self.local = self.project / 'local.jsonl'
        shutil.copyfile(self.archived, self.local)
        self.executable(self.bin / 'claude', '#!/usr/bin/env python3\n'
                        'import json, os, sys\nfrom pathlib import Path\n'
                        "prompt = sys.argv[-1]\n"
                        "files = next((line.split('=', 1)[1] for line in prompt.splitlines() if line.startswith('SESSION_PATHS_FILE=')), None)\n"
                        "Path(os.environ['PROMPT_CAPTURE']).write_text(prompt + (Path(files).read_text() if files else ''))\n"
                        f"print(json.dumps({{'type': 'assistant', 'message': {{'content': [{{'type': 'text', 'text': {NORMAL_REPORT!r}}}]}}}}))\n"
                        "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False}))\n")
        self.calls = self.base / 'ccsi.calls'
        self.calls.touch()
        self.checkpoint = self.out / 'distill-extract.checkpoint'
        self.checkpoint.write_text('2020-01-02 03:04:05\n')
        self.ledger = self.out / 'distill-candidates.jsonl'
        self.ledger.write_text('{"session":"protected","seq":"old sequence"}\n')
        self.digest = self.out / 'distill-errors.txt'
        self.digest.write_text('previous digest\n')
        self.previous = self.out / '2026-08-12-recap.md'
        self.previous.write_text('previous report\n')
        self.rba_ledger = self.out / 'rba-verify-ledger.jsonl'
        self.rba_ledger.write_text('{"session":"protected"}\n')
        self.prompt = self.base / 'prompt'

    @staticmethod
    def executable(path, content):
        path.write_text(content)
        path.chmod(0o700)

    def invoke(self, item, refresh=0, check=0, mode='sample', python_skip=False, extra_args=(), root_alias=None, python_check=0, vendor_paths=None):
        if python_skip:
            (self.scripts / 'recap-user-batches.py').write_text(
                'import sys\nfrom pathlib import Path\n'
                "out = Path(sys.argv[sys.argv.index('--out') + 1])\nout.mkdir()\n"
                f"manifest = out / 'manifest.json'\nmanifest.write_text({SKIP!r})\nprint(manifest)\n"
            )
        path = HERE / SCRIPTS[item]
        source = path.read_text()
        if any(line.startswith(('OUT_DIR="/Users/linhancheng/code/social-info', 'REPO_DIR="/Users/linhancheng/code/social-info'))
               for line in source.splitlines()):
            # Relocate the dispatcher baseline's literal output directory for safe replay.
            source = source.replace('/Users/linhancheng/code/social-info', str(self.repo))
            source = source.replace('/Users/linhancheng/.local/bin:', f'{self.bin}:')
            path = self.scripts / path.name
            path.write_text(source)
        env = dict(HOME=str(self.home), TMPDIR=str(self.base), TZ='UTC',
                   PATH=f'{self.bin}:{os.environ["PATH"]}', CALLS=str(self.calls),
                   TRANSCRIPTS=f'{self.archived}\n', REFRESH_STATUS=str(refresh), CHECK_STATUS=str(check), PYTHON_CHECK_STATUS=str(python_check), MISSING=MISSING,
                   PYTHON_MISSING='ccsi: source unavailable: /Volumes/Test Archive/claude-projects',
                   DISTILL_OUT_DIR=str(self.out), RECAP_REPO_DIR=str(self.repo), RECAP_DATE=DATE,
                   RECAP_WINDOW_END='2026-08-14T12:00:00Z', RECAP_CLAUDE_BIN=str(self.bin / 'claude'),
                   RECAP_LOG_DIR=str(self.base / 'logs'), PROMPT_CAPTURE=str(self.prompt),
                   RBA_LEDGER=str(self.rba_ledger), RBA_DATE=DATE)
        if vendor_paths is not None:
            env['VENDOR_PATHS'] = json.dumps([(vendor, str(path)) for vendor, path in vendor_paths])
        cmd = ['bash', str(path)]
        if root_alias is not None:
            env['RBA_PROJECTS_DIR'] = str(root_alias)
            env['TRANSCRIPTS'] = f'{self.archived.resolve()}\n'
        if item == 'M10' and mode == 'finalize':
            env['MISSING'] = 'ccsi: source unavailable: /Volumes/Test Archive/claude-projects'
            env['PYTHON_CHECK_STATUS'] = str(check)
            cmd = ['python3', '-B', str(HERE / 'rba-verify-finalize.py'), '--date', DATE,
                   '--ledger', str(self.rba_ledger), '--report', str(self.out / f'{DATE}-rba-verify.md')]
        if item == 'M8':
            cmd = ['node', str(path), '--date', DATE, '--root', str(root_alias or self.project.parent),
                   '--reports', str(self.out), '--mode', mode]
        return subprocess.run([*cmd, *extra_args], cwd=self.repo, env=env, text=True, capture_output=True, check=False)

    def args(self, item, refresh=True):
        args = ['ls', '--refresh', '--strict'] if refresh else ['ls', '--strict']
        args += ['--vendor', 'cc']
        if item == 'M7':
            args += ['--vendor', 'codex']
        args += ['--subagents', 'include' if item == 'M7' else 'exclude']
        cutoffs = {'M6': '2020-01-02T03:04:05+0000', 'M8': '2026-08-08T00:00:00.000Z',
                   'M9': WINDOW_START, 'M10': '2026-08-08T00:00:00.000Z'}
        if item == 'M7':
            actual = self.recorded()[0]
            self.assertEqual(actual[-2], '--since')
            delta = datetime.now().astimezone() - datetime.fromisoformat(actual[-1])
            self.assertAlmostEqual(delta.total_seconds(), 7 * 24 * 3600, delta=60)
            return args + actual[-2:]
        return args + ['--since', cutoffs[item]]

    def expected_rechecks(self):
        shell = self.args(self.item, refresh=False)
        if self.item == 'M9':
            return [['ls', '--strict', '--vendor', 'cc', '--since', '2026-08-13T12:00:00+00:00', '--subagents', 'exclude'], shell]
        return [shell]

    def recorded(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def report(self, item):
        if item == 'M7':
            return self.digest
        if item == 'M8':
            return self.out / f'{DATE}-evidence-level.md'
        if item == 'M9':
            return self.out / f'{DATE}-recap.md'
        return None

    def assert_skip(self, item, result):
        self.assertEqual(result.returncode, 0, result.stderr)
        if item == 'M10':
            self.assertEqual(json.loads(result.stdout), {'eligible': 0, 'samples': [], 'skip_reason': SKIP.strip()})
        else:
            self.assertEqual(self.report(item).read_text() if self.report(item) else result.stdout, SKIP)
        self.assertEqual(self.checkpoint.read_text(), '2020-01-02 03:04:05\n')
        self.assertNotIn('fixture', self.ledger.read_text())
        self.assertEqual(self.previous.read_text(), 'previous report\n')
        self.assertEqual(self.rba_ledger.read_text(), '{"session":"protected"}\n')
        if len(self.recorded()) == 1:
            self.assertFalse(self.prompt.exists(), 'recap must not launch its model after initial exit 3')
        if item == 'M8':
            packet = json.loads(result.stdout)
            batches = packet.pop('batches', [])
            self.assertEqual(packet, {'date': DATE, 'due': True, 'last_success_date': None, 'days_since': None,
                                     'eligible': 0, 'sample_count': 0, 'audit_nonce': '0' * 64,
                                     'attempt_nonce': '0' * 64, 'challenge': '0' * 64, 'skip_reason': SKIP.strip()})
            self.assertEqual(batches, [
                {'index': i, 'range': {'start': i * 2 - 1, 'end': i * 2}, 'path': '', 'audit_nonce': '0' * 64}
                for i in range(1, 11)
            ])
            self.assertEqual(sorted(p.name for p in self.out.glob(f'{DATE}-evidence-level*')), [f'{DATE}-evidence-level.md'])
        print(f'{item} skip body={SKIP.strip()!r}, checkpoint={self.checkpoint.read_text().strip()!r}', flush=True)

    def test_a1_success_uses_one_refresh_and_preserves_results(self):
        result = self.invoke(self.item)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.recorded(), 'no ccsi listing')
        self.assertEqual(self.recorded(), [self.args(self.item), *self.expected_rechecks()])
        if self.item == 'M6':
            self.assertIn('"intent":"fixture intent"', self.ledger.read_text())
            self.assertNotEqual(self.checkpoint.read_text(), '2020-01-02 03:04:05\n')
        if self.item == 'M7':
            self.assertIn(f'=== session: {self.archived} (errors: 1)', self.digest.read_text())
        if self.item == 'M8':
            manifest = json.loads((self.out / f'{DATE}-evidence-level-manifest.json').read_text())
            self.assertEqual([(row['session'], row['path']) for row in manifest['samples']], [('fixture', str(self.archived))])
        if self.item == 'M9':
            self.assertEqual(self.report(self.item).read_text(), f'{NORMAL_REPORT}\n')
            self.assertIn(str(self.archived), self.prompt.read_text())
        if self.item == 'M10':
            self.assertEqual(json.loads(result.stdout), {'eligible': 1, 'samples': [
                {'session': 'fixture', 'invoke': '2026-08-14T02:00:00.000Z', 'path': str(self.archived)}]})
        print(f'{self.item} arguments={self.recorded()!r}, checkpoint={self.checkpoint.read_text().strip()!r}', flush=True)

    def test_a2_initial_unavailable_publishes_only_skip(self):
        result = self.invoke(self.item, refresh=3)
        self.assertTrue(self.recorded(), 'no strict list to detect unavailable sources')
        self.assertEqual(self.recorded(), [self.args(self.item)])
        self.assert_skip(self.item, result)

    def test_a2_recheck_unavailable_publishes_only_skip(self):
        result = self.invoke(self.item, check=3)
        self.assertTrue(self.recorded(), 'no strict recheck before publishing')
        self.assertEqual(self.recorded(), [self.args(self.item), *self.expected_rechecks()])
        self.assert_skip(self.item, result)

    def assert_failures_preserve_state(self, refresh, check):
        if self.report(self.item):
            self.report(self.item).write_text('protected same-day report\n')
        before = {p: p.read_bytes() for p in self.out.iterdir()}
        result = self.invoke(self.item, refresh=refresh, check=check)
        self.assertNotEqual(result.returncode, 0, 'nonzero ccsi status was swallowed')
        self.assertIn('fixture: index unavailable', result.stderr)
        self.assertEqual(result.stdout, '')
        self.assertEqual({p: p.read_bytes() for p in self.out.iterdir()}, before)
        self.assertEqual(self.recorded(), [self.args(self.item)] + ([] if refresh else self.expected_rechecks()))
        print(f'{self.item} failure {refresh}/{check}, checkpoint before/after={self.checkpoint.read_text().strip()!r}; report and ledger bytes match', flush=True)

    def test_a3_initial_failure_is_not_an_empty_listing(self):
        self.assert_failures_preserve_state(refresh=2, check=0)

    def test_a4_recheck_failure_preserves_state_and_reports(self):
        self.assert_failures_preserve_state(refresh=0, check=7)


for item in SCRIPTS:
    globals()[item] = type(item, (Channels,), {'item': item})
del Channels, item


def distill_errors_codex_test(self):
    def rollout(path, label):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'type': 'event_msg', 'timestamp': '2026-08-14T02:00:00Z', 'payload': {
            'type': 'exec_command_end', 'stderr': label, 'command': ['fixture'], 'aggregated_output': 'x' * 1024,
        }}) + '\n')
        return path

    shutil.copyfile(Path.home() / '.claude/scripts/extract-errors.py',
                    self.home / '.claude/scripts/extract-errors.py')
    mirror = self.home / '.claude/projects/codex/2026/08/14'
    copy = rollout(mirror / 'rollout-copy.jsonl', 'stale mirror error')
    native = rollout(self.home / '.codex/sessions/2026/08/14' / copy.name, 'native error')
    unique = rollout(mirror / 'rollout-old.jsonl', 'mirror-only error')
    cc = self.archived
    with cc.open('a') as stream:
        print(json.dumps({'type': 'user', 'timestamp': '2026-08-14T02:00:00Z', 'message': {'content': [
            {'type': 'tool_result', 'is_error': True, 'content': 'Claude error'},
        ]}}), file=stream)
    inputs = [('cc', cc), ('codex', copy), ('codex', native), ('codex', unique)]
    for paths in (inputs, inputs[::-1]):
        result = self.invoke('M7', vendor_paths=paths)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('sessions with errors: 3, total errors: 3', result.stdout)
        digest = self.digest.read_text()
        for path, label in ((cc, 'Claude error'), (native, 'native error'), (unique, 'mirror-only error')):
            self.assertEqual(digest.count(f'=== session: {path} (errors: 1)'), 1, digest)
            self.assertIn(label, digest)
        self.assertNotIn('stale mirror error', digest)

    native.unlink()
    result = self.invoke('M7', vendor_paths=inputs)
    self.assertEqual(result.returncode, 0, result.stderr)
    self.assertIn('sessions with errors: 3, total errors: 3', result.stdout)
    self.assertIn('stale mirror error', self.digest.read_text())


M7.test_codex_mirror_recovers_errors_without_double_counting = distill_errors_codex_test


def python_skip_test(self):
    result = self.invoke('M9', python_skip=True)
    self.assertEqual(result.returncode, 0, result.stderr)
    self.assertEqual(self.report('M9').read_text(), SKIP)
    self.assertFalse(self.prompt.exists())
    self.assertEqual(self.recorded(), [self.args('M9')])


M9.test_a2_accepts_ticket_05_skip_manifest = python_skip_test


def recap_end_to_end_test(self):
    result = self.invoke('M9')
    self.assertEqual(result.returncode, 0, result.stderr)
    refreshes = [args for args in self.recorded() if '--refresh' in args]
    self.assertEqual(refreshes, [self.args('M9')], 'Bash and Python must share a single refreshed listing')
    self.assertEqual(self.recorded(), [*refreshes, *self.expected_rechecks()])
    self.assertEqual(self.report('M9').read_text(), f'{NORMAL_REPORT}\n')
    print(f'recap Bash + Python calls={self.recorded()!r}', flush=True)


def recap_real_python_skip_test(self):
    result = self.invoke('M9', python_check=3)
    self.assertEqual(result.returncode, 0, result.stderr)
    self.assertEqual(self.recorded(), [self.args('M9'), self.expected_rechecks()[0]])
    self.assertEqual(self.report('M9').read_text(), 'SD 卡不在，本週跳過：/Volumes/Test Archive/claude-projects\n')
    self.assertFalse(self.prompt.exists())


M9.test_only_one_refresh_across_recap_wrapper_and_python = recap_end_to_end_test
M9.test_python_recheck_skip_is_published_without_launching_report_model = recap_real_python_skip_test


def rba_publication_test(self):
    report = self.out / f'{DATE}-rba-verify.md'
    manifest = report.with_suffix('.json')
    report.write_text('previous valid report\n')
    ledger_before = self.rba_ledger.read_bytes()
    primary = {'eligible': 1, 'samples': [{'session': 'fixture', 'invoke': '2026-08-14T02:00:00.000Z',
               'path': str(self.archived), 'topic': 'fixture', 'claims': [], 'R1': 'PASS', 'R2': 'PASS', 'R3': 'PASS', 'note': ''}]}
    args = ['--primary-json', json.dumps(primary), '--verifier-json', '{"missed_claims":[],"false_greens":[]}']
    with self.subTest(check=7):
        failed = self.invoke('M10', check=7, mode='finalize', extra_args=args)
        self.assertEqual(failed.returncode, 7, 'late general failure must propagate before any report write')
        self.assertIn('fixture: index unavailable', failed.stderr)
        self.assertEqual(failed.stdout, '')
        self.assertEqual(report.read_text(), 'previous valid report\n')
        self.assertEqual(self.rba_ledger.read_bytes(), ledger_before)
        self.assertFalse(manifest.exists())
    with self.subTest(check=3):
        self.calls.write_text('')
        skipped = self.invoke('M10', check=3, mode='finalize', extra_args=args)
        self.assertEqual(skipped.returncode, 0, skipped.stderr)
        self.assertEqual(self.recorded(), [['ls', '--strict', '--vendor', 'cc', '--since',
                                           '2026-08-08T00:00:00.000Z', '--subagents', 'exclude']])
        self.assertEqual(report.read_text(), 'SD 卡不在，本週跳過：/Volumes/Test Archive/claude-projects\n')
        self.assertEqual(self.rba_ledger.read_bytes(), ledger_before)
        self.assertFalse(manifest.exists())
        self.assertEqual(json.loads(skipped.stdout)['skip_reason'], report.read_text().strip())
    recovered = self.invoke('M10', mode='finalize', extra_args=args)
    self.assertEqual(recovered.returncode, 0, recovered.stderr)
    self.assertEqual(json.loads(manifest.read_text())['eligible'], 1)
    self.assertIn('fixture', report.read_text())
    self.assertNotEqual(self.rba_ledger.read_bytes(), ledger_before)
    print(f'RBA publication recovered after strict checks: {self.recorded()!r}', flush=True)


M10.test_finalizer_rechecks_before_report_or_ledger_writes = rba_publication_test



def evidence_publication_test(self):
    result = self.invoke('M8')
    self.assertEqual(result.returncode, 0, result.stderr)
    nonce = json.loads(result.stdout)['audit_nonce']
    row = {'sample_index': 1, 'result': 'FAIL', 'findings': [
        {'type': 'unsourced-completion', 'quote': 'fixture answer'}]}
    audit = base64.b64encode(json.dumps({'audit_nonce': nonce, 'rows': [row]}).encode()).decode()
    args = ['--audit-b64', audit, '--audit-nonce', nonce]
    self.calls.write_text('')
    skipped = self.invoke('M8', check=3, mode='finalize', extra_args=args)
    self.assertEqual(skipped.returncode, 0, skipped.stderr)
    self.assertEqual(self.recorded(), [self.args('M8', refresh=False)])
    self.assertEqual(self.report('M8').read_text(), SKIP)
    self.assertEqual(json.loads(skipped.stdout), {
        'date': DATE, 'ok': False, 'report_path': str(self.report('M8')),
        'manifest_path': str(self.out / f'{DATE}-evidence-level-manifest.json'), 'eligible': None,
        'sample_count': None, 'tp_style_violation_count': None, 'audit_nonce': None,
        'reaudit_sample_count': 0, 'reaudit_nonce': None, 'top_violations': [], 'challenge': None,
        'skip_reason': SKIP.strip(),
    })
    self.assertFalse((self.out / f'{DATE}-evidence-level.verified.json').exists())
    self.assertFalse((self.out / f'{DATE}-evidence-level.publish.json').exists())
    recovered = self.invoke('M8', mode='finalize', extra_args=args)
    self.assertEqual(recovered.returncode, 0, recovered.stderr)
    self.assertTrue(json.loads(recovered.stdout)['ok'])
    self.assertIn('fixture answer', self.report('M8').read_text())
    self.assertTrue((self.out / f'{DATE}-evidence-level.verified.json').exists())


M8.test_a2_rechecks_after_audit_before_actual_publication = evidence_publication_test


def alias_root_test(self):
    alias = self.base / 'source alias'
    alias.symlink_to(self.archived.parent.parent, target_is_directory=True)
    result = self.invoke(self.item, root_alias=alias)
    self.assertEqual(result.returncode, 0, result.stderr)
    self.assertEqual(self.recorded(), [self.args(self.item), *self.expected_rechecks()])
    self.assertEqual(json.loads(result.stdout)['eligible'], 1, 'an indexed file under a symlink root must count')
    if self.item == 'M8':
        samples = json.loads((self.out / f'{DATE}-evidence-level-manifest.json').read_text())['samples']
    else:
        samples = json.loads(result.stdout)['samples']
    self.assertEqual([(row['session'], row['path']) for row in samples], [('fixture', str(self.archived.resolve()))])


M8.test_custom_root_alias_matches_physical_index_path = alias_root_test
M10.test_custom_root_alias_matches_physical_index_path = alias_root_test


class MigrationGuard(unittest.TestCase):
    @unittest.skipUnless(os.getenv('CCSI_MIGRATION_TEST_MANIFEST'), 'supply the controller’s temporary manifest')
    def test_a6_migrated_sources_pass_guard(self):
        checker = Path.home() / '.claude/scripts/check-ccsi-transcript-migrations.py'
        result = subprocess.run(['python3', str(checker), '--manifest', os.environ['CCSI_MIGRATION_TEST_MANIFEST']],
                                capture_output=True, text=True, check=False)
        print(result.stdout.strip(), flush=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main(verbosity=2)
