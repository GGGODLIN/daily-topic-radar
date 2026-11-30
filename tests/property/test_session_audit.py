"""Property-based tests for scripts/local-analysis/session-audit.py.

Covers contracts grounded in source comments, existing tests, and historical fixes:
- Secret redaction consistency across env/JSON/text/obj representations & idempotence
- Byte splitting (`split_bytes`) lossless UTF-8 round-trip and budget bounds
- Model response parsing (`message_from_response`, `parse_analysis`, `finding_failure`,
  `quote_on_line`, `valid_rule_tags`)
- Document building & part locating (`build_document`, `locate_parts`, `replayed_copy`)
- Markdown rule parsing (`markdown_sections`, `split_rules`)
- Friction log insertion & rule-violation aggregation (`insert_pending`, `preserved`,
  `rule_target`, `apply_rule_violations`)
- SQLite state transitions (`upsert`, `store_findings`, `migrate_stable_inode`)
"""

from __future__ import annotations

import importlib.util
import json
import tempfile
from pathlib import Path
from unittest import mock

from hypothesis import given, settings
from hypothesis import strategies as st

SCRIPT_PATH = Path(__file__).resolve().parents[2] / "scripts" / "local-analysis" / "session-audit.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("session_audit_mod", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


SA = _load_module()

SETTINGS = settings(database=None, deadline=None, max_examples=150)
DB_SETTINGS = settings(database=None, deadline=None, max_examples=25)

# --- Reusable generators ---

_ALNUM_UPPER = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
_ALNUM_LOWER = "abcdefghijklmnopqrstuvwxyz0123456789"
_ALNUM_MIX = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"

env_prefix_st = st.text(
    alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZ", min_size=2, max_size=8
)

# Secret values guaranteed non-placeholder, no whitespace/quotes/delimiters,
# and containing both alpha and digit with length >= 20 so bare_key_secret also accepts them.
strong_secret_st = st.tuples(
    st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz", min_size=4, max_size=8),
    st.text(alphabet="0123456789", min_size=4, max_size=8),
    st.text(alphabet=_ALNUM_MIX, min_size=12, max_size=18),
).map(lambda parts: "s" + parts[0] + parts[1] + parts[2])

safe_text_st = st.text(
    alphabet=st.characters(blacklist_categories=("Cs",), blacklist_characters="\x00"),
    max_size=120,
)

# Suffixes that represent credential values in env/JSON/assignments (per c015082, c326612, 812349a, 654c8c8)
CREDENTIAL_ENV_SUFFIXES = (
    "PASS",
    "PWD",
    "PASSWORD",
    "PASSWD",
    "SECRET",
    "TOKEN",
    "API_KEY",
    "ACTIVE_KEY",
    "ACCESS_KEY",
    "PRIVATE_KEY",
    "VAPID_PRIVATE",
    "MANAGEMENT_KEY",
)


# =====================================================================
# 1. Secret redaction & credential detection contracts
# =====================================================================


@SETTINGS
@given(
    prefix=env_prefix_st,
    suffix=st.sampled_from(SA.SENSITIVE_SUFFIXES),
    secret=strong_secret_st,
)
def test_redact_text_and_obj_consistent_across_sensitive_suffixes(prefix, suffix, secret):
    """All SENSITIVE_SUFFIXES must be redacted in env assignment, dict obj, and valid JSON."""
    env_key = f"{prefix}_{suffix}"
    assert SA.sensitive_key(env_key) is True

    # Env assignment form
    redacted_env = SA.redact_text(f"{env_key}={secret}")
    assert secret not in redacted_env

    # Dict object form
    redacted_dict = SA.redact_obj({env_key.lower(): secret})
    assert redacted_dict[env_key.lower()] == "[REDACTED]"

    # Valid JSON text form
    payload = json.dumps({env_key.lower(): secret})
    redacted_json = SA.redact_text(payload)
    assert secret not in redacted_json


@SETTINGS
@given(
    prefix=env_prefix_st,
    suffix=st.sampled_from(CREDENTIAL_ENV_SUFFIXES),
    secret=strong_secret_st,
)
def test_truncated_json_redacts_all_credential_suffixes(prefix, suffix, secret):
    """Contract (c015082, c326612, 812349a, 654c8c8): truncated/unparseable JSON fragments
    with any credential suffix must still have their secret value redacted by JSON_SECRET_RE."""
    key = f"{prefix.lower()}_{suffix.lower()}"
    truncated_json = f'{{"{key}": "{secret}"'  # missing closing brace -> raw_decode fails
    redacted = SA.redact_text(truncated_json)
    assert secret not in redacted, f"Truncated JSON leaked secret for key {key}: {redacted}"


