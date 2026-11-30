"""session-audit"""

import importlib.util
import json
from pathlib import Path
from string import ascii_lowercase

from hypothesis import given
from hypothesis import strategies as st

spec = importlib.util.spec_from_file_location(
    "session_audit", Path(__file__).resolve().parents[2] / "scripts/local-analysis/session-audit.py"
)
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)
word = st.text(ascii_lowercase, min_size=1, max_size=24)


@given(
    label=st.sampled_from(["password", "api_key", "management_key", "vapid_private", "密碼"]),
    suffix=word,
    depth=st.integers(0, 6),
)
def test_nested_json_redaction_matches_object_redaction_and_is_idempotent(label, suffix, depth):
    """scripts/local-analysis/session-audit.py:453-479,515-527; c015082 | 巢狀 JSON 與物件遮罩等價且冪等，保留非敏感欄位及外層文字。"""
    payload = {label: "synthetic-" + suffix, "description": "保留這個說明"}
    expected = {label: "[REDACTED]", "description": payload["description"]}
    for _ in range(depth):
        payload = {"entries": [0, payload, False]}
        expected = {"entries": [0, expected, False]}
    before, after = "before first line\n\n", "\nafter last line"
    text = before + json.dumps(payload, ensure_ascii=False) + after
    redacted = audit.redact_text(text)

    assert audit.redact_obj(payload) == expected
    assert redacted.startswith(before) and redacted.endswith(after)
    assert json.loads(redacted[len(before) : -len(after)]) == expected
    assert audit.redact_text(redacted) == redacted


@given(
    code=st.integers(0, 999_999),
    whitespace=st.sampled_from([" ", "\t", "="]),
    quote=st.sampled_from(["", '"', "'"]),
    suffix=word,
)
def test_mfa_redaction_preserves_surrounding_arguments(code, whitespace, quote, suffix):
    """scripts/local-analysis/session-audit.py:170-173,505; 7044953 | MFA 六位數參數在不同拼法均遮罩，其他 CLI 參數保留。"""
    prefix = f"aws sts get-session-token --token-code{whitespace}{quote}"
    tail = f"{quote} --profile test-{suffix}"
    assert audit.redact_text(f"{prefix}{code:06d}{tail}") == f"{prefix}[REDACTED]{tail}"


@given(
    parts=st.lists(word, min_size=1, max_size=7),
    stop=st.sampled_from(["complete", "truncated", "unknown", "missing"]),
)
def test_reply_completion_is_consistent_across_supported_envelopes(parts, stop):
    """scripts/local-analysis/session-audit.py:891-923; 3d0040c | 不同回件格式的完整、截斷或無結束訊號判定一致。"""
    content = "\n".join(parts)
    finish, reason, expected = {
        "complete": ("stop", "end_turn", (content, None)),
        "truncated": ("length", "max_tokens", (None, "finish-length")),
        "unknown": ("tool_calls", "tool_use", (None, "finish-unconfirmed")),
        "missing": (None, None, (None, "finish-unconfirmed")),
    }[stop]
    chat = {"choices": [{"finish_reason": finish, "message": {"content": content}}]}
    messages = {
        "stop_reason": reason,
        "content": [{"type": "text", "text": part} for part in parts],
    }
    messages["content"].insert(0, {"type": "thinking", "text": "irrelevant"})
    assert audit.message_from_response(json.dumps(chat).encode()) == expected
    assert audit.message_from_response(json.dumps(messages).encode()) == expected


@given(text=st.text("ab\n中é𐍈", max_size=300), budget=st.integers(4, 73))
def test_utf8_chunks_round_trip_at_byte_boundaries(text, budget):
    """scripts/local-analysis/session-audit.py:1480-1495; 3d0040c | 分段 byte offset 連續、有上限且可無損重組 Unicode。"""
    encoded = text.encode()
    chunks = audit.split_bytes(encoded, budget)
    cursor = 0
    for start, end, chunk in chunks:
        assert start == cursor
        assert 0 < end - start <= budget
        assert chunk.encode() == encoded[start:end]
        cursor = end
    assert cursor == len(encoded)
    assert "".join(chunk for _, _, chunk in chunks) == text


@given(line=st.integers(2, 1000), quote=word)
def test_literal_line_marker_inside_transcript_cannot_rebind_quote(line, quote):
    """scripts/local-analysis/session-audit.py:926-947,992-1002,1245-1253 | 使用者正文中的類似行號標記不能代替快照的來源行號。"""
    phrase = "observed quote " + quote
    row = {
        "type": "user",
        "message": {"role": "user", "content": f"refer to [line={line}] {phrase}"},
    }
    rendered, *_ = audit.build_document((json.dumps(row) + "\n").encode())
    assert audit.quote_on_line(rendered, 1, phrase)
    assert not audit.quote_on_line(rendered, line, phrase)




@given(parts=st.lists(word, min_size=1, max_size=8), earlier=st.integers(0, 5))
def test_queued_human_prompt_string_and_text_blocks_have_equivalent_evidence(parts, earlier):
    """scripts/local-analysis/session-audit.py:1216-1229; scripts/local-analysis/session-audit-attachments.test.py:33; scripts/local-analysis/session-retro.test.py:193 | 排隊人類輸入的字串及文字區塊格式應產生同一引用與來源行。"""
    text = "\n".join(parts)
    representation = [{"type": "text", "text": part} for part in parts]
    before = b"{}\n" * earlier

    def render(prompt):
        record = {"type": "attachment", "attachment": {"type": "queued_command", "prompt": prompt}}
        document, _, limits, *_ = audit.build_document(before + json.dumps(record).encode() + b"\n")
        return document, limits

    plain, plain_limits = render(text)
    blocks, block_limits = render(representation)
    assert blocks == plain
    assert block_limits == plain_limits == set()
    assert audit.quote_on_line(blocks, earlier + 1, text)


@given(width=st.integers(4, 10), tick=st.sampled_from(["`", "~"]), suffix=word)
def test_nested_short_fence_does_not_create_rules_or_change_parent_headings(width, tick, suffix):
    """scripts/local-analysis/session-audit.py:1699-1766; scripts/local-analysis/session-audit.test.py:2528 | 例示程式碼不是規則，較短的內部標記不能提早關閉外層圍欄。"""
    outer, inner = tick * width, tick * (width - 1)
    beginning = "# Parent\n\n- Keep this rule\n\n"
    ending = f"\n## Child\n\n- Real rule {suffix}\n"
    fenced = (
        f"{outer}markdown\n{inner}\n## Example heading\n- example list item\n{inner}\n{outer}\n"
    )

    base = audit.split_rules("rules/common/test.md", beginning + ending)
    actual = audit.split_rules("rules/common/test.md", beginning + fenced + ending)
    assert actual == base
    assert [rule["heading"] for rule in actual] == ["Parent", "Parent > Child"]
