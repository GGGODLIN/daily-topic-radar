#!/usr/bin/env python3
"""memory-conflict-wide.py 確定性部分的測試：挑新筆記、計費、成功判定、快照與引文核對、串流斷線判失敗。不呼叫 SubQ 或判官。"""
import argparse
import contextlib
import datetime as dt
import functools
import http.server
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location('mcw', HERE / 'memory-conflict-wide.py')
mcw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mcw)


def git(repo, *args, date=None):
    env = {**os.environ, 'GIT_AUTHOR_DATE': date, 'GIT_COMMITTER_DATE': date} if date else None
    subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True, env=env)


class NewNotesTest(unittest.TestCase):
    def test_added_in_window_oldest_first_and_only_live_notes(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d).resolve()
            mem = repo / 'memory'
            (mem / 'archive').mkdir(parents=True)
            git(repo, 'init', '-q')
            git(repo, 'config', 'user.email', 't@t')
            git(repo, 'config', 'user.name', 't')
            (mem / 'old.md').write_text('old')
            git(repo, 'add', '.')
            git(repo, 'commit', '-qm', 'old', date='2026-11-01T00:00:00')
            for name in ('a_first.md', '_index_x.md', 'MEMORY.md', 'archive/old2.md', 'gone.md'):
                (mem / name).write_text(name)
            git(repo, 'add', '.')
            git(repo, 'commit', '-qm', 'first', date='2026-12-01T00:00:00')
            (mem / 'z_second.md').write_text('z')
            (mem / 'gone.md').unlink()
            (mem / 'old.md').write_text('old edited')
            git(repo, 'add', '-A')
            git(repo, 'commit', '-qm', 'second', date='2026-12-03T00:00:00')
            got = mcw.new_notes('2026-11-28T00:00:00', '2026-12-04T00:00:00', mcw.current_notes(mem), repo=repo)
            self.assertEqual([p.name for p, _ in got], ['a_first.md', 'z_second.md'])


class BacklogTest(unittest.TestCase):
    """積壓超過上限時，每則都要輪到，不能因為窗尾跳到現在而永久漏掉。"""

    def drain(self, times, cap):
        notes = [(f'n{i:03d}', dt.datetime.fromisoformat(t)) for i, t in enumerate(times)]
        now, since, asked = '2026-12-24T22:00:00+08:00', notes[0][1], []
        for _ in range(len(notes) + 1):
            kept, until = mcw.take_oldest([n for n in notes if n[1] >= since], cap, now)
            asked.append(kept)
            if until == now:
                return asked
            since = dt.datetime.fromisoformat(until)
        self.fail('backlog never drained')

    def test_every_note_is_asked_once_oldest_first(self):
        times = [f'2026-12-{d:02d}T10:00:{s:02d}+08:00' for d in range(5, 20) for s in range(3)]
        asked = self.drain(times, 10)
        self.assertEqual([n for run in asked for n in run], [f'n{i:03d}' for i in range(45)])
        self.assertGreater(len(asked), 4)

    def test_notes_added_in_the_same_second_stay_together(self):
        asked = self.drain(['2026-12-05T10:00:00+08:00'] + ['2026-12-06T10:00:00+08:00'] * 4
                           + ['2026-12-07T10:00:00+08:00'], 3)
        self.assertEqual([len(run) for run in asked], [5, 1])

    def test_weeks_that_stop_early_still_reach_every_note(self):
        """真的走 select → report → commit-cursor：每輪只問成功 2 則就停，仍要全部輪到，中文檔名也算。"""
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d).resolve() / 'claude'
            mem, runs, cursor = repo / 'memory', Path(d) / 'runs', Path(d) / 'cursor.json'
            mem.mkdir(parents=True)
            git(repo, 'init', '-q')
            git(repo, 'config', 'user.email', 't@t')
            git(repo, 'config', 'user.name', 't')
            for i in range(9):
                (mem / f'筆記{i}.md').write_text(str(i))
                git(repo, 'add', '.')
                git(repo, 'commit', '-qm', 'x', date=f'2026-12-0{i // 3 + 5}T10:00:00Z')
            cursor.write_text(json.dumps({'window_end': '2026-12-05T00:00:00+00:00'}))
            args = argparse.Namespace(cursor=str(cursor), days=7, cap=4)
            answer = {'error': None, 'finish': 'stop', 'text': '{"findings": []}'}
            asked = []
            with mock.patch.multiple(mcw, MEMORY=mem, CLAUDE_REPO=repo, current_notes=lambda: sorted(mem.glob('*.md')),
                                     new_notes=functools.partial(mcw.new_notes, repo=repo), rules_text=lambda: 'r'):
                for week in range(6):
                    run = runs / f'w{week}'
                    args.run_dir = str(run)
                    with contextlib.redirect_stdout(io.StringIO()):
                        mcw.cmd_select(args)
                    focus = json.loads((run / 'focus.json').read_text())
                    (run / 'focus').mkdir()
                    for f in focus[:2]:
                        asked.append(f)
                        mcw.record_path(run, f).write_text(json.dumps({'focus': f, **answer}))
                    state = json.loads((run / 'state.json').read_text())
                    (run / 'state.json').write_text(json.dumps({**state, 'scan_complete': len(focus) <= 2}))
                    (run / 'report.md').write_text('r')
                    with contextlib.redirect_stdout(io.StringIO()):
                        mcw.cmd_commit_cursor(args)
        self.assertEqual(sorted(Path(f).name for f in asked), [f'筆記{i}.md' for i in range(9)])

    def test_within_cap_keeps_all_and_moves_to_now(self):
        focus = [('a', dt.datetime.fromisoformat('2026-12-05T10:00:00+08:00'))]
        self.assertEqual(mcw.take_oldest(focus, 1, 'now'), (['a'], 'now'))
        self.assertEqual(mcw.take_oldest(focus * 3, 0, 'now'), (['a'] * 3, 'now'))


