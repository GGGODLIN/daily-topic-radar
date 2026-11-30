"""retro-import"""

import importlib.util
import json
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

spec = importlib.util.spec_from_file_location(
    "retro_import", Path(__file__).resolve().parents[2] / "scripts/local-analysis/retro-import.py"
)
importer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(importer)


@given(index=st.integers(0, 100_000), gap=st.integers(1, 12), padding=st.booleans())
def test_cross_anchor_ignores_id_prefixes_and_rejects_duplicate_actual_id(index, gap, padding):
    """scripts/local-analysis/retro-import.py:55-65; e5e368b | cross 證據錨點以精確 ID 及唯一檔案行定位，前綴與空白不干擾。"""
    target = f"pattern-{index}"
    token = json.dumps(target)
    exact = (
        json.dumps({"id": target}, separators=(",", ":")) if padding else json.dumps({"id": target})
    )
    rows = [json.dumps({"id": target + "-extended"})] * gap + [exact, json.dumps({"label": target})]
    assert importer.locate_id(rows, target) == (gap + 1, token)
    with pytest.raises(importer.Reject, match="not a unique cross line"):
        importer.locate_id(rows + [exact], target)
    with pytest.raises(importer.Reject, match="not a unique cross line"):
        importer.locate_id(rows[:gap], target)


@given(index=st.integers(0, 10_000), fillers=st.integers(0, 12))
def test_critic_anchor_binds_the_id_field_of_the_matching_record(index, fillers):
    """scripts/local-analysis/retro-import.py:176-212; e5e368b | 評審錨點必須落在對應 pattern_id 欄位所在行，不可被描述文字中恰巧相同的值誤導。"""
    target = f"pattern-{index}"
    decoy = {"pattern_id": target + "-other", "note": target, "verdict": "counterexample"}
    exact = {"pattern_id": target, "verdict": "supported"}
    report = {"findings": [decoy, exact]}
    lines = ['{"findings": [', " " * fillers + json.dumps(decoy) + ",", json.dumps(exact), "]}"]
    assert json.loads("\n".join(lines)) == report
    hits, copied, limitations = importer.review_hits(
        [("critic.json", "fixture/critic.json", lines, report)], target
    )
    assert not limitations
    assert [(entry["line"], entry["quote"]) for entry in hits] == [(3, json.dumps(target))]
    assert [(entry["line"], entry["finding"]) for entry in copied] == [(3, exact)]
