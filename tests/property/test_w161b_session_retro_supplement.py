"""session-retro.py：母場採用子代理成果後的補讀材料，要和常規閱讀一樣派得出去；子代理分層的判定。"""
import argparse
import importlib.util
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hypothesis import given, settings
from hypothesis import strategies as st

HERE = Path(__file__).resolve().parents[2] / "scripts/local-analysis"
if str(HERE) not in sys.path:
    sys.path.append(str(HERE))
SPEC = importlib.util.spec_from_file_location("w161_session_retro_supplement", HERE / "session-retro.py")
retro = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(retro)

START = datetime(2026, 10, 20, 1, 0, tzinfo=UTC)
NOW = datetime(2026, 10, 20, 4, 0, tzinfo=UTC)


def _at(seconds):
    return retro.iso(START + timedelta(seconds=seconds))


def _parent(status):
    return [
        {"sessionId": "s1", "type": "user", "timestamp": _at(0), "uuid": "p0", "promptSource": "typed", "origin": {"kind": "human"},
         "message": {"role": "user", "content": "請派工"}},
        {"sessionId": "s1", "type": "assistant", "timestamp": _at(1), "uuid": "p1", "message": {"role": "assistant", "id": "m1", "content": [
            {"type": "tool_use", "id": "call1", "name": "Agent", "input": {"prompt": "查一下"}}]}},
        {"sessionId": "s1", "type": "user", "timestamp": _at(900), "uuid": "p2", "toolUseResult": {"agentId": "a1", "status": status},
         "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "call1", "content": "回來了"}]}}]


def _child(outputs, answer):
    base = {"sessionId": "s1", "agentId": "a1", "isSidechain": True}
    rows = [{**base, "type": "user", "timestamp": _at(2), "uuid": "c0", "message": {"role": "user", "content": "去查"}}]
    for number, (length, failed) in enumerate(outputs):
        rows.append({**base, "type": "assistant", "timestamp": _at(3 + number * 2), "uuid": f"u{number}", "message": {
            "role": "assistant", "id": f"cm{number}", "content": [{"type": "tool_use", "id": f"r{number}", "name": "Read", "input": {"file_path": f"/x{number}"}}]}})
        rows.append({**base, "type": "user", "timestamp": _at(4 + number * 2), "uuid": f"v{number}", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"r{number}", "content": "字y" * (length // 2), **({"is_error": True} if failed else {})}]}})
    return [*rows, {**base, "type": "assistant", "timestamp": _at(600), "uuid": "end", "message": {
        "role": "assistant", "id": "last", "stop_reason": "end_turn", "content": [{"type": "text", "text": answer}]}}]


def _prepare(root, status, child):
    source = root / "projects/work/s1.jsonl"
    log = root / "projects/work/s1/subagents/agent-a1.jsonl"
    log.parent.mkdir(parents=True)
    (root / "reports").mkdir()
    for path, rows in ((source, _parent(status)), (log, child)):
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    parser = retro.parser()
    with (patch.object(retro, "list_transcripts", lambda **_k: [str(source)]), patch.object(retro, "check_transcript_sources", lambda **_k: None),
          patch.object(retro, "prepare_rule_basis", lambda *_a: {"reason": "fixture"}), patch.dict(os.environ, {"HOME": str(root / "home")})):
        found = retro.inventory(parser.parse_args(["inventory", "--projects-root", str(root / "projects"), "--reports-root", str(root / "reports"),
                                                   "--out", str(root / "inventory"), "--now", retro.iso(NOW)]))
        made = retro.prepare(parser.parse_args(["prepare", "--inventory", found["inventory_path"], "--out", str(root / "reports/run"), "--window", "day"]))
    return retro.plan_context(Path(made["plan_path"]))


OUTPUTS = st.lists(st.tuples(st.sampled_from([4, 200, 1500, 2600, 6000]), st.just(False)), min_size=1, max_size=3)


@settings(max_examples=25, deadline=None)
@given(OUTPUTS)
def test_an_adopted_subagent_can_always_be_supplemented(outputs):
    """session-retro.py:2550-2590、3054-3073、3135-3141 | 補讀預覽建得出來，凍結材料就要通過派工核對；工具輸出長短不影響。"""
    with TemporaryDirectory() as tmp, patch.object(retro, "REFERENCES", []):
        root = Path(tmp).resolve()
        plan, run = _prepare(root, "completed", _child(outputs, "完成"))
        child, = plan["subagents"]
        assert child["recognized"] and not child["selected"]
        # 閱讀席指出真人批准採用這份成果後，程式會把它升為必讀；這裡直接給出那個狀態。
        status = {"subagents": [{**child, "classification": "mandatory", "reasons": ["major-adoption"], "reading": "unread"}], "subagent_gaps": []}
        with patch.object(retro, "prior_validation", lambda *_a, **_k: {"units": [], "subagent_status": status}):
            made = retro.supplement_run(argparse.Namespace(plan=str(run / "plan.json")))
        extra, _ = retro.plan_context(Path(made["plan_path"]))
        wanted = set(extra["supplement"]["requested"])
        items = [item for item in retro.stage_items(extra, run, "reading") if item["session"] in wanted]
        given, gaps, _, _ = retro.reading_dispatch(extra, run, Path(made["plan_path"]), items, "workflow")
    assert not gaps
    assert [row["item"]["unit"] for row in given] == [item["unit"] for item in items]
