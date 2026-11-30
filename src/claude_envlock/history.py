"""Audit history for claude-envlock: configuration changes and runtime gate decisions.

- <root>/history.jsonl (mode 0600): append-only log of install / upgrade / apply / rollback events.
  Never records values of extra_env variables (key names only), avoiding credential leaks.
- <root>/decisions.log (mode 0600): written by prompt.py when a launch triggers Block/Continue.
"""
import argparse
import json
import os
from pathlib import Path
import sys
import time

HISTORY_FILE = 'history.jsonl'
DECISIONS_FILE = 'decisions.log'


def _append_jsonl(path, payload):
    line = json.dumps(payload, ensure_ascii=False)
    try:
        path.parent.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'a', encoding='utf-8', errors='backslashreplace') as handle:
            handle.write(line + '\n')
    except OSError:
        pass


def diff_settings(previous, current):
    """Compute a privacy-safe summary of setting changes between two Config objects."""
    if previous is None:
        summary = {
            'port': current.port,
            'cli_timezone': current.cli_timezone,
            'allowed_exit_ips': list(current.allowed_exit_ips),
            'on_mismatch': current.on_mismatch,
        }
        if current.extra_env:
            summary['extra_env_keys'] = sorted(current.extra_env)
        return summary

    changes = {}
    for field in ('port', 'cli_timezone', 'on_mismatch', 'chrome', 'takeover'):
        old_val, new_val = getattr(previous, field), getattr(current, field)
        if old_val != new_val:
            changes[field] = {'from': old_val, 'to': new_val}
    if tuple(previous.allowed_exit_ips) != tuple(current.allowed_exit_ips):
        changes['allowed_exit_ips'] = {
            'from': list(previous.allowed_exit_ips),
            'to': list(current.allowed_exit_ips),
        }
    old_keys, new_keys = set(previous.extra_env), set(current.extra_env)
    added = sorted(new_keys - old_keys)
    removed = sorted(old_keys - new_keys)
    modified = sorted(k for k in (old_keys & new_keys) if previous.extra_env[k] != current.extra_env[k])
    if added or removed or modified:
        extra_diff = {}
        if added:
            extra_diff['added'] = added
        if removed:
            extra_diff['removed'] = removed
        if modified:
            extra_diff['changed'] = modified
        changes['extra_env'] = extra_diff
    return changes


def record_change(root, action, version, changes=None, files_updated=0, backups=(), note=None):
    """Append one install/apply/upgrade/rollback audit entry to <root>/history.jsonl."""
    entry = {
        'time': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
        'action': action,
        'version': version,
        'files_updated': int(files_updated),
    }
    if changes:
        entry['changes'] = changes
    if backups:
        entry['backups'] = list(backups)
    if note:
        entry['note'] = note
    _append_jsonl(Path(root) / HISTORY_FILE, entry)


def _read_jsonl(path, source):
    entries = []
    if not path.exists():
        return entries
    try:
        lines = path.read_text(encoding='utf-8', errors='replace').splitlines()
    except OSError:
        return entries
    for idx, raw in enumerate(lines):
        raw = raw.strip()
        if not raw:
            continue
        try:
            item = json.loads(raw)
        except ValueError:
            continue
        if isinstance(item, dict):
            item = dict(item)
            item['_source'] = source
            item['_order'] = idx
            entries.append(item)
    return entries


def load_entries(root, kind='all', limit=20):
    """Load merged history entries sorted newest-first."""
    root = Path(root)
    entries = []
    if kind in ('all', 'changes'):
        entries.extend(_read_jsonl(root / HISTORY_FILE, 'change'))
    if kind in ('all', 'decisions'):
        entries.extend(_read_jsonl(root / DECISIONS_FILE, 'decision'))
    entries.sort(key=lambda item: (item.get('time', ''), item.get('_order', 0)), reverse=True)
    if limit and limit > 0:
        entries = entries[:limit]
    return entries


def _format_change_detail(entry):
    parts = []
    action = entry.get('action', 'change')
    version = entry.get('version')
    if version:
        parts.append('v{}'.format(version))
    files = entry.get('files_updated')
    if isinstance(files, int) and files > 0:
        parts.append('{} file(s)'.format(files))
    changes = entry.get('changes') or {}
    if isinstance(changes, dict):
        if action == 'install':
            if 'port' in changes:
                parts.append('port={}'.format(changes['port']))
            if 'cli_timezone' in changes:
                parts.append('tz={}'.format(changes['cli_timezone']))
            ips = changes.get('allowed_exit_ips') or []
            if ips:
                parts.append('exit_ips={}'.format(' '.join(ips)))
            if 'on_mismatch' in changes:
                parts.append('on_mismatch={}'.format(changes['on_mismatch']))
        else:
            for key, val in changes.items():
                if isinstance(val, dict) and 'from' in val and 'to' in val:
                    parts.append('{}: {} -> {}'.format(key, val['from'], val['to']))
                elif key == 'extra_env' and isinstance(val, dict):
                    sub = ', '.join('{}:{}'.format(k, '/'.join(v)) for k, v in val.items() if v)
                    if sub:
                        parts.append('extra_env({})'.format(sub))
    if entry.get('backups'):
        parts.append('backups={}'.format(len(entry['backups'])))
    if entry.get('note'):
        parts.append(str(entry['note']))
    return '; '.join(parts) if parts else 'no setting changes'


def _format_decision_detail(entry):
    launcher = entry.get('launcher', '?')
    parent = entry.get('parent') or '?'
    problems = entry.get('problems') or []
    summary = '; '.join(str(p) for p in problems[:2])
    if len(problems) > 2:
        summary += ' (+{} more)'.format(len(problems) - 2)
    return '{} (parent={}) - {}'.format(launcher, parent, summary or 'no details')


def format_entries(entries):
    """Render history entries into readable terminal lines."""
    if not entries:
        return ['No history recorded yet.']
    lines = []
    for entry in entries:
        ts = entry.get('time', '-')
        if entry.get('_source') == 'change':
            tag = 'CHANGE  '
            label = str(entry.get('action', 'change'))
            detail = _format_change_detail(entry)
        else:
            tag = 'DECISION'
            label = str(entry.get('decision', 'unknown'))
            detail = _format_decision_detail(entry)
        lines.append('{}  [{}] {:<17} {}'.format(ts, tag, label, detail))
    return lines


def parse_args(argv):
    ap = argparse.ArgumentParser(prog='claude-envlock history',
                                 description='Show configuration changes and runtime gate decisions.')
    ap.add_argument('--type', choices=('all', 'changes', 'decisions'), default='all',
                    help='filter history entries (default: all)')
    ap.add_argument('--changes', action='store_const', const='changes', dest='type',
                    help='shortcut for --type changes')
    ap.add_argument('--decisions', action='store_const', const='decisions', dest='type',
                    help='shortcut for --type decisions')
    ap.add_argument('--limit', type=int, default=20,
                    help='maximum entries to show (default: 20; 0 = all)')
    ap.add_argument('--json', action='store_true', dest='as_json',
                    help='output entries as JSON')
    return ap.parse_args(argv)


def main(root, args=None):
    try:
        parsed = parse_args(list(args or ()))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    entries = load_entries(root, kind=parsed.type, limit=parsed.limit)
    if parsed.as_json:
        clean = [{k: v for k, v in item.items() if not k.startswith('_')}
                 | {'source': item.get('_source')} for item in entries]
        print(json.dumps(clean, indent=2, ensure_ascii=False))
        return 0
    for line in format_entries(entries):
        print(line)
    return 0
