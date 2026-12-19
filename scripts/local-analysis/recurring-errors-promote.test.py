import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).with_name('recurring-errors-promote.py')
DATE = '2026-10-20'


class PromoteTest(unittest.TestCase):
    def test_skip_report_has_no_candidate_but_malformed_report_still_fails(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            report = base / f'{DATE}-recurring-errors.md'
            ledger = base / 'pending-actions.jsonl'
            ledger.write_text('{"title":"protected","status":"pending"}\n')
            before = ledger.read_bytes()
            cmd = [sys.executable, '-B', str(SCRIPT), '--date', DATE, '--report', str(report), '--ledger', str(ledger)]
            for text in ('SD 卡不在，本週跳過\n', 'SD 卡不在，本週跳過：/Volumes/Test Archive\n'):
                with self.subTest(text=text):
                    report.write_text(text)
                    run = subprocess.run(cmd, capture_output=True, text=True)
                    self.assertEqual((run.returncode, run.stderr), (0, ''))
                    self.assertEqual(json.loads(run.stdout), {
                        'date': DATE, 'report_path': str(report), 'eligible_count': 0, 'candidate': None,
                    })
                    self.assertEqual(ledger.read_bytes(), before)
            for text in ('# truncated report\n', 'SD 卡不在，本週跳過\nstale analysis\n'):
                with self.subTest(text=text):
                    report.write_text(text)
                    run = subprocess.run(cmd, capture_output=True, text=True)
                    self.assertEqual(run.returncode, 1)
                    self.assertIn('report must contain exactly one recurring pattern section', run.stderr)
                    self.assertEqual(run.stdout, '')
                    self.assertEqual(ledger.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
