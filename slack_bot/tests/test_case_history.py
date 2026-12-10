import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from slack_bot.case_history import CaseHistory, unknown_tracking
from slack_bot.monitor import atomic_json


def test_history_retains_observations_and_separates_platforms(tmp_path):
    path = tmp_path / 'case_tracking_history.json'
    history = CaseHistory(path, atomic_json)
    case = {'entity_name': 'test_a', 'platform': 'A10'}
    other = {**case, 'platform': 'H100'}
    history.record(case, 'discovered', 'attempt1')
    snapshot = {**unknown_tracking(case, ''), 'active_nvbugs': [{'bug_id': '123', 'status': 'Dev - Open - To fix'}],
                'nvbug_lookup_status': 'complete', 'lookup_errors': [],
                'waive_status': {'is_waived': False, 'status': 'not_waived',
                                 'active_prs': [{'url': 'https://github.com/NVIDIA/TensorRT-LLM/pull/5', 'state': 'open'}]}}
    history.record(case, 'tracking_before_analysis', 'attempt1', snapshot=snapshot)
    history.record(other, 'discovered', 'attempt1')
    history.record(case, 'discovered', 'attempt2')  # Reappearing cases retain prior records.
    history.record(case, 'discovered', 'attempt2')  # Duplicate callbacks are idempotent.
    restarted = CaseHistory(path, atomic_json)
    assert restarted.current(case)['active_nvbugs'][0]['bug_id'] == '123'
    assert restarted.current(case)['waive_status']['active_prs'][0]['state'] == 'open'
    assert restarted.current(other)['nvbug_lookup_status'] == 'unknown'
    data = json.loads(path.read_text())
    assert len(data['cases']) == 2 and len(data['cases'][history.key(case)]['history']) == 3


def test_corrupt_history_is_not_overwritten(tmp_path):
    path = tmp_path / 'history.json'
    path.write_text('broken history')
    history = CaseHistory(path, atomic_json)
    with pytest.raises(ValueError):
        history.record({'entity_name': 'case'}, 'discovered', '1')
    assert path.read_text() == 'broken history'


def test_concurrent_history_updates_preserve_all_cases(tmp_path):
    path = tmp_path / 'history.json'
    first, second = CaseHistory(path, atomic_json), CaseHistory(path, atomic_json)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda n: (first if n % 2 else second).record(
            {'entity_name': f'test_{n}', 'platform': 'A10'}, 'discovered', '1'), range(10)))
    assert len(json.loads(path.read_text())['cases']) == 10


def test_wrong_case_snapshot_is_rejected(tmp_path):
    history = CaseHistory(tmp_path / 'history.json', atomic_json)
    with pytest.raises(ValueError, match='different case'):
        history.record({'entity_name': 'a'}, 'checked', '1', snapshot={'entity_name': 'b'})


@pytest.mark.parametrize('bucket', ['active_prs', 'inactive_prs', 'unknown_prs'])
def test_merged_fix_pr_cleanup_preserves_other_prs_and_audit_history(tmp_path, bucket):
    history = CaseHistory(tmp_path / 'history.json', atomic_json)
    case = {'entity_name': 'a', 'platform': 'CPU'}
    snapshot = unknown_tracking(case, '')
    snapshot['waive_status'][bucket] = [{'url': 'merged'}, {'url': 'other'}]
    history.record(case, 'discovered', '1', snapshot=snapshot)
    assert history.remove_pr_reference('merged') == 1
    assert history.current(case)['waive_status'][bucket] == [{'url': 'other'}]
    observations = history.entries()[history.key(case)]['history']
    assert observations[0]['tracking']['waive_status'][bucket][0]['url'] == 'merged'
    assert observations[-1]['event'] == 'merged_fix_pr_cleanup'
    assert history.remove_pr_reference('merged') == 0
