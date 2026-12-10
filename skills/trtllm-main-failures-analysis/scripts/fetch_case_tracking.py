#!/usr/bin/env python3
"""Read existing bug/waive state for one case. Never create or modify bugs/PRs."""
import argparse
import json
import re
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

from ensure_waive_bugs import Backend, atomic_json, bug_ids
from github_config import read_github_json


class ReadOnlyBackend(Backend):
    def request(self, url, payload=None, token=None):
        if payload is not None:
            raise PermissionError('Case tracking permits GET requests only')
        return super().request(url, token=token)

    def github(self, path):
        return read_github_json(path)

    def find_waive_prs(self, entity, platform=None):
        # Search is discovery only; verify the actual added waive line below.
        term = entity.split('::')[-1].split('[')[0][:120]
        query = f'repo:NVIDIA/TensorRT-LLM is:pr is:open waive "{term}"'
        found = []
        for page in range(1, 11):
            data = self.github('/search/issues?' + urllib.parse.urlencode({'q': query, 'per_page': 100, 'page': page}))
            if data.get('incomplete_results') or not isinstance(data.get('items'), list):
                raise ValueError('Incomplete waive PR search')
            for item in data['items']:
                number = item['number']
                patches = []
                for file_page in range(1, 31):
                    files = self.github(f'/repos/NVIDIA/TensorRT-LLM/pulls/{number}/files?per_page=100&page={file_page}')
                    if not isinstance(files, list):
                        raise ValueError('Invalid PR file response')
                    patches.extend(f.get('patch', '') for f in files if f.get('filename', '').endswith('waives.txt'))
                    if len(files) < 100:
                        break
                else:
                    raise ValueError('Incomplete PR file listing')
                matching = [line[1:] for patch in patches for line in patch.splitlines()
                            if line.startswith('+') and not line.startswith('+++')
                            and re.match(re.escape(entity) + r'(?=\s|$)', line[1:].strip())]
                if matching:
                    global_waive = any(re.fullmatch(re.escape(entity) + r"\s+(?:SKIP|XFAIL)(?:\s+\([^)]*\))?\s*", line.strip()) for line in matching)
                    scope_match = global_waive or platform is None or any(
                        re.search(r"(?<![A-Za-z0-9])" + re.escape(platform) + r"(?![A-Za-z0-9])", line) for line in matching)
                    found.append({'url': item['html_url'], 'scope_verified': scope_match})
            if len(data['items']) < 100:
                return found
        raise ValueError('Waive PR search exceeds pagination limit')


def status_value(value):
    return str(value.get('Value', '')) if isinstance(value, dict) else str(value or '')


def bug_activity(status):
    if re.search(r'\bopen\b', status, re.I):
        return True
    if re.search(r'\b(closed|resolved|fixed)\b', status, re.I):
        return False
    return None


def references(value, ids, prs):
    """Only explicit tracking fields count; failing source PRs are not waive PRs."""
    if isinstance(value, list):
        for item in value:
            references(item, ids, prs)
    elif isinstance(value, dict):
        for field in ('waive_bugs', 'bug_ids', 'associated_bug_ids', 'confirmed_matching_bug_ids',
                      'bug_id', 'bug_url', 'waive_bug_url', 'active_nvbugs', 'inactive_nvbugs', 'unknown_nvbugs'):
            if field in value:
                ids.update(bug_ids(value[field]))
        for field in ('waive_pr', 'waive_pr_url', 'waive_prs', 'active_waive_pr', 'active_waive_prs',
                      'active_prs', 'inactive_prs', 'unknown_prs'):
            if field in value:
                prs.update(re.findall(r'https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[0-9]+', json.dumps(value[field])))
        for field in ('results', 'actions', 'executions', 'waive_status'):
            if field in value:
                references(value[field], ids, prs)


