"""retro-replay.py：重播兩臂只差目標段落、續跑時已送出的條文不能改、只跑前置判讀的剩餘次數。"""
import importlib.util
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/local-analysis/retro-replay.py"
SPEC = importlib.util.spec_from_file_location("w161_retro_replay", SCRIPT)
replay = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(replay)

SETTINGS = settings(max_examples=100, deadline=None)
SITES = st.lists(st.sampled_from(["old", "new"]), min_size=1, max_size=3)
OLD, NEW = "舊條文：先做再說", "新條文：先查再做"


@SETTINGS
@given(SITES, st.lists(st.sampled_from(["original", "swapped"]), min_size=1, max_size=4), st.sampled_from(["old", "new"]))
def test_a_paragraph_that_was_already_sent_cannot_be_edited_on_resume(recorded, arms, edited):
    """retro-replay.py:830-872、898-904 | 續跑先對欄位：已經隨某次呼叫送出的條文若被改過，必須列為不符，不能混進同一份實驗。"""
    versions = replay.arm_bodies({}, [{"recorded": version} for version in recorded])
    sent = {version for arm in arms for version in versions[arm]}
    change = {"id": "c1", "kind": "rule", "rule_path": "/r", "effective_time": "2026-12-01T00:00:00Z", "old_text": OLD, "new_text": NEW}
    record = {"status": "incomplete", "change": {k: change[k] for k in ("id", "kind", "rule_path", "effective_time")},
              "rule_versions": {"old_text": OLD, "new_text": NEW, "recorded": recorded[-1]},
              "replacements": [{"session_line": n, "path": "/r", "recorded": version} for n, version in enumerate(recorded)],
              "attempts": [{"arm": arm, "version": versions[arm][-1], "outcome": "ok"} for arm in arms]}
    spec = {"change": {**change, edited + "_text": "改寫過的條文"}, "event": {"session_file": "/s.jsonl", "response_line": 9},
            "route": {"label": "a", "relay": "b", "key_env": "K"}, "condition": "c"}
    reported = replay.resume_mismatches(record, spec, "http://127.0.0.1:9", None, 10)
    assert (f"change.{edited}_text" in reported) == (edited in sent)
