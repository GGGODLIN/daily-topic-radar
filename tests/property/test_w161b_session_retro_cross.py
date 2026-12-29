"""session-retro.py：跨場階段的追蹤觀察去向、裁決席數、主項範圍與派工檢查。"""
import importlib.util
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hypothesis import given, settings
from hypothesis import strategies as st

HERE = Path(__file__).resolve().parents[2] / "scripts/local-analysis"
if str(HERE) not in sys.path:
    sys.path.append(str(HERE))
SPEC = importlib.util.spec_from_file_location("w161_session_retro_cross", HERE / "session-retro.py")
retro = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(retro)


@settings(max_examples=60, deadline=None)
@given(st.integers(0, 1600))
def test_every_pending_candidate_gets_a_seat_the_dispatcher_accepts(pending):
    """session-retro.py:4298-4306、7102-7120 | 席數跟著候選數長，不再默默丟掉超出的候選；算出來的席次派工腳本也要收。"""
    units = retro.decision_seat_units(pending)
    assert len(units) >= retro.DECISION_MIN_SEATS and len(set(units)) == len(units)
    counts = [len(range(pending)[n * retro.DECISION_SEAT_CANDIDATES:(n + 1) * retro.DECISION_SEAT_CANDIDATES]) for n in range(len(units))]
    assert sum(counts) == pending
    if not pending:
        return
    with TemporaryDirectory() as tmp:
        out = Path(tmp).resolve()
        source = out / "input.json"
        source.write_text("{}\n", encoding="utf-8")
        template = out / "template.js"
        template.write_text("const preset = null\n", encoding="utf-8")
        orders = [{"unit": u, "input_path": str(source), "count": c, "report_path": str(out / f"{u}.json")}
                  for u, c in zip(units, counts, strict=True) if c]
        preset = {"stage": "cross-decide", "model": "m", "effort": "medium", "concurrency": 8, "instructions": "x", "orders": orders}
        with patch.dict(retro.CROSS_TEMPLATES, {"secondary": template}):
            assert retro.secondary_script(preset, out)["orders"] == len(orders)
