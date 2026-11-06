#!/usr/bin/env python3
"""Log verified failure groups locally. Step 8 external actions are disabled.

No NVBugs or CI-report calls are made by this command. --apply is rejected.
"""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import sys
import time
import urllib.parse
import urllib.error
import urllib.request

CI_REPORT = 'http://tensorrt-llm.tensorrt-llm-ci-report.sc2-paas.nvidia.com'
NVBUGS = 'https://prod.api.nvidia.com/int/nvbugs/api'
WAIVE_ACTIONS = {'propose-waive', 'propose-temporary-waive'}
EXCLUDED = {'infra', 'pr-own-defect', 'regression-fixed'}


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name+'.')
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(value, stream, indent=2)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def rows(path):
    value = json.loads(Path(path).read_text())
    return value if isinstance(value, list) else value.get('results', [value])


def key(case):
    return json.dumps([case['entity_name'], case.get('platform')], separators=(',', ':'))


def bug_ids(value):
    """Only recognize explicit IDs/bug URLs, never arbitrary build numbers."""
    found = set()
    if isinstance(value, list):
        for item in value:
            found.update(bug_ids(item))
    elif isinstance(value, dict):
        for name in ('bug_id', 'BugId', 'id', 'bug_url', 'url', 'waive_bug_url'):
            if name in value:
                found.update(bug_ids(value[name]))
    elif isinstance(value, (str, int)) and not isinstance(value, bool):
        text = str(value)
        if re.fullmatch(r'[1-9][0-9]*', text):
            found.add(text)
        found.update(re.findall(r'https?://(?:nvbugs(?:pro)?\.nvidia\.com/(?:bug/)?|nvbugs/)([1-9][0-9]*)', text))
    return sorted(found)


class ServiceError(ValueError):
    def __init__(self, message, data=None):
        super().__init__(message)
        self.data = data