@SETTINGS
@given(
    prefix=env_prefix_st,
    suffix=st.sampled_from(CREDENTIAL_ENV_SUFFIXES),
    secret=strong_secret_st,
)
def test_credential_names_detects_all_credential_env_suffixes(prefix, suffix, secret):
    """Contract (c015082, c326612, 654c8c8): ENV_SECRET_RE in credential_names must stay
    in sync with credential suffixes in SENSITIVE_SUFFIXES."""
    env_key = f"{prefix}_{suffix}"
    names = SA.credential_names(f"{env_key}={secret}")
    assert env_key in names, f"credential_names missed {env_key} (got {names})"


@SETTINGS
@given(
    text=st.one_of(
        safe_text_st,
        st.tuples(env_prefix_st, st.sampled_from(SA.SENSITIVE_SUFFIXES), strong_secret_st).map(
            lambda t: f'{t[0]}_{t[1]}={t[2]} {{"{t[0].lower()}_{t[1].lower()}": "{t[2]}"}}'
        ),
        st.tuples(strong_secret_st, st.text(alphabet=_ALNUM_LOWER, min_size=3, max_size=8)).map(
            lambda t: f"Authorization: Bearer {t[0]}\nCookie: sid={t[0]}\nhttps://{t[1]}:{t[0]}@example.com/p?token={t[0]}"
        ),
        st.integers(min_value=100000, max_value=999999).map(
            lambda code: f"aws-mfa-prod.sh {code} --token-code={code}"
        ),
    )
)
def test_redact_text_is_idempotent(text):
    """build_document invokes redact_text on each part and again on the joined document;
    redaction must be idempotent: redact_text(redact_text(s)) == redact_text(s)."""
    once = SA.redact_text(text)
    twice = SA.redact_text(once)
    assert twice == once


@SETTINGS
@given(
    user=st.text(alphabet=_ALNUM_LOWER, min_size=3, max_size=10),
    password=strong_secret_st,
    host=st.text(alphabet=_ALNUM_LOWER, min_size=3, max_size=10),
    param=st.sampled_from(
        ["k", "key", "api_key", "token", "access_token", "auth", "secret", "sig", "signature", "pass", "password", "code", "state"]
    ),
    qsecret=strong_secret_st,
    webhook_id=st.integers(min_value=10**10, max_value=10**18),
    webhook_tok=strong_secret_st,
    mfa=st.integers(min_value=100000, max_value=999999),
)
def test_redact_text_removes_url_webhook_and_mfa_secrets(
    user, password, host, param, qsecret, webhook_id, webhook_tok, mfa
):
    """Contracts (5f4d69e, 7044953, 04633d5): URI passwords, credential URL params,
    Discord webhook path tokens, and 6-digit MFA CLI codes must never survive redact_text."""
    out_url = SA.redact_text(f"https://{user}:{password}@{host}.example.com/cb?{param}={qsecret}")
    assert password not in out_url
    assert qsecret not in out_url

    out_webhook = SA.redact_text(f"https://discord.com/api/webhooks/{webhook_id}/{webhook_tok}")
    assert webhook_tok not in out_webhook

    out_mfa1 = SA.redact_text(f"aws-mfa-dev.sh {mfa}")
    assert str(mfa) not in out_mfa1

    out_mfa2 = SA.redact_text(f"aws sts get-session-token --token-code {mfa}")
    assert str(mfa) not in out_mfa2


@SETTINGS
@given(
    label=st.sampled_from(["初始密碼", "預設密碼", "臨時密碼", "登入密碼", "密碼", "口令", "金鑰", "密鑰", "私鑰"]),
    sep=st.sampled_from(["：", ":", "="]),
    secret=strong_secret_st,
    paren_pair=st.sampled_from([("（", "）"), ("(", ")")]),
)
def test_redact_text_removes_cjk_secret_labels_and_parens(label, sep, secret, paren_pair):
    """Contracts (8d3c0a5, 04633d5): CJK password/key labels and parenthetical secrets must be redacted."""
    open_p, close_p = paren_pair
    out_label = SA.redact_text(f"• {label}{sep}{secret}")
    assert secret not in out_label
    out_paren = SA.redact_text(f"{label}{open_p}{secret}{close_p}")
    assert secret not in out_paren


