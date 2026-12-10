"""CI-gated Merge when ready for verified, tracked main-branch waive PRs."""
from __future__ import annotations

import importlib
import json
import re
from urllib.request import Request, urlopen

from .skill_scripts import load_skill_script

QUERY = '''query($number:Int!) {
  repository(owner:"NVIDIA",name:"TensorRT-LLM") {
    squashMergeAllowed mergeCommitAllowed rebaseMergeAllowed
    pullRequest(number:$number) {
      id state mergedAt isDraft baseRefName headRefOid mergeStateStatus
      autoMergeRequest { enabledAt }
      files(first:100) { nodes { path } pageInfo { hasNextPage } }
      commits(last:1) { nodes { commit { oid statusCheckRollup {
        state contexts(first:100) { nodes {
          __typename
          ... on CheckRun { name status conclusion }
          ... on StatusContext { context state }
        } pageInfo { hasNextPage } }
      } } } }
    }
  }
}'''


class WaivePRMerger:
    def __init__(self, graphql=None):
        self.graphql = graphql or self._graphql

    @staticmethod
    def _graphql(query, variables):
        load_skill_script('github_evidence')  # Install shared credential helper path.
        token = importlib.import_module('github_config').load_token()
        if not token:
            raise ValueError('GitHub credentials required for waive PR auto-merge')
        request = Request('https://api.github.com/graphql',
            data=json.dumps({'query': query, 'variables': variables}).encode(),
            headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json',
                     'Accept': 'application/vnd.github+json', 'User-Agent': 'trtllm-ci-analysis'},
            method='POST')
        with urlopen(request, timeout=30) as response:
            payload = json.load(response)
        if payload.get('errors'):
            raise ValueError('; '.join(item.get('message', 'GitHub GraphQL error') for item in payload['errors']))
        return payload['data']

    def check(self, record):
        match = re.fullmatch(r'https://github\.com/NVIDIA/TensorRT-LLM/pull/([1-9][0-9]*)', record['url'])
        if not match or record.get('scope_verified') is not True:
            return {'status': 'unverified_scope'}
        repo = self.graphql(QUERY, {'number': int(match[1])})['repository']
        pr = repo['pullRequest']
        if pr['state'] == 'MERGED':
            return {'status': 'merged', 'merged': True, 'merged_at': pr['mergedAt']}
        if pr['state'] != 'OPEN' or pr['isDraft'] or pr['baseRefName'] != 'main':
            return {'status': 'not_ready'}
        if pr.get('autoMergeRequest'):
            return {'status': 'enabled', 'merge_status': 'Merge when ready', 'head_sha': pr['headRefOid']}
        files = pr['files']
        if files['pageInfo']['hasNextPage'] or not files['nodes'] or any(
                item['path'] != 'tests/integration/test_lists/waives.txt' for item in files['nodes']):
            return {'status': 'not_waive_only'}
        commits = pr['commits']['nodes']
        commit = commits[-1]['commit'] if commits else {}
        rollup = commit.get('statusCheckRollup') or {}
        contexts = rollup.get('contexts') or {}
        checks = contexts.get('nodes') or []
        passed = lambda c: (c.get('state') == 'SUCCESS' if c.get('__typename') == 'StatusContext'
                            else c.get('status') == 'COMPLETED' and c.get('conclusion') in {'SUCCESS', 'NEUTRAL', 'SKIPPED'})
        # Require a positive, complete current-head signal. GitHub still enforces
        # required checks, reviews and branch/queue rules when merging.
        if (commit.get('oid') != pr['headRefOid'] or rollup.get('state') != 'SUCCESS'
                or not checks or contexts.get('pageInfo', {}).get('hasNextPage', True)
                or not all(passed(c) for c in checks)
                or not any(c.get('state') == 'SUCCESS' or c.get('conclusion') == 'SUCCESS' for c in checks)):
            return {'status': 'waiting_for_ci', 'head_sha': pr['headRefOid']}
        method = next((name for name, field in [('SQUASH', 'squashMergeAllowed'),
                       ('MERGE', 'mergeCommitAllowed'), ('REBASE', 'rebaseMergeAllowed')] if repo.get(field)), None)
        if not method:
            return {'status': 'no_merge_method'}
        inputs = {'pullRequestId': pr['id'], 'expectedHeadOid': pr['headRefOid'], 'mergeMethod': method}
        if pr['mergeStateStatus'] == 'CLEAN':
            operation, typename = 'mergePullRequest', 'MergePullRequestInput'
        else:
            operation, typename = 'enablePullRequestAutoMerge', 'EnablePullRequestAutoMergeInput'
        mutation = f'''mutation($input:{typename}!) {{ {operation}(input:$input) {{
          pullRequest {{ id state mergedAt autoMergeRequest {{ enabledAt }} }}
        }} }}'''
        result = self.graphql(mutation, {'input': inputs})[operation]['pullRequest']
        if result['state'] == 'MERGED':
            return {'status': 'merged', 'merged': True, 'merged_at': result['mergedAt']}
        if not result.get('autoMergeRequest'):
            raise ValueError('GitHub did not confirm Merge when ready')
        return {'status': 'enabled', 'merge_status': 'Merge when ready', 'head_sha': pr['headRefOid']}
