#!/usr/bin/env python3
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from ccsi_test_fixture import UNAVAILABLE, ccsi_calls, ccsi_env, expected_calls

SCRIPT = Path(__file__).with_name('recap-user-batches.py')


class RecapUserBatchesTest(unittest.TestCase):
  def test_collects_non_keyword_corrections_with_exact_window_and_batches(self):
    with tempfile.TemporaryDirectory() as temp:
      root = Path(temp) / 'projects'
      project = root / 'example'
      project.mkdir(parents=True)
      source = project / 'session.jsonl'
      rows = [
        {'type': 'user', 'timestamp': '2026-10-24T00:00:00Z', 'message': {'content': '排除下界'}},
        {'type': 'user', 'timestamp': '2026-10-24T00:00:01Z', 'message': {'content': '沒看到workflow啊'}},
        {'type': 'user', 'timestamp': '2026-10-24T08:00:00+08:00', 'message': {'content': '同一下界也排除'}},
        {'type': 'user', 'timestamp': '2026-10-24T12:00:00Z', 'message': {'content': [{'type': 'tool_result', 'content': '工具內不要'}, {'type': 'text', 'text': '又停了？'}]}},
        {'type': 'user', 'timestamp': '2026-10-25T00:00:00Z', 'message': {'content': '你還是沒有動作'}},
        {'type': 'user', 'timestamp': '2026-10-25T00:00:01Z', 'message': {'content': '排除上界之外'}},
        {'type': 'user', 'timestamp': '2026-10-24T12:00:00Z', 'isMeta': True, 'message': {'content': '注入文字'}},
        {'type': 'user', 'timestamp': '2026-10-24T12:00:00Z', 'message': {'content': '<task-notification>背景通知</task-notification>'}},
        {'type': 'user', 'timestamp': '2026-10-24T12:00:00Z', 'message': {'content': 'Base directory for this skill: /skill\n指示'}},
        {'type': 'user', 'timestamp': '2026-10-24T12:00:00Z', 'message': {'content': '<command-message>wait-what</command-message>\n<command-name>/wait-what</command-name>\n很長的注入正文'}},
        {'type': 'user', 'timestamp': '2026-10-24T12:00:00Z', 'origin': {'kind': 'worker'}, 'message': {'content': 'worker 轉送'}},
        {'type': 'user', 'timestamp': '2026-10-24T12:00:00Z', 'message': {'content': '普通回應也要讀'}},
      ]
      source.write_text('\n'.join(json.dumps(x, ensure_ascii=False) for x in rows) + '\n')
      os.utime(source, (1792886401, 1792886401))
      sub = project / 'subagents'
      sub.mkdir()
      (sub / 'agent.jsonl').write_text(json.dumps(rows[1]))
      out = Path(temp) / 'batches'
      run = subprocess.run([sys.executable, '-I', '-B', str(SCRIPT), '--root', str(root), '--start', '2026-10-24T00:00:00Z', '--end', '2026-10-25T00:00:00Z', '--out', str(out), '--batch-size', '2'], capture_output=True, text=True, env=ccsi_env(temp, root=root))
      self.assertEqual(run.returncode, 0, run.stderr)
      manifest = json.loads(Path(run.stdout.strip()).read_text())
      self.assertEqual(manifest['message_count'], 5)
      self.assertEqual([x['count'] for x in manifest['batches']], [2, 2, 1])
      messages = [json.loads(line) for batch in manifest['batches'] for line in Path(batch['path']).read_text().splitlines()]
      self.assertEqual([x['text'] for x in messages], ['沒看到workflow啊', '又停了？', '/wait-what', '普通回應也要讀', '你還是沒有動作'])
      self.assertEqual([x['line'] for x in messages], [2, 4, 10, 12, 5])
      self.assertTrue(all(x['path'] == str(source.resolve()) and x['session'] == 'session.jsonl' for x in messages))

  def test_reports_unparseable_records_without_inventing_message_timestamps(self):
    with tempfile.TemporaryDirectory() as temp:
      root = Path(temp) / 'projects'
      root.mkdir()
      (root / 'session.jsonl').write_text('\n'.join([
        'not-json',
        json.dumps({'type': 'user', 'message': {'content': '有內容但沒有時間'}}),
        json.dumps({'type': 'user', 'timestamp': '2026-10-24T12:00:00Z', 'message': None}),
        json.dumps({'type': 'user', 'timestamp': '2026-10-24T12:00:00Z', 'message': {'content': '普通對話'}}),
      ]) + '\n')
      with (root / 'session.jsonl').open('ab') as source:
        source.write(b'{"broken":"\xff"}\n')
      run = subprocess.run([sys.executable, '-I', '-B', str(SCRIPT), '--root', str(root), '--start', '2026-10-24T00:00:00Z', '--end', '2026-10-25T00:00:00Z', '--out', str(Path(temp) / 'out')], capture_output=True, text=True, env=ccsi_env(temp, root=root))
      self.assertEqual(run.returncode, 0, run.stderr)
      manifest = json.loads(Path(run.stdout.strip()).read_text())
      self.assertEqual(manifest['message_count'], 1)
      self.assertEqual(manifest['diagnostics']['invalid_records'], 2)
      self.assertEqual(manifest['diagnostics']['human_messages_without_valid_timestamp'], 1)

  def test_skips_vanished_jsonl_files_without_failing(self):
    with tempfile.TemporaryDirectory() as temp:
      root = Path(temp) / 'projects'
      root.mkdir()
      (root / 'ok.jsonl').write_text(
        json.dumps({'type': 'user', 'timestamp': '2026-10-24T12:00:00Z', 'message': {'content': '仍在的對話'}}) + '\n'
      )
      (root / 'vanished.jsonl').symlink_to(root / 'does-not-exist.jsonl')
      run = subprocess.run([sys.executable, '-I', '-B', str(SCRIPT), '--root', str(root), '--start', '2026-10-24T00:00:00Z', '--end', '2026-10-25T00:00:00Z', '--out', str(Path(temp) / 'out')], capture_output=True, text=True, env=ccsi_env(temp, root=root))
      self.assertEqual(run.returncode, 0, run.stderr)
      manifest = json.loads(Path(run.stdout.strip()).read_text())
      self.assertEqual(manifest['message_count'], 1)
      self.assertEqual(manifest['diagnostics']['skipped_missing_files'], 1)

  def test_parallel_and_serial_match_on_adversarial_json_and_large_corpus(self):
    with tempfile.TemporaryDirectory() as temp:
      root = Path(temp) / 'projects'
      pad = 'A' * 3000
      for idx in range(10):
        proj = root / f'p{idx:02d}'
        proj.mkdir(parents=True)
        lines = [
          f'{{"type":"\\u0075ser","timestamp":"2026-10-24T10:{idx:02d}:00Z","message":{{"content":"escaped {idx}"}}}}'.encode(),
          f'{{"type":"assistant","payload":"{pad}",}}'.encode(),
          f'{{"type":"assistant","payload":"{pad}\t{pad}"}}'.encode(),
          b'{"type":"assistant","payload":"' + pad.encode() + b'\xff' + pad.encode() + b'"}',
          b'\x0b\x0c   ',
          f'["{pad}","x"]'.encode(),
          f'{{"type":"assistant","n":NaN,"payload":"{"B" * 240000}"}}'.encode(),
          f'{{"type":"user","timestamp":"2026-10-24T11:{idx:02d}:00Z","message":{{"content":[{{"type":"text","text":"圖文 {idx}"}},{{"type":"image","data":"{pad}"}}]}}}}'.encode(),
          f'{{"type":"assistant","type":"user","timestamp":"2026-10-24T12:{idx:02d}:00Z","message":{{"content":"dup {idx}"}}}}\r'.encode(),
        ]
        (proj / f's{idx:02d}.jsonl').write_bytes(b'\n'.join(lines) + b'\n')

      def run_with(workers, out_name):
        env = {**ccsi_env(temp, root=root), 'RECAP_USER_BATCHES_WORKERS': str(workers)}
        res = subprocess.run(
          [sys.executable, '-I', '-B', str(SCRIPT), '--root', str(root), '--start', '2026-10-24T00:00:00Z', '--end', '2026-10-25T00:00:00Z', '--out', str(Path(temp) / out_name)],
          capture_output=True, text=True, env=env,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        man = json.loads(Path(res.stdout.strip()).read_text())
        msgs = [json.loads(ln) for b in man['batches'] for ln in Path(b['path']).read_text().splitlines()]
        return man['diagnostics'], msgs

      diag1, msgs1 = run_with(1, 'out1')
      diag4, msgs4 = run_with(4, 'out4')
      self.assertEqual(diag4, diag1)
      self.assertEqual(msgs4, msgs1)
      self.assertEqual(diag1['files_enumerated'], 10)
      self.assertEqual(diag1['invalid_records'], 40)
      self.assertEqual(len(msgs1), 30)


class CcsiRecapTest(unittest.TestCase):
  def test_explicit_root_accepts_ccsi_source_alias(self):
    with tempfile.TemporaryDirectory() as temp:
      home = Path(temp).resolve()
      root = home / 'projects'
      source = root / 'project' / 'session.jsonl'
      source.parent.mkdir(parents=True)
      source.write_text(json.dumps({'type': 'user', 'timestamp': '2026-10-24T12:00:00Z',
                                    'content': 'message through an alias'}) + '\n')
      alias = home / 'projects-alias'
      alias.symlink_to(root, target_is_directory=True)
      outside = home / 'outside' / 'unrelated.jsonl'
      outside.parent.mkdir()
      outside.write_bytes(source.read_bytes())
      for requested, listed in ((alias, source), (root, alias / 'project' / source.name)):
        with self.subTest(requested=requested.name, listed=listed.parent.parent.name):
          out = home / f'out-{requested.name}'
          env = {**ccsi_env(home, paths=[outside, listed]), 'HOME': str(home)}
          run = subprocess.run([sys.executable, '-I', '-B', str(SCRIPT), '--root', str(requested),
                                '--start', '2026-10-24T00:00:00Z', '--end', '2026-10-25T00:00:00Z',
                                '--out', str(out)], env=env, capture_output=True, text=True)
          self.assertEqual(run.returncode, 0, run.stderr)
          manifest = json.loads((out / 'manifest.json').read_text())
          self.assertEqual(manifest['message_count'], 1)
          row = json.loads(Path(manifest['batches'][0]['path']).read_text())
          self.assertEqual((row['path'], row['text']), (str(source), 'message through an alias'))

  def test_ccsi_window_and_report_publication(self):
    for listing, recheck in ((0, 0), (3, 0), (0, 3), (7, 0), (0, 7)):
      with self.subTest(listing=listing, recheck=recheck), tempfile.TemporaryDirectory() as temp:
        home = Path(temp).resolve()
        root = home / '.claude' / 'projects'
        root.mkdir(parents=True)
        source = home / 'archive' / 'session.jsonl'
        source.parent.mkdir()
        source.write_text('\n'.join(json.dumps({'type': 'user', 'timestamp': stamp, 'content': text})
                                    for stamp, text in [('2026-10-24T00:00:00Z', 'too early'),
                                                        ('2026-10-25T00:00:00Z', 'archived message'),
                                                        ('2026-10-25T00:00:01Z', 'too late')]) + '\n')
        out = home / 'out'
        report = out / 'manifest.json'
        old_report = b'{"message_count": 42}\n'
        if 7 in (listing, recheck):
          out.mkdir()
          report.write_bytes(old_report)
        env = {**ccsi_env(home, paths=[source], listing=listing, recheck=recheck), 'HOME': str(home)}
        run = subprocess.run([sys.executable, '-I', '-B', str(SCRIPT), '--root', str(root),
                              '--start', '2026-10-24T00:00:00Z', '--end', '2026-10-25T00:00:00Z',
                              '--out', str(out)], env=env, capture_output=True, text=True)
        if 3 in (listing, recheck):
          self.assertEqual((run.returncode, report.read_text()), (0, UNAVAILABLE))
          self.assertEqual(list(out.iterdir()), [report])
        elif 7 in (listing, recheck):
          with self.subTest(property='protected report'):
            self.assertEqual(report.read_bytes(), old_report)
          with self.subTest(property='ordinary error'):
            self.assertEqual(run.returncode, 7, run.stderr)
        else:
          manifest = json.loads(report.read_bytes())
          self.assertEqual(manifest['message_count'], 1)
          message = json.loads(Path(manifest['batches'][0]['path']).read_bytes())
          self.assertEqual((message['text'], message['path']), ('archived message', str(source)))
        with self.subTest(property='query'):
          self.assertEqual(ccsi_calls(home), expected_calls('2026-10-24T00:00:00+00:00')[:1 if listing else 2])


if __name__ == '__main__':
  unittest.main()
