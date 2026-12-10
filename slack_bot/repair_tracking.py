"""Deduplicated repair requests and fix-PR reconciliation for main-break bugs."""
from __future__ import annotations

import base64
import fcntl
import importlib
import json
import logging
import os
import re
import signal
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

from .agent import child_env
from .case_history import BUG_BUCKETS
from .repair_bot_api import RepairBotAPI, RepairPreflightError

log = logging.getLogger('slack_bot.repair_tracking')
REPO = 'NVIDIA/TensorRT-LLM'
PR_PATTERN = r'https://github\.com/NVIDIA/TensorRT-LLM/pull/([1-9][0-9]*)'


def now():
    return datetime.now(timezone.utc).isoformat()


class RepairBackend:
    """Read tracking APIs; dispatch through the configured native API or adapter."""
    def __init__(self, settings):
        self.settings = settings
        scripts = settings.skills_dir / 'trtllm-main-failures-analysis/scripts'
        if str(scripts) not in sys.path:
            sys.path.insert(0, str(scripts))
        module = importlib.import_module('fetch_case_tracking')
        self.api = module.ReadOnlyBackend()
        self.bug_activity = module.bug_activity
        self.status_value = module.status_value
        self.bug_ids = module.bug_ids
        self.repair_api = RepairBotAPI(settings.repair_api_url, settings.repair_timeout_seconds) if settings.repair_api_url else None

    def discover(self, entries):
        candidates = {}
        errors = []
        def add(bug_id, case=None):
            bug_id = str(bug_id)
            if not re.fullmatch(r'[1-9][0-9]*', bug_id):
                return
            item = candidates.setdefault(bug_id, {'bug_id': bug_id, 'cases': []})
            if case:
                identity = {'entity_name': case['entity_name'], 'platform': case.get('platform')}
                if identity not in item['cases']:
                    item['cases'].append(identity)
        for entry in entries.values():
            for bucket in BUG_BUCKETS:
                for bug in entry.get('current', {}).get(bucket, []):
                    add(bug['bug_id'], entry)
        # Refresh the widest supported dashboard window through its existing script.
        directory = self.settings.analysis_output_dir / 'repair-discovery'
        directory.mkdir(parents=True, exist_ok=True)
        output = directory / 'detections.json'
        try:
            run = subprocess.run([sys.executable, str(self.settings.skills_dir /
                'trtllm-main-failures-analysis/scripts/fetch_failures.py'), '--days', '30',
                '--include-stages', '--out', str(output)], cwd=self.settings.repo_root,
                env=child_env(self.settings), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=self.settings.fetch_timeout_seconds)
            if run.returncode:
                raise RuntimeError('dashboard fetch failed')
            for case in json.loads(output.read_text())['main_broken_groups']:
                for bug_id in self.bug_ids(case.get('waive_bugs', [])):
                    add(bug_id, case)
        except Exception as error:
            errors.append('dashboard discovery: ' + type(error).__name__)
        try:
            response = self.api.github(f'/repos/{REPO}/contents/tests/integration/test_lists/waives.txt?ref=main')
            text = base64.b64decode(response['content']).decode()
            for line in text.splitlines():
                # Only explicit bug links on effective rules count as associations.
                if not line.strip() or line.lstrip().startswith('#'):
                    continue
                for bug_id in self.bug_ids(line):
                    add(bug_id, {'entity_name': line.split()[0], 'platform': None})
        except Exception as error:
            errors.append('main waives discovery: ' + type(error).__name__)
        if self.repair_api:
            try:
                self.repair_api.prime(candidates)
            except Exception as error:
                errors.append('repair-bot state discovery: ' + type(error).__name__)
        return list(candidates.values()), {'errors': errors,
            'scope': 'known history + dashboard Main Breaks (30 days) + main waives.txt',
            'exhaustive_all_time': False}

    def bug(self, bug_id):
        if getattr(self, 'repair_api', None):
            bug = self.repair_api.lookup(bug_id)
            run = bug.get('run') or {}
            return {'bug_id': bug_id, 'synopsis': bug.get('title', ''),
                    'nvbug_status': bug.get('status', 'unknown'), 'nvbug_source': bug.get('_source', 'repair-bot/api/search'),
                    'is_open': True if bug.get('state') == 'open' else False if bug.get('state') in {'closed', 'v2c'} else None,
                    'repair_run_id': run.get('id'), 'repair_run_status': run.get('status'),
                    'repair_run_end_reason': run.get('end_reason'),
                    'repair_run_active': self.repair_api.active(run)}
        bug = self.api.get_bug(bug_id)
        status = self.status_value(bug.get('BugAction') or bug.get('status'))
        return {'bug_id': bug_id, 'synopsis': bug.get('Synopsis', ''), 'nvbug_status': status,
                'is_open': self.bug_activity(status)}

    def pr(self, url, bug_id):
        match = re.fullmatch(PR_PATTERN, url)
        if not match:
            raise ValueError('Fix PR must belong to NVIDIA/TensorRT-LLM')
        number = match[1]
        pr = self.api.github(f'/repos/{REPO}/pulls/{number}')
        if pr.get('base', {}).get('ref') != 'main':
            raise ValueError('Fix PR must target main')
        text = pr.get('title', '') + '\n' + (pr.get('body') or '')
        service_run = (self.repair_api.lookup(bug_id).get('run') or {}) if getattr(self, 'repair_api', None) else {}
        known_urls = {p['url'] for p in service_run.get('prs', []) if p.get('url')}
        if service_run.get('pr_url'):
            known_urls.add(service_run['pr_url'])
        if url not in known_urls and not re.search(r'(?<![0-9])' + re.escape(bug_id) + r'(?![0-9])', text):
            raise ValueError('PR does not explicitly reference this NVBug')
        files = []
        for page in range(1, 101):
            batch = self.api.github(f'/repos/{REPO}/pulls/{number}/files?per_page=100&page={page}')
            if not isinstance(batch, list):
                raise ValueError('Invalid PR file listing')
            files.extend(item['filename'] for item in batch)
            if len(batch) < 100:
                break
        else:
            raise ValueError('Incomplete PR file listing')
        # A merged waiver must never be mistaken for a merged repair.
        fix = any(not name.endswith(('waives.txt', '.md')) for name in files)
        return {'url': url, 'state': pr['state'], 'merged': bool(pr.get('merged') or pr.get('merged_at')),
                'merged_at': pr.get('merged_at'), 'is_fix': fix}

    def prs(self, bug_id):
        found = []
        if getattr(self, 'repair_api', None):
            run = self.repair_api.lookup(bug_id).get('run') or {}
            urls = {p['url'] for p in run.get('prs', []) if p.get('url')}
            if run.get('pr_url'):
                urls.add(run['pr_url'])
            found.extend(self.pr(url, bug_id) for url in sorted(urls))
        if getattr(self, 'repair_api', None):
            if self.repair_api.lookup(bug_id).get('state') != 'open':
                return found
            if not hasattr(self, '_open_prs'):
                opened = []
                for page in range(1, 101):
                    batch = self.api.github(f'/repos/{REPO}/pulls?state=open&base=main&per_page=100&page={page}')
                    if not isinstance(batch, list):
                        raise ValueError('Invalid open PR inventory')
                    opened.extend(batch)
                    if len(batch) < 100:
                        self._open_prs = opened
                        break
                else:
                    raise ValueError('Incomplete open PR inventory; dispatch suppressed')
            known = {pr['url'] for pr in found}
            for pr in self._open_prs:
                text = pr.get('title', '') + '\n' + (pr.get('body') or '')
                if re.search(r'(?<![0-9])' + re.escape(bug_id) + r'(?![0-9])', text):
                    url = pr['html_url']
                    if url not in known:
                        found.append(self.pr(url, bug_id))
                        known.add(url)
            return found
        query = f'repo:{REPO} is:pr base:main "{bug_id}" in:title,body'
        for page in range(1, 11):
            data = self.api.github('/search/issues?' + urlencode({'q': query, 'per_page': 100, 'page': page}))
            if data.get('incomplete_results') or data.get('total_count', 1001) > 1000:
                raise ValueError('Incomplete fix PR search; dispatch suppressed')
            items = data.get('items')
            if not isinstance(items, list):
                raise ValueError('Invalid fix PR search')
            for item in items:
                text = item.get('title', '') + '\n' + (item.get('body') or '')
                if re.search(r'(?<![0-9])' + re.escape(bug_id) + r'(?![0-9])', text):
                    found.append(self.pr(item['html_url'], bug_id))
            if page * 100 >= data['total_count']:
                return found
        raise ValueError('Incomplete fix PR search; dispatch suppressed')

    def trigger(self, request):
        if getattr(self, 'repair_api', None):
            # Recheck open PRs at dispatch time, after the pass-wide inventory.
            # GitHub search errors/incomplete responses are ambiguous, never absence.
            bug_id = request['bug_id']
            try:
                data = self.api.github('/search/issues?' + urlencode({'q':
                    f'repo:{REPO} is:pr is:open base:main "{bug_id}" in:title,body', 'per_page': 100}))
                if data.get('incomplete_results') or not isinstance(data.get('items'), list) or data.get('total_count', 101) > 100:
                    raise ValueError('Incomplete dispatch-time PR search')
            except Exception as error:
                raise RepairPreflightError('PR check failed before dispatch') from error
            for item in data['items']:
                text = item.get('title', '') + '\n' + (item.get('body') or '')
                if re.search(r'(?<![0-9])' + re.escape(bug_id) + r'(?![0-9])', text):
                    return {'accepted': True, 'existing_pr': True, 'pr_url': item['html_url'],
                            'idempotency_key': request['idempotency_key']}
            return self.repair_api.trigger(request)
        command = self.settings.repair_command
        if not command:
            raise ValueError('SLACK_BOT_REPAIR_COMMAND_JSON is not configured')
        # No shell interpolation. Adapter must deduplicate the supplied idempotency key.
        proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, cwd=self.settings.repo_root,
                                env=child_env(self.settings), start_new_session=True)
        try:
            stdout, _ = proc.communicate(json.dumps(request), timeout=self.settings.repair_timeout_seconds)
        except BaseException:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.communicate()
            except ProcessLookupError:
                pass
            raise
        if proc.returncode:
            raise RuntimeError('Repair adapter failed; outcome unknown')
        receipt = json.loads(stdout)
        if receipt.get('accepted') is not True or receipt.get('idempotency_key') != request['idempotency_key']:
            raise ValueError('Unconfirmed repair receipt; outcome unknown')
        return receipt


