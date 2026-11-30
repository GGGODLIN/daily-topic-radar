import importlib.util
import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hypothesis import given
from hypothesis import strategies as st

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/local-analysis/session-audit.py"
SPEC = importlib.util.spec_from_file_location("property_session_audit", SCRIPT)
audit = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(audit)

WORDS = st.text(alphabet="abcdefghij甲乙丙", min_size=3, max_size=24)
SYNTHETIC_VALUE = st.text(alphabet="abcdefghij", min_size=12, max_size=24).map(
    lambda tail: "fixture9" + tail
)


@given(SYNTHETIC_VALUE, WORDS, st.sampled_from(["api_key", "MANAGEMENT_KEY", "vapid-private", "初始密碼"]))
def test_recursive_redaction_is_idempotent_and_keeps_public_fields(value, public, key):
    """scripts/local-analysis/session-audit.py:515 | 物件與陣列逐層遮敏，保留其他欄位，且可重複處理。"""
    original = {"public": public, "blocks": [{key: value, "id": public}, {"values": [1, False, None]}]}
    expected = {"public": public, "blocks": [{key: "[REDACTED]", "id": public}, {"values": [1, False, None]}]}
    assert audit.redact_obj(original) == expected
    assert audit.redact_obj(expected) == expected
    assert original["blocks"][0][key] == value


@given(SYNTHETIC_VALUE, WORDS, st.sampled_from(["Authorization", "Cookie", "Set-Cookie"]))
def test_redaction_preserves_json_shape_around_header_values(value, public, header):
    """scripts/local-analysis/session-audit.py:453 | 遮蔽標頭值時保留嵌入 JSON 的結構與其他欄位。"""
    original = {"log": f"{header}: {value}", "public": public}
    text = audit.redact_text(json.dumps(original, ensure_ascii=False))
    assert value not in text
    sanitized = json.loads(text)
    assert set(sanitized) == set(original)
    assert sanitized["public"] == public
    assert audit.redact_text(text) == text


@given(
    st.lists(st.text(alphabet="abcé甲🌱\r\x00", max_size=32), min_size=1, max_size=20),
    st.booleans(),
)
def test_streaming_and_memory_transcripts_agree_on_byte_coordinates(lines, final_newline):
    """scripts/local-analysis/session-audit.py:1027 | 串流與記憶體讀取的行號和位元組範圍相同。"""
    encoded = [line.encode() for line in lines]
    if not final_newline and not encoded[-1]:
        encoded[-1] = b"z"
    records = [line + b"\n" for line in encoded]
    if not final_newline:
        records[-1] = encoded[-1]
    raw = b"".join(records)
    expected = []
    offset = 0
    for number, record in enumerate(records, 1):
        end = offset + len(record)
        expected.append((number, offset, end, record))
        offset = end
    with TemporaryDirectory(dir=Path(__file__).parent) as directory:
        path = Path(directory) / "transcript.jsonl"
        path.write_bytes(raw)
        streamed, _ = audit.read_source(path)
        assert list(audit.iter_lines(streamed)) == expected
    assert list(audit.iter_lines(raw)) == expected


def finding(quote, line):
    return {
        "status": "unresolved", "target": "fixture", "observation": "observation",
        "check_direction": "check", "independent_recurrence": False,
        "evidence": [{"quote": quote, "source_line": line}],
    }


@given(WORDS, WORDS, st.integers(1, 10))
def test_analysis_keeps_only_findings_with_quotes_on_the_cited_line(left, right, padding):
    """scripts/local-analysis/session-audit.py:926 | 回報逐則核對引文及實體行，只保留有效發現。"""
    first, second = f"左文-{left}", f"右文-{right}"
    raw = ("\n" * padding + "\n".join(
        json.dumps({"type": "user", "message": {"content": word}}, ensure_ascii=False)
        for word in (first, second)
    )).encode()
    document, *_ = audit.build_document(raw)
    line = padding + 1
    valid = [finding(first, line), finding(second, line + 1)]
    invalid = finding(second, line)
    analysis = {"continuity": "", "findings": [valid[0], invalid, valid[1]], "limitations": []}
    normalized, failures = audit.parse_analysis(json.dumps(analysis), document)
    assert normalized["findings"] == valid
    assert failures == {"quote-not-in-snapshot"}


@given(WORDS, st.integers(1, 12))
def test_transcript_line_annotations_do_not_hide_adjacent_evidence(word, padding):
    """scripts/local-analysis/session-audit.py:926 | 正文含行號註記時仍可引用同行的其他原文。"""
    real_line, mentioned_line = padding + 1, padding + 5
    quote = f"原文-{word}"
    body = f"previous note [line={mentioned_line}]: {quote}"
    raw = ("\n" * padding + json.dumps({"type": "user", "content": body}, ensure_ascii=False)).encode()
    document, *_ = audit.build_document(raw)
    assert audit.quote_on_line(document, real_line, quote)


