"""retro-replay.py 整條命令：技能資料夾路徑含空格時，不論對話載入的是新版或舊版都要能回放；換行寫法不影響辨認。"""
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

SUITE = Path(__file__).resolve().parents[2] / "scripts/local-analysis/retro-replay.test.py"
spec = importlib.util.spec_from_file_location("w161c_retro_replay_suite", SUITE)
suite = importlib.util.module_from_spec(spec)
spec.loader.exec_module(suite)

NEW_LOADED = {"paragraph": suite.NEW_TEXT, "effective_time": suite.EFFECTIVE}
OLD_LOADED = {"paragraph": suite.OLD_TEXT, "effective_time": suite.SKILL_EFFECTIVE}


@pytest.fixture
def case():
    made = suite.SkillReplay()
    made.setUp()
    yield made
    made.doCleanups()


def dry_run(case, folder, purpose, paragraph, effective_time, newline="\n", loaded=suite.SKILL_NAME):
    """只到等待核准為止，不送出任何模型請求。"""
    rows, line = suite.skill_session_rows(paragraph)
    body = next(row for row in rows if row.get("isMeta"))["message"]["content"][0]
    header, rest = body["text"].split("\n", 1)
    header = header.replace("/tester/", f"/{folder}/").replace(suite.SKILL_NAME, loaded)
    body["text"] = f"{header}\n{rest}".replace("\n", newline)
    made = case.skill_spec(SimpleNamespace(origin="https://fixture.invalid"), (rows, line), effective_time=effective_time,
                           rule_path=suite.SKILL_PATH.replace("/tester/", f"/{folder}/"))
    _, payload = case.replay(case.mutated(made, lambda change: change.update(purpose=purpose)), approve=False)
    return payload["status"]


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
@pytest.mark.parametrize("folder", ["tester", "my project"])
@pytest.mark.parametrize("purpose", ["primary", "side_effect"])
def test_a_loaded_new_version_can_be_replayed(case, purpose, folder, newline):
    assert dry_run(case, folder, purpose, **NEW_LOADED, newline=newline) == "awaiting_approval"


@pytest.mark.parametrize("folder", ["tester", "my project"])
def test_a_loaded_old_version_can_be_replayed(case, folder):
    assert dry_run(case, folder, "primary", **OLD_LOADED) == "awaiting_approval"


@pytest.mark.parametrize("loaded", ["other", f"my {suite.SKILL_NAME}", f"{suite.SKILL_NAME} old"])
def test_another_skill_in_a_spaced_folder_is_not_taken_for_this_one(case, loaded):
    assert dry_run(case, "my project", "primary", **NEW_LOADED, loaded=loaded) == "cannot_replay"
