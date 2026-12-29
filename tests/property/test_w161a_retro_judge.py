"""Judge action accounting for harmless shell text. No command is executed."""

import importlib.util
import sys
from pathlib import Path
from unittest.mock import patch

from hypothesis import given
from hypothesis import strategies as st

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/local-analysis/retro-judge.py"
spec = importlib.util.spec_from_file_location("w161_retro_judge", SCRIPT)
judge = importlib.util.module_from_spec(spec)
with (
    patch.dict(sys.modules, {spec.name: judge}),
    patch.object(sys, "dont_write_bytecode", True),
    patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]),
):
    spec.loader.exec_module(judge)


def run(text):
    return {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": text}}]}


@given(st.integers(0, 9999), st.integers(1, 9999))
def test_arithmetic_expansion_is_not_a_subcommand(n, extra):
    """retro-judge.test.py:718-729. Computing a number adds no tool action."""
    literal = run(f"printf '%d' {n + extra}")
    computed = run(f"printf '%d' $(({n} + {extra}))")
    assert judge.extra_actions([literal], [computed]) == []