class CostAndParseTest(unittest.TestCase):
    def test_call_cost_splits_cached_and_uses_reserve_when_usage_missing(self):
        usage = {'prompt_tokens': 2_600_000, 'prompt_tokens_details': {'cached_tokens': 2_590_000},
                 'completion_tokens': 10_000}
        self.assertAlmostEqual(mcw.call_cost(usage, 9), (10_000 * 0.10 + 2_590_000 * 0.01 + 10_000 * 0.50) / 1e6)
        self.assertEqual(mcw.call_cost(None, 0.36), 0.36)

    def test_only_valid_findings_object_counts_as_answer(self):
        self.assertIsNone(mcw.parse_findings(''))
        self.assertIsNone(mcw.parse_findings('{"findings": [ broken'))
        self.assertIsNone(mcw.parse_findings('{"findings": ["str"]}'))
        self.assertEqual(mcw.parse_findings('{"findings": []}'), [])
        self.assertEqual(mcw.parse_findings('說明 {"findings": [{"kind": "duplicate"}]} 結束'), [{'kind': 'duplicate'}])

    def test_succeeded_requires_stop_and_valid_json(self):
        ok = {'error': None, 'finish': 'stop', 'text': '{"findings": []}'}
        self.assertTrue(mcw.succeeded(ok))
        self.assertFalse(mcw.succeeded({**ok, 'finish': 'length'}))
        self.assertFalse(mcw.succeeded({**ok, 'text': ''}))
        self.assertFalse(mcw.succeeded({**ok, 'error': {'x': 1}}))
        self.assertFalse(mcw.succeeded(None))