@given(WORDS, st.integers(1, 12))
def test_finding_rejects_boolean_source_line_even_when_numerically_equal(word, padding):
    """scripts/local-analysis/session-audit.py:939 | 證據行號是整數欄位，布林值即使等於 1 也不合法。"""
    quote = f"{word}" + "x" * padding
    document, *_ = audit.build_document(json.dumps({"type": "user", "content": quote}).encode())
    assert audit.finding_failure(finding(quote, 1), document) is None
    assert audit.finding_failure(finding(quote, True), document) == "missing-required"


@given(WORDS, st.sampled_from(["length", "max_tokens", "tool_calls", "refusal", None]), st.booleans())
def test_incomplete_model_reply_never_yields_usable_analysis(word, finish, messages_style):
    """scripts/local-analysis/session-audit.py:891 | 回傳文字即使合法，外層完成狀態未確認時也不得使用。"""
    content = json.dumps({"continuity": word, "findings": [], "limitations": []})
    if messages_style:
        envelope = {"stop_reason": finish, "content": [{"type": "text", "text": content}]}
    else:
        envelope = {"choices": [{"finish_reason": finish, "message": {"content": content}}]}
    raw = json.dumps(envelope).encode()
    assert audit.message_from_response(raw)[0] is None
    assert not audit.readable_analysis(raw)


def insert_source(connection, path):
    connection.execute(
        "INSERT INTO sources (inode, path, name, classification, included, status, latest_complete, "
        "generation, session_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("source", str(path), path.name, "human-main", 1, "pending", 0, 1, "fixture"),
    )
    connection.commit()
    return connection.execute("SELECT * FROM sources WHERE inode = 'source'").fetchone()


@given(WORDS, st.sampled_from(["é", "甲", "🌱"]), st.integers(3, 15))
def test_analysis_fragment_round_trip_keeps_multibyte_boundary(word, char, copies):
    """scripts/local-analysis/session-audit.py:2205 | 分片與游標必須無損地跨越 UTF-8 邊界。"""
    message = word * 15 + char * copies + "尾段"
    with TemporaryDirectory(dir=Path(__file__).parent) as directory:
        folder = Path(directory)
        path = folder / "source.jsonl"
        path.write_text(json.dumps({"type": "user", "content": message}, ensure_ascii=False), encoding="utf-8")
        raw, failure = audit.read_source(path)
        assert failure is None
        with closing(audit.connect(folder, True)) as connection:
            row = insert_source(connection, path)
            prep = audit.prepare_source(connection, row, raw, rules_repo=None)
            document = prep["doc_bytes"]
            limit = len(document.split(b"\n", 1)[0]) + 1 + len((word * 15).encode()) + 1
            reply = {"continuity": "", "limitations": [], "findings": []}
            envelope = {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(reply)}}]}
            body = json.dumps(envelope).encode()
            fragments = {"new": 0}
            received = []
            with patch.object(audit, "instruction_budget", return_value=limit):
                stream = audit.analyze_one(connection, row, raw, "", "", "fixture", fragments,
                                           float("inf"), 10, None, prep=prep)
                try:
                    request, _ = next(stream)
                    while True:
                        user_text = request["messages"][1]["content"]
                        chunk = user_text.split("\n<transcript>\n", 1)[1].removesuffix("\n</transcript>")
                        received.append(chunk.split("\n", 1)[1])
                        request, _ = stream.send((200, body))
                except StopIteration:
                    pass
            saved = connection.execute("SELECT doc_offset, latest_complete FROM sources").fetchone()
    assert "".join(received) == message
    assert tuple(saved) == (len(document), 1)


@given(WORDS, WORDS, st.integers(1, 25), st.integers(1, 25))
def test_explicit_resolution_only_closes_the_referenced_issue(left, right, line, gap):
    """7fed648 | 明示已解決的回報只關閉所引用事件，保留同來源的其他未解事件。"""
    with TemporaryDirectory(dir=Path(__file__).parent) as directory:
        folder = Path(directory)
        with closing(audit.connect(folder, True)) as connection:
            insert_source(connection, folder / "source.jsonl")
            first = finding(f"左-{left}", line)
            other = finding(f"右-{right}", line + gap)
            assert audit.store_findings(connection, "source", 1, [first, other]) is None
            refs = {row["source_line"]: row["issue_ref"] for row in audit.snapshot_candidates(connection)}
            assert len(refs) == 2
            resolution = {**finding("已處理", line + gap + 1), "status": "resolved", "issue_ref": refs[line]}
            assert audit.store_findings(connection, "source", 1, [resolution]) is None
            assert [row["issue_ref"] for row in audit.snapshot_candidates(connection)] == [refs[line + gap]]
