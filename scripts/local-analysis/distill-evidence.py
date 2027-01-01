#!/usr/bin/env python3
"""Read saved, validated Retro material and the original correction/observation ledgers."""
import argparse
import datetime as dt
import json
import os
import runpy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / 'reports/local-analysis'


def verified_events(retro, reports_root, start, end, *, report_args=None, versions=False, plans=(), window=None):
    """Only whole canonical blocks covered by independently accepted reading units; window collects the accepted readings of every in-window event."""
    events, unavailable = {}, []
    paths = [*map(Path, plans), *Path(reports_root).glob('*/plan.json'), *Path(reports_root).glob('*/supplement-plan.json')]
    for path in sorted(set(p.resolve() for p in paths)):
        try:
            plan, run = retro.plan_context(path)
            if report_args is not None and not retro.report_sources_match(plan, report_args.projects_root):
                continue
            if retro.moment(plan['cutoff']) < start:
                continue
            receipt = retro.prior_validation(plan, run, 'reading', must_pass=False, retained=True)
            if receipt.get('schema_version') != 1:
                raise ValueError('unknown reading receipt version')
            canonical = retro.canonical_for_plan(retro.load(run / 'canonical.json'), plan)
            layout = retro.reading_layout(plan, canonical)
            selected = {shard['id']: session for session in plan['sessions'] for shard in session['shards']}
            if set(selected) != {unit['unit'] for unit in receipt['units']}:
                raise ValueError('reading units differ from plan')
            spans = {}
            for unit in receipt['units']:
                if unit['pass'] is not True or unit.get('read_gaps'):
                    continue
                if unit.get('reading_item'):
                    retro.reading_proof(unit)
                elif unit.get('reading_components'):
                    for proof in unit['reading_components']:
                        retro.reading_proof(proof)
                else:
                    # Legacy results lack the dispatch binding needed to establish actual coverage.
                    unavailable.append(str(path))
                    continue
                session = selected[unit['unit']]['session']
                for number, left, right in layout[unit['unit']]:
                    spans.setdefault((session, number), []).append((left, right))
            for (session, number), covered in spans.items():
                event = canonical[session][number]
                if event['scope'] != 'window' or not start < retro.moment(event['event_time']) <= end:
                    continue
                if window is not None:
                    window.setdefault(retro.event_key(event), []).append(event)
                if list(retro.subtract_spans(0, len(event['text']), covered)):
                    continue
                key = (retro.event_key(event), retro.event_version(event)) if versions else retro.event_key(event)
                reference = {'plan': str(path), 'session': session, 'line': event['source_line'], 'timestamp': event['event_time']}
                entry = events.setdefault(key, {'event': event, 'references': []})
                if retro.event_version(entry['event']) != retro.event_version(event):
                    entry['conflict'] = True
                entry['references'].append(reference)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            unavailable.append(str(path))
    return [value for value in events.values() if not value.get('conflict')], sorted(set(unavailable + [
        ref['plan'] for value in events.values() if value.get('conflict') for ref in value['references']]))


def store_view(store, start, end, retro):
    result = {'confirmed': [], 'pending': [], 'observations': [], 'pending_observations': [], 'status': 'pending'}
    module = runpy.run_path(str(Path(__file__).with_name('retro-store.py')))
    try:
        with module['locked'](store, writable=False) as (_, book):
            rows = module['load_entries'](book)
        for row in rows:
            if row['type'] != 'event' or not start < retro.moment(row['event_at']) <= end:
                continue
            group = 'confirmed' if row['verification'] == 'confirmed' and row.get('anchors') and row.get('review_sources') else 'pending'
            result[group].append(row)
        for row in module['current_observations'](rows):
            if row.get('event_time') and start < retro.moment(row['event_time']) <= end:
                group = 'observations' if row.get('outcome') in ('opportunity_met', 'recurrence', 'not_applicable') and row.get('evidence') else 'pending_observations'
                result[group].append(row)
        result['status'] = 'available'
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        result['status'] = 'pending'
    return result


def counts(retro, events):
    """Totals over events, each given as its accepted readings; a total is None when readings of one event disagree on it."""
    days = [{retro.moment(e['event_time']).date() for e in readings} for readings in events]
    tools = [{e['label'] == 'assistant-tool_use' for e in readings} for readings in events]
    return {'days': len(set().union(*days)) if all(len(values) == 1 for values in days) else None,
            'sessions': len({readings[0]['session'] for readings in events}),
            'tool_attempts': tools.count({True}) if all(len(values) == 1 for values in tools) else None}


