"""session-retro.py：改動是否真的載入（event-evidence）、引文視窗、升主項門檻與派工腳本大小。"""
import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from hypothesis import given, settings
from hypothesis import strategies as st

HERE = Path(__file__).resolve().parents[2] / "scripts/local-analysis"
if str(HERE) not in sys.path:
    sys.path.append(str(HERE))
SPEC = importlib.util.spec_from_file_location("w161_session_retro_evidence", HERE / "session-retro.py")
retro = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(retro)

SETTINGS = settings(max_examples=80, deadline=None)
T0 = datetime(2026, 12, 1, tzinfo=UTC)
STEM = st.text(alphabet="abcdefghij", min_size=3, max_size=8)


def _at(minutes):
    return retro.iso(T0 + timedelta(minutes=minutes))


def _tool(minutes, command, call="t1"):
    return {"type": "assistant", "timestamp": _at(minutes),
            "message": {"role": "assistant", "content": [{"type": "tool_use", "id": call, "name": "Bash", "input": {"command": command}}]}}


def _evidence(rows, change, line):
    with TemporaryDirectory() as tmp:
        path = Path(tmp).resolve() / "sess.jsonl"
        path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
        return retro.event_evidence(path, change["id"], retro.parse_change(change), line)


@SETTINGS
@given(STEM, STEM, st.sampled_from([".py", ".sh"]), st.sampled_from(["-", "_"]), st.sampled_from(["hook", "script"]))
def test_running_another_script_is_not_evidence_that_the_changed_one_ran(prefix, stem, suffix, joiner, kind):
    """session-retro.py:6154-6167 | 只有事件自己呼叫該支 hook／script 才算載入；檔名較長的另一支不算。"""
    name = stem + suffix
    change = {"id": "c1", "kind": kind, "name": name, "effective_time": _at(0)}
    ran = _evidence([_tool(5, f"python3 /opt/tools/{name} --check")], change, 1)
    assert (ran["loaded"], ran["basis"]) == ("loaded", "executed_in_event")
    other = _evidence([_tool(5, f"python3 /opt/tools/{prefix}{joiner}{name} --check")], change, 1)
    assert other["loaded"] == "unchecked", other["reason"]
