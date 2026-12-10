import copy
import json
import threading

from slack_bot.case_history import CaseHistory, unknown_tracking
from slack_bot.config import Settings
from slack_bot.monitor import atomic_json
from slack_bot.tracking_refresh import TrackingRefresher


def fixture(tmp_path, bugs=None, prs=None):
    settings = Settings('', '', repo_root=tmp_path, output_dir=tmp_path)
    history = CaseHistory(settings.case_tracking_history_path, atomic_json)
    case = {'entity_name': 'test_a', 'platform': 'A10'}
    snapshot = unknown_tracking(case, '')
    snapshot['active_nvbugs'] = bugs or []
    snapshot['waive_status']['active_prs'] = prs or []
    history.record(case, 'discovered', '1', snapshot=snapshot)
    worker = TrackingRefresher(settings, history, atomic_json)
    return worker, history, case, snapshot


def test_merged_pr_and_closed_bug_remove_case(tmp_path, monkeypatch):
    worker, history, case, snapshot = fixture(tmp_path, [{'bug_id': '1', 'status': 'open'}], [{'url': 'https://github.com/NVIDIA/TensorRT-LLM/pull/5'}])
    def query(entries):
        key, entry = next(iter(entries.items()))
        updated = copy.deepcopy(snapshot)
        updated['active_nvbugs'] = []
        updated['inactive_nvbugs'] = [{'bug_id': '1', 'status': 'Dev - Closed - Verified'}]
        updated['waive_status'].update(active_prs=[], inactive_prs=[{'url': snapshot['waive_status']['active_prs'][0]['url'], 'merged_at': '2026-11-11T10:00:00Z'}], is_waived=True)
        return {key: {'expected_revision': entry['last_seen_at'], 'snapshot': updated}}
    monkeypatch.setattr(worker, '_query', query)
    assert worker.run_once()['removed'] == 1
    assert history.entries() == {}


def test_closed_bug_removed_but_open_bug_keeps_case(tmp_path, monkeypatch):
    worker, history, case, snapshot = fixture(tmp_path, [{'bug_id': '1', 'status': 'open'}, {'bug_id': '2', 'status': 'open'}])
    def query(entries):
        key, entry = next(iter(entries.items()))
        updated = copy.deepcopy(snapshot)
        updated.update(active_nvbugs=[{'bug_id': '2', 'status': 'Dev - Open - To fix'}], inactive_nvbugs=[{'bug_id': '1', 'status': 'Dev - Closed - Verified'}])
        updated['waive_status'].update(status='waived', is_waived=True, source='waives.txt@main')
        return {key: {'expected_revision': entry['last_seen_at'], 'snapshot': updated}}
    monkeypatch.setattr(worker, '_query', query)
    assert worker.run_once()['updated'] == 1
    assert history.current(case)['active_nvbugs'][0]['bug_id'] == '2'
    assert history.current(case)['inactive_nvbugs'] == []
    assert history.current(case)['waive_status']['is_waived'] is True


def test_empty_case_removed_without_network_queries(tmp_path, monkeypatch):
    worker, history, _, _ = fixture(tmp_path)
    monkeypatch.setattr(worker, '_query', lambda entries: (_ for _ in ()).throw(AssertionError('No query expected')))
    assert worker.run_once()['removed'] == 1
    assert history.entries() == {}


def test_failed_lookup_keeps_unknown_references(tmp_path, monkeypatch):
    worker, history, case, snapshot = fixture(tmp_path, [{'bug_id': '1'}])
    def query(entries):
        key, entry = next(iter(entries.items()))
        updated = copy.deepcopy(snapshot)
        updated.update(active_nvbugs=[], unknown_nvbugs=[{'bug_id': '1', 'status': 'unknown'}])
        return {key: {'expected_revision': entry['last_seen_at'], 'snapshot': updated}}
    monkeypatch.setattr(worker, '_query', query)
    worker.run_once()
    assert history.current(case)['unknown_nvbugs'][0]['bug_id'] == '1'


def test_stale_refresh_does_not_overwrite_worker_observation(tmp_path, monkeypatch):
    worker, history, case, snapshot = fixture(tmp_path, [{'bug_id': '1'}])
    def query(entries):
        key, entry = next(iter(entries.items()))
        updated = copy.deepcopy(snapshot)
        updated.update(active_nvbugs=[], inactive_nvbugs=[{'bug_id': '1', 'status': 'closed'}])
        history.record(case, 'worker_update', '2', snapshot=snapshot)
        return {key: {'expected_revision': entry['last_seen_at'], 'snapshot': updated}}
    monkeypatch.setattr(worker, '_query', query)
    assert worker.run_once()['stale'] == 1
    assert history.current(case)['active_nvbugs'][0]['bug_id'] == '1'


def test_missing_reference_in_result_does_not_allow_pruning(tmp_path, monkeypatch):
    worker, history, case, _ = fixture(tmp_path, [{'bug_id': '1'}])
    monkeypatch.setattr(worker, '_query', lambda entries: {key: {
        'expected_revision': entry['last_seen_at'], 'snapshot': unknown_tracking(case, 'bad output')}
        for key, entry in entries.items()})
    assert worker.run_once()['failed'] == 1
    assert history.current(case)['active_nvbugs'][0]['bug_id'] == '1'


