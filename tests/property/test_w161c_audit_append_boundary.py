"""session-audit.py：分塊分析到一半時舊內容被改寫，切點只差一個位元組也要重讀；真正的追加照舊接續。"""
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest

SPEC = importlib.util.spec_from_file_location("w161c_growth_append", Path(__file__).with_name("test_w161b_session_audit_growth.py"))
growth = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(growth)
audit = growth.audit
# 比核對前綴用的尾段長，改寫前面的內容不會動到尾段。
TAIL = "尾" * audit.TAIL_BYTES


def _write(path, *texts):
    path.write_bytes(b"".join(growth._row(n, text) for n, text in enumerate(texts)))


def _unread(connection, path, finish=0):
    """這一輪要送出的內容；接著把前 finish 塊記成已分析。"""
    row = connection.execute("SELECT * FROM sources").fetchone()
    prep = audit.prepare_source(connection, row, audit.Transcript(path), None)
    blocks = audit.unfinished_blocks(connection, row, prep, 60)
    for block in blocks[:finish]:
        connection.execute("UPDATE doc_blocks SET cursor = block_end WHERE block_start = ?", (block["block_start"],))
    audit.finish_blocks(connection, row, prep)
    return b"".join(prep["doc_bytes"][block["cursor"]:block["block_end"]] for block in blocks).decode()


@pytest.mark.parametrize("earlier", [(), ("前一批甲", "前一批乙")])
def test_a_rewrite_that_moves_a_cut_by_one_byte_is_read_again(earlier):
    with TemporaryDirectory() as tmp, patch.object(audit, "session_rules", lambda *_a: None):
        path, connection = Path(tmp) / "s.jsonl", audit.connect(Path(tmp), write=True)
        connection.execute("INSERT INTO sources (inode, path, name, classification, included, status, latest_complete, generation, session_id) "
                           "VALUES ('i', ?, 's', 'human-main', 1, 'pending', 0, 0, 's')", (str(path),))
        if earlier:
            _write(path, *earlier)
            _unread(connection, path, finish=len(earlier))
        _write(path, *earlier, "OLD", "bbbb", TAIL)
        sent = _unread(connection, path, finish=1)
        assert "OLD" in sent and not any(text in sent for text in earlier)
        assert "OLD" not in _unread(connection, path)
        # 檔案大小與尾段都沒變，只有第二筆記錄的開頭往後移了一個位元組。
        _write(path, *earlier, "NEW!", "bbb", TAIL)
        assert "NEW!" in _unread(connection, path)
        connection.close()
