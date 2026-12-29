"""session-audit.py：大對話分塊分析途中或完成後又長出新內容、時間回查遇到寫到一半的壞列。"""
import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hypothesis import given, settings
from hypothesis import strategies as st

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/local-analysis/session-audit.py"
SPEC = importlib.util.spec_from_file_location("w161_session_audit_growth", SCRIPT)
audit = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(audit)
T0 = datetime(2026, 12, 1, tzinfo=UTC)


def _row(number, text):
    return json.dumps({"type": "assistant", "sessionId": "s", "uuid": f"u{number}", "timestamp": audit.iso_utc(T0 + timedelta(minutes=number)),
                       "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}, ensure_ascii=False).encode() + b"\n"


TEXTS = st.lists(st.text(alphabet="甲乙 abc", min_size=1, max_size=30).map(lambda text: "甲" + text), min_size=1, max_size=5)


@settings(max_examples=25, deadline=None)
@given(TEXTS.filter(lambda texts: len(texts) > 1), TEXTS, st.integers(60, 100), st.data())
def test_blocks_already_analysed_are_kept_when_the_session_grows(before, added, size, data):
    """session-audit.py:3253、3269-3273、3357-3360、3377-3386、4567 | 對話只會往後追加；舊內容沒變時，分析完的塊不重送，追加的部分照常接續。"""
    with TemporaryDirectory() as tmp, patch.object(audit, "session_rules", lambda *_a: None):
        path = Path(tmp) / "s.jsonl"
        path.write_bytes(b"".join(_row(n, text) for n, text in enumerate(before)))
        connection = audit.connect(Path(tmp), write=True)
        connection.execute("INSERT INTO sources (inode, path, name, classification, included, status, latest_complete, generation, session_id) "
                           "VALUES ('i', ?, 's', 'human-main', 1, 'pending', 0, 0, 's')", (str(path),))

        def look():
            row = connection.execute("SELECT * FROM sources").fetchone()
            return row, audit.prepare_source(connection, row, audit.Transcript(path), None)

        row, prep = look()
        blocks = audit.unfinished_blocks(connection, row, prep, size)
        assert len(blocks) == len(before)
        done = data.draw(st.integers(1, len(blocks)), label="已分析完的塊數")
        for block in blocks[:done]:
            connection.execute("UPDATE doc_blocks SET cursor = block_end WHERE block_start = ?", (block["block_start"],))
        audit.finish_blocks(connection, row, prep)
        with path.open("ab") as handle:
            handle.writelines(_row(len(before) + n, text) for n, text in enumerate(added))
        row, grown = look()
        assert grown["doc_bytes"].startswith(prep["doc_bytes"])
        left = audit.unfinished_blocks(connection, row, grown, size)
        connection.close()
        first_unread = blocks[done]["block_start"] if done < len(blocks) else len(prep["doc_bytes"])
        assert min([block["block_start"] for block in left], default=grown["start"]) == first_unread