# =====================================================================
# 2. Byte chunking (`split_bytes`) invariants
# =====================================================================


@SETTINGS
@given(
    text=st.text(
        alphabet=st.characters(blacklist_categories=("Cs",)),
        min_size=0,
        max_size=600,
    ),
    budget=st.integers(min_value=4, max_value=120),
)
def test_split_bytes_lossless_utf8_partition(text, budget):
    """split_bytes must partition UTF-8 bytes contiguously, obey budget, and round-trip losslessly."""
    data = text.encode("utf-8")
    chunks = SA.split_bytes(data, budget)

    if not data:
        assert chunks == []
        return

    assert chunks[0][0] == 0
    assert chunks[-1][1] == len(data)
    prev_end = 0
    reconstructed = []
    for start, end, piece in chunks:
        assert start == prev_end
        assert start < end
        assert (end - start) <= budget
        assert piece.encode("utf-8") == data[start:end]
        reconstructed.append(piece)
        prev_end = end
    assert "".join(reconstructed) == text


# =====================================================================
# 3. Analysis response parsing, quote matching & rule tag validation
# =====================================================================


@SETTINGS
@given(
    finish=st.sampled_from(["stop", "end_turn", "stop_sequence"]),
    body=st.text(min_size=1, max_size=80).filter(lambda s: bool(s.strip())),
    wrap_anthropic=st.booleans(),
)
def test_message_from_response_accepts_valid_envelopes(finish, body, wrap_anthropic):
    """Valid OpenAI and Anthropic response envelopes with terminal stop reasons return content."""
    if wrap_anthropic:
        raw = json.dumps({"stop_reason": finish, "content": [{"type": "text", "text": body}]}).encode()
    else:
        raw = json.dumps({"choices": [{"finish_reason": finish, "message": {"content": body}}]}).encode()
    content, err = SA.message_from_response(raw)
    assert err is None
    assert content == body


@SETTINGS
@given(
    finish=st.sampled_from(["length", "max_tokens"]),
    body=st.text(min_size=1, max_size=40).filter(lambda s: bool(s.strip())),
)
def test_message_from_response_rejects_truncated_finish(finish, body):
    """finish_reason length / max_tokens must always fail with finish-length."""
    raw = json.dumps({"choices": [{"finish_reason": finish, "message": {"content": body}}]}).encode()
    content, err = SA.message_from_response(raw)
    assert content is None
    assert err == "finish-length"


@SETTINGS
@given(
    line_no=st.integers(min_value=1, max_value=50),
    other_line=st.integers(min_value=51, max_value=100),
    body_prefix=st.text(alphabet="abcdefghijklmnopqrstuvwxyz ", min_size=3, max_size=20),
    fake_line_no=st.integers(min_value=101, max_value=200),
    quote=st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=5, max_size=16),
)
def test_quote_on_line_ignores_inline_bracket_line_markers(line_no, other_line, body_prefix, fake_line_no, quote):
    """Contract: quote_on_line checks whether `quote` appears in the block for `source_line`.
    Literal `[line=N` text inside a message body must not split the block or misattribute lines."""
    text = (
        f"[line={line_no} block=0 offset=0 role=assistant type=assistant uuid=u1 tool=- tool_use_id=- is_error=false]\n"
        f"{body_prefix} [line={fake_line_no} in log] {quote}\n"
        f"[line={other_line} block=0 offset=100 role=user type=user uuid=u2 tool=- tool_use_id=- is_error=false]\n"
        f"unrelated other line"
    )
    assert SA.quote_on_line(text, line_no, quote) is True
    assert SA.quote_on_line(text, fake_line_no, quote) is False


