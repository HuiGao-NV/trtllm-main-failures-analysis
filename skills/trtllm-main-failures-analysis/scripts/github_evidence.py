#!/usr/bin/env python3
"""Save a single read-only GitHub REST response. No gh CLI or Slack bot required."""
import argparse
import json
import sys
from pathlib import Path
from urllib.error import HTTPError

from github_config import read_github_json


def github_get(path, timeout=30):
    return read_github_json(path, timeout=timeout)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--path', required=True, help='API-relative path; add explicit page/per_page if needed')
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--timeout', type=int, default=30)
    args = parser.parse_args(argv)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    try:
        data = github_get(args.path, args.timeout)
    except HTTPError as error:
        payload = {'error': {'status': error.code, 'path': args.path,
                             'response': getattr(error, 'response_body', str(error))}}
        args.out.write_text(json.dumps(payload, indent=2) + '\n')
        print(json.dumps(payload), file=sys.stderr)
        return 1
    args.out.write_text(json.dumps(data, indent=2) + '\n')
    print(json.dumps({'out': str(args.out)}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
