import importlib.util
import json
import re
import sqlite3
from argparse import Namespace
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from hypothesis import given
from hypothesis import strategies as st

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/local-analysis/session-audit-consume.py"
SPEC = importlib.util.spec_from_file_location("property_session_audit_consume", SCRIPT)
consume = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(consume)

IDS = st.integers(0, 10_000)
WORDS = st.text(alphabet="abc xyz甲乙丙", min_size=1, max_size=25)
DATE = "2026-01-15"


@given(st.lists(st.tuples(IDS, IDS), min_size=1, max_size=12))
def test_cursor_tracks_independent_monotonic_watermarks(updates):
    """scripts/local-analysis/session-audit-consume.py:2 | 水位線各自遞增，重讀後保有相同的水位線與歷史。"""
    with TemporaryDirectory(dir=Path(__file__).parent) as directory:
        state = Path(directory)
        max_finding = max_rule = 0
        for index, (finding_id, rule_id) in enumerate(updates, 1):
            before = (max_finding, max_rule)
            saved = consume.save_cursor(state, finding_id, rule_id, f"report-{index}.md")
            max_finding = max(max_finding, finding_id)
            max_rule = max(max_rule, rule_id)
            assert (saved["last_finding_id"], saved["last_rule_tag_id"]) == (max_finding, max_rule)
            assert consume.load_cursor(state) == saved
            assert len(saved["history"]) == index
            last = saved["history"][-1]
            assert (last["from_finding_id"], last["from_rule_tag_id"]) == before


@given(IDS, IDS, st.text(alphabet="[]{} abc甲乙丙", min_size=1, max_size=25), st.booleans())
def test_invalid_report_cannot_advance_cursor_or_create_ledger(finding_id, rule_id, body, malformed_array):
    """6b88bbad | 嵌入標記缺失或 JSON 無效時，提交保持既有游標與帳本。"""
    with TemporaryDirectory(dir=Path(__file__).parent) as directory:
        state = Path(directory)
        report = state / "report.md"
        ledger = state / "ledger.jsonl"
        text = f"<!-- session-audit-ledger-findings: [x{body}] -->" if malformed_array else f"# {body}"
        report.write_text(text, encoding="utf-8")
        consume.save_cursor(state, finding_id, rule_id, "previous.md")
        cursor = state / consume.CURSOR_FILENAME
        prior = cursor.read_bytes()
        args = Namespace(
            state=str(state), report=str(report), date=DATE, findings_file=None, ledger=str(ledger),
            finding_id=finding_id + 1, rule_tag_id=rule_id + 1, note="",
        )
        output = StringIO()
        with redirect_stdout(output):
            assert consume.cmd_commit(args) == 1
        assert json.loads(output.getvalue())["ok"] is False
        assert cursor.read_bytes() == prior
        assert not ledger.exists()


@given(st.lists(st.tuples(WORDS, WORDS), max_size=10), st.booleans())
def test_embedded_findings_round_trip_order_and_unicode(entries, compact):
    """scripts/local-analysis/session-audit-consume.py:279 | 合法嵌入陣列保留筆數、順序與 Unicode。"""
    rows = [{"title": title, "note": note} for title, note in entries]
    payload = json.dumps(rows, ensure_ascii=False, indent=None if compact else 2)
    with TemporaryDirectory(dir=Path(__file__).parent) as directory:
        report = Path(directory) / "report.md"
        report.write_text(f"# 摘要\n\n<!-- session-audit-ledger-findings:\n{payload}\n-->\n", encoding="utf-8")
        assert consume.extract_findings_from_report(str(report)) == rows


@given(st.text(alphabet="abAB19-. :_甲乙💬", max_size=220), IDS)
def test_normalized_source_key_is_stable_under_retry(raw, fallback):
    """scripts/local-analysis/session-audit-consume.py:269 | 來源鍵長度與字元受限，重新正規化不改身分。"""
    normalized = consume.sanitize_source_key(raw, fallback, DATE)
    assert normalized.startswith("session-audit-consume:") and len(normalized) <= 128
    assert set(normalized) <= set("abcdefghijklmnopqrstuvwxyz0123456789:._-")
    assert consume.sanitize_source_key(normalized, fallback, DATE) == normalized


@given(st.lists(st.booleans(), min_size=2, max_size=14), st.integers(1, 5), IDS)
def test_prepare_batches_only_latest_unresolved_issues(open_states, batch_size, checkpoint):
    """7fed648 / scripts/local-analysis/session-audit-consume.py:105 | 已關閉事件不回流，全數未解事件按水位與批次順序保留。"""
    with TemporaryDirectory(dir=Path(__file__).parent) as directory:
        state = Path(directory)
        with closing(sqlite3.connect(state / "state.sqlite")) as conn:
            conn.executescript("""
                CREATE TABLE sources (inode, path, classification, generation, included, status, mtime);
                CREATE TABLE findings (id, inode, generation, status, target, observation, check_direction,
                                       quote, source_line, issue_ref);
                CREATE TABLE rule_tags (id, inode, generation, verdict, rule_path, rule_heading, rule_id,
                                        quote, conversation_time);
                INSERT INTO sources VALUES ('inode', 'fixture.jsonl', 'human-main', 1, 1, 'complete', 1);
            """)
            fresh = []
            for index, is_open in enumerate(open_states, 1):
                finding_id = checkpoint + 2 * index - 1
                record = (finding_id, "inode", 1, "unresolved", "fixture", "obs", "check", "quote", index,
                          f"issue-{index}")
                conn.execute("INSERT INTO findings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", record)
                if is_open:
                    fresh.append(finding_id)
                else:
                    resolved = (finding_id + 1, *record[1:3], "resolved", *record[4:])
                    conn.execute("INSERT INTO findings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", resolved)
            conn.commit()
        consume.save_cursor(state, checkpoint, 0, "previous.md")
        args = Namespace(state=str(state), out_dir=str(state / "out"), after_finding_id=None,
                         after_rule_tag_id=None, since_mtime=None, since_iso=None, batch_size=batch_size,
                         bg_mode_file=str(state / "bg-mode.json"))
        with redirect_stdout(StringIO()) as output:
            assert consume.cmd_prepare(args) == 0
        manifest = json.loads(output.getvalue())
        ids = []
        for batch in manifest["batches"]:
            text = Path(batch["path"]).read_text(encoding="utf-8")
            batch_ids = [int(value) for value in re.findall(r"^## F(\d+) \|", text, re.M)]
            assert len(batch_ids) == batch["finding_count"] <= batch_size
            ids.extend(batch_ids)
        assert ids == fresh
        assert manifest["dedup_finding_count"] == len(fresh)
        assert consume.load_cursor(state)["last_finding_id"] == checkpoint