class Backend:
    def __init__(self, ci_report=CI_REPORT):
        self.ci_report = ci_report.rstrip('/')
        self.last_ci = 0.0
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(self, url, payload=None, token=None):
        if payload is not None and urllib.parse.urlparse(url).path in {
                '/api/bugs/create', '/api/bugs/link', '/api/waive/create_pr'}:
            raise PermissionError('Step 8 is logging-only; bug/link/waive-PR writes are disabled')
        headers = {'Accept': 'application/json'}
        if token:
            headers['Authorization'] = 'Bearer '+token
        data = None
        if payload is not None:
            data = json.dumps(payload).encode()
            headers['Content-Type'] = 'application/json'
        if url.startswith(self.ci_report+'/'):
            time.sleep(max(0, .5-(time.monotonic()-self.last_ci)))
            self.last_ci = time.monotonic()
        req = urllib.request.Request(url, data=data, headers=headers)
        # Never retry a write: a lost response may already have created a bug.
        try:
            with self.opener.open(req, timeout=90) as response:
                result = json.load(response)
        except urllib.error.HTTPError as error:
            # create_pr may return HTTP502 with a created branch but no PR.
            # Preserve that structured partial receipt rather than discarding it.
            try:
                result = json.loads(error.read())
            except (ValueError, OSError):
                raise ServiceError(f'HTTP {error.code}; response could not be decoded') from error
        if not isinstance(result, dict):
            raise ValueError('Unexpected non-object API response')
        return result

    def ci(self, path, payload=None):
        result = self.request(self.ci_report+path, payload)
        if result.get('success') is not True or not isinstance(result.get('data'), dict):
            raise ServiceError('ci_report lookup/write failed: '+str(result.get('error', 'invalid response')),
                               data=result.get('data'))
        return result['data']

    def associations(self, entity):
        query = urllib.parse.urlencode({'turtle_name': entity, 'branch': 'main', 'days': 90})
        data = self.ci('/api/bugs/history?'+query)
        if not isinstance(data.get('bugs'), list):
            raise ValueError('Missing association list')
        return data['bugs']

    def get_bug(self, bug_id):
        token = os.environ.get('NVBUGS_API_TOKEN') or os.environ.get('NVBUGS_TOKEN')
        if not token:
            raise ValueError('NVBugs token required for candidate review')
        result = self.request(NVBUGS+'/bug/GetBug/'+str(bug_id), token=token)
        if result.get('IsSuccess') is not True or not isinstance(result.get('ReturnValue'), dict):
            raise ValueError('Could not read candidate bug details')
        return result['ReturnValue']

    def search(self, field, value):
        token = os.environ.get('NVBUGS_API_TOKEN') or os.environ.get('NVBUGS_TOKEN')
        if not token:
            raise ValueError('NVBUGS_API_TOKEN (or NVBUGS_TOKEN) is required for duplicate search')
        found = []
        for page in range(1, 51):
            filters = [{'FieldName': 'ModuleName', 'FieldValue': 'TensorRT - TRT_LLM'},
                       {'FieldName': field, 'FieldValue': '*'+value+'*'}]
            result = self.request(NVBUGS+f'/Search/GetBugs?page={page}&limit=100', filters, token)
            if result.get('IsSuccess') is not True or not isinstance(result.get('ReturnValue'), list):
                raise ValueError('NVBugs search failed or returned an invalid list')
            total = result.get('TotalCount')
            if not isinstance(total, int) or isinstance(total, bool) or total < 0:
                raise ValueError('NVBugs search did not provide a valid total count')
            batch = result['ReturnValue']
            found.extend(batch)
            if len(found) >= total:
                return found
            if not batch:
                raise ValueError('Incomplete NVBugs search; creation suppressed')
        raise ValueError('NVBugs search exceeds pagination limit; creation suppressed')

    def create(self, payload):
        return self.ci('/api/bugs/create', payload)

    def link(self, entity, bug_id, requester):
        # Omit job/build so this association does not post a bug comment.
        return self.ci('/api/bugs/link', {'turtle_name': entity, 'bug_id': bug_id,
                       'branch': 'main', 'linked_by': requester})

    def waive_check(self, entity, stage, platform):
        query = urllib.parse.urlencode({'turtle_name': entity, 'stage_name': stage,
                                        'branch': 'main', 'gpu_type': platform})
        return self.ci('/api/waive/check?'+query)

    def waive_preview(self, payload):
        return self.ci('/api/waive/preview', payload)

    def waive_create(self, payload):
        return self.ci('/api/waive/create_pr', payload)


def eligible(action, analysis):
    category = str(analysis.get('category', '')).lower()
    return (action.get('entity_kind') != 'stage' and analysis.get('entity_kind') != 'stage'
            and action.get('handler') not in EXCLUDED
            and not category.startswith(('infra failure', 'pr-own defect'))
            and any(a.get('action') in WAIVE_ACTIONS for a in action.get('actions', [])))


