"""magpie-rot-audit.py：時間窗、損毀檔、點數扣減與主動探測選型的契約。"""
import contextlib
import gzip
import importlib.util
import io
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hypothesis import given, settings
from hypothesis import strategies as st

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/local-analysis/magpie-rot-audit.py"
SPEC = importlib.util.spec_from_file_location("w161_magpie_rot_audit", SCRIPT)
rot = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(rot)

TAIPEI = timezone(timedelta(hours=8))
DAY = "2026-06-15"  # 重播用的過去日期；當天 23:59:59（台北）就是結算點
DAY_END = datetime(2026, 6, 15, 23, 59, 59, tzinfo=TAIPEI)
SETTINGS = settings(max_examples=60, deadline=None)


def _audit(root, *, usage=(), routing=None, sources=None, providers=None):
    """在程序內跑一次 main()；公開查價、點數監看與主動探測全關，不連網。"""
    root = Path(root)
    providers = providers or [{"id": "alpha", "models": ["m1"]}, {"id": "beta", "models": ["m2"]}]
    sources = sources or {p["id"]: {"billing_mode": "free_isolated", "expires_at": None} for p in providers}
    (root / "providers.json").write_text(json.dumps({"providers": providers, "groups": []}), encoding="utf-8")
    (root / "ledger.json").write_text(json.dumps({"sources": sources}), encoding="utf-8")
    (root / "usage.jsonl").write_text("".join(json.dumps(r) + "\n" for r in usage), encoding="utf-8")
    (root / "routing").mkdir(exist_ok=True)
    for name, raw in (routing or {}).items():
        (root / "routing" / name).write_bytes(raw)
    env = {"HOME": str(root), "MAGPIE_ROT_PROVIDERS": str(root / "providers.json"),
           "MAGPIE_ROT_PLUGINS": str(root / "plugins.json"), "MAGPIE_ROT_USAGE": str(root / "usage.jsonl"),
           "MAGPIE_ROT_ROUTING_DIR": str(root / "routing"), "MAGPIE_ROT_LEDGER": str(root / "ledger.json"),
           "MAGPIE_ROT_DATE": DAY, "MAGPIE_ROT_PROBE_ZERO_TRAFFIC": "0", "MAGPIE_ROT_CHECK_PRICING_API": "0",
           "MAGPIE_ROT_CHECK_QUOTA": "0"}
    out, err = io.StringIO(), io.StringIO()
    with patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = rot.main(["--daily-report"])
    return code, out.getvalue()


def _handover(at):
    return {"t": at.isoformat(), "status": 200,
            "tries": [{"id": "alpha@a", "model": "m1", "status": 429, "fail": "rate limited"},
                      {"id": "beta@b", "model": "m2", "status": 200}]}


def _jsonl(rows):
    return "".join(json.dumps(r) + "\n" for r in rows).encode()


# 相對結算點的分鐘數：負值在窗內或更早，正值是重播日之後才發生的紀錄。
OFFSETS = st.lists(st.integers(-3 * 1440, 3 * 1440).filter(lambda m: abs(m + 1440) > 1), max_size=30)


@SETTINGS
@given(OFFSETS)
def test_replayed_day_counts_only_handovers_inside_its_own_24h(offsets):
    """magpie-rot-audit.py:450,698 | 重播過去日期停在當日結尾，「過去 24 小時」的接手次數不得含之後的紀錄。"""
    stamps = [DAY_END + timedelta(minutes=m) for m in offsets]
    files = {}
    for at in stamps:
        files.setdefault(f"{at.astimezone(TAIPEI).date().isoformat()}.jsonl", []).append(_handover(at))
    with TemporaryDirectory() as tmp:
        code, text = _audit(tmp, routing={name: _jsonl(rows) for name, rows in files.items()})
    assert code == 0
    inside = sum(-1440 <= m <= 0 for m in offsets)
    if inside >= rot.FALLBACK_MASK_THRESHOLD:
        assert f"接手 ×{inside}（" in text
    else:
        assert "備援遮蔽／灰故障" not in text


@SETTINGS
@given(st.integers(1, 12), st.data())
def test_damaged_gzip_routing_file_is_reported_not_fatal(count, data):
    """magpie-rot-audit.py:7、135-136、668-670 | 損毀的 routing .gz 要列「路由紀錄讀取異常」，不能讓整份健檢崩潰。"""
    raw = bytearray(gzip.compress(_jsonl([_handover(DAY_END - timedelta(minutes=n)) for n in range(count)]), mtime=0))
    # 只動壓縮內容本體（標頭 10 位元組之後），模擬磁碟或同步造成的位元損壞。
    index = data.draw(st.integers(10, len(raw) - 1))
    raw[index] ^= data.draw(st.integers(1, 255))
    try:
        gzip.decompress(bytes(raw))
        damaged = False
    except Exception:  # noqa: BLE001 - 任何解壓失敗都代表檔案已損毀
        damaged = True
    with TemporaryDirectory() as tmp:
        code, text = _audit(tmp, routing={f"{DAY}.jsonl.gz": bytes(raw)})
    assert code == 0
    if damaged:
        assert "路由紀錄讀取異常" in text
