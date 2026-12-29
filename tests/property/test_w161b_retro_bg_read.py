"""retro-bg-read.py：背景閱讀回件的落檔、收據與輪詢契約。"""
import contextlib
import importlib.util
import io
import json
import sys
import urllib.request
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hypothesis import given, settings
from hypothesis import strategies as st

HERE = Path(__file__).resolve().parents[2] / "scripts/local-analysis"
if str(HERE) not in sys.path:
    sys.path.append(str(HERE))


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bg = _load("w161_retro_bg_read", "retro-bg-read.py")
retro = _load("w161_retro_for_bg", "session-retro.py")

UNIT, SESSION = "s01-u01", "sess"
SETTINGS = settings(max_examples=60, deadline=None)
TEXT = st.text(alphabet=st.characters(exclude_categories=["Cs"]), max_size=20)


def _finish(tmp, reply, pages=("hello",)):
    root = Path(tmp).resolve()
    out = root / "bg"
    files = []
    for number, text in enumerate(pages, 1):
        page = root / f"p{number:02d}.txt"
        page.write_text(text, encoding="utf-8")
        files.append(str(page))
    item = {"unit": UNIT, "session": SESSION, "report_path": str(root / f"reports/{UNIT}.json")}
    request = out / f"requests/{UNIT}.json"
    bg.save(request, bg.request_body("gpt-6.3-astra", "shared", "prompt", files, "high", "8h"))
    state = {UNIT: {"attempt": "a", "status": "in_progress", "window": "8h", "request_path": str(request)}}
    response = {"id": "resp_1", "status": "completed", "usage": {},
                "output": [{"type": "message", "content": [{"type": "output_text", "text": reply}]}]}
    # 回應是從 HTTP 內文 json.loads 來的，先走一次同樣的往返。
    response = json.loads(json.dumps(response))
    with contextlib.redirect_stdout(io.StringIO()):
        bg.finish(out, retro, item, response, files, state)
    return out, item, state, files


@SETTINGS
@given(st.one_of(st.none(), st.booleans(), st.integers(), TEXT, st.lists(TEXT, max_size=2),
                 st.dictionaries(TEXT, TEXT, max_size=2)))
def test_unrecognised_report_status_is_held_for_inspection(status):
    """retro-bg-read.py:154-159 | status 不在已知集合就列 receipt-needs-inspection，不論模型給什麼 JSON 型別。"""
    known = {"complete", "partial", "failed"}
    reply = json.dumps({"unit": UNIT, "session": SESSION, "status": status, "findings": []})
    with TemporaryDirectory() as tmp:
        _, item, state, _ = _finish(tmp, reply)
        expected = "completed" if isinstance(status, str) and status in known else "receipt-needs-inspection"
        assert state[UNIT]["status"] == expected
        assert Path(item["report_path"]).exists() == (expected == "completed")


@SETTINGS
@given(st.sampled_from(["findings", "tracking_observations"]),
       st.one_of(st.none(), st.booleans(), st.integers(-5, 5), st.floats(allow_nan=False, allow_infinity=False),
                 TEXT, st.lists(TEXT, max_size=2), st.dictionaries(TEXT, TEXT, max_size=2)))
def test_malformed_report_lists_do_not_abort_the_reading_run(field, value):
    """retro-bg-read.py:150 | 形狀不合的回件算「已回但不合格」交給 validate／--repair，不能讓整輪中斷。"""
    reply = json.dumps({"unit": UNIT, "session": SESSION, "status": "complete", field: value})
    with TemporaryDirectory() as tmp:
        out, item, state, _ = _finish(tmp, reply)
        assert state[UNIT]["status"] in {"completed", "receipt-needs-inspection"}
        if state[UNIT]["status"] == "completed":
            assert json.loads(Path(item["report_path"]).read_text(encoding="utf-8"))[field] == value


class _Reply(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


@SETTINGS
@given(st.dictionaries(st.sampled_from(["id", "status"]), st.text(max_size=8), min_size=1), st.data())
def test_truncated_http_success_body_is_reported_not_raised(payload, data):
    """retro-bg-read.py:60-74,364-366 | 讀回內容驗不了就記 readback-unverified 續輪詢；截斷的 200 內文不該炸掉整輪。"""
    raw = json.dumps(payload).encode()
    body = raw[:data.draw(st.integers(0, len(raw)))]
    with patch.object(urllib.request, "urlopen", lambda *_a, **_k: _Reply(body)):
        status, got = bg.call("GET", "https://example.invalid/r", "k")
    assert isinstance(status, int)
    if body == raw:
        assert (status, got) == (200, payload)
    else:
        assert not (status == 200 and isinstance(got, dict) and got == payload)
