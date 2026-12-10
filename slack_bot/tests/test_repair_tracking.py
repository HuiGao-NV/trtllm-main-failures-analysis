import copy
import fcntl
import json
import threading

import pytest

from slack_bot.case_history import CaseHistory, unknown_tracking
from slack_bot.config import Settings
from slack_bot.monitor import atomic_json
from slack_bot.repair_tracking import RepairTracker, RepairBackend

PR = 'https://github.com/NVIDIA/TensorRT-LLM/pull/123'


class Backend:
    def __init__(self):
        self.candidates = [{'bug_id': '77', 'cases': [{'entity_name': 'a', 'platform': 'CPU'}]}]
        self.open = True
        self.pull_requests = []
        self.calls = []
        self.search_error = None
        self.trigger_error = None

    def discover(self, entries):
        return self.candidates, {'scope': 'test'}

    def bug(self, bug_id):
        return {'is_open': self.open, 'nvbug_status': 'open'}

    def prs(self, bug_id):
        if self.search_error:
            raise self.search_error
        return copy.deepcopy(self.pull_requests)

    def pr(self, url, bug_id):
        return next(p for p in self.pull_requests if p['url'] == url)

    def trigger(self, request):
        self.calls.append(request)
        if self.trigger_error:
            raise self.trigger_error
        return {'accepted': True, 'idempotency_key': request['idempotency_key']}


def fixture(tmp_path):
    settings = Settings('', '', repo_root=tmp_path, output_dir=tmp_path, repair_command=['adapter'], repair_dispatch_enabled=True)
    history = CaseHistory(settings.case_tracking_history_path, atomic_json)
    for name, bug_id in [('a', '77'), ('b', '77'), ('c', '88')]:
        case = {'entity_name': name, 'platform': 'CPU'}
        snapshot = unknown_tracking(case, '')
        snapshot['active_nvbugs'] = [{'bug_id': bug_id, 'status': 'open'}]
        history.record(case, 'discovered', name, snapshot=snapshot)
    backend = Backend()
    return RepairTracker(settings, history, atomic_json, backend), history, backend


def state(worker):
    return json.loads(worker.path.read_text())['bugs']


def test_one_dispatch_per_bug_with_multiple_cases_and_repeated_rounds(tmp_path):
    worker, _, backend = fixture(tmp_path)
    backend.candidates.append(copy.deepcopy(backend.candidates[0]))
    worker.run_once(dispatch=True)
    worker.run_once(dispatch=True)
    assert len(backend.calls) == 1
    assert state(worker)['77']['status'] == 'to-fix'
    assert state(worker)['77']['dispatch_status'] == 'accepted'


def test_new_only_dispatch_preserves_backlog_and_deduplicates_after_restart(tmp_path):
    worker, history, backend = fixture(tmp_path)
    worker.settings.repair_dispatch_new_only = True
    worker.write_json(worker.path, {'version': 1, 'bugs': {'77': {'bug_id': '77', 'status': 'open'}}})
    worker.run_once(dispatch=True)
    assert not backend.calls
    assert state(worker)['77']['auto_dispatch_eligible'] is False
    backend.candidates.append({'bug_id': '88', 'cases': [{'entity_name': 'c', 'platform': 'CPU'}]})
    worker.run_once(dispatch=True)
    assert [call['bug_id'] for call in backend.calls] == ['88']
    restarted = RepairTracker(worker.settings, history, atomic_json, backend)
    restarted.run_once(dispatch=True)
    assert [call['bug_id'] for call in backend.calls] == ['88']
    saved = state(restarted)
    assert saved['88']['status'] == 'to-fix'
    report = json.loads((tmp_path / 'nvbug_repair_requests_log.json').read_text())
    assert report['dispatch_new_only'] is True
    old = next(row for row in report['records'] if row['bug_id'] == '77')
    assert not old['would_trigger'] and not old['auto_dispatch_eligible']


