#!/usr/bin/env python3
"""Recheck known references and main's waives.txt. All external access is GET-only."""
import argparse
import base64
import copy
import json
import re
from pathlib import Path

from ensure_waive_bugs import atomic_json, bug_ids
from fetch_case_tracking import ReadOnlyBackend, collect

WAIVES_PATH = '/repos/NVIDIA/TensorRT-LLM/contents/tests/integration/test_lists/waives.txt?ref=main'


class CachedBackend(ReadOnlyBackend):
    def __init__(self):
        super().__init__()
        self.cache = {}

    def _cached(self, key, operation):
        if key not in self.cache:
            try:
                self.cache[key] = (True, operation())
            except Exception as error:
                self.cache[key] = (False, error)
        ok, value = self.cache[key]
        if not ok:
            raise value
        return value

    def github(self, path):
        return self._cached(('github', path), lambda: super(CachedBackend, self).github(path))

    def get_bug(self, bug_id):
        return self._cached(('bug', bug_id), lambda: super(CachedBackend, self).get_bug(bug_id))


def match_waives(text, case, previous=None):
    """Match literal pytest IDs (brackets included), parent IDs and full: scope."""
    matches, uncertain = [], []
    entity = case['entity_name']
    prior = (previous or {}).get('waive_status', {})
    scopes = [str(value) for value in (case.get('platform'), case.get('stage'), prior.get('stage'), case.get('sm')) if value]
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        match = re.match(r'(.+?)\s+(?:SKIP|XFAIL)\b', line)
        if not match:
            continue
        pattern = match[1]
        scope = None
        if pattern.startswith('full:'):
            scope, separator, pattern = pattern[5:].partition('/')
            if not separator:
                continue
        if not (entity == pattern or ('[' not in pattern and entity.startswith(pattern + '['))
                or entity.startswith(pattern + '::')):
            continue
        if scope is None or any(value == scope or value.startswith(scope + '-') for value in scopes):
            matches.append(line)
        elif not scopes or scope.startswith('sm') and case.get('sm') is None:
            uncertain.append(line)
    return {'is_waived': True if matches else None if uncertain else False,
            'matching_lines': matches, 'unverified_scope_lines': uncertain}


def refresh(case, previous, backend, waives_text=None, waives_sha=None):
    case = copy.deepcopy(case)
    # A dashboard value saved hours ago is not a current observation.
    case.pop('waived', None)
    file_status = match_waives(waives_text, case, previous) if waives_text is not None else None
    if file_status:
        case['waive_bugs'] = bug_ids(file_status['matching_lines'])
    previous_stage = previous.get('waive_status', {}).get('stage')
    if previous_stage:
        case['stage'] = previous_stage
    snapshot = collect(case, backend, previous=previous, discover=False)
    waive = snapshot['waive_status']
    if file_status is not None:
        waive.update(file_status, status='waived' if file_status['is_waived'] is True else
                     'not_waived' if file_status['is_waived'] is False else 'unknown',
                     source='waives.txt@main', waives_blob_sha=waives_sha)
    elif any(pr.get('scope_verified') and (pr.get('merged') or pr.get('merged_at'))
             for bucket in ('active_prs', 'inactive_prs', 'unknown_prs') for pr in waive.get(bucket, [])):
        waive.update(is_waived=True, status='waived', source='merged_waive_pr')
    if waives_text is None:
        snapshot['lookup_errors'].append('waives.txt: unavailable; used current API/merge evidence when available')
    return snapshot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input-json', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    entries = json.loads(args.input_json.read_text())['cases']
    backend = CachedBackend()
    text, sha = None, None
    try:
        content = backend.github(WAIVES_PATH)
        if content.get('encoding') != 'base64':
            raise ValueError('Unknown waive-file encoding')
        text = base64.b64decode(content['content'], validate=False).decode('utf-8')
        sha = content.get('sha')
    except Exception:
        pass
    result = {'version': 1, 'cases': {}}
    atomic_json(args.out, result)
    for key, entry in entries.items():
        case = {field: entry.get(field) for field in ('entity_name', 'platform', 'entity_kind')}
        try:
            snapshot = refresh(case, entry['current'], backend, text, sha)
            result['cases'][key] = {'expected_revision': entry['last_seen_at'], 'snapshot': snapshot}
        except Exception as error:
            result['cases'][key] = {'expected_revision': entry['last_seen_at'], 'error': type(error).__name__}
        # Checkpoint each result so timeout/shutdown never discards completed checks.
        atomic_json(args.out, result)


if __name__ == '__main__':
    main()
