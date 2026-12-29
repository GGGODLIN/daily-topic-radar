"""Run the embedded Python selection logic with an in-memory gateway."""

import json
import os
import sys
import time
import urllib.request
from contextlib import redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from hypothesis import given, settings
from hypothesis import strategies as st

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/local-analysis/free-pool-daily.sh"
code = SCRIPT.read_text(encoding="utf-8").split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
HELLO = compile(code, str(SCRIPT), "exec")


def probe(folder, members, blocked):
    config = folder / "providers.json"
    config.write_text(
        json.dumps(
            {
                "providers": [{"id": "p"}, {"id": "off", "off": True}],
                "groups": [
                    dict(id="free", members=members),
                    dict(id="audit-tail-eco", members=members[::-1]),
                ],
            }
        ),
        encoding="utf-8",
    )
    calls = []

    def offline(request, timeout):
        if isinstance(request, str):
            return BytesIO(b'{"data":[]}')
        calls.append(json.loads(request.data)["model"])
        reply = BytesIO(b'{"choices":[{"message":{"content":"hello"}}]}')
        reply.status = 200
        return reply

    args = ["-", str(config), "https://example.invalid/v1", str(blocked)]
    log = StringIO()
    with (
        patch.object(urllib.request, "urlopen", side_effect=offline),
        patch.object(sys, "argv", args),
        patch.object(os, "environ", {}),
        patch.object(time, "sleep", return_value=None),
        redirect_stdout(log),
    ):
        try:
            exec(HELLO, {"__name__": "__main__"})
        except SystemExit as exc:
            if exc.code:
                return calls, True
        except FileNotFoundError:
            return calls, True
    return calls, "HELLO_FAIL\t" in log.getvalue()


@settings(max_examples=12, deadline=None)
@given(st.integers(1, 6))
def test_no_eligible_legs_cannot_certify_liveness(n):
    """free-pool-daily.sh:22-24,44,181,254-256,307-311. A pass requires a successful hello."""
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        blocked = root / "unsafe"
        blocked.write_text("p\n", encoding="utf-8")
        calls, failure = probe(root, [f"p/m{i}" for i in range(n)], blocked)
        assert calls == []
        assert failure, "no hello was attempted, but no finding reaches the liveness section"