@SETTINGS
@given(
    flag=st.booleans(),
    status=st.sampled_from(["unresolved", "resolved", "uncertain"]),
)
def test_finding_failure_rejects_boolean_source_line(flag, status):
    """Contract (same as valid_rule_tags:1862): source_line must be an integer line number, not a bool."""
    chunk = (
        "[line=1 block=0 offset=0 role=assistant type=assistant uuid=u1 tool=- tool_use_id=- is_error=false]\n"
        "hello world\n"
        "[line=0 block=0 offset=0 role=assistant type=assistant uuid=u0 tool=- tool_use_id=- is_error=false]\n"
        "hello world"
    )
    finding = {
        "status": status,
        "independent_recurrence": False,
        "target": "tool",
        "observation": "obs",
        "check_direction": "check",
        "evidence": [{"source_line": flag, "quote": "hello"}],
    }
    assert SA.finding_failure(finding, chunk) == "missing-required"


@SETTINGS
@given(
    valid_quotes=st.lists(
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=4, max_size=12),
        min_size=1,
        max_size=4,
        unique=True,
    ),
    verdict=st.sampled_from(["applied", "violated"]),
)
def test_valid_rule_tags_filters_invalid_without_dropping_valid(valid_quotes, verdict):
    """Contract (line 1851): invalid rule tags (unknown label, bad verdict, bool line, missing quote)
    are individually dropped while valid tags in the same chunk are preserved."""
    chunk_lines = []
    for idx, q in enumerate(valid_quotes, 1):
        chunk_lines.append(
            f"[line={idx} block=0 offset={idx * 10} role=assistant type=assistant uuid=u{idx} tool=- tool_use_id=- is_error=false]\n{q}"
        )
    sent = "\n".join(chunk_lines)
    labels = {f"R{i}": {"id": f"id{i}", "path": "CLAUDE.md", "heading": "H", "text": "t"} for i in range(1, len(valid_quotes) + 1)}

    tags = [
        {"rule": f"R{i}", "verdict": verdict, "source_line": i, "quote": q}
        for i, q in enumerate(valid_quotes, 1)
    ] + [
        {"rule": "R999", "verdict": verdict, "source_line": 1, "quote": valid_quotes[0]},
        {"rule": "R1", "verdict": "ignored", "source_line": 1, "quote": valid_quotes[0]},
        {"rule": "R1", "verdict": verdict, "source_line": True, "quote": valid_quotes[0]},
        {"rule": "R1", "verdict": verdict, "source_line": 1, "quote": "NOT_IN_SNAPSHOT_ZZZ"},
    ]
    kept = SA.valid_rule_tags({"rule_tags": tags}, sent, labels)
    assert len(kept) == len(valid_quotes)
    assert [entry[3] for entry in kept] == valid_quotes


# =====================================================================
# 4. Document building & part byte-range invariants
# =====================================================================


@SETTINGS
@given(
    messages=st.lists(
        st.tuples(
            st.sampled_from(["user", "assistant"]),
            st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 中文", min_size=1, max_size=40),
            st.booleans(),  # whether to insert a replayed copy right before
        ),
        min_size=1,
        max_size=8,
    )
)
def test_build_document_and_locate_parts_invariants(messages):
    """build_document + locate_parts:
    - skips api-request* / <unii-view> replayed copies without shifting real line numbers
    - locate_parts produces contiguous monotonic UTF-8 byte ranges covering the whole document."""
    lines = []
    expected_lines = []
    line_num = 0
    for role, text, add_replay in messages:
        if add_replay:
            line_num += 1
            lines.append(json.dumps({"type": "api-request-replay", "message": {"role": "user", "content": "dup"}}))
            line_num += 1
            lines.append(json.dumps({"type": "user", "message": {"role": "user", "content": "<unii-view>snapshot"}}))
        line_num += 1
        expected_lines.append(line_num)
        lines.append(json.dumps({"type": role, "sessionId": "s1", "message": {"role": role, "content": text}}))

    raw = ("\n".join(lines) + "\n").encode("utf-8")
    doc, images, limits, thinking, synthetic, session_ids, parts = SA.build_document(raw)

    assert [p["line"] for p in parts] == expected_lines
    assert "s1" in session_ids
    assert thinking == 0
    assert synthetic is False

    located = SA.locate_parts(doc, parts)
    doc_bytes = doc.encode("utf-8")
    assert len(located) == len(parts)
    assert located[0]["doc_start"] == 0
    assert located[-1]["doc_end"] == len(doc_bytes)
    for idx, part in enumerate(located):
        assert part["doc_start"] < part["doc_end"]
        if idx > 0:
            assert part["doc_start"] == located[idx - 1]["doc_end"]
        chunk = doc_bytes[part["doc_start"] : part["doc_end"]].decode("utf-8")
        assert chunk.startswith(f"[line={part['line']} ")