def process_case(action, analysis, executions, backend, registry, save, apply, requester, tracking_identity=None, on_payload=None):
    identity = key(action)
    marker = tracking_identity or ('trtllm-waive-'+hashlib.sha256(identity.encode()).hexdigest()[:24])
    result = {'entity_name': action['entity_name'], 'platform': action.get('platform'),
              'tracking_key': marker, 'created': False}
    if not eligible(action, analysis):
        return dict(result, status='not-recommended-for-waive')
    # A known association is enough, including closed/historical bugs. Do not
    # reopen bugs or silently decide that a different failure needs a new one.
    known = []
    for obj in (action, analysis):
        for name in ('associated_bug_ids', 'waive_bugs', 'bug_id', 'bug_url'):
            known += bug_ids(obj.get(name))
    for item in action.get('actions', []):
        for name in ('bug_id', 'bug_url', 'url'):
            known += bug_ids(item.get(name))
    for exe in executions:
        known += bug_ids(exe.get('waive_bug_url'))
        known += bug_ids(exe.get('bug_links', []))
    confirmed = bug_ids(action.get('confirmed_matching_bug_ids', []))
    known += confirmed
    saved = registry.get(identity, {})
    known += bug_ids(saved.get('bug_ids', []))
    if known:
        ids = sorted(set(known))
        pending = bool(confirmed or saved.get('link_pending'))
        registry[identity] = dict(saved, bug_ids=ids, link_pending=pending)
        save()
        if pending and apply:
            if not requester:
                return dict(result, status='missing-requester', bug_ids=ids)
            for bid in ids:
                backend.link(action['entity_name'], bid, requester)
            registry[identity]['link_pending'] = False
            save()
        return dict(result, status='existing', bug_ids=ids, link_pending=pending and not apply)
    associations = backend.associations(action['entity_name'])
    result['associations'] = associations
    known = bug_ids(associations)
    if associations and not known:
        raise ValueError('Association records lack usable bug IDs; creation suppressed')
    if known:
        registry[identity] = {'bug_ids': known, 'status': 'existing'}
        save()
        return dict(result, status='existing', bug_ids=known)
    # Recover a lost SaveBug response by its stable marker before considering a
    # new creation. The marker is embedded in the created bug description.
    marker_matches = backend.search('Description', marker)
    if marker_matches:
        if len(marker_matches) != 1 or len(bug_ids(marker_matches)) != 1:
            return dict(result, status='candidate-review-required', candidates=marker_matches)
        ids = bug_ids(marker_matches)
        registry[identity] = {'status': 'recovered', 'bug_ids': ids, 'link_pending': True}
        save()
        if apply and requester:
            backend.link(action['entity_name'], ids[0], requester)
            registry[identity]['link_pending'] = False
            save()
        return dict(result, status='recovered', bug_ids=ids,
                    link_pending=registry[identity]['link_pending'])
    if saved.get('status') == 'creating':
        return dict(result, status='creation-outcome-unknown',
                    note='Prior creation may have succeeded. Reconcile marker/ci_report; no retry.')
    # Search both title and body, with no open-status filter. Candidate bugs
    # need semantic review before association or creation; a title hit is not
    # automatically proof that two failures have the same cause.
    candidates = []
    terms = [action['entity_name']]
    short_name = action['entity_name'].split('::')[-1].split('[')[0].split('/')[-1]
    if short_name not in terms:
        terms.append(short_name)
    for term in terms:
        for field in ('Synopsis', 'Description'):
            matches = backend.search(field, term)
            result.setdefault('searches', []).append({'field': field, 'term': term, 'matches': matches})
            candidates += matches
    review = action.get('bug_search_review', [])
    dismissed = {str(item['bug_id']) for item in review
                 if item.get('decision') == 'unrelated' and item.get('reason', '').strip()
                 and re.fullmatch(r'[1-9][0-9]*', str(item.get('bug_id', '')))}
    result['candidate_review'] = review
    remaining = [c for c in candidates if not bug_ids(c) or not set(bug_ids(c)) <= dismissed]
    if remaining:
        details = [backend.get_bug(bid) for bid in bug_ids(remaining)]
        return dict(result, status='candidate-review-required', candidates=remaining,
                    candidate_details=details)
    if not executions:
        return dict(result, status='missing-execution-evidence')
    if not requester:
        return dict(result, status='missing-requester')
    representative = executions[0]
    for field in ('job', 'build', 'stage'):
        if not representative.get(field):
            return dict(result, status='missing-execution-evidence', missing_field=field)
    reasoning = analysis.get('reasoning', '').strip()
    if not reasoning:
        return dict(result, status='missing-analysis')
    if not analysis.get('full_error', '').strip():
        return dict(result, status='missing-full-error')
    description = (f"Tracking key: {marker}\nCase: {action['entity_name']}\n"
                   f"Platform: {action.get('platform')}\nFailure type: {analysis.get('category')}\n"
                   f"Analysis: {reasoning}\n\nFull error / callstack:\n"
                   f"{analysis.get('full_error') or representative.get('short_error_msg', '')}\n\n"
                   f"Failing executions:\n{json.dumps(executions, indent=2)}\n\n"
                   'Expected: CI test passes. Actual: recorded main-branch failure.\n'
                   'Temporary waive recommended; bug tracks investigation and removal of the waive.\n'
                   f"Evidence files: {json.dumps(analysis.get('evidence_files', []))}")
    payload = {'turtle_name': action['entity_name'], 'gpu_type': action.get('platform') or '',
               'job_name': representative['job'], 'build_id': str(representative['build']),
               'stage_name': representative['stage'], 'requester': requester,
               'target_branch': 'main', 'error_msg': description,
               'save_as_draft': False, 'pr_only': False}
    result['create_payload'] = payload  # durable dry-run/audit artifact
    if on_payload is not None:
        on_payload(payload)
    if not apply:
        return dict(result, status='would-create')
    registry[identity] = {'status': 'creating', 'tracking_key': marker}
    save()  # Write-ahead receipt: preserve across timeout/crash/restart.
    reply = backend.create(payload)
    ids = bug_ids(reply.get('bug_id'))
    if len(ids) != 1:
        raise ValueError('Create returned no valid bug ID; outcome unknown, do not retry')
    registry[identity] = {'status': 'created', 'bug_ids': ids, 'tracking_key': marker, 'link_pending': True}
    save()  # Save ID before any subsequent operation/report generation.
    if ids[0] not in bug_ids(backend.associations(action['entity_name'])):
        backend.link(action['entity_name'], ids[0], requester)
    registry[identity]['link_pending'] = False
    save()
    return dict(result, status='created', created=True, bug_ids=ids,
                bug_url=reply.get('bug_url', f'https://nvbugspro.nvidia.com/bug/{ids[0]}'))


