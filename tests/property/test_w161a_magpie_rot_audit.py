"""Pure provider selection, local history, and in-memory pricing responses."""

import importlib.util
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hypothesis import given, settings
from hypothesis import strategies as st

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/local-analysis/magpie-rot-audit.py"
spec = importlib.util.spec_from_file_location("w161_magpie_rot_audit", SCRIPT)
audit = importlib.util.module_from_spec(spec)
with (
    patch.dict(sys.modules, {spec.name: audit}),
    patch.object(sys, "dont_write_bytecode", True),
    patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]),
):
    spec.loader.exec_module(audit)

END = datetime(2026, 12, 3, 23, 59, 59, tzinfo=audit.TAIPEI)


@settings(max_examples=15, deadline=None)
@given(st.integers(1, 86400), st.integers(0, 9))
def test_replayed_routing_window_ignores_later_fallbacks(seconds, earlier):
    """magpie-rot-audit.py:450-452,636,668-698. Later traffic cannot trigger a past alert."""

    def fallback(stamp):
        return (
            json.dumps(
                dict(
                    t=stamp.isoformat(),
                    status=200,
                    tries=[dict(id="p", status=429), dict(id="q", status=200)],
                )
            )
            + "\n"
        )

    with TemporaryDirectory() as folder:
        root = Path(folder)
        cutoff = END - timedelta(hours=24)
        (root / "2026-12-03.jsonl").write_text(
            fallback(END - timedelta(hours=1)) * earlier, encoding="utf-8"
        )
        before, errors = audit.iter_routing_24h(root, cutoff, END.date())
        assert not errors and len(before) == earlier
        later = fallback(END + timedelta(seconds=seconds))
        (root / "2026-12-04.jsonl").write_text(later * (10 - earlier), encoding="utf-8")
        after, errors = audit.iter_routing_24h(root, cutoff, END.date())
        assert not errors and after == before
