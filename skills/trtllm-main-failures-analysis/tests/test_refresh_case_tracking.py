import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from refresh_case_tracking import match_waives, refresh


class Backend:
    def __init__(self, merged=False):
        self.merged = merged
        self.discovery_calls = 0

    def associations(self, entity):
        self.discovery_calls += 1
        raise AssertionError('The timed job must recheck known references only')

    def find_waive_prs(self, *args):
        self.discovery_calls += 1
        raise AssertionError('No search during refresh')

    def get_bug(self, bug_id):
        return {'BugAction': {'Value': 'Dev - Open - To fix'}}

    def github(self, path):
        return {'state': 'closed' if self.merged else 'open', 'merged': self.merged,
                'merged_at': '2026-11-11T00:00:00Z' if self.merged else None,
                'base': {'ref': 'main'}}


def previous():
    return {'active_nvbugs': [{'bug_id': '1'}],
            'waive_status': {'active_prs': [{'url': 'https://github.com/NVIDIA/TensorRT-LLM/pull/5'}]}}


def test_waive_file_matches_global_scoped_and_parametric_cases():
    case = {'entity_name': 'path/test.py::test_a[x.y]', 'platform': 'A10'}
    assert match_waives('path/test.py::test_a SKIP (https://nvbugs/1)', case)['is_waived'] is True
    text = 'full:A10/path/test.py::test_a[x.y] SKIP (https://nvbugs/1)'
    assert match_waives(text, case)['is_waived'] is True
    assert match_waives(text, {**case, 'platform': 'H100'})['is_waived'] is False
    assert match_waives(text, {**case, 'entity_name': 'path/test.py::test_a[xAy]'})['is_waived'] is False
    assert match_waives('# ' + text, case)['is_waived'] is False
    assert match_waives('full:sm90/path/test.py::test_a SKIP', case)['is_waived'] is None


def test_open_pr_does_not_mark_case_waived_and_discovery_is_skipped():
    backend = Backend()
    snapshot = refresh({'entity_name': 'test_a', 'platform': 'A10', 'waived': True}, previous(), backend, '')
    assert snapshot['waive_status']['is_waived'] is False
    assert snapshot['waive_status']['active_prs'][0]['state'] == 'open'
    assert backend.discovery_calls == 0


def test_merged_pr_updates_waive_status_with_current_file_as_authority():
    case = {'entity_name': 'test_a', 'platform': 'A10'}
    snapshot = refresh(case, previous(), Backend(merged=True), 'test_a SKIP (https://nvbugs/1)', 'blob123')
    assert snapshot['waive_status']['is_waived'] is True
    assert snapshot['waive_status']['waives_blob_sha'] == 'blob123'
    assert snapshot['waive_status']['inactive_prs'][0]['merged'] is True
    # A waive can have been removed from main since the old PR merged.
    snapshot = refresh(case, previous(), Backend(merged=True), '')
    assert snapshot['waive_status']['is_waived'] is False


def test_merged_pr_is_fallback_when_waive_file_is_unavailable():
    snapshot = refresh({'entity_name': 'test_a', 'platform': 'A10'}, previous(), Backend(merged=True))
    assert snapshot['waive_status']['is_waived'] is True
    assert snapshot['waive_status']['source'] == 'merged_waive_pr'