class RepairTracker:
    def __init__(self, settings, history, write_json, backend=None):
        self.settings, self.history, self.write_json = settings, history, write_json
        self.backend = backend
        self.stop_event = threading.Event()
        self._thread = None

    @property
    def path(self):
        return self.settings.analysis_output_dir / 'nvbug_repair_status.json'

    @property
    def completed_path(self):
        return self.settings.analysis_output_dir / 'nvbug_repair_completed.json'

    def start(self):
        if not self.settings.repair_enabled or (self._thread and self._thread.is_alive()):
            return
        if self.settings.repair_interval <= 0:
            raise ValueError('Repair interval must be positive')
        self.stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name='nvbug-repair-tracker', daemon=True)
        self._thread.start()
        log.info('Started NVBug repair tracker: interval=%ss native_api=%s dispatch=%s new_only=%s',
                 self.settings.repair_interval, bool(self.settings.repair_api_url),
                 self.settings.repair_dispatch_enabled, self.settings.repair_dispatch_new_only)

    def stop(self):
        self.stop_event.set()

    def join(self, timeout=8):
        if self._thread:
            self._thread.join(timeout)

    def _loop(self):
        while not self.stop_event.is_set():
            try:
                self.run_once(dispatch=self.settings.repair_dispatch_enabled)
            except Exception:
                log.exception('NVBug repair reconciliation failed')
            self.stop_event.wait(self.settings.repair_interval)

    @staticmethod
    def _read(path, key):
        if not path.exists():
            return {'version': 1, key: {}}
        data = json.loads(path.read_text())
        if data.get('version') != 1 or not isinstance(data.get(key), dict):
            raise ValueError('Invalid repair registry; refusing to overwrite')
        return data

    def log_requests(self, state, discovery=None, *, dispatch=False):
        """Save proposals and skip reasons; this method never invokes a repair."""
        records = []
        for bug_id, entry in state['bugs'].items():
            open_prs = [pr['url'] for pr in entry.get('prs', []) if pr.get('state') == 'open']
            reserved = entry.get('dispatch_status') in {'dispatching', 'accepted', 'unknown'}
            # Main-break associations are candidates without a fresh lifecycle
            # lookup. Only an explicit inactive state rules one out.
            candidate = entry.get('is_open') is not False
            outside = entry.get('repair_run_status') == 'outside_trtllm'
            in_scope = not self.settings.repair_dispatch_new_only or entry.get('auto_dispatch_eligible', False)
            propose = candidate and not (entry.get('repair_run_active') or open_prs or reserved or outside)
            eligible = in_scope and entry.get('is_open') is True and not (entry.get('error') or entry.get('repair_run_active') or open_prs or reserved or outside)
            records.append({'bug_id': bug_id, 'bug_url': f'https://nvbugs/{bug_id}',
                'synopsis': entry.get('synopsis'), 'nvbug_status': entry.get('nvbug_status'), 'is_open': entry.get('is_open'),
                'fixing_status': entry.get('status'), 'fix_pr_url': entry.get('fix_pr_url'),
                'open_prs': open_prs, 'repair_run_id': entry.get('repair_run_id'),
                'cases': entry.get('cases', []), 'checked_at': entry.get('checked_at'),
                'is_candidate': candidate, 'propose_repair': propose,
                'auto_dispatch_eligible': in_scope,
                'repair_run_status': entry.get('repair_run_status'),
                'repair_run_end_reason': entry.get('repair_run_end_reason'),
                'would_trigger': eligible, 'action': 'propose-repair' if propose else 'skip-inactive-or-existing',
                'reason': 'Main-break bug candidate; logging only; no repair requested' if propose else entry.get('blocked_reason') or
                    ('existing open PR' if open_prs else 'existing repair run or lookup uncertainty')})
        payload = {'generated_at': now(), 'mode': 'dispatch' if dispatch else 'logging-only',
                   'dispatch_enabled': dispatch, 'candidate_count': len(records),
                   'dispatch_new_only': self.settings.repair_dispatch_new_only,
                   'open_bug_count': sum(row['is_open'] is True for row in records),
                   'unknown_bug_count': sum(row['is_open'] is None for row in records),
                   'proposed_repair_count': sum(row['propose_repair'] for row in records),
                   'dispatch_eligible_count': sum(row['would_trigger'] for row in records),
                   'discovery': discovery or {}, 'records': records}
        self.write_json(self.settings.analysis_output_dir / 'nvbug_repair_requests_log.json', payload)
        return payload

    def run_once(self, *, dispatch=False):
        dispatch = bool(dispatch and self.settings.repair_dispatch_enabled)
        root = self.settings.analysis_output_dir
        root.mkdir(parents=True, exist_ok=True)
        with open(str(self.path) + '.lock', 'a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {'status': 'already_running'}
            backend = self.backend or RepairBackend(self.settings)
            state = self._read(self.path, 'bugs')
            completed = self._read(self.completed_path, 'bugs')
            # Finish interrupted cleanup before any new discovery or dispatch.
            for bug_id in completed['bugs']:
                self.history.remove_for_bug(bug_id)
                fix_pr_url = completed['bugs'][bug_id].get('fix_pr_url')
                if fix_pr_url:
                    self.history.remove_pr_reference(fix_pr_url)
                state['bugs'].pop(bug_id, None)
            candidates, discovery = backend.discover(self.history.entries())
            # Existing registry entries are the durable baseline when new-only
            # dispatch is enabled. Restarting never promotes this backlog.
            if self.settings.repair_dispatch_new_only:
                for entry in state['bugs'].values():
                    entry.setdefault('auto_dispatch_eligible', False)
            # Normalize saved records written before fixed meant merged.
            for entry in state['bugs'].values():
                if entry.get('status') not in {'fixed', 'pr-open', 'unknown'}:
                    continue
                fixing = any(pr.get('state') == 'open' and pr.get('is_fix')
                             for pr in entry.get('prs', []))
                if fixing:
                    entry['status'] = 'in-fix'
                elif entry.get('repair_run_active') or entry.get('dispatch_status') in {'dispatching', 'accepted', 'unknown'}:
                    entry['status'] = 'to-fix'
                elif entry.get('status') in {'fixed', 'pr-open', 'unknown'}:
                    entry['status'] = 'open'
            for candidate in candidates:
                bug_id = candidate['bug_id']
                if bug_id in completed['bugs']:
                    continue
                entry = state['bugs'].setdefault(bug_id, {'bug_id': bug_id, 'status': 'open', 'nvbug_status': 'unknown', 'is_open': None, 'created_at': now(), 'auto_dispatch_eligible': True})
                entry.setdefault('nvbug_status', 'unknown')
                entry.setdefault('is_open', None)
                entry['cases'] = candidate.get('cases', [])
            self.write_json(self.path, state)
            for bug_id, entry in list(state['bugs'].items()):
                if self.stop_event.is_set():
                    break
                try:
                    info = backend.bug(bug_id)
                    if info.get('is_open') is None:
                        # An unavailable observation does not erase the last
                        # lifecycle state or change the local repair status.
                        lifecycle_fields = {'is_open', 'nvbug_status', 'synopsis'}
                        entry.update({key: value for key, value in info.items()
                                      if key not in lifecycle_fields}, checked_at=now(),
                                     nvbug_lookup_status='unavailable')
                    else:
                        entry.update(info, checked_at=now(), nvbug_lookup_status='complete')
                        if info['is_open'] is False:
                            entry['status'] = 'inactive'
                        elif entry.get('status') == 'inactive':
                            entry['status'] = 'open'
                    if info.get("repair_run_active"):
                        entry.update(status="to-fix", dispatch_status="accepted")
                    prs = backend.prs(bug_id)
                    known = entry.get('fix_pr_url')
                    if known and known not in {p['url'] for p in prs}:
                        prs.append(backend.pr(known, bug_id))
                    entry['prs'] = prs
                    entry.pop('error', None)
                    entry.pop('blocked_reason', None)
                    merged = next((p for p in prs if p['merged'] and p['is_fix']), None)
                    if merged:
                        # Durable completion receipt prevents redispatch while bug closure lags.
                        completed['bugs'][bug_id] = {'status': 'fixed', 'fix_pr_url': merged['url'],
                                                    'merged_at': merged.get('merged_at'), 'recorded_at': now()}
                        self.write_json(self.completed_path, completed)
                        self.history.remove_for_bug(bug_id)
                        self.history.remove_pr_reference(merged['url'])
                        del state['bugs'][bug_id]
                    else:
                        if known and any(p['url'] == known and p['state'] == 'closed' and not p['merged'] for p in prs):
                            entry.update(status='open', previous_fix_pr_url=known)
                            entry.pop('fix_pr_url', None)
                        opened = [p for p in prs if p['state'] == 'open']
                        fixing = next((p for p in opened if p['is_fix']), None)
                        if fixing:
                            entry.update(status='in-fix', fix_pr_url=fixing['url'])
                            entry.pop('error', None)
                        elif opened:
                            entry.update(status='open', blocked_reason='existing open PR references this bug')
                        elif info.get('is_open') is not True:
                            entry['blocked_reason'] = 'NVBug is not verified open'
                        elif info.get('repair_run_active'):
                            entry.update(status='to-fix', blocked_reason='repair-bot already has an active run')
                        elif info.get('repair_run_status') == 'outside_trtllm':
                            entry.update(status='open', blocked_reason='repair-bot completed: outside TensorRT-LLM; external owner action needed')
                        elif entry.get('dispatch_status') in {'dispatching', 'accepted', 'unknown'}:
                            entry['status'] = 'to-fix'
                            entry['blocked_reason'] = 'repair already requested; awaiting PR or manual reconciliation'
                        elif not dispatch:
                            entry['blocked_reason'] = 'dispatch disabled for this run'
                        elif self.settings.repair_dispatch_new_only and not entry.get('auto_dispatch_eligible', False):
                            entry['blocked_reason'] = 'existing backlog; automatic dispatch is limited to newly detected bugs'
                        elif not (self.settings.repair_command or self.settings.repair_api_url):
                            entry['blocked_reason'] = 'repair-bot adapter is not configured'
                        else:
                            key = f'trtllm-main-nvbug-{bug_id}'
                            entry.update(status='to-fix', dispatch_status='dispatching', idempotency_key=key)
                            self.write_json(self.path, state)  # Reserve before external side effects.
                            try:
                                receipt = backend.trigger({'bug_id': bug_id, 'bug_url': f'https://nvbugs/{bug_id}',
                                    'repository': REPO, 'base_branch': 'main', 'cases': entry.get('cases', []),
                                    'idempotency_key': key})
                                entry.update(status='to-fix', dispatch_status='accepted', requested_at=now(),
                                             repair_run_id=receipt.get('run_id'), repair_receipt=receipt)
                                log.info('Repair request accepted: nvbug=%s run_id=%s', bug_id, receipt.get('run_id'))
                                if receipt.get('pr_url'):
                                    pr = backend.pr(receipt['pr_url'], bug_id)
                                    if pr['is_fix'] and pr['state'] == 'open':
                                        entry.update(status='in-fix', fix_pr_url=pr['url'])
                            except RepairPreflightError as error:
                                entry.update(dispatch_status='not_started', error=type(error).__name__,
                                             blocked_reason='preflight failed; no repair request was submitted')
                            except Exception as error:
                                entry.update(dispatch_status='unknown', error=type(error).__name__)
                    self.write_json(self.path, state)
                except Exception as error:
                    entry.update(error=type(error).__name__, checked_at=now(),
                                 blocked_reason='lookup failed; repair dispatch suppressed')
                    self.write_json(self.path, state)
            summary = {'checked_at': now(), 'discovery': discovery, 'tracked_bugs': len(state['bugs']),
                       'completed_bugs': len(completed['bugs']), 'dispatch_requested': dispatch,
                       'dispatch_new_only': self.settings.repair_dispatch_new_only,
                       'nvbugs_token_configured': bool(os.environ.get('NVBUGS_API_TOKEN') or os.environ.get('NVBUGS_TOKEN')),
                       'repair_adapter_configured': bool(self.settings.repair_command or self.settings.repair_api_url),
                       'repair_api_url': self.settings.repair_api_url}
            request_log = self.log_requests(state, discovery, dispatch=dispatch)
            summary['proposed_repairs'] = request_log['proposed_repair_count']
            self.write_json(root / 'nvbug_repair_refresh_status.json', summary)
            return summary


def main():
    import argparse
    from .config import load_settings
    from .case_history import CaseHistory
    from .monitor import atomic_json
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dispatch', action='store_true')
    args = parser.parse_args()
    settings = load_settings()
    history = CaseHistory(settings.case_tracking_history_path, atomic_json)
    print(json.dumps(RepairTracker(settings, history, atomic_json).run_once(dispatch=args.dispatch)))


if __name__ == '__main__':
    main()
