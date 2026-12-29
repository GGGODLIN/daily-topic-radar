"""session-audit.py：分塊都讀完之後，追加只讀新的部分；讀過的內容被改寫、切點跟著移位時要重讀。"""
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest

SPEC = importlib.util.spec_from_file_location("w161c_growth_serial", Path(__file__).with_name("test_w161b_session_audit_growth.py"))
growth = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(growth)
audit = growth.audit
# 比核對前綴用的尾段長，改寫前面的內容不會動到尾段。
TAIL = "尾" * audit.TAIL_BYTES


def _look(connection, path, texts):
    path.write_bytes(b"".join(growth._row(n, text) for n, text in enumerate(texts)))
    row = connection.execute("SELECT * FROM sources").fetchone()
    return row, audit.prepare_source(connection, row, audit.Transcript(path), None)


def _read(connection, path, texts):
    """分塊讀完這一輪該讀的內容，回傳送出的文字。"""
    row, prep = _look(connection, path, texts)
    if prep is None:
        return ""
    blocks = audit.unfinished_blocks(connection, row, prep, 60)
    connection.execute("UPDATE doc_blocks SET cursor = block_end")
    audit.finish_blocks(connection, row, prep)
    return b"".join(prep["doc_bytes"][block["cursor"]:block["block_end"]] for block in blocks).decode()


@pytest.mark.parametrize("moved", [1, 2])
@pytest.mark.parametrize("serial", [False, True])
@pytest.mark.parametrize("appends", [0, 1, 2])
def test_finished_blocks_are_kept_on_append_and_read_again_on_rewrite(appends, serial, moved):
    texts = ["開頭", "OLD", "bbbbb", TAIL]
    with TemporaryDirectory() as tmp, patch.object(audit, "session_rules", lambda *_a: None):
        path, connection = Path(tmp) / "s.jsonl", audit.connect(Path(tmp), write=True)
        connection.execute("INSERT INTO sources (inode, path, name, classification, included, status, latest_complete, generation, session_id) "
                           "VALUES ('i', ?, 's', 'human-main', 1, 'pending', 0, 0, 's')", (str(path),))
        if serial:
            # 逐段分析停在第一筆的「開」和「頭」之間，之後才改成分塊。
            _, prep = _look(connection, path, texts)
            raw, doc = prep["raw"], prep["doc_bytes"]
            stop = doc.index("頭".encode())
            audit.mark(connection, "i", "pending", False, [], 0, doc_offset=stop, doc_tail=audit.prefix_tail(doc, stop), file_size=len(raw),
                       file_tail=audit.prefix_tail(raw, len(raw)), file_mtime_ns=raw.mtime_ns)
        assert "OLD" in _read(connection, path, texts)
        for number in range(appends):
            texts += [f"追加{number}", TAIL]
            sent = _read(connection, path, texts)
            assert f"追加{number}" in sent and "OLD" not in sent
        # 檔案大小與尾段都沒變，只有第三筆記錄的開頭往後移。
        texts[1:3] = ["OLD" + "!" * moved, "b" * (5 - moved)]
        assert "OLD!" in _read(connection, path, texts)
        connection.close()
