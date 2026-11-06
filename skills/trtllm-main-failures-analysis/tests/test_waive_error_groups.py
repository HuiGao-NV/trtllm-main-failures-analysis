import importlib.util
from pathlib import Path
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

SCRIPTS = Path(__file__).parents[1]/'scripts'
def load(name):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS/(name+'.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

core = load('ensure_waive_bugs')
groups = load('waive_error_groups')


class Backend:
    def __init__(self):
        self.bugs, self.prs, self.links, self.previews = [], [], [], []
        self.waived, self.associated = {}, {}
        self.fail_check = self.fail_bug = self.fail_pr = False

    def waive_check(self, entity, stage, platform):
        if self.fail_check:
            raise RuntimeError('waive lookup unavailable')
        return self.waived.get(entity, {'is_waived': False})

    def associations(self, entity):
        return [{'bug_id': b} for b in self.associated.get(entity, [])]

    def search(self, field, value):
        return []

    def create(self, payload):
        self.bugs.append(payload)
        if self.fail_bug:
            raise TimeoutError('bug response lost')
        return {'bug_id': 1000000+len(self.bugs)}

    def link(self, entity, bug_id, requester):
        self.links.append((entity, bug_id))
        self.associated.setdefault(entity, []).append(bug_id)

    def waive_preview(self, payload):
        self.previews.append(payload)
        lines = [f"{i['turtle_name']} SKIP (https://nvbugs/{i['bug_id']})" for i in payload['waive_items']]
        return {'new_lines': lines, 'total_new': len(lines)}

    def waive_create(self, payload):
        self.prs.append(payload)
        if self.fail_pr:
            raise TimeoutError('PR response lost after branch created')
        return {'pr_url': f'https://github.com/NVIDIA/TensorRT-LLM/pull/{900+len(self.prs)}',
                'pr_number': 900+len(self.prs), 'lines_added': len(payload['waive_items'])}


class GroupedWaiveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.backend = Backend()
        self.actions, self.analyses, self.executions = [], [], []
        self.add_case('a', 'ValueError in shared_parser')
        self.add_case('b', 'ValueError in shared_parser')

    def add_case(self, name, error, platform='CPU'):
        identity = {'entity_name': 'unittest/'+name+'.py::test_run', 'platform': platform}
        self.actions.append(dict(identity, handler='regression-open', actions=[{'action': 'propose-waive'}]))
        self.analyses.append(dict(identity, category='Regression', full_error='Full traceback '+name,
                                  error_signature=error, reasoning='Mechanically verified shared parser defect'))
        self.executions.append(dict(identity, executions=[{'job': 'LLM/main/L0_MergeRequest_PR',
                                                           'build': '44', 'stage': 'CPU-Generic-x86-1'}]))

    def run_groups(self, apply=True):
        return groups.run_groups(core, self.actions, self.analyses, self.executions, self.backend,
                                 self.root/'registry.json', self.root/'results.json', apply, 'huig@nvidia.com')

    def test_shared_error_has_one_bug_and_one_pr(self):
        result = self.run_groups()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['status'], 'waive-pr-created')
        self.assertEqual(len(self.backend.bugs), 1)
        self.assertEqual(len(self.backend.prs), 1)
        items = self.backend.prs[0]['waive_items']
        self.assertEqual(len(items), 2)
        self.assertEqual({i['bug_id'] for i in items}, {'1000001'})
        self.assertIn('unittest/a.py', self.backend.bugs[0]['error_msg'])
        self.assertIn('unittest/b.py', self.backend.bugs[0]['error_msg'])
        self.assertEqual({name for name, _ in self.backend.links}, {a['entity_name'] for a in self.actions})

    def test_different_origins_remain_separate(self):
        self.analyses[1]['error_signature'] = 'ValueError in different_parser'
        self.assertEqual(len(self.run_groups()), 2)
        self.assertEqual(len(self.backend.bugs), 2)
        self.assertEqual(len(self.backend.prs), 2)

    def test_cross_platform_same_verified_error_groups(self):
        self.actions[1]['platform'] = self.analyses[1]['platform'] = self.executions[1]['platform'] = 'DGX_B200'
        self.assertEqual(len(self.run_groups()), 1)
        self.assertEqual(len(self.backend.bugs), 1)

    def test_no_signature_does_not_merge_different_full_errors(self):
        for a in self.analyses:
            del a['error_signature']
        self.assertEqual(len(self.run_groups()), 2)

    def test_already_waived_member_is_not_in_pr(self):
        first = self.actions[0]['entity_name']
        self.backend.waived[first] = {'is_waived': True, 'bug_url': 'https://nvbugs/12345'}
        result = self.run_groups()[0]
        self.assertEqual(result['bug_ids'], ['12345'])
        self.assertFalse(self.backend.bugs)
        self.assertEqual([i['turtle_name'] for i in self.backend.prs[0]['waive_items']],
                         [self.actions[1]['entity_name']])

    def test_all_waived_skips_pr(self):
        for a in self.actions:
            self.backend.waived[a['entity_name']] = {'is_waived': True, 'bug_url': 'https://nvbugs/12345'}
        self.assertEqual(self.run_groups()[0]['status'], 'already-waived')
        self.assertFalse(self.backend.prs)

    def test_existing_bug_on_second_member_prevents_new_bug(self):
        self.backend.associated[self.actions[1]['entity_name']] = ['12345']
        self.assertEqual(self.run_groups()[0]['bug_ids'], ['12345'])
        self.assertFalse(self.backend.bugs)
        self.assertEqual(len(self.backend.prs), 1)

    def test_conflicting_existing_bugs_need_review(self):
        for bid, a in enumerate(self.actions, 10):
            self.backend.associated[a['entity_name']] = [str(bid)]
        self.assertEqual(self.run_groups()[0]['status'], 'conflicting-existing-bugs')
        self.assertFalse(self.backend.bugs)
        self.assertFalse(self.backend.prs)

    def test_dry_run_has_no_bug_link_or_pr_writes(self):
        self.assertEqual(self.run_groups(False)[0]['status'], 'would-create-group-bug-and-waive-pr')
        self.assertFalse(self.backend.bugs or self.backend.links or self.backend.prs)

    def test_bad_waive_check_blocks_all_group_writes(self):
        self.backend.fail_check = True
        self.assertEqual(self.run_groups()[0]['status'], 'blocked')
        self.assertFalse(self.backend.bugs or self.backend.prs)

    def test_repeat_run_reuses_pending_pr(self):
        self.run_groups()
        self.assertEqual(self.run_groups()[0]['status'], 'existing-waive-pr')
        self.assertEqual(len(self.backend.bugs), 1)
        self.assertEqual(len(self.backend.prs), 1)

    def test_lost_pr_response_is_not_retried(self):
        self.backend.fail_pr = True
        self.assertEqual(self.run_groups()[0]['status'], 'blocked')
        self.backend.fail_pr = False
        self.assertEqual(self.run_groups()[0]['status'], 'waive-pr-outcome-unknown')
        self.assertEqual(len(self.backend.prs), 1)
        self.assertEqual(len(self.backend.bugs), 1)

    def test_lost_bug_response_is_not_retried(self):
        self.backend.fail_bug = True
        self.assertEqual(self.run_groups()[0]['status'], 'blocked')
        self.backend.fail_bug = False
        self.assertEqual(self.run_groups()[0]['status'], 'creation-outcome-unknown')
        self.assertEqual(len(self.backend.bugs), 1)
        self.assertFalse(self.backend.prs)

    def test_new_member_reuses_group_bug_and_only_new_member_gets_pr(self):
        self.run_groups()
        self.add_case('c', 'ValueError in shared_parser')
        self.run_groups()
        self.assertEqual(len(self.backend.bugs), 1)
        self.assertEqual(len(self.backend.prs), 2)
        self.assertEqual([i['turtle_name'] for i in self.backend.prs[1]['waive_items']],
                         ['unittest/c.py::test_run'])

    def test_every_member_search_finishes_before_any_bug_creation(self):
        self.backend.get_bug = lambda bid: {'BugId': bid, 'Description': 'candidate details'}
        self.backend.search = lambda field, value: [{'BugId': 88}] if value == self.actions[1]['entity_name'] else []
        self.assertEqual(self.run_groups()[0]['status'], 'candidate-review-required')
        self.assertFalse(self.backend.bugs or self.backend.prs)

    def test_partial_pr_branch_receipt_preserved(self):
        def partial(payload):
            self.backend.prs.append(payload)
            raise core.ServiceError('PR creation failed', {'branch_name': 'waive-existing-branch'})
        self.backend.waive_create = partial
        self.assertEqual(self.run_groups()[0]['status'], 'blocked')
        import json
        state = json.loads((self.root/'registry.json').read_text())
        record = next(iter(state['groups'].values()))
        self.assertEqual(record['partial_response']['branch_name'], 'waive-existing-branch')
        self.assertEqual(self.run_groups()[0]['status'], 'waive-pr-outcome-unknown')
        self.assertEqual(len(self.backend.prs), 1)

    def test_concurrent_workers_create_once(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: self.run_groups(), range(2)))
        self.assertEqual(len(self.backend.bugs), 1)
        self.assertEqual(len(self.backend.prs), 1)