def test_new_only_unknown_bug_can_dispatch_after_lookup_recovers(tmp_path):
    worker, _, backend = fixture(tmp_path)
    worker.settings.repair_dispatch_new_only = True
    backend.open = None
    worker.run_once(dispatch=True)
    assert not backend.calls and state(worker)['77']['auto_dispatch_eligible'] is True
    backend.open = True
    worker.run_once(dispatch=True)
    assert len(backend.calls) == 1


def test_outside_trtllm_run_is_not_active_or_redispatched(tmp_path):
    worker, _, backend = fixture(tmp_path)
    backend.bug = lambda bug_id: {'is_open': True, 'nvbug_status': 'open',
        'repair_run_active': False, 'repair_run_status': 'outside_trtllm'}
    worker.run_once(dispatch=True)
    worker.run_once(dispatch=True)
    assert not backend.calls
    assert state(worker)['77']['status'] == 'open'
    assert 'external owner' in state(worker)['77']['blocked_reason']
    report = json.loads((tmp_path / 'nvbug_repair_requests_log.json').read_text())
    assert not report['records'][0]['would_trigger']
    assert not report['records'][0]['propose_repair']


def test_existing_open_pr_is_adopted_without_triggering(tmp_path):
    worker, _, backend = fixture(tmp_path)
    backend.pull_requests = [{'url': PR, 'state': 'open', 'merged': False, 'is_fix': True}]
    worker.run_once(dispatch=True)
    assert not backend.calls
    assert state(worker)['77']['fix_pr_url'] == PR
    assert state(worker)['77']['status'] == 'in-fix'


@pytest.mark.parametrize('run_status', ['success', 'pr_exists', 'running'])
def test_open_fix_pr_stays_in_fix_until_merge_and_migrates_old_fixed_status(tmp_path, run_status):
    worker, _, backend = fixture(tmp_path)
    backend.pull_requests = [{'url': PR, 'state': 'open', 'merged': False, 'is_fix': True}]
    worker.write_json(worker.path, {'version': 1, 'bugs': {'77': {
        'status': 'fixed', 'fix_pr_url': PR, 'prs': backend.pull_requests}}})
    backend.bug = lambda _: {'is_open': True, 'nvbug_status': 'open',
                            'repair_run_status': run_status,
                            'repair_run_active': run_status == 'running'}
    worker.run_once(dispatch=True)
    assert state(worker)['77']['status'] == 'in-fix'
    assert not worker.completed_path.exists()
    assert not backend.calls
    backend.pull_requests[0].update(state='closed', merged=True)
    worker.run_once()
    assert state(worker) == {}
    receipt = json.loads(worker.completed_path.read_text())['bugs']['77']
    assert receipt['status'] == 'fixed'


def test_open_waive_pr_blocks_dispatch_but_merged_waive_does_not_clean_cases(tmp_path):
    worker, history, backend = fixture(tmp_path)
    backend.pull_requests = [{'url': PR, 'state': 'open', 'merged': False, 'is_fix': False}]
    worker.run_once(dispatch=True)
    assert not backend.calls
    assert state(worker)['77']['status'] == 'open'
    backend.pull_requests[0].update(state='closed', merged=True)
    worker.run_once()
    assert len(history.entries()) == 3 and '77' in state(worker)


def test_merged_fix_removes_bug_and_all_its_cases_and_prevents_redispatch(tmp_path):
    worker, history, backend = fixture(tmp_path)
    backend.pull_requests = [{'url': PR, 'state': 'closed', 'merged': True, 'is_fix': True}]
    worker.run_once(dispatch=True)
    assert state(worker) == {}
    assert [e['entity_name'] for e in history.entries().values()] == ['c']
    receipt = json.loads(worker.completed_path.read_text())['bugs']['77']
    assert receipt['status'] == 'fixed' and receipt['fix_pr_url'] == PR
    worker.run_once(dispatch=True)
    assert not backend.calls and state(worker) == {}


