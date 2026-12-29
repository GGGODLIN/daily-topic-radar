"""session-retro.py：真的執行了追蹤腳本的平常寫法都要留下載入證據，只是提到檔名的不算。"""
import pytest
from test_w161b_session_retro_evidence import _at, _evidence, _tool


def _loaded(command, name):
    change = {"id": "c1", "kind": "script", "name": name, "effective_time": _at(0)}
    return _evidence([_tool(5, command)], change, 1)["loaded"]


@pytest.mark.parametrize("command", [
    "python3 -s job.py", "python3 -X dev job.py", "python3 -W ignore -X dev /opt/tools/job.py", "command python3 job.py",
    "caffeinate -i python3 job.py", "sudo -n python3 job.py", "uv run --with requests job.py", "uv run --python 3.12 job.py",
    "uv run --offline --project ./ python3 job.py", "env -u PYTHONPATH python3 job.py", "/usr/bin/env -u PYTHONPATH job.py"])
def test_ordinary_ways_to_run_the_script_count_as_running_it(command):
    assert _loaded(command, "job.py") == "loaded"
    assert _loaded(command.replace("job.py", "lint.py job.py"), "job.py") == "unchecked"


def test_shell_options_decide_whether_the_script_ran():
    assert _loaded("bash -euo pipefail job.sh", "job.sh") == "loaded"
    for command in ("bash -n job.sh", "bash -nx job.sh", "bash -s job.sh", "command -v job.sh"):
        assert _loaded(command, "job.sh") == "unchecked", command
