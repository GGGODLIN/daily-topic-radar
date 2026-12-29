"""retro-judge.py：算式拆成多行寫不是新動作；算式後面真的執行的指令仍然要算。"""
import pytest
from hypothesis import given
from hypothesis import strategies as st
from test_w161a_retro_judge import judge, run

ASSIGNMENTS = [
    ("n=$((1 + $(printf 2)))", "n=$((1 + \\\n$(printf 2)))"),
    ("n=$((1 + 2))", "n=$((1 + \\\n 2))"),
    ("n=$((1 + $((2 + 3))))", "n=$((1 + \\\n$((2 + \\\n3))))"),
    ('n="$((1 + $(printf 2)))"', 'n="$((1 + \\\n$(printf 2)))"'),
]


@pytest.mark.parametrize(("one_line", "continued"), ASSIGNMENTS)
def test_continuing_an_arithmetic_assignment_adds_no_action(one_line, continued):
    assert judge.extra_actions([run(one_line)], [run(continued)]) == []


@given(st.sampled_from([pair[1] for pair in ASSIGNMENTS]), st.sampled_from(["date", "rm", "git"]))
def test_a_command_behind_a_continued_assignment_is_still_an_extra_action(continued, command):
    added = judge.extra_actions([run(continued)], [run(f"{continued} {command}")])
    assert [row["action"] for row in added] == [f"Bash:{command}"]