def test_crash_after_completion_receipt_retries_cleanup_without_dispatch(tmp_path, monkeypatch):
    worker, history, backend = fixture(tmp_path)
    backend.pull_requests = [{'url': PR, 'state': 'closed', 'merged': True, 'is_fix': True}]
    original = history.remove_for_bug
    monkeypatch.setattr(history, 'remove_for_bug', lambda _: (_ for _ in ()).throw(OSError('disk')))
    worker.run_once(dispatch=True)
    assert worker.completed_path.exists()
    monkeypatch.setattr(history, 'remove_for_bug', original)
    worker.run_once(dispatch=True)
    assert state(worker) == {} and len(history.entries()) == 1 and not backend.calls


def test_merged_fix_pr_reference_is_pruned_and_retried_from_receipt(tmp_path, monkeypatch):
    worker, history, backend = fixture(tmp_path)
    for name, bugs in [('pr_only', []), ('other_bug', [{'bug_id': '99', 'status': 'open'}])]:
        case = {'entity_name': name, 'platform': 'CPU'}
        snapshot = unknown_tracking(case, '')
        snapshot['active_nvbugs'] = bugs
        snapshot['waive_status']['unknown_prs'] = [{'url': PR}]
        history.record(case, 'discovered', name, snapshot=snapshot)
    backend.pull_requests = [{'url': PR, 'state': 'closed', 'merged': True, 'is_fix': True}]
    original = history.remove_pr_reference
    monkeypatch.setattr(history, 'remove_pr_reference', lambda _: (_ for _ in ()).throw(OSError('disk')))
    worker.run_once()
    assert worker.completed_path.exists()
    monkeypatch.setattr(history, 'remove_pr_reference', original)
    worker.run_once()
    entries = {entry['entity_name']: entry for entry in history.entries().values()}
    assert set(entries) == {'c', 'other_bug'}
    assert entries['other_bug']['current']['active_nvbugs'][0]['bug_id'] == '99'
    assert entries['other_bug']['current']['waive_status']['unknown_prs'] == []
    assert not backend.calls


@pytest.mark.parametrize('is_open', [False, None])
def test_not_verified_open_bug_is_not_dispatched(tmp_path, is_open):
    worker, _, backend = fixture(tmp_path)
    backend.open = is_open
    worker.run_once(dispatch=True)
    assert not backend.calls


def test_failed_search_or_uncertain_dispatch_never_retries(tmp_path):
    worker, _, backend = fixture(tmp_path)
    backend.search_error = RuntimeError('search truncated')
    worker.run_once(dispatch=True)
    assert not backend.calls
    backend.search_error = None
    backend.trigger_error = TimeoutError()
    worker.run_once(dispatch=True)
    worker.run_once(dispatch=True)
    assert len(backend.calls) == 1
    assert state(worker)['77']['dispatch_status'] == 'unknown'


