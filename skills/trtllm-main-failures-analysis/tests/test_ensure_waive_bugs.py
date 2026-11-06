import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('ensure_waive_bugs', Path(__file__).parents[1]/'scripts/ensure_waive_bugs.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class FakeBackend:
    def __init__(self):
        self.history = []
        self.matches = []
        self.created = []
        self.linked = []
        self.fail_lookup = False
        self.fail_create = False

    def associations(self, entity):
        if self.fail_lookup:
            raise RuntimeError('lookup unavailable')
        return self.history

    def get_bug(self, bug_id):
        return {'BugId': bug_id, 'Description': 'candidate details'}

    def search(self, field, value):
        return self.matches

    def link(self, entity, bug_id, requester):
        self.linked.append((entity, bug_id))

    def create(self, payload):
        self.created.append(payload)
        if self.fail_create:
            raise TimeoutError('creation response lost')
        return {'bug_id': 1234567, 'bug_url': 'https://nvbugs/1234567'}


class EnsureWaiveBugsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.backend = FakeBackend()
        self.action = {'entity_name': 'unittest/a.py::test_x', 'platform': 'CPU', 'handler': 'flaky',
                       'actions': [{'action': 'propose-waive'}]}
        self.analysis = dict(self.action, category='Flaky test', reasoning='Verified native crash', full_error='Full traceback')
        self.execution = dict(self.action, executions=[{'job': 'LLM/main/L0_MergeRequest_PR',
                             'build': '17', 'stage': 'CPU-Generic-x86-1'}])

    def run_case(self, apply=True, action=None, analysis=None):
        return m.run([action or self.action], [analysis or self.analysis], [self.execution],
                     self.backend, self.root/'state.json', self.root/'result.json', apply, 'huig@nvidia.com')[0]

    def test_only_recommended_cases_create(self):
        self.action['actions'] = [{'action': 'file-nvbug'}]
        self.assertEqual(self.run_case()['status'], 'not-recommended-for-waive')
        self.assertFalse(self.backend.created)
        self.action['actions'] = [{'action': 'propose-waive'}]
        for handler in ['infra', 'pr-own-defect', 'regression-fixed']:
            self.action['handler'] = handler
            self.assertEqual(self.run_case()['status'], 'not-recommended-for-waive')

    def test_existing_closed_association_is_reused(self):
        self.backend.history = [{'bug_id': '99', 'status': 'Dev - Closed - Verified'}]
        self.assertEqual(self.run_case()['bug_ids'], ['99'])
        self.assertFalse(self.backend.created)

    def test_known_bug_url_skips_remote_lookups(self):
        self.execution['executions'][0]['waive_bug_url'] = 'https://nvbugspro.nvidia.com/bug/7034332'
        self.backend.fail_lookup = True
        self.assertEqual(self.run_case()['bug_ids'], ['7034332'])

    def test_dry_run_and_then_create_once_across_runs(self):
        self.assertEqual(self.run_case(apply=False)['status'], 'would-create')
        self.assertFalse(self.backend.created)
        first = self.run_case()
        self.assertEqual(first['status'], 'created')
        self.assertIn('Full traceback', self.backend.created[0]['error_msg'])
        self.assertEqual(self.run_case()['status'], 'existing')
        self.assertEqual(len(self.backend.created), 1)

    def test_parallel_runs_share_lock_and_registry(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.run_case(), range(2)))
        self.assertEqual(sorted(r['status'] for r in results), ['created', 'existing'])
        self.assertEqual(len(self.backend.created), 1)

    def test_failed_lookup_never_creates(self):
        self.backend.fail_lookup = True
        self.assertEqual(self.run_case()['status'], 'blocked')
        self.assertFalse(self.backend.created)

    def test_search_candidates_require_review(self):
        self.backend.search = lambda field, val: [] if val.startswith('trtllm-waive-') else [{'BugId': 88}]
        self.assertEqual(self.run_case()['status'], 'candidate-review-required')
        self.assertFalse(self.backend.created)

    def test_reviewed_unrelated_candidates_allow_creation(self):
        self.backend.search = lambda field, val: [] if val.startswith('trtllm-waive-') else [{'BugId': 88}]
        self.action['bug_search_review'] = [{'bug_id': '88', 'decision': 'unrelated', 'reason': 'Different test and stack'}]
        self.assertEqual(self.run_case()['status'], 'created')

    def test_confirmed_candidate_links_without_creating(self):
        self.action['confirmed_matching_bug_ids'] = ['88']
        self.assertEqual(self.run_case()['status'], 'existing')
        self.assertEqual(self.backend.linked, [('unittest/a.py::test_x', '88')])
        self.assertFalse(self.backend.created)

    def test_uncertain_creation_does_not_retry_even_when_search_empty(self):
        self.backend.fail_create = True
        self.assertEqual(self.run_case()['status'], 'blocked')
        self.backend.fail_create = False
        self.assertEqual(self.run_case()['status'], 'creation-outcome-unknown')
        self.assertEqual(len(self.backend.created), 1)

    def test_lost_response_recovers_bug_by_marker(self):
        self.backend.fail_create = True
        self.run_case()
        self.backend.matches = [{'BugId': 1234567}]
        self.assertEqual(self.run_case()['status'], 'recovered')
        self.assertEqual(len(self.backend.created), 1)

    def test_link_failure_preserves_created_id_and_retries_only_link(self):
        with patch.object(self.backend, 'link', side_effect=RuntimeError('link unavailable')):
            first = self.run_case()
        self.assertEqual(first['status'], 'blocked')
        self.assertTrue(first['created'])
        self.assertEqual(first['bug_ids'], ['1234567'])
        self.assertEqual(self.run_case()['status'], 'existing')
        self.assertEqual(len(self.backend.created), 1)

    def test_full_error_and_requester_required_for_new_bug(self):
        self.analysis.pop('full_error')
        self.assertEqual(self.run_case()['status'], 'missing-full-error')
        self.assertFalse(self.backend.created)
        self.analysis['full_error'] = 'traceback'
        result = m.run([self.action], [self.analysis], [self.execution], self.backend,
                       self.root/'state.json', self.root/'result.json', True, '')[0]
        self.assertEqual(result['status'], 'missing-requester')
        self.assertFalse(self.backend.created)

    def test_case_keys_include_platform(self):
        self.run_case()
        second = dict(self.action, platform='DGX_B200')
        self.execution = dict(self.execution, platform='DGX_B200')
        result = self.run_case(action=second, analysis=dict(self.analysis, platform='DGX_B200'))
        self.assertEqual(result['status'], 'created')
        self.assertEqual(len(self.backend.created), 2)

    def test_search_pagination_failure_is_not_empty_success(self):
        backend = m.Backend()
        backend.request = lambda *args: {'IsSuccess': True, 'ReturnValue': [], 'TotalCount': 2}
        with patch.dict('os.environ', {'NVBUGS_API_TOKEN': 'test-only'}):
            with self.assertRaisesRegex(ValueError, 'Incomplete'):
                backend.search('Description', 'case')

    def test_malformed_association_blocks_creation(self):
        self.backend.history = [{'unexpected': 'shape'}]
        self.assertEqual(self.run_case()['status'], 'blocked')
        self.assertFalse(self.backend.created)


if __name__ == '__main__':
    unittest.main()