def collect(case, backend, previous=None, evidence=None, *, discover=True):
    now = datetime.now(timezone.utc).isoformat()
    ids, prs, errors = set(), set(), []
    evidence = evidence or []
    for item in [case, previous or {}, *evidence]:
        references(item, ids, prs)
    unverified_prs = {item.get('url') for item in (previous or {}).get('waive_status', {}).get('unknown_prs', []) if item.get('scope_verified') is False}
    association_ok = False
    try:
        associations = backend.associations(case['entity_name']) if discover else []
        associated_ids = bug_ids(associations)
        if associations and not associated_ids:
            raise ValueError('Association lookup returned no valid bug IDs')
        ids.update(associated_ids)
        association_ok = True
    except Exception as error:
        errors.append('bug associations: ' + type(error).__name__)
    # Dashboard observations are a labelled fallback when no execution stage is available.
    waived = case.get('waived') if isinstance(case.get('waived'), bool) else None
    waive = {'status': 'waived' if waived is True else 'not_waived' if waived is False else 'unknown',
             'is_waived': waived, 'source': 'dashboard' if waived is not None else 'unknown',
             'active_prs': [], 'inactive_prs': [], 'unknown_prs': [], 'pr_lookup_status': 'unknown'}
    stage = case.get('stage') or case.get('stage_name')
    for item in evidence:
        rows = item if isinstance(item, list) else item.get('results', [item]) if isinstance(item, dict) else []
        for row in rows:
            if isinstance(row, dict) and row.get('entity_name', case['entity_name']) == case['entity_name'] and row.get('platform', case.get('platform')) == case.get('platform'):
                for execution in row.get('executions', []):
                    stage = stage or execution.get('stage')
    if stage:
        try:
            check = backend.waive_check(case['entity_name'], stage, case.get('platform') or '')
            if not isinstance(check.get('is_waived'), bool):
                raise ValueError('Waive lookup lacks boolean status')
            waive.update(is_waived=check['is_waived'], status='waived' if check['is_waived'] else 'not_waived',
                         source='ci_report', stage=stage, reason=check.get('reason') or check.get('waive_reason'))
            references(check, ids, prs)
            # A PR returned by the scoped waive-check API is an explicit waive reference.
            if check.get('pr_url'):
                prs.add(check['pr_url'])
        except Exception as error:
            errors.append('waive status: ' + type(error).__name__)
    active, inactive, unknown = [], [], []
    for bug_id in sorted(ids):
        record = {'bug_id': bug_id, 'url': 'https://nvbugs/' + bug_id, 'status': 'unknown'}
        try:
            bug = backend.get_bug(bug_id)
            record.update(status=status_value(bug.get('BugAction') or bug.get('status')),
                          synopsis=bug.get('Synopsis', ''), created_at=bug.get('RequestDate'))
            activity = bug_activity(record['status'])
        except Exception as error:
            errors.append(f'nvbug {bug_id}: {type(error).__name__}')
            activity = None
        (active if activity is True else inactive if activity is False else unknown).append(record)
    try:
        for item in (backend.find_waive_prs(case['entity_name'], case.get('platform')) if discover else []):
            prs.add(item['url'])
            if item.get('scope_verified'):
                unverified_prs.discard(item['url'])
            else:
                unverified_prs.add(item['url'])
        waive['pr_lookup_status'] = 'partial' if discover else 'complete'
        waive['pr_discovery_scope'] = 'known references and matching added waive lines from case-name search'
    except Exception as error:
        detail = str(error) if hasattr(error, 'response_body') else type(error).__name__
        errors.append('waive PR discovery: ' + detail)
    for url in sorted(prs):
        record = {'url': url, 'state': 'unknown'}
        try:
            match = re.fullmatch(r'https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/([0-9]+)', url)
            if not match:
                raise ValueError('Invalid waive PR URL')
            owner, repo, number = match.groups()
            pr = backend.github(f'/repos/{owner}/{repo}/pulls/{number}')
            record.update(number=int(number), state=pr.get('state', 'unknown'), merged_at=pr.get('merged_at'),
                          merged=pr.get('merged', bool(pr.get('merged_at'))),
                          title=pr.get('title', ''), created_at=pr.get('created_at'),
                          scope_verified=url not in unverified_prs and pr.get('base', {}).get('ref') == 'main')
            bucket = 'unknown_prs' if not record['scope_verified'] else 'active_prs' if pr.get('state') == 'open' and not pr.get('merged_at') else 'inactive_prs' if pr.get('state') == 'closed' or pr.get('merged_at') or pr.get('merged') else 'unknown_prs'
        except Exception as error:
            errors.append('waive PR status: ' + type(error).__name__)
            bucket = 'unknown_prs'
        waive[bucket].append(record)
    if waive['unknown_prs']:
        waive['pr_lookup_status'] = 'partial' if waive['pr_lookup_status'] == 'complete' else 'unknown'
    return {'entity_name': case['entity_name'], 'platform': case.get('platform'), 'observed_at': now,
            'active_nvbugs': active, 'inactive_nvbugs': inactive, 'unknown_nvbugs': unknown,
            'nvbug_lookup_status': 'complete' if association_ok and not unknown else 'partial' if association_ok or active or inactive else 'unknown',
            'waive_status': waive, 'lookup_errors': errors,
            'nvbug_creation_enabled': False, 'waive_pr_creation_enabled': False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input-json', type=Path, required=True)
    parser.add_argument('--previous-json', type=Path)
    parser.add_argument('--case-dir', type=Path)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    payload = json.loads(args.input_json.read_text())
    cases = payload.get('main_broken_groups', [])
    if len(cases) != 1:
        parser.error('Tracking requires exactly one case')
    previous = json.loads(args.previous_json.read_text()) if args.previous_json else None
    evidence = []
    if args.case_dir:
        for pattern in ('analysis*.json', 'actions*.json', 'exec*.json', 'waive_pr_response.json'):
            for path in args.case_dir.glob(pattern):
                try:
                    record = json.loads(path.read_text())
                    if path.name == 'waive_pr_response.json' and isinstance(record, dict) and record.get('pr_url'):
                        record['waive_pr_url'] = record['pr_url']
                    evidence.append(record)
                except (OSError, ValueError):
                    pass
    atomic_json(args.out, collect(cases[0], ReadOnlyBackend(), previous, evidence))
    print(f'Saved read-only case tracking to {args.out}')


if __name__ == '__main__':
    main()