class SnapshotAndCandidatesTest(unittest.TestCase):
    def test_snapshot_round_trip_strips_line_prefixes(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = Path(d) / 'a.md', Path(d) / 'b.md'
            a.write_text('第一行\n2| 看起來像前綴\n', encoding='utf-8')
            b.write_text('乙\n', encoding='utf-8')
            snap = mcw.read_snapshot(mcw.build_corpus([a, b]))
            self.assertEqual(snap[str(a)], '第一行\n2| 看起來像前綴')
            self.assertEqual(snap[str(b)], '乙')

    def test_drops_outside_corpus_wrong_focus_misquote_short_and_duplicate(self):
        with tempfile.TemporaryDirectory() as d:
            run = Path(d)
            (run / 'focus').mkdir()
            fa, fb = '/m/a.md', '/m/b.md'
            snap = {fa: '甲說：token 放在 social-info env 裡', fb: '乙說：token 已改放 Keychain 了'}
            good = {'file_a': fa, 'quote_a': 'token 放在  social-info env', 'file_b': fb, 'quote_b': 'token 已改放 Keychain'}
            second_quote = {**good, 'quote_a': '甲說：token 放在'}
            outside = {**good, 'file_b': '/etc/passwd'}
            wrong_focus = {**good, 'file_a': fb, 'file_b': fa}
            misquote = {**good, 'quote_b': 'token 放在 social-info env'}
            short = {**good, 'quote_a': '甲說'}
            findings = [good, good, second_quote, outside, wrong_focus, misquote, short]
            rec = {'focus': fa, 'error': None, 'finish': 'stop', 'text': json.dumps({'findings': findings})}
            (run / 'focus' / 'a.json').write_text(json.dumps(rec))
            (run / 'focus' / 'failed.json').write_text(json.dumps({**rec, 'finish': None, 'error': {'x': 1}}))
            kept, stats = mcw.candidates(run, snap)
            self.assertEqual([k['quote_a'] for k in kept], [good['quote_a'], second_quote['quote_a']])
            self.assertEqual(stats, {'raw': 7, 'malformed': 0, 'outside_corpus': 2, 'misquote': 2, 'duplicate': 1})


class RoundTwoTest(unittest.TestCase):
    def test_malformed_fields_are_skipped_not_raised(self):
        with tempfile.TemporaryDirectory() as d:
            run = Path(d)
            (run / 'focus').mkdir()
            bad = {'file_a': '/m/a.md', 'file_b': ['/m/b.md'], 'quote_a': 12345678, 'quote_b': 'x' * 10}
            rec = {'focus': '/m/a.md', 'error': None, 'finish': 'stop', 'text': json.dumps({'findings': [bad]})}
            (run / 'focus' / 'a.json').write_text(json.dumps(rec))
            kept, stats = mcw.candidates(run, {'/m/a.md': 'a', '/m/b.md': 'b'})
            self.assertEqual((kept, stats['malformed']), ([], 1))

    def test_record_paths_do_not_collide(self):
        run = Path('/r')
        p1 = mcw.record_path(run, str(mcw.MEMORY / 'a' / 'b.md'))
        p2 = mcw.record_path(run, str(mcw.MEMORY / 'a__b.md'))
        p3 = mcw.record_path(run, str(mcw.MEMORY / 'a%2Fb.md'))
        self.assertEqual(len({p1, p2, p3}), 3)

    def test_spent_counts_pending_attempt_at_reserve(self):
        with tempfile.TemporaryDirectory() as d:
            run = Path(d)
            (run / 'focus').mkdir()
            (run / 'focus' / 'x.json').write_text(json.dumps({'attempts': [{'cost': 0.03}, {'pending': True, 'cost': 0.36}]}))
            self.assertAlmostEqual(mcw.spent_so_far(run), 0.39)

    def run_commit(self, run, cursor, state, report=True):
        (run / 'state.json').write_text(json.dumps(state))
        if report:
            (run / 'report.md').write_text('r')
        mcw.cmd_commit_cursor(type('A', (), {'run_dir': str(run), 'cursor': str(cursor)}))
        return json.loads(cursor.read_text())['window_end'] if cursor.exists() else None

    def test_cursor_moves_only_forward_and_only_after_complete_scan(self):
        with tempfile.TemporaryDirectory() as d:
            run, cursor = Path(d), Path(d) / 'cursor.json'
            t1, t0 = '2026-12-10T22:00:00+08:00', '2026-12-03T22:00:00+08:00'
            self.assertIsNone(self.run_commit(run, cursor, {'window_end': t1, 'scan_complete': False}))
            (run / 'report.md').unlink()
            self.assertIsNone(self.run_commit(run, cursor, {'window_end': t1, 'scan_complete': True}, report=False))
            self.assertEqual(self.run_commit(run, cursor, {'window_end': t1, 'scan_complete': True}), t1)
            self.assertEqual(self.run_commit(run, cursor, {'window_end': t0, 'scan_complete': True}), t1)


class PrefixTest(unittest.TestCase):
    def test_prefix_is_focus_independent_and_suffix_names_focus(self):
        p = mcw.build_prefix('RULES', '===== FILE: /x.md =====\n1| hi', 1)
        self.assertNotIn('FOCUS 檔：', p)
        self.assertIn('FOCUS 檔：/m/n.md', mcw.focus_suffix('/m/n.md'))
        self.assertTrue(p.endswith('1| hi\n'))


class StreamTest(unittest.TestCase):
    def serve(self, body_after_headers):
        class H(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def do_POST(self):
                self.rfile.read(int(self.headers.get('Content-Length', 0)))
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.send_header('Transfer-Encoding', 'chunked')
                self.end_headers()
                for chunk in body_after_headers:
                    self.wfile.write(f'{len(chunk):x}\r\n'.encode() + chunk + b'\r\n')
                self.wfile.write(b'0\r\n\r\n')
                self.wfile.flush()

            def log_message(self, *a):
                pass
        srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        orig = mcw.SUBQ_URL
        mcw.SUBQ_URL = f'http://127.0.0.1:{srv.server_port}/'
        self.addCleanup(setattr, mcw, 'SUBQ_URL', orig)

    def test_clean_close_without_finish_is_failure(self):
        self.serve([])
        rec = mcw.ask_subq('p', 'k', 'high', timeout=5)
        self.assertEqual(rec['error'], {'stream_closed_without_finish': True})
        self.assertFalse(mcw.succeeded(rec))

    def test_request_carries_fixed_cache_key(self):
        sent = []

        def fake(req, timeout):
            sent.append(json.loads(req.data))
            raise OSError('stop')
        real, mcw.urllib.request.urlopen = mcw.urllib.request.urlopen, fake
        try:
            mcw.ask_subq('p1', 'k', 'high', timeout=5)
            mcw.ask_subq('p2', 'k', 'medium', timeout=5)
        finally:
            mcw.urllib.request.urlopen = real
        self.assertEqual([b.get('prompt_cache_key') for b in sent], [mcw.CACHE_KEY] * 2)

    def test_normal_stream_collects_text_usage_and_finish(self):
        evs = [{'choices': [{'delta': {'content': '{"findings": []}'}}]},
               {'choices': [{'delta': {}, 'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 5}}]
        self.serve([f'data: {json.dumps(e)}\n\n'.encode() for e in evs] + [b'data: [DONE]\n\n'])
        rec = mcw.ask_subq('p', 'k', 'high', timeout=5)
        self.assertTrue(mcw.succeeded(rec))
        self.assertEqual(rec['usage'], {'prompt_tokens': 5})


if __name__ == '__main__':
    unittest.main()
