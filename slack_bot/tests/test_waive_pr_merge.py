import copy

import pytest

from slack_bot.waive_pr_merge import WaivePRMerger

URL = 'https://github.com/NVIDIA/TensorRT-LLM/pull/123'
RECORD = {'url': URL, 'scope_verified': True}


def setup():
    pr = {'id': 'PR_123', 'state': 'OPEN', 'mergedAt': None, 'isDraft': False,
          'baseRefName': 'main', 'headRefOid': 'head1', 'mergeStateStatus': 'BLOCKED',
          'autoMergeRequest': None,
          'files': {'nodes': [{'path': 'tests/integration/test_lists/waives.txt'}],
                    'pageInfo': {'hasNextPage': False}},
          'commits': {'nodes': [{'commit': {'oid': 'head1', 'statusCheckRollup': {
              'state': 'SUCCESS', 'contexts': {'nodes': [
                  {'__typename': 'CheckRun', 'name': 'CI', 'status': 'COMPLETED', 'conclusion': 'SUCCESS'},
                  {'__typename': 'StatusContext', 'context': 'Jenkins', 'state': 'SUCCESS'}],
                  'pageInfo': {'hasNextPage': False}}}}}]}}
    calls = []
    def graphql(query, variables):
        calls.append((query, variables))
        if query.startswith('query'):
            return {'repository': {'squashMergeAllowed': True, 'mergeCommitAllowed': True,
                                   'rebaseMergeAllowed': True, 'pullRequest': pr}}
        operation = 'mergePullRequest' if 'mergePullRequest(' in query else 'enablePullRequestAutoMerge'
        merged = operation == 'mergePullRequest'
        return {operation: {'pullRequest': {'id': pr['id'], 'state': 'MERGED' if merged else 'OPEN',
            'mergedAt': '2026-12-07T10:00:00Z' if merged else None,
            'autoMergeRequest': None if merged else {'enabledAt': 'now'}}}}
    return WaivePRMerger(graphql), pr, calls


def test_passed_current_head_enables_merge_when_ready_with_head_guard():
    worker, _, calls = setup()
    result = worker.check(RECORD)
    assert result['merge_status'] == 'Merge when ready'
    assert len(calls) == 2
    assert calls[1][1]['input'] == {'pullRequestId': 'PR_123', 'expectedHeadOid': 'head1', 'mergeMethod': 'SQUASH'}
    assert 'enablePullRequestAutoMerge(' in calls[1][0]


def test_fully_ready_pr_uses_normal_merge_and_confirms_cleanup():
    worker, pr, calls = setup()
    pr['mergeStateStatus'] = 'CLEAN'
    result = worker.check(RECORD)
    assert result['merged'] and result['merged_at']
    assert 'mergePullRequest(' in calls[1][0]


@pytest.mark.parametrize('condition', ['failed', 'pending', 'empty', 'partial', 'old_head', 'all_skipped'])
def test_no_mutation_without_complete_passing_current_head_ci(condition):
    worker, pr, calls = setup()
    commit = pr['commits']['nodes'][0]['commit']
    rollup = commit['statusCheckRollup']
    if condition == 'failed':
        rollup['contexts']['nodes'][0]['conclusion'] = 'FAILURE'
    elif condition == 'pending':
        rollup['state'] = 'PENDING'
    elif condition == 'empty':
        rollup['contexts']['nodes'] = []
    elif condition == 'partial':
        rollup['contexts']['pageInfo']['hasNextPage'] = True
    elif condition == 'old_head':
        commit['oid'] = 'old_head'
    elif condition == 'all_skipped':
        rollup['contexts']['nodes'] = [{'__typename': 'CheckRun', 'status': 'COMPLETED', 'conclusion': 'SKIPPED'}]
    assert worker.check(RECORD)['status'] == 'waiting_for_ci'
    assert len(calls) == 1


@pytest.mark.parametrize('condition', ['draft', 'closed', 'base', 'files', 'partial_files', 'already_enabled', 'merged'])
def test_ineligible_or_already_handled_pr_never_mutates(condition):
    worker, pr, calls = setup()
    if condition == 'draft': pr['isDraft'] = True
    elif condition == 'closed': pr['state'] = 'CLOSED'
    elif condition == 'base': pr['baseRefName'] = 'release'
    elif condition == 'files': pr['files']['nodes'].append({'path': 'tensorrt_llm/main.py'})
    elif condition == 'partial_files': pr['files']['pageInfo']['hasNextPage'] = True
    elif condition == 'already_enabled': pr['autoMergeRequest'] = {'enabledAt': 'earlier'}
    elif condition == 'merged': pr.update(state='MERGED', mergedAt='earlier')
    worker.check(RECORD)
    assert len(calls) == 1


def test_unverified_scope_never_queries_github():
    worker, _, calls = setup()
    assert worker.check({'url': URL})['status'] == 'unverified_scope'
    assert worker.check({'url': 'https://github.com/other/repo/pull/123', 'scope_verified': True})['status'] == 'unverified_scope'
    assert calls == []


def test_mutation_failure_propagates_without_retry():
    worker, _, calls = setup()
    original = worker.graphql
    def changed_head(query, variables):
        if query.startswith('mutation'):
            calls.append((query, variables))
            raise ValueError('head changed')
        return original(query, variables)
    worker.graphql = changed_head
    with pytest.raises(ValueError, match='head changed'):
        worker.check(RECORD)
    assert len(calls) == 2