if __name__ == '__main__':
    unittest.main()


class LoggingOnlyTest(unittest.TestCase):
    def test_logs_group_members_and_preserves_recommendations(self):
        with tempfile.TemporaryDirectory() as tmp:
            identity = lambda n: {'entity_name': n, 'platform': 'CPU'}
            actions = [dict(identity(n), handler='flaky', actions=[{'action': 'propose-waive'}])
                       for n in ['test_a', 'test_b']]
            analyses = [dict(identity(n), error_signature='SIGSEGV in native_fn',
                             full_error='original full stderr', reasoning='verified', evidence_files=['stderr.log'])
                        for n in ['test_a', 'test_b']]
            out = Path(tmp)/'failure_groups.json'
            result = groups.log_groups(core, actions, analyses, [], out)
            self.assertEqual(len(result), 1)
            self.assertEqual(result[0]['status'], 'logged')
            self.assertEqual(len(result[0]['members']), 2)
            self.assertFalse(result[0]['external_actions_performed'])
            self.assertTrue(out.with_suffix('.md').exists())
            self.assertTrue((out.parent/'error-groups'/result[0]['group_id']/'result.json').exists())

    def test_cli_does_not_access_backend_or_registry(self):
        import json
        import subprocess
        import sys
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            action = {'entity_name': 'test_a', 'platform': 'CPU', 'actions': [{'action': 'propose-waive'}]}
            analysis = dict(action, error_signature='native crash', full_error='traceback')
            for name, rows in [('actions', [action]), ('analyses', [analysis]), ('executions', [])]:
                (root/(name+'.json')).write_text(json.dumps({'results': rows}))
            state = root/'registry.json'
            state.write_text('unchanged-invalid-json')
            args = [sys.executable, str(SCRIPTS/'ensure_waive_bugs.py')]
            for name in ['actions', 'analyses', 'executions']:
                args += ['--'+name+'-json', str(root/(name+'.json'))]
            args += ['--state-file', str(state), '--out', str(root/'groups.json')]
            done = subprocess.run(args, capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(state.read_text(), 'unchanged-invalid-json')
            self.assertFalse(Path(str(state)+'.lock').exists())

    def test_cli_apply_rejected_before_input_reads(self):
        import subprocess
        import sys
        args = [sys.executable, str(SCRIPTS/'ensure_waive_bugs.py'), '--apply']
        for name in ['actions-json', 'analyses-json', 'executions-json', 'out']:
            args += ['--'+name, '/does/not/exist']
        done = subprocess.run(args, capture_output=True, text=True)
        self.assertEqual(done.returncode, 2)
        self.assertIn('--apply is disabled', done.stderr)

    def test_live_backend_write_endpoints_are_disabled(self):
        backend = core.Backend()
        with self.assertRaises(PermissionError):
            backend.create({'turtle_name': 'test'})
        with self.assertRaises(PermissionError):
            backend.link('test', '123', 'requester')
        with self.assertRaises(PermissionError):
            backend.waive_create({'waive_items': []})


class StageExclusionTest(unittest.TestCase):
    def test_stages_are_dropped_before_analysis_validation_or_grouping(self):
        with tempfile.TemporaryDirectory() as tmp:
            actions = [{'entity_name': n, 'platform': 'CPU',
                        'actions': [{'action': 'propose-waive'}]}
                       for n in ['test_case', 'stage_in_action', 'stage_in_analysis', 'stage_in_execution']]
            actions[1]['entity_kind'] = 'stage'  # Intentionally has no analysis.
            analyses = [{'entity_name': n, 'platform': 'CPU', 'full_error': 'same fault'}
                        for n in ['test_case', 'stage_in_analysis', 'stage_in_execution']]
            analyses[1]['entity_kind'] = 'stage'
            executions = [{'entity_name': 'stage_in_execution', 'platform': 'CPU', 'entity_kind': 'stage'}]
            out = Path(tmp)/'groups.json'
            result = groups.log_groups(core, actions, analyses, executions, out)
            self.assertEqual(len(result), 1)
            self.assertEqual([m['entity_name'] for m in result[0]['members']], ['test_case'])
            self.assertNotIn('stage_in_', out.read_text())
