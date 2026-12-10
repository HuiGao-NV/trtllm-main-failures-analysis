import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from fetch_case_tracking import collect, ReadOnlyBackend


class Backend:
    def associations(self, entity):
        return [{'bug_id': '1'}, {'bug_id': '2'}, {'bug_id': '3'}]

    def get_bug(self, bug_id):
        if bug_id == '3':
            raise ValueError('Credentials unavailable')
        return {'BugAction': {'Value': 'Dev - Open - To fix' if bug_id == '1' else 'Dev - Closed - Verified'}}

    def waive_check(self, entity, stage, platform):
        return {'is_waived': False, 'pr_url': 'https://github.com/NVIDIA/TensorRT-LLM/pull/5'}

    def find_waive_prs(self, entity, platform):
        return [{'url': 'https://github.com/NVIDIA/TensorRT-LLM/pull/6', 'scope_verified': True}]

    def github(self, path):
        return {'state': 'open' if path.endswith('/5') else 'closed', 'merged_at': None,
                'base': {'ref': 'main'}, 'title': 'Waive case'}


def test_tracks_active_closed_and_unknown_bugs_and_open_waive_pr():
    snapshot = collect({'entity_name': 'test_a', 'platform': 'A10', 'stage': 'stage'}, Backend())
    assert [b['bug_id'] for b in snapshot['active_nvbugs']] == ['1']
    assert [b['bug_id'] for b in snapshot['inactive_nvbugs']] == ['2']
    assert [b['bug_id'] for b in snapshot['unknown_nvbugs']] == ['3']
    assert snapshot['nvbug_lookup_status'] == 'partial'
    assert snapshot['waive_status']['is_waived'] is False  # An open PR is not an effective waive.
    assert [p['number'] for p in snapshot['waive_status']['active_prs']] == [5]
    assert [p['number'] for p in snapshot['waive_status']['inactive_prs']] == [6]
    assert snapshot['nvbug_creation_enabled'] is False
    assert snapshot['waive_pr_creation_enabled'] is False


def test_new_bug_from_current_waive_lookup_is_included():
    backend = Backend()
    backend.waive_check = lambda *args: {'is_waived': True, 'waive_bug_url': 'https://nvbugs/4'}
    snapshot = collect({'entity_name': 'test_a', 'platform': 'A10', 'stage': 'stage'}, backend)
    assert '4' in [b['bug_id'] for b in snapshot['inactive_nvbugs']]
    assert snapshot['waive_status']['status'] == 'waived'


def test_lookup_failures_are_unknown_not_empty_verified_results():
    backend = Backend()
    def fail(*args):
        raise RuntimeError('Unavailable')
    backend.associations = backend.waive_check = backend.find_waive_prs = fail
    snapshot = collect({'entity_name': 'test_a', 'stage': 'stage'}, backend)
    assert snapshot['nvbug_lookup_status'] == 'unknown'
    assert snapshot['waive_status']['is_waived'] is None
    assert snapshot['waive_status']['pr_lookup_status'] == 'unknown'
    assert len(snapshot['lookup_errors']) == 3


def test_prior_refs_are_rechecked_and_unverified_platform_prs_stay_unknown():
    backend = Backend()
    backend.associations = lambda entity: []
    backend.find_waive_prs = lambda *args: [{'url': 'https://github.com/NVIDIA/TensorRT-LLM/pull/5', 'scope_verified': False}]
    previous = {'active_nvbugs': [{'bug_id': '2'}]}
    snapshot = collect({'entity_name': 'test_a', 'platform': 'A10'}, backend, previous=previous)
    assert snapshot['active_nvbugs'] == [] and snapshot['inactive_nvbugs'][0]['bug_id'] == '2'
    assert snapshot['waive_status']['active_prs'] == []
    assert snapshot['waive_status']['unknown_prs'][0]['state'] == 'open'


def test_read_only_backend_rejects_all_mutation_methods():
    backend = ReadOnlyBackend()
    for operation in (lambda: backend.create({}), lambda: backend.link('case', '1', 'user'),
                      lambda: backend.waive_create({}), lambda: backend.waive_preview({})):
        with pytest.raises(PermissionError, match='GET requests only'):
            operation()


def test_waive_search_checks_added_waive_line_and_platform_scope():
    backend = ReadOnlyBackend()
    def github(path):
        if path.startswith('/search/issues'):
            return {'items': [{'number': 5, 'html_url': 'https://github.com/NVIDIA/TensorRT-LLM/pull/5'}]}
        return [{'filename': 'tests/waives.txt', 'patch': '+test_a SKIP A10 (https://nvbugs/1)'}]
    backend.github = github
    assert backend.find_waive_prs('test_a', 'A10')[0]['scope_verified'] is True
    assert backend.find_waive_prs('test_a', 'H100')[0]['scope_verified'] is False
