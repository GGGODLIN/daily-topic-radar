#!/usr/bin/env python3
"""Prepare fixed-window user messages without semantic prefiltering."""

import argparse
from concurrent.futures import ProcessPoolExecutor
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path

_DEFAULT_MAX_WORKERS = 4
_PARALLEL_MIN_FILES = 8
_PARALLEL_MIN_BYTES = 2 * 1024 * 1024

NOISE_PREFIXES = (
  '<system-reminder>', '<task-notification>', '[SYSTEM NOTIFICATION',
  '<cross-session-message', '[main]', '<local-command',
  'Base directory for this skill:', 'Caveat:', 'Shell cwd',
  'Stop hook feedback', 'AUTO-SAVE',
)
CORRECTION_COMMANDS = {'/wait-what', '/wait-what-plus'}


def moment(value):
  parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
  if parsed.tzinfo is None:
    raise ValueError('timestamp requires a timezone')
  return parsed.astimezone(UTC)


def human_text(row):
  if row.get('type') != 'user' or row.get('isMeta') or row.get('isSidechain'):
    return ''
  origin = row.get('origin')
  if isinstance(origin, dict) and origin.get('kind') not in (None, 'human'):
    return ''
  if row.get('isSynthetic') or row.get('isCompactSummary'):
    return ''
  message = row.get('message')
  content = message.get('content', row.get('content', '')) if isinstance(message, dict) else row.get('content', '')
  if isinstance(content, list):
    content = '\n'.join(block['text'] for block in content
                        if isinstance(block, dict) and block.get('type') == 'text'
                        and isinstance(block.get('text'), str))
  if not isinstance(content, str):
    return ''
  text = content.strip()
  if not text or text.startswith(NOISE_PREFIXES):
    return ''
  if text.startswith(('<command-name>', '<command-message>', '<command-args>')):
    command = re.search(r'<command-name>([^<]+)</command-name>', text)
    return command.group(1) if command and command.group(1) in CORRECTION_COMMANDS else ''
  return text[:400]


def _resolve_workers():
  raw = os.environ.get('RECAP_USER_BATCHES_WORKERS')
  if raw is not None and raw.strip():
    try:
      return max(1, min(16, int(raw.strip())))
    except ValueError:
      return 1
  return max(1, min(_DEFAULT_MAX_WORKERS, os.cpu_count() or 1))


def _scan_files(args):
  paths, start, end = args
  messages = []
  invalid_records = 0
  missing_timestamps = 0
  skipped_missing_files = 0
  for path_str in paths:
    path = Path(path_str)
    try:
      source_ctx = path.open('rb')
    except FileNotFoundError:
      skipped_missing_files += 1
      continue
    with source_ctx as source:
      for line_number, line in enumerate(source, 1):
        if not line.strip():
          continue
        try:
          row = json.loads(line)
          if not isinstance(row, dict):
            raise ValueError('record is not an object')
        except ValueError:
          invalid_records += 1
          continue
        text = human_text(row)
        if not text:
          continue
        try:
          stamp = moment(row['timestamp'])
        except (KeyError, TypeError, ValueError, AttributeError):
          missing_timestamps += 1
          continue
        if start < stamp <= end:
          messages.append({
            'path': path_str, 'session': path.name, 'line': line_number,
            'timestamp': row['timestamp'], 'text': text,
          })
  return messages, invalid_records, missing_timestamps, skipped_missing_files


def _staggered_buckets(files, workers):
  sized = []
  total_bytes = 0
  for path in files:
    try:
      size = path.stat().st_size
    except OSError:
      size = 0
    total_bytes += size
    sized.append((size, str(path)))
  if total_bytes < _PARALLEL_MIN_BYTES:
    return None
  sized.sort(reverse=True)
  buckets = [[] for _ in range(workers)]
  loads = [0] * workers
  for size, path_str in sized:
    idx = min(range(workers), key=loads.__getitem__)
    buckets[idx].append(path_str)
    loads[idx] += size
  # 反轉奇數桶，避免全庫最大的檔案在同一瞬間同時展開吃爆峰值記憶體。
  for idx in range(1, workers, 2):
    buckets[idx].reverse()
  return [bucket for bucket in buckets if bucket]


def collect(root, start, end):
  files = []
  for dirpath, dirnames, filenames in os.walk(root):
    dirnames[:] = [d for d in dirnames if d != 'subagents']
    base = Path(dirpath)
    for name in filenames:
      if name.endswith('.jsonl'):
        files.append(base / name)
  files.sort()

  workers = _resolve_workers()
  buckets = (
    _staggered_buckets(files, workers)
    if workers > 1 and len(files) >= _PARALLEL_MIN_FILES and __name__ == '__main__'
    else None
  )

  if buckets and len(buckets) > 1:
    messages = []
    invalid_records = 0
    missing_timestamps = 0
    skipped_missing_files = 0
    with ProcessPoolExecutor(max_workers=len(buckets)) as executor:
      for part_msgs, inv, miss_ts, skipped in executor.map(
        _scan_files, [(bucket, start, end) for bucket in buckets]
      ):
        messages.extend(part_msgs)
        invalid_records += inv
        missing_timestamps += miss_ts
        skipped_missing_files += skipped
  else:
    messages, invalid_records, missing_timestamps, skipped_missing_files = _scan_files(
      ([str(path) for path in files], start, end)
    )

  messages.sort(key=lambda row: (moment(row['timestamp']), row['path'], row['line']))
  return messages, {
    'files_enumerated': len(files), 'invalid_records': invalid_records,
    'human_messages_without_valid_timestamp': missing_timestamps,
    'skipped_missing_files': skipped_missing_files,
  }


def main():
  parser = argparse.ArgumentParser()
  parser.add_argument('--root', required=True)
  parser.add_argument('--start', required=True)
  parser.add_argument('--end', required=True)
  parser.add_argument('--out', required=True)
  parser.add_argument('--batch-size', type=int, default=40)
  args = parser.parse_args()
  start, end = moment(args.start), moment(args.end)
  if start >= end or args.batch_size < 1:
    parser.error('start must precede end and batch-size must be positive')
  root = Path(args.root).expanduser().resolve()
  if not root.is_dir():
    parser.error('root must be an existing directory')
  out = Path(args.out).resolve()
  out.mkdir(parents=True, exist_ok=False, mode=0o700)
  messages, diagnostics = collect(root, start, end)
  batches = []
  for offset in range(0, len(messages), args.batch_size):
    batch = messages[offset:offset + args.batch_size]
    path = out / f'batch-{len(batches) + 1:04d}.jsonl'
    path.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in batch), encoding='utf-8')
    batches.append({'path': str(path), 'count': len(batch)})
  manifest = out / 'manifest.json'
  manifest.write_text(json.dumps({
    'window_start': args.start, 'window_end': args.end,
    'message_count': len(messages), 'batches': batches,
    'diagnostics': diagnostics,
  }, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
  print(manifest)


if __name__ == '__main__':
  main()