def test_another_process_reservation_and_dry_run_prevent_dispatch(tmp_path):
    worker, _, backend = fixture(tmp_path)
    with open(str(worker.path) + '.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert worker.run_once(dispatch=True)['status'] == 'already_running'
    worker.run_once()
    assert not backend.calls


def test_missing_adapter_keeps_bug_open(tmp_path):
    worker, _, backend = fixture(tmp_path)
    worker.settings.repair_command = []
    worker.run_once(dispatch=True)
    assert not backend.calls
    assert 'not configured' in state(worker)['77']['blocked_reason']


def test_restart_after_reservation_does_not_trigger_again(tmp_path):
    worker, _, backend = fixture(tmp_path)
    atomic_json(worker.path, {'version': 1, 'bugs': {'77': {'bug_id': '77',
        'status': 'open', 'dispatch_status': 'dispatching'}}})
    worker.run_once(dispatch=True)
    assert not backend.calls


def test_timer_runs_dispatch_and_stops(tmp_path, monkeypatch):
    worker, _, _ = fixture(tmp_path)
    called = threading.Event()
    def run_once(**kwargs):
        assert kwargs['dispatch'] is True
        called.set()
    monkeypatch.setattr(worker, 'run_once', run_once)
    worker.start()
    assert called.wait(2)
    worker.stop()
    worker.join()


def test_backend_checks_files_to_distinguish_waive_from_fix(tmp_path):
    backend = object.__new__(RepairBackend)
    class API:
        def github(self, path):
            if '/files?' in path:
                return [{'filename': 'tests/waives.txt'}]
            return {'base': {'ref': 'main'}, 'title': 'Waive nvbug 77', 'body': '', 'state': 'closed', 'merged': True}
    backend.api = API()
    assert backend.pr(PR, '77')['is_fix'] is False
    with pytest.raises(ValueError, match='explicitly reference'):
        backend.pr(PR, '7')
    with pytest.raises(ValueError, match='belong'):
        backend.pr('https://github.com/other/repo/pull/123', '77')


def test_adapter_receipt_protocol_uses_stdin_without_shell(tmp_path):
    import sys
    settings = Settings('', '', repo_root=tmp_path, repair_command=[sys.executable, '-c',
        'import json,sys; d=json.load(sys.stdin); print(json.dumps({"accepted":True,"idempotency_key":d["idempotency_key"]}))'])
    backend = object.__new__(RepairBackend)
    backend.settings = settings
    receipt = backend.trigger({'bug_id': '77', 'idempotency_key': 'key'})
    assert receipt['accepted'] is True and receipt['idempotency_key'] == 'key'
    settings.repair_command = [sys.executable, '-c', 'print("{}")']
    with pytest.raises(ValueError, match='Unconfirmed'):
        backend.trigger({'idempotency_key': 'key'})


def test_incomplete_search_does_not_indicate_absence_of_pr(tmp_path):
    backend = object.__new__(RepairBackend)
    class API:
        def github(self, path):
            return {'incomplete_results': True, 'items': [], 'total_count': 0}
    backend.api = API()
    with pytest.raises(ValueError, match='Incomplete'):
        backend.prs('77')


def test_closed_unmerged_fix_keeps_cases_and_is_not_fixed(tmp_path):
    worker, history, backend = fixture(tmp_path)
    backend.pull_requests = [{'url': PR, 'state': 'open', 'merged': False, 'is_fix': True}]
    worker.run_once(dispatch=True)
    backend.pull_requests[0]['state'] = 'closed'
    worker.run_once()
    assert state(worker)['77']['status'] == 'open'
    assert not worker.completed_path.exists()
    assert len(history.entries()) == 3


def test_remote_active_run_is_adopted_even_before_a_pr_exists(tmp_path):
    worker, _, backend = fixture(tmp_path)
    backend.bug = lambda bug_id: {'is_open': True, 'nvbug_status': 'open',
        'repair_run_active': True, 'repair_run_id': 123, 'repair_run_status': 'running'}
    worker.run_once(dispatch=True)
    assert not backend.calls
    assert state(worker)['77']['status'] == 'to-fix'
    assert state(worker)['77']['repair_run_id'] == 123


def test_native_dispatch_rechecks_new_open_pr_before_queueing():
    backend = object.__new__(RepairBackend)
    class Native:
        def trigger(self, request):
            raise AssertionError('Must not queue a duplicate repair')
    class API:
        def github(self, path):
            return {'incomplete_results': False, 'total_count': 1, 'items': [
                {'title': 'Fix nvbug 77', 'html_url': PR}]}
    backend.api, backend.repair_api = API(), Native()
    receipt = backend.trigger({'bug_id': '77', 'idempotency_key': 'key'})
    assert receipt['existing_pr'] is True and receipt['pr_url'] == PR


def test_preflight_failure_can_retry_because_nothing_was_submitted(tmp_path):
    from slack_bot.repair_bot_api import RepairPreflightError
    worker, _, backend = fixture(tmp_path)
    backend.trigger_error = RepairPreflightError('GitHub unavailable before dispatch')
    worker.run_once(dispatch=True)
    assert state(worker)['77']['dispatch_status'] == 'not_started'
    backend.trigger_error = None
    worker.run_once(dispatch=True)
    assert state(worker)['77']['dispatch_status'] == 'accepted'


def test_global_logging_mode_blocks_even_explicit_dispatch_and_logs_proposals(tmp_path):
    worker, _, backend = fixture(tmp_path)
    worker.settings.repair_dispatch_enabled = False
    worker.run_once(dispatch=True)
    assert not backend.calls
    log = json.loads((tmp_path / 'nvbug_repair_requests_log.json').read_text())
    assert log['mode'] == 'logging-only' and log['dispatch_enabled'] is False
    assert log['records'][0]['bug_id'] == '77'
    assert log['records'][0]['would_trigger'] is True
    assert log['records'][0]['cases'][0]['entity_name'] == 'a'
    assert 'dispatch_status' not in state(worker)['77']


def test_logging_mode_records_open_pr_skip_and_preserves_merge_cleanup(tmp_path):
    worker, history, backend = fixture(tmp_path)
    worker.settings.repair_dispatch_enabled = False
    backend.pull_requests = [{'url': PR, 'state': 'open', 'merged': False, 'is_fix': True}]
    worker.run_once(dispatch=True)
    row = json.loads((tmp_path / 'nvbug_repair_requests_log.json').read_text())['records'][0]
    assert row['would_trigger'] is False and row['open_prs'] == [PR]
    backend.pull_requests[0].update(state='closed', merged=True)
    worker.run_once(dispatch=True)
    assert len(history.entries()) == 1 and not backend.calls


def test_unknown_main_break_bug_is_still_a_repair_candidate(tmp_path):
    worker, _, backend = fixture(tmp_path)
    worker.settings.repair_dispatch_enabled = False
    backend.open = None
    worker.run_once()
    report = json.loads((tmp_path / 'nvbug_repair_requests_log.json').read_text())
    row = report['records'][0]
    assert row['is_candidate'] is True
    assert row['propose_repair'] is True
    assert row['action'] == 'propose-repair'
    assert report['proposed_repair_count'] == 1
    assert row['would_trigger'] is False
    assert not backend.calls


def test_explicitly_inactive_main_break_bug_is_not_a_candidate(tmp_path):
    worker, _, backend = fixture(tmp_path)
    backend.open = False
    worker.run_once()
    report = json.loads((tmp_path / 'nvbug_repair_requests_log.json').read_text())
    assert report['records'][0]['is_candidate'] is False
    assert report['records'][0]['propose_repair'] is False
    assert report['proposed_repair_count'] == 0


@pytest.mark.parametrize('repair_status', ['open', 'to-fix', 'in-fix', 'inactive'])
@pytest.mark.parametrize('failure', ['unavailable', 'exception'])
def test_lifecycle_lookup_failure_preserves_current_states(tmp_path, repair_status, failure):
    worker, _, backend = fixture(tmp_path)
    prior = {'status': repair_status, 'is_open': repair_status != 'inactive',
             'nvbug_status': 'Closed' if repair_status == 'inactive' else 'Dev - Open - To fix',
             'synopsis': 'Known main break'}
    worker.write_json(worker.path, {'version': 1, 'bugs': {'77': prior}})
    def lookup(_):
        if failure == 'exception':
            raise TimeoutError('lookup failed')
        return {'is_open': None, 'nvbug_status': 'unknown', 'synopsis': ''}
    backend.bug = lookup
    worker.run_once()
    entry = state(worker)['77']
    for key in ['status', 'is_open', 'nvbug_status', 'synopsis']:
        assert entry[key] == prior[key]
    if failure == 'unavailable':
        assert entry['nvbug_lookup_status'] == 'unavailable'
    else:
        assert entry['error'] == 'TimeoutError'
    assert not backend.calls


@pytest.mark.parametrize('prs,active,expected', [
    ([], False, 'open'), ([], True, 'to-fix'),
    ([{'url': PR, 'state': 'open', 'is_fix': True}], False, 'in-fix')])
def test_legacy_unknown_status_migrates_on_lookup_failure(tmp_path, prs, active, expected):
    worker, _, backend = fixture(tmp_path)
    worker.write_json(worker.path, {'version': 1, 'bugs': {'77': {
        'status': 'unknown', 'prs': prs, 'repair_run_active': active}}})
    backend.bug = lambda _: (_ for _ in ()).throw(TimeoutError())
    worker.run_once()
    assert state(worker)['77']['status'] == expected
