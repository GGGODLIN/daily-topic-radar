"""memory-conflict-wide.py：只有寫進正式 report.md 的答案才算已報告；另外匯出的草稿不能讓筆記從下週名單消失。"""
import json

import test_w161a_memory_conflict_wide_weekly as weekly

wide_week = weekly.wide_week


def selected_next_week(args):
    args.run_dir = args.run_dir.parent / "next"
    wide_week.cmd_select(args)
    return json.loads((args.run_dir / "focus.json").read_text(encoding="utf-8"))


def resumed_after_partial_report(args):
    args.limit = 1
    wide_week.cmd_scan(args)
    weekly.publish(args)
    args.limit = 0
    wide_week.cmd_scan(args)


def test_a_draft_export_does_not_mark_new_answers_as_reported():
    with weekly.week(2) as (args, paths):
        resumed_after_partial_report(args)
        official = args.out
        published = official.read_bytes()
        args.out = args.run_dir / "draft.md"
        weekly.publish(args)
        assert args.out.exists() and official.read_bytes() == published
        assert selected_next_week(args) == [str(paths[1])]


def test_republishing_the_official_report_covers_the_new_answers():
    with weekly.week(2) as (args, _paths):
        resumed_after_partial_report(args)
        weekly.publish(args)
        assert selected_next_week(args) == []
