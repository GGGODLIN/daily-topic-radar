"""A scan must neither lose a live note nor make its spending look smaller."""

import importlib.util
import sys
from pathlib import Path
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[2] / "scripts/local-analysis/memory-conflict-wide.py"
spec = importlib.util.spec_from_file_location("w161_memory_conflict_wide", SCRIPT)
wide = importlib.util.module_from_spec(spec)
with (
    patch.dict(sys.modules, {spec.name: wide}),
    patch.object(sys, "dont_write_bytecode", True),
    patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]),
):
    spec.loader.exec_module(wide)
