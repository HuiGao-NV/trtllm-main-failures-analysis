#!/usr/bin/env python3
"""Archive repair-bot UI and read-only API evidence. Never submit a repair."""
import argparse
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


def request_json(base, path, payload=None, timeout=120):
    if path not in {'/api/health', '/api/runs', '/api/search'}:
        raise ValueError('Only read-only repair endpoints are supported')
    if payload is not None and path != '/api/search':
        raise ValueError('Only read-only bug search accepts a POST payload')
    request = Request(base + path, data=json.dumps(payload).encode() if payload is not None else None,
                      headers={'Accept': 'application/json', 'Content-Type': 'application/json'},
                      method='POST' if payload is not None else 'GET')
    with urlopen(request, timeout=timeout) as response:
        data = json.load(response)
    if not isinstance(data, dict) or data.get('error'):
        raise ValueError('Invalid repair-bot read response')
    return data


def inspect_repair_bot(base_url, out_dir, bugs=(), timeout=120):
    base = (base_url or '').rstrip('/')
    if urlsplit(base).scheme not in {'http', 'https'} or not urlsplit(base).netloc:
        raise ValueError('Provide a repair-bot base URL')
    if any(not re.fullmatch(r'[1-9][0-9]*', bug_id) for bug_id in bugs):
        raise ValueError('Bug IDs must be positive integers')
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    def save(name, data):
        (out_dir / name).write_text(json.dumps(data, indent=2) + '\n')
    for name, path in [('health.json', '/api/health'), ('runs.json', '/api/runs')]:
        save(name, request_json(base, path, timeout=timeout))
    for name, path in [('index.html', '/'), ('faq.html', '/faq'), ('app.js', '/static/app.js')]:
        with urlopen(Request(base + path, method='GET'), timeout=timeout) as response:
            (out_dir / name).write_bytes(response.read())
    for bug_id in bugs:
        data = request_json(base, '/api/search', {'bug_ids': bug_id}, timeout)
        rows = data.get('bugs')
        matches = [row for row in rows if str(row.get('id')) == bug_id] if isinstance(rows, list) else []
        if len(matches) != 1:
            raise ValueError('Repair service did not return the requested bug')
        save(f'bug-{bug_id}.json', matches[0])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', default=os.environ.get('SLACK_BOT_REPAIR_API_URL', ''))
    parser.add_argument('--out-dir', type=Path, required=True)
    parser.add_argument('--bug', action='append', default=[])
    parser.add_argument('--timeout', type=int, default=120)
    args = parser.parse_args(argv)
    inspect_repair_bot(args.base_url, args.out_dir, args.bug, args.timeout)
    print(json.dumps({'out_dir': str(args.out_dir), 'repairs_submitted': False}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
