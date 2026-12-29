"""Only the original model and the versions actually used can support a replay verdict."""

import importlib.util
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/local-analysis/retro-replay.py"
spec = importlib.util.spec_from_file_location("w161_retro_replay", SCRIPT)
replay = importlib.util.module_from_spec(spec)
with (
    patch.dict(sys.modules, {spec.name: replay}),
    patch.object(sys, "dont_write_bytecode", True),
    patch.object(sys, "path", [str(SCRIPT.parent), *sys.path]),
):
    spec.loader.exec_module(replay)


@settings(max_examples=12, deadline=None)
@given(st.text("abc", min_size=1, max_size=8))
def test_stand_in_side_run_cannot_be_attributed_to_primary_model(suffix):
    """retro-replay.py:456-460,994-1016. A stand-in's replies cannot back a verdict."""
    with TemporaryDirectory() as directory:
        root = Path(directory)
        for purpose, size in (("primary", 10), ("side_effect", 5)):
            model = None if purpose == "primary" else "other-" + suffix
            record = dict(
                schema_version=1,
                purpose=purpose,
                status="complete",
                model_config=dict(model="original", stand_in_model=model, route_label="local"),
                change=dict(id="change", rule_path="rule.md"),
                rule_versions=dict(old_text="old", new_text="new"),
                judge=dict(
                    by="test", at="2026-12-02T00:00:00Z", evidence="notes", condition="example"
                ),
                attempts=[
                    dict(
                        n=i + 1,
                        version="new" if i % 2 else "old",
                        outcome="ok",
                        content=[dict(type="text", text=model or "original")],
                    )
                    for i in range(size * 2)
                ],
            )
            path = root / purpose / "run.json"
            path.parent.mkdir()
            path.write_text(json.dumps(record), encoding="utf-8")
        args = SimpleNamespace(
            run=root / "primary", side_effects=[root / "side_effect"], out=root / "judge.json"
        )
        with pytest.raises(replay.Usage):
            replay.judge_input_command(args)
        assert not args.out.exists()


@given(st.lists(st.sampled_from(["old", "new"]), min_size=2, max_size=8))
def test_all_original_load_sites_in_a_sent_precheck_are_frozen(versions):
    """retro-replay.py:428-432,768-770,899-904. A precheck sends every recorded site."""
    sites = [
        {"recorded": version, "session_line": i + 1, "path": "rule.md"}
        for i, version in enumerate(versions)
    ]
    arms = replay.arm_bodies({}, sites)
    record = {
        "purpose": "primary",
        "replacements": sites,
        "status": "precheck_passed",
        "rule_versions": {"recorded": versions[-1], "old_text": "before", "new_text": "after"},
        "attempts": [
            dict(n=i + 1, arm="original", version=arms["original"][-1], outcome="ok")
            for i in range(replay.PRECHECK_RUNS)
        ],
    }
    assert set(arms["original"]) <= replay.used_versions(record)


@given(st.text("abc", min_size=1, max_size=10))
def test_skill_header_survives_spaces_in_parent_directory(name):
    """retro-replay.py:262-264,301-311. The final directory component names the loaded skill."""
    suffix = f"/skills/{name}\n\nDo the work"
    assert replay.is_skill_body("Base directory for this skill: /project" + suffix, name)
    assert replay.is_skill_body("Base directory for this skill: /my project" + suffix, name)