# =====================================================================
# 5. Markdown rule splitting contracts
# =====================================================================


@SETTINGS
@given(
    h1=st.text(alphabet="abcdefghijklm", min_size=2, max_size=10),
    h2=st.text(alphabet="abcdefghijklm", min_size=2, max_size=10),
    item1=st.text(alphabet="abcdefghijklm ", min_size=3, max_size=20).filter(lambda s: bool(s.strip())),
    code_heading=st.text(alphabet="nopqrstuvwxyz", min_size=2, max_size=10),
    code_body=st.text(alphabet="nopqrstuvwxyz ", min_size=3, max_size=20).filter(lambda s: bool(s.strip())),
)
def test_split_rules_ignores_fenced_code_and_tracks_heading_hierarchy(h1, h2, item1, code_heading, code_body):
    """Contract (lines 1699-1766): fenced code blocks are neither headings nor rules;
    rule IDs are deterministic and unique."""
    md = (
        f"# {h1}\n\n"
        f"## {h2}\n\n"
        f"- {item1.strip()}\n\n"
        f"```markdown\n"
        f"# {code_heading}\n"
        f"- {code_body.strip()}\n"
        f"```\n"
    )
    rules_a = SA.split_rules("rules/common/test.md", md)
    rules_b = SA.split_rules("rules/common/test.md", md)
    assert rules_a == rules_b
    assert len({r["id"] for r in rules_a}) == len(rules_a)
    assert all(code_heading not in r["heading"] for r in rules_a)
    assert all(code_body.strip() not in r["text"] for r in rules_a)
    assert any(r["heading"] == f"{h1} > {h2}" and item1.strip() in r["text"] for r in rules_a)


# =====================================================================
# 6. Friction log insertion & rule violation aggregation contracts
# =====================================================================


