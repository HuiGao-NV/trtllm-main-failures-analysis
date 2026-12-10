"""Native client for the repair-bot v2 API used by its own Search page."""
from __future__ import annotations

import json
import re
import time
from urllib.request import Request, urlopen

TERMINAL = {'success', 'partial_success', 'pr_exists', 'fix_failed',
            'not_reproducible', 'c2', 'infra_failure', 'cancelled', 'outside_trtllm'}


class RepairPreflightError(RuntimeError):
    """Read-only checks failed before any repair request was submitted."""


class RepairBotAPI:
    def __init__(self, base_url, timeout=120):
        self.base_url = base_url.rstrip('/')
        self.timeout = timeout
        self.bugs = {}

    def request(self, path, payload=None):
        request = Request(self.base_url + path,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={'Accept': 'application/json', 'Content-Type': 'application/json'},
            method='POST' if payload is not None else 'GET')
        # Never retry a fix POST: its response can be lost after a run is queued.
        with urlopen(request, timeout=self.timeout) as response:
            data = json.load(response)
        if not isinstance(data, dict) or data.get('error'):
            raise ValueError('Invalid repair-bot response')
        return data

    def prime(self, bug_ids):
        """Read cached lifecycle states and runs without fetching hundreds of full bugs."""
        ids = [str(bug_id) for bug_id in bug_ids if re.fullmatch(r'[1-9][0-9]*', str(bug_id))]
        runs = self.request('/api/runs').get('runs')
        states = self.request('/api/bug-states', {'bug_ids': ids}).get('states')
        if not isinstance(runs, list) or not isinstance(states, dict):
            raise ValueError('Invalid repair-bot inventory response')
        by_bug = {str(run['bug_id']): run for run in runs}
        for bug_id in ids:
            state = states.get(bug_id) or {}
            checked = state.get('checked_at')
            fresh = isinstance(checked, (int, float)) and 0 <= time.time() - checked <= 1800
            known = state.get('state', 'unknown') if fresh and not state.get('error') else 'unknown'
            run = by_bug.get(bug_id)
            self.bugs[bug_id] = {'id': bug_id, 'state': known, 'status': state.get('action', 'unknown'),
                'title': (run or {}).get('title', ''), 'run': run,
                '_source': 'repair-bot/api/bug-states', 'checked_at': checked}

    def lookup(self, bug_id, *, refresh=False):
        bug_id = str(bug_id)
        if not re.fullmatch(r'[1-9][0-9]*', bug_id):
            raise ValueError('Invalid NVBug ID')
        if refresh or bug_id not in self.bugs:
            rows = self.request('/api/search', {'bug_ids': bug_id}).get('bugs')
            if not isinstance(rows, list):
                raise ValueError('Invalid repair-bot search response')
            matches = [row for row in rows if str(row.get('id')) == bug_id]
            if len(matches) != 1:
                raise ValueError('Repair-bot did not return this bug')
            self.bugs[bug_id] = matches[0]
        return self.bugs[bug_id]

    @staticmethod
    def active(run):
        return bool(run) and run.get('status') not in TERMINAL

    def trigger(self, request):
        bug_id = request['bug_id']
        try:
            bug = self.lookup(bug_id, refresh=True)
        except Exception as error:
            raise RepairPreflightError('Bug-state read failed before dispatch') from error
        if bug.get('state') != 'open':
            raise RepairPreflightError('NVBug is not open; refusing to queue')
        run = bug.get('run')
        if (run or {}).get('status') == 'outside_trtllm':
            raise RepairPreflightError('Repair requires an external owner; refusing to requeue')
        if self.active(run) or any(pr.get('state') == 'open' for pr in (run or {}).get('prs', [])):
            return {'accepted': True, 'idempotency_key': request['idempotency_key'],
                    'run_id': run['id'], 'existing_run': True}
        # Match the dashboard payload. False does not prevent the remote service
        # from subsequently enrolling its own PR in automatic monitoring.
        result = self.request('/api/fix', {'bug_ids': [bug_id],
            'titles': {bug_id: bug.get('title', '')},
            'severities': {bug_id: bug.get('severity', '')},
            'fixer': {'backend': 'codex', 'model': 'openai/openai/gpt-6.1-sol'},
            'reviewer': {'backend': 'codex', 'model': 'openai/openai/gpt-6-astra'},
            'monitor': False})
        rows = result.get('results')
        if not isinstance(rows, list):
            raise ValueError('Unconfirmed repair queue response')
        matches = [row for row in rows if str(row.get('bug_id')) == str(bug_id)]
        if len(matches) != 1:
            raise ValueError('Unconfirmed repair queue result')
        row = matches[0]
        if row.get('queued') is not True:
            # A racing caller may have queued it. Accept only a verified active run.
            run = self.lookup(bug_id, refresh=True).get('run')
            if not self.active(run):
                raise ValueError('Repair was not queued and no active run was found')
        return {'accepted': True, 'idempotency_key': request['idempotency_key'],
                'run_id': row.get('run_id') or (run or {}).get('id'),
                'queue_result': row}
