"""session-retro.py：裁決席次多到三位數時，任何一席交過報告後，重跑 decide 都要停下，不能換掉那一席的輸入。"""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from test_w161b_session_retro_cross import retro

PLAN = {"models": {"merge": "m"}, "efforts": {"merge": "high"}, "concurrency": 8}


@pytest.mark.parametrize("seat", [2, 100])
def test_a_seat_that_wrote_keeps_its_input_when_decide_is_rerun(seat):
    rows = [{"id": f"P{n}", "source_finding_ids": [f"f{n}"]} for n in range(retro.DECISION_SEAT_CANDIDATES * (seat - 1) + 2)]
    synthesis = {"patterns": [], "dispositions": []}
    with TemporaryDirectory() as tmp, patch.object(retro, "composition_writer", return_value={"report": synthesis}):
        run = Path(tmp).resolve()
        (run / "reports").mkdir()
        retro.save(run / "cross-synthesis-preset.json", {"report_path": str(run / "reports/cross-session.json")})
        retro.save(run / "cross-batch-results.json", {"batches": [{"patterns": rows, "dispositions": []}]})
        assert retro.prep_decide(PLAN, run, ["synthesis"])["seats"] == seat
        kept = [run / f"cross-decide-{seat:02d}-input.json", run / "cross-decide-preset.json"]
        before = [path.read_bytes() for path in kept]
        retro.save(run / f"reports/cross-decide-{seat:02d}.json", {"status": "partial"})
        synthesis.update(patterns=[rows[0]], dispositions=[{"id": "f0"}])
        with pytest.raises(retro.Invalid, match="already wrote"):
            retro.prep_decide(PLAN, run, ["synthesis"])
        assert [path.read_bytes() for path in kept] == before
