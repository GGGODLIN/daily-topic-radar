#!/usr/bin/env python3
"""distill-evidence.py 的輸出契約：stdout 只給摘要，逐筆明細（含使用者原話）寫進私有檔。"""

import contextlib
import importlib.util
import io
import json
import stat
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).with_name("distill-evidence.py")
spec = importlib.util.spec_from_file_location("distill_evidence", SCRIPT)
evidence = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evidence)

FULL = {
    "schema_version": 1,
    "coverage": {"status": "partial", "unavailable": ["/run/plan.json"]},
    "corrections": {"verified": [{"quote": "已核原話"}], "pending": [{"quote": "待核原話"}] * 400, "retracted": [], "legacy_unlinked": []},
    "events": {"confirmed": [], "pending": [], "observations": [{"id": "o"}] * 1500, "pending_observations": [{"id": "p"}] * 9000, "status": "available"},
    "writes": 0,
}


class OutputTest(unittest.TestCase):
    def run_main(self, detail_dir):
        original, argv, stdout = evidence.projection, sys.argv, io.StringIO()
        evidence.projection = lambda _args: json.loads(json.dumps(FULL))
        sys.argv = [str(SCRIPT), "--date", "2026-12-22", "--detail-dir", str(detail_dir)]
        try:
            with contextlib.redirect_stdout(stdout):
                evidence.main()
        finally:
            evidence.projection, sys.argv = original, argv
        return stdout.getvalue()

    def test_stdout_is_a_summary_and_details_go_to_a_private_file(self):
        detail_dir = Path(tempfile.mkdtemp()) / "detail"
        for _ in range(2):  # 同日重跑要能覆寫
            text = self.run_main(detail_dir)
        self.assertLess(len(text), 5000)
        self.assertNotIn("待核原話", text)
        summary = json.loads(text)
        self.assertEqual(summary["coverage"], FULL["coverage"])
        self.assertEqual(summary["corrections"], {"verified": FULL["corrections"]["verified"], "pending": 400, "retracted": 0, "legacy_unlinked": 0})
        self.assertEqual(summary["events"], {"confirmed": 0, "pending": 0, "observations": 1500, "pending_observations": 9000, "status": "available"})
        path = Path(summary["detail_path"])
        self.assertEqual(path, detail_dir / "2026-12-22.json")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), FULL)
        self.assertEqual((stat.S_IMODE(path.stat().st_mode), stat.S_IMODE(detail_dir.stat().st_mode)), (0o600, 0o700))


if __name__ == "__main__":
    unittest.main()
