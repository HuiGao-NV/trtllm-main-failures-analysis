"""Reusable read-only/offline utilities extracted from temporary analysis helpers.

Run from the repository: slack_bot/.venv/bin/python -m slack_bot.tools --help
These commands do not submit repairs, send Slack, or infer failure categories.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
from pathlib import Path

from .skill_scripts import load_skill_script

preview_message = load_skill_script('slack_message_preview').preview_message




def audit_scripts(roots: list[Path]) -> dict:
    """Inventory without executing/importing any discovered script."""
    records, seen = [], set()
    for root in roots:
        paths = [root] if root.is_file() else root.rglob('*')
        for path in sorted(paths):
            if path.suffix not in {'.py', '.sh'} or not path.is_file() or path.is_symlink():
                continue
            if any(part in {'__pycache__', '.venv', '.git', 'node_modules'} for part in path.parts):
                continue
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            data = path.read_bytes()
            text = data.decode(errors='replace')
            records.append({'path': str(resolved), 'sha256': hashlib.sha256(data).hexdigest(),
                'lines': len(text.splitlines()), 'has_cli': 'argparse' in text or 'click.command' in text,
                'has_absolute_workspace_path': any(value in text for value in ('/monitor_data/', '/home/huig/')),
                'disposition': 'keep with original run; not promoted automatically',
                'review': 'static inventory only; scripts were not executed'})
    return {'script_count': len(records), 'unique_content_count': len({row['sha256'] for row in records}),
            'records': records}


def _save_json(path: Path, data):
    from .monitor import atomic_json
    atomic_json(path, data)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    preview = commands.add_parser('preview-message', help='Update case-name previews in an existing message; never send it')
    preview.add_argument('--groups-json', type=Path, required=True)
    preview.add_argument('--message-file', type=Path, required=True)
    preview.add_argument('--out', type=Path, required=True)
    audit = commands.add_parser('audit-scripts', help='Inventory scripts without executing them')
    audit.add_argument('--root', type=Path, action='append', required=True)
    audit.add_argument('--out', type=Path, required=True)
    repair_log = commands.add_parser('repair-log', help='Export a repair proposal log from saved state; no network or cleanup')
    repair_log.add_argument('--state-json', type=Path)
    repair_log.add_argument('--out-dir', type=Path, required=True)
    inspect = commands.add_parser('repair-inspect', help='Save repair UI/API evidence; never queue a repair')
    inspect.add_argument('--base-url')
    inspect.add_argument('--bug', action='append', default=[])
    inspect.add_argument('--out-dir', type=Path, required=True)
    github = commands.add_parser('github-get', help='Save a GitHub REST GET response using existing credentials')
    github.add_argument('--path', required=True, help='API-relative path, e.g. repos/NVIDIA/TensorRT-LLM/pulls/22014')
    github.add_argument('--out', type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == 'preview-message':
        result, _ = preview_message(args.message_file.read_text(), json.loads(args.groups_json.read_text()))
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(result)
        print(json.dumps({'out': str(args.out), 'characters': len(result), 'sent': False}))
    elif args.command == 'audit-scripts':
        if any(not root.exists() for root in args.root):
            parser.error('Every audit root must exist')
        report = audit_scripts(args.root)
        _save_json(args.out, report)
        print(json.dumps({'out': str(args.out), 'scripts': report['script_count'],
                          'unique_content': report['unique_content_count']}))
    else:
        from .config import load_settings
        settings = load_settings()
        if args.command == 'repair-log':
            from .repair_tracking import RepairTracker
            source = args.state_json or settings.analysis_output_dir / 'nvbug_repair_status.json'
            if not source.is_file():
                parser.error('Saved repair state does not exist')
            # No CaseHistory or API backend is constructed or invoked.
            settings.output_dir = args.out_dir
            worker = RepairTracker(settings, None, _save_json)
            with open(str(source) + '.lock', 'a') as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    parser.error('Repair state is being refreshed; retry export after the refresh')
                state = worker._read(source, 'bugs')
                report = worker.log_requests(state, {'scope': 'saved observations; no fresh lookups'}, dispatch=False)
            print(json.dumps({'out': str(args.out_dir / 'nvbug_repair_requests_log.json'),
                              'candidates': report['candidate_count'], 'mode': 'logging-only'}))
        elif args.command == 'github-get':
            data = load_skill_script('github_evidence').github_get(args.path)
            _save_json(args.out, data)
            print(json.dumps({'out': str(args.out)}))
        elif args.command == 'repair-inspect':
            base = args.base_url or settings.repair_api_url
            load_skill_script('inspect_repair_bot').inspect_repair_bot(
                base, args.out_dir, args.bug, settings.repair_timeout_seconds)
            print(json.dumps({'out_dir': str(args.out_dir), 'repairs_submitted': False}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