def run(actions, analyses, executions, backend, state_file, out, apply=False, requester=''):
    state_file, out = Path(state_file), Path(out)
    state_file.parent.mkdir(parents=True, exist_ok=True)
    results = []
    with open(str(state_file)+'.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads(state_file.read_text()) if state_file.exists() else {'version': 1, 'cases': {}}
        registry = state['cases']
        save = lambda: atomic_json(state_file, state)
        by_analysis = {key(a): a for a in analyses}
        by_exec = {key(e): e.get('executions', []) for e in executions}
        for action in actions:
            try:
                analysis = by_analysis.get(key(action))
                if analysis is None:
                    raise ValueError('Missing matching analysis for case/platform')
                result = process_case(action, analysis, by_exec.get(key(action), []),
                                      backend, registry, save, apply, requester)
            except Exception as exc:
                result = {'entity_name': action.get('entity_name'), 'platform': action.get('platform'),
                          'status': 'blocked', 'error': str(exc),
                          'created': registry.get(key(action), {}).get('status') == 'created',
                          'bug_ids': registry.get(key(action), {}).get('bug_ids', [])}
            results.append(result)
            atomic_json(out, {'results': results})
    return results


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('actions-json', 'analyses-json', 'executions-json', 'out'):
        p.add_argument('--'+name, required=True, type=Path)
    p.add_argument('--state-file', type=Path, help='Compatibility option; registry is not accessed')
    mode = p.add_mutually_exclusive_group()
    mode.add_argument('--apply', action='store_true', help='Disabled: Step 8 only logs failure groups')
    mode.add_argument('--dry-run', action='store_true', help='Only look up bugs and save proposed payloads (default)')
    p.add_argument('--requester', default=os.environ.get('NVBUGS_REQUESTER', ''))
    p.add_argument('--ci-report-base', default=CI_REPORT)
    args = p.parse_args()
    if args.apply:
        p.error('--apply is disabled: Step 8 logs failure groups only')
    from waive_error_groups import log_groups
    results = log_groups(sys.modules[__name__], rows(args.actions_json),
                         rows(args.analyses_json), rows(args.executions_json), args.out)
    print(json.dumps({'out': str(args.out), 'statuses': [r['status'] for r in results]}))
    ok = {'logged', 'not-recommended-for-waive'}
    return 0 if all(r['status'] in ok for r in results) else 1


if __name__ == '__main__':
    raise SystemExit(main())