def test_timer_starts_immediately_and_stops(tmp_path, monkeypatch):
    worker, _, _, _ = fixture(tmp_path)
    called = threading.Event()
    monkeypatch.setattr(worker, 'run_once', lambda: called.set())
    worker.start()
    assert called.wait(2)
    worker.stop()
    worker.join()
    assert not worker._thread.is_alive()


def test_closed_unmerged_pr_remains_for_followup(tmp_path, monkeypatch):
    worker, history, case, snapshot = fixture(tmp_path, prs=[{'url': 'https://github.com/NVIDIA/TensorRT-LLM/pull/5'}])
    def query(entries):
        key, entry = next(iter(entries.items()))
        updated = copy.deepcopy(snapshot)
        updated['waive_status'].update(active_prs=[], inactive_prs=[{
            'url': snapshot['waive_status']['active_prs'][0]['url'], 'state': 'closed', 'merged_at': None}])
        return {key: {'expected_revision': entry['last_seen_at'], 'snapshot': updated}}
    monkeypatch.setattr(worker, '_query', query)
    assert worker.run_once()['updated'] == 1
    assert history.current(case)['waive_status']['inactive_prs'][0]['state'] == 'closed'


def test_partial_batch_does_not_remove_unchecked_cases(tmp_path, monkeypatch):
    worker, history, case, snapshot = fixture(tmp_path, bugs=[{'bug_id': '1'}])
    monkeypatch.setattr(worker, '_query', lambda entries: {})
    assert worker.run_once()['unchecked'] == 1
    assert history.current(case)['active_nvbugs'][0]['bug_id'] == '1'


def test_stop_terminates_refresh_subprocess_and_keeps_checkpoint(tmp_path):
    import os
    import time
    from pathlib import Path

    worker, _, _, _ = fixture(tmp_path)
    worker.settings.skills_dir = tmp_path / 'skills'
    script = worker.settings.skills_dir / 'trtllm-main-failures-analysis/scripts/refresh_case_tracking.py'
    script.parent.mkdir(parents=True)
    pid_file = tmp_path / 'child.pid'
    script.write_text('import os, sys, json, time\nfrom pathlib import Path\n'
                      f'Path({str(pid_file)!r}).write_text(str(os.getpid()))\n'
                      'Path(sys.argv[sys.argv.index("--out") + 1]).write_text(json.dumps({"version": 1, "cases": {}}))\n'
                      'time.sleep(30)\n')
    results = []
    thread = threading.Thread(target=lambda: results.append(worker._query({})))
    thread.start()
    try:
        deadline = time.monotonic() + 3
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert pid_file.exists()
        time.sleep(0.1)
        worker.stop()
        thread.join(5)
        assert not thread.is_alive() and results == [{}]
        import pytest
        with pytest.raises(ProcessLookupError):
            os.kill(int(pid_file.read_text()), 0)
    finally:
        worker.stop()
        thread.join(5)


def test_waive_auto_merge_enabled_and_kept_until_confirmed_merged(tmp_path, monkeypatch):
    from slack_bot import tracking_refresh
    url = 'https://github.com/NVIDIA/TensorRT-LLM/pull/5'
    worker, history, case, snapshot = fixture(tmp_path, bugs=[{'bug_id': '1', 'status': 'open'}],
        prs=[{'url': url, 'scope_verified': True}])
    worker.settings.waive_pr_auto_merge_enabled = True
    def query(entries):
        return {key: {'expected_revision': entry['last_seen_at'], 'snapshot': copy.deepcopy(snapshot)}
                for key, entry in entries.items()}
    monkeypatch.setattr(worker, '_query', query)
    result = {'status': 'enabled', 'merge_status': 'Merge when ready'}
    class Merger:
        def check(self, pr): return result
    monkeypatch.setattr(tracking_refresh, 'WaivePRMerger', Merger)
    worker.run_once()
    assert history.current(case)['waive_status']['active_prs'][0]['merge_status'] == 'Merge when ready'
    result.update(status='merged', merged=True, merged_at='2026-12-07T10:00:00Z')
    worker.run_once()
    assert history.current(case)['waive_status']['active_prs'] == []
    assert history.current(case)['active_nvbugs'][0]['bug_id'] == '1'


def test_waive_merge_error_keeps_active_pr(tmp_path, monkeypatch):
    from slack_bot import tracking_refresh
    worker, history, case, snapshot = fixture(tmp_path,
        prs=[{'url': 'https://github.com/NVIDIA/TensorRT-LLM/pull/5', 'scope_verified': True}])
    worker.settings.waive_pr_auto_merge_enabled = True
    monkeypatch.setattr(worker, '_query', lambda entries: {key: {
        'expected_revision': entry['last_seen_at'], 'snapshot': copy.deepcopy(snapshot)}
        for key, entry in entries.items()})
    class Merger:
        def check(self, pr): raise ValueError('permission denied')
    monkeypatch.setattr(tracking_refresh, 'WaivePRMerger', Merger)
    worker.run_once()
    pr = history.current(case)['waive_status']['active_prs'][0]
    assert pr['auto_merge']['status'] == 'error'
    assert pr['auto_merge']['error'] == 'permission denied'