def projection(args):
    correction = runpy.run_path(str(Path(__file__).with_name('correction_ledger.py')))
    retro = correction['retro_module']()
    start, end = retro.moment(args.start), retro.moment(args.end)
    args.plan += sorted(Path(args.reports_root).glob('*/supplement-plan.json'))
    report = correction['report'](args, retro)
    window = {}
    events, unavailable = verified_events(retro, args.reports_root, start, end, report_args=args, plans=args.plan, window=window)
    coverage = {key: report[key] for key in ('status', 'window', 'gaps', 'used', 'unavailable', 'pending_ledger_lines')}
    coverage['unavailable'] = sorted(set(coverage['unavailable'] + unavailable))
    if unavailable and coverage['status'] == 'reviewed':
        coverage['status'] = 'partial'
    reviewed = [item['event'] for item in events]
    # Condensed pages hide the middle of long blocks, so the verified subset can be smaller than a reviewed window.
    total, known = counts(retro, window.values()), counts(retro, [[event] for event in reviewed])
    complete = coverage['status'] == 'reviewed' and not coverage['unavailable']
    corrections = {'verified': [], 'pending': [], 'retracted': [], 'legacy_unlinked': []}
    active, latest, _, _, ledger_problems = correction['read_view'](args.ledger)
    linked = set()
    for row in report['candidates']:
        group = {'recorded': 'verified', 'retracted': 'retracted', 'pending': 'pending'}[row['status']]
        number = row['ledger_line']
        if ledger_problems or latest.get(correction['key'](row)) != number or active.get(number) != row['effective']:
            group = 'pending'
        else:
            linked.add(number)
        corrections[group].append(row)
    for number, row in active.items():
        # Historical rows have a local date only. They cannot establish an original event timestamp.
        date = row.get('date')
        if number not in linked and (not isinstance(date, str) or start.astimezone().date().isoformat() <= date <= end.astimezone().date().isoformat()):
            corrections['legacy_unlinked'].append({'ledger': args.ledger, 'ledger_line': number, 'session': row.get('session'), 'date': row.get('date')})
    coverage['pending_ledger_lines'] = sorted(set(coverage['pending_ledger_lines'] + ledger_problems))
    coverage['ledger_status'] = 'available' if Path(args.ledger).is_file() and not ledger_problems else 'pending'
    return {'schema_version': 1, 'coverage': coverage, 'window_days': (end - start).total_seconds() / 86400,
            'denominators': {key: value if complete else None for key, value in total.items()},
            'verified_subset_denominators': {key: value if reviewed or complete else None for key, value in known.items()},
            'corrections': corrections, 'events': store_view(args.store, start, end, retro),
            'writes': 0}


def summary(full, detail_path):
    # 2026-12-22 那週完整輸出 12 MB，放 stdout 會被 agent 的指令輸出上限截斷；已核糾正量少且是判讀主體，直接附上。
    def count(group, keep=()):
        return {key: len(value) if isinstance(value, list) and key not in keep else value for key, value in group.items()}
    return {**full, 'corrections': count(full['corrections'], keep=('verified',)), 'events': count(full['events']),
            'detail_path': str(detail_path)}


def write_detail(directory, name, full):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    path = directory / name
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), 'w', encoding='utf-8') as handle:
        os.fchmod(handle.fileno(), 0o600)
        json.dump(full, handle, ensure_ascii=False)
    return path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--date', type=dt.date.fromisoformat)
    parser.add_argument('--start')
    parser.add_argument('--end')
    parser.add_argument('--reports-root', default=str(ROOT / 'retro-workflow'))
    parser.add_argument('--projects-root', help='limit coverage to one projects root instead of all indexed sources')
    parser.add_argument('--ledger', default=str(ROOT / 'rule-adherence-ledger.jsonl'))
    parser.add_argument('--store', default=str(ROOT / 'retro-accumulation'))
    parser.add_argument('--detail-dir', type=Path, default=ROOT / 'distill-evidence')
    parser.add_argument('--plan', action='append', default=[])
    args = parser.parse_args()
    if args.date and not (args.start or args.end):
        end = dt.datetime.combine(args.date + dt.timedelta(days=1), dt.time(), dt.UTC) - dt.timedelta(microseconds=1)
        args.start, args.end = (end - dt.timedelta(days=7)).isoformat(), end.isoformat()
    if not args.start or not args.end:
        parser.error('supply --date or both --start and --end')
    full = projection(args)
    path = write_detail(args.detail_dir, args.end[:10] + '.json', full)
    print(json.dumps(summary(full, path), ensure_ascii=False))


if __name__ == '__main__':
    main()