@SETTINGS
@given(
    before_lines=st.lists(st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 -", min_size=1, max_size=30), max_size=4),
    pending_lines=st.lists(st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 -", min_size=1, max_size=30), max_size=4),
    after_lines=st.lists(st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 -", min_size=1, max_size=30), max_size=4),
    extra=st.lists(st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 ", min_size=2, max_size=25).map(lambda s: f"- {s}"), min_size=1, max_size=4),
)
def test_insert_pending_preserves_existing_lines_and_places_before_next_section(
    before_lines, pending_lines, after_lines, extra
):
    """insert_pending must preserve every existing line in order (`preserved`) and insert
    `extra` inside `## 待折` before any subsequent `## ` section."""
    doc = "\n".join(
        ["# Header", *before_lines, "## 待折", *pending_lines, "## 已折", *after_lines]
    ) + "\n"
    updated = SA.insert_pending(doc, extra)
    assert updated is not None
    assert SA.preserved(doc, updated) is True
    idx_pending = updated.index("## 待折")
    idx_done = updated.index("## 已折")
    for line in extra:
        pos = updated.index(line)
        assert idx_pending < pos < idx_done


@SETTINGS
@given(
    heading=st.text(alphabet="abcdefghijklmnopqrstuvwxyz ;]\"'\n\r0123456789", min_size=0, max_size=80),
    rule_id=st.text(alphabet="0123456789abcdef", min_size=8, max_size=16),
)
def test_rule_target_round_trips_through_regex(heading, rule_id):
    """Contract (line 3411): rule_target escapes `;` and `]` so RULE_ENTRY_TARGET_RE
    extracts the exact full target without truncation."""
    target = SA.rule_target("rules/common/style.md", heading, rule_id)
    assert ";" not in target
    assert "]" not in target
    assert "\n" not in target
    assert "\r" not in target
    line = f"- 2026-11-01 [source_ref={target}; target={target}; flags=speculation] test"
    matches = SA.RULE_ENTRY_TARGET_RE.findall(line)
    assert matches == [target]


@SETTINGS
@given(
    violations=st.lists(
        st.tuples(
            st.text(alphabet="0123456789abcdef", min_size=8, max_size=12),
            st.text(alphabet="abcdefghijklmnopqrstuvwxyz ", min_size=3, max_size=20),
            st.integers(min_value=1, max_value=500),
        ),
        min_size=1,
        max_size=6,
    )
)
def test_apply_rule_violations_is_idempotent(violations):
    """Applying the same violations twice to the resulting friction log adds zero new entries/sublines."""
    base = "# Friction\n\n## 待折\n\n## 已折\n"
    items = [
        {
            "rule_path": "rules/common/demo.md",
            "rule_heading": "Style",
            "rule_id": rid,
            "source_ref": f"session:s1#{ln}:{rid}",
            "quote": q,
            "conversation_time": "2026-11-01T00:00:00Z",
            "commit_sha": "deadbeef",
        }
        for rid, q, ln in violations
    ]
    with mock.patch.object(SA, "rule_text", return_value="rule body"):
        text1, fresh1, entries1, sublines1 = SA.apply_rule_violations(base, items, "/nonexistent", "2026-11-05")
        merged = SA.insert_pending(text1, fresh1)
        assert merged is not None
        assert entries1 >= 1
        assert sublines1 >= 1

        text2, fresh2, entries2, sublines2 = SA.apply_rule_violations(merged, items, "/nonexistent", "2026-11-05")
        assert text2 == merged
        assert fresh2 == []
        assert entries2 == 0
        assert sublines2 == 0


# =====================================================================
# 7. SQLite state machine (`upsert`, `store_findings`, `migrate_stable_inode`)
# =====================================================================


@DB_SETTINGS
@given(
    size1=st.integers(min_value=10, max_value=10000),
    mtime1=st.integers(min_value=1_000_000_000, max_value=2_000_000_000),
    delta_size=st.integers(min_value=0, max_value=500),
    delta_mtime=st.integers(min_value=0, max_value=500),
)
def test_upsert_tracks_change_by_size_and_mtime(size1, mtime1, delta_size, delta_mtime):
    """Contract (49089bb, lines 1437-1477): unchanged (size, mtime_ns) keeps complete status;
    any change to size or mtime_ns resets status='pending' and latest_complete=0."""
    with tempfile.TemporaryDirectory() as tmp:
        conn = SA.connect(Path(tmp), write=True)
        try:
            item = {
                "inode": "12345",
                "path": "/tmp/a.jsonl",
                "name": "a.jsonl",
                "classification": "human-main",
                "included": True,
                "mtime": float(mtime1) / 1e9,
                "session_id": "sess-1",
                "size": size1,
                "mtime_ns": mtime1,
            }
            SA.upsert(conn, item)
            SA.mark(conn, "12345", "complete", True, [], 0, file_size=size1, file_mtime_ns=mtime1)
            conn.commit()

            item2 = {**item, "size": size1 + delta_size, "mtime_ns": mtime1 + delta_mtime}
            SA.upsert(conn, item2)
            conn.commit()

            row = conn.execute("SELECT status, latest_complete, file_size FROM sources WHERE inode = '12345'").fetchone()
            if delta_size == 0 and delta_mtime == 0:
                assert row["status"] == "complete"
                assert row["latest_complete"] == 1
            else:
                assert row["status"] == "pending"
                assert row["latest_complete"] == 0
                assert row["file_size"] == size1  # preserved for prefix resume
        finally:
            conn.close()


@DB_SETTINGS
@given(
    ino=st.integers(min_value=1, max_value=999999),
    dev1=st.integers(min_value=1, max_value=100),
    dev2=st.integers(min_value=101, max_value=200),
    offset1=st.integers(min_value=0, max_value=5000),
    offset2=st.integers(min_value=0, max_value=5000),
)
def test_migrate_stable_inode_keeps_deepest_and_is_idempotent(ino, dev1, dev2, offset1, offset2):
    """Contract (a912302, lines 329-391): duplicate st_dev:st_ino rows collapse to a single st_ino
    keeping the deepest analyzed row, and re-running migration is a no-op."""
    with tempfile.TemporaryDirectory() as tmp:
        conn = SA.connect(Path(tmp), write=True)
        try:
            conn.execute("PRAGMA user_version = 0")
            k1, k2 = f"{dev1}:{ino}", f"{dev2}:{ino}"
            for k, off in ((k1, offset1), (k2, offset2)):
                conn.execute(
                    """INSERT INTO sources
                       (inode, path, name, classification, included, status, latest_complete, generation, doc_offset, session_id)
                       VALUES (?, ?, 's.jsonl', 'human-main', 1, 'complete', 1, 1, ?, 's1')""",
                    (k, f"/p/{k}.jsonl", off),
                )
                conn.execute(
                    """INSERT INTO findings
                       (inode, generation, status, independent_recurrence, target, observation, check_direction, quote, source_line, issue_ref)
                       VALUES (?, 1, 'unresolved', 0, 't', ?, 'c', 'q', 1, ?)""",
                    (k, f"obs-{k}", f"ref-{k}"),
                )
            conn.commit()

            SA.migrate_stable_inode(conn)
            rows = conn.execute("SELECT inode, doc_offset FROM sources").fetchall()
            assert len(rows) == 1
            assert rows[0]["inode"] == str(ino)
            assert rows[0]["doc_offset"] == max(offset1, offset2)
            # Only the winning row's finding survives
            findings = conn.execute("SELECT inode FROM findings").fetchall()
            assert len(findings) == 1
            assert findings[0]["inode"] == str(ino)

            # Idempotent re-run
            SA.migrate_stable_inode(conn)
            assert conn.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 1
        finally:
            conn.close()


@DB_SETTINGS
@given(
    secret=strong_secret_st,
    bad_ref=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789:-#", min_size=4, max_size=20),
)
def test_store_findings_rejects_unknown_ref_and_redacts_text(secret, bad_ref):
    """Contract (lines 1921-1951): unknown issue_ref is rejected with 'unknown-issue-ref'
    and not inserted; stored observations/check_directions are redacted."""
    with tempfile.TemporaryDirectory() as tmp:
        conn = SA.connect(Path(tmp), write=True)
        try:
            conn.execute(
                """INSERT INTO sources
                   (inode, path, name, classification, included, status, latest_complete, generation, session_id)
                   VALUES ('1', '/p/a.jsonl', 'a.jsonl', 'human-main', 1, 'pending', 0, 1, 's1')"""
            )
            conn.commit()

            findings = [
                {
                    "status": "unresolved",
                    "independent_recurrence": False,
                    "target": "t",
                    "observation": f"leaked API_KEY={secret}",
                    "check_direction": f"check TOKEN={secret}",
                    "evidence": [{"source_line": 1, "quote": "hello"}],
                },
                {
                    "status": "resolved",
                    "independent_recurrence": False,
                    "target": "t",
                    "observation": "bad ref finding",
                    "check_direction": "check",
                    "issue_ref": bad_ref,
                    "evidence": [{"source_line": 2, "quote": "world"}],
                },
            ]
            failure = SA.store_findings(conn, "1", 1, findings)
            conn.commit()
            assert failure == "unknown-issue-ref"
            rows = conn.execute("SELECT observation, check_direction FROM findings").fetchall()
            assert len(rows) == 1
            assert secret not in rows[0]["observation"]
            assert secret not in rows[0]["check_direction"]
        finally:
            conn.close()


# =====================================================================
# 8. Routing, model-safety, loopback endpoint, lock_state & candidates
# =====================================================================


@SETTINGS
@given(
    leg=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789-", min_size=2, max_size=12),
    dir_name=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789-", min_size=2, max_size=12),
    target_base=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789-/", min_size=2, max_size=16).filter(
        lambda s: not s.startswith("/") and not s.endswith("/")
    ),
    effort_tag=st.one_of(st.none(), st.sampled_from(["low", "medium", "high"])),
)
def test_workdir_routes_preserves_target_with_colon_and_avoids_prefix_collision(
    leg, dir_name, target_base, effort_tag
):
    """Contract (session-audit.py:2415-2430):
    - parse_workdir_routes parses `leg:/root:target` preserving colons inside model names (e.g. `model:high`).
    - routed_model matches `/root` and `/root/...` but never sibling `/root-extra`."""
    root = f"/work/{dir_name}"
    target = f"{target_base}:{effort_tag}" if effort_tag else target_base
    routes = SA.parse_workdir_routes(f"{leg}:{root}:{target}")
    assert routes == [(leg, root, target)]
    assert SA.routed_model(leg, root, routes) == target
    assert SA.routed_model(leg, f"{root}/sub", routes) == target
    assert SA.routed_model(leg, f"{root}-sibling", routes) == leg


@SETTINGS
@given(
    host=st.sampled_from(["example.com", "192.168.1.1", "0.0.0.0", "10.0.0.1"]),
    port=st.integers(min_value=1024, max_value=65535),
    loopback=st.sampled_from(["127.0.0.1", "localhost"]),
)
def test_endpoint_for_enforces_loopback_http_with_port(host, port, loopback):
    """Contract (session-audit.py:843-851): endpoint_for accepts only http://127.0.0.1:<port>
    or http://localhost:<port>, rejecting external hosts and https."""
    assert SA.endpoint_for(f"http://{loopback}:{port}") == f"http://{loopback}:{port}/v1/chat/completions"
    assert SA.endpoint_for(f"http://{loopback}:{port}/custom/chat/completions") == f"http://{loopback}:{port}/custom/chat/completions"
    for bad in (f"http://{host}:{port}", f"https://{loopback}:{port}", f"http://{loopback}"):
        try:
            SA.endpoint_for(bad)
        except SystemExit as exc:
            assert exc.code == 2
        else:
            raise AssertionError(f"endpoint_for unexpectedly accepted {bad!r}")


@SETTINGS
@given(
    marker_text=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 ", min_size=1, max_size=20),
    is_standalone=st.booleans(),
    in_pending_section=st.booleans(),
)
def test_lock_state_only_recognizes_standalone_marker_in_pending_section(
    marker_text, is_standalone, in_pending_section
):
    """Contract (84b4702, session-audit.py:3341-3358): lock_state recognizes active review locks
    only on standalone marker lines inside `## 待折`, ignoring inline references or other sections."""
    marker = "<!-- friction-review-lock:v1 session=s1 claimed_at=2026-01-01T00:00:00Z expires_at=2099-01-01T00:00:00Z -->"
    line = marker if is_standalone else f"- 2026-11-05 quote: {marker_text} {marker}"
    doc = f"## 待折\n{line}\n## 已折\n" if in_pending_section else f"## 待折\n\n## 已折\n{line}\n"
    state = SA.lock_state(doc)
    if is_standalone and in_pending_section:
        assert state == "active"
    else:
        assert state is None


@DB_SETTINGS
@given(
    final_status=st.sampled_from(["unresolved", "resolved", "uncertain"]),
    indep_recur=st.booleans(),
    include_uncertain=st.booleans(),
)
def test_snapshot_candidates_uses_latest_status_per_issue_ref(final_status, indep_recur, include_uncertain):
    """Contract (7fed648, 86b4e6c, session-audit.py:2971-3014):
    - Updating an issue_ref supersedes earlier findings for that same (inode, issue_ref).
    - Resolved findings are excluded unless independent_recurrence is True.
    - Uncertain findings are excluded when include_uncertain=False."""
    with tempfile.TemporaryDirectory() as tmp:
        conn = SA.connect(Path(tmp), write=True)
        try:
            conn.execute(
                """INSERT INTO sources
                   (inode, path, name, classification, included, status, latest_complete, generation, session_id)
                   VALUES ('1', '/p/a.jsonl', 'a.jsonl', 'human-main', 1, 'complete', 1, 1, 's1')"""
            )
            conn.execute(
                """INSERT INTO findings
                   (inode, generation, status, independent_recurrence, target, observation, check_direction, quote, source_line, issue_ref)
                   VALUES ('1', 1, 'unresolved', 0, 't', 'obs1', 'chk', 'q1', 1, 'ref-1')"""
            )
            conn.execute(
                """INSERT INTO findings
                   (inode, generation, status, independent_recurrence, target, observation, check_direction, quote, source_line, issue_ref)
                   VALUES ('1', 1, ?, ?, 't', 'obs2', 'chk', 'q2', 2, 'ref-1')""",
                (final_status, int(indep_recur)),
            )
            conn.commit()
            cands = SA.snapshot_candidates(conn, statuses=("complete", "partial"), include_uncertain=include_uncertain)
        finally:
            conn.close()

    expected = (
        final_status == "unresolved"
        or (final_status == "uncertain" and include_uncertain)
        or (final_status == "resolved" and indep_recur)
    )
    assert len(cands) == (1 if expected else 0)
    if expected:
        assert cands[0]["status"] == final_status
        assert cands[0]["observation"] == "obs2"
