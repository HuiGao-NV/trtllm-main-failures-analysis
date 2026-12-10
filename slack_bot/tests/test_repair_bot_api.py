import pytest
from slack_bot.repair_bot_api import RepairBotAPI, RepairPreflightError


def client(monkeypatch, run=None, state='open', queued=True):
    api = RepairBotAPI('https://repair/v2')
    calls = []
    def request(path, payload=None):
        calls.append((path, payload))
        if path == '/api/search':
            return {'bugs': [{'id': '77', 'title': 'CI failure', 'severity': '3-Functionality', 'state': state, 'run': run}]}
        return {'results': [{'bug_id': '77', 'queued': queued, 'run_id': 123}]}
    monkeypatch.setattr(api, 'request', request)
    return api, calls


def test_trigger_matches_search_page_payload_and_uses_codex(monkeypatch):
    api, calls = client(monkeypatch)
    result = api.trigger({'bug_id': '77', 'idempotency_key': 'key'})
    assert result['accepted'] is True and result['run_id'] == 123
    path, payload = calls[-1]
    assert path == '/api/fix' and payload['bug_ids'] == ['77']
    assert payload['monitor'] is False
    assert payload['fixer']['backend'] == payload['reviewer']['backend'] == 'codex'


def test_outside_trtllm_is_terminal_and_is_not_requeued(monkeypatch):
    api, calls = client(monkeypatch, run={'id': 5, 'status': 'outside_trtllm'})
    assert not api.active({'id': 5, 'status': 'outside_trtllm'})
    with pytest.raises(RepairPreflightError, match='external owner'):
        api.trigger({'bug_id': '77', 'idempotency_key': 'key'})
    assert [path for path, _ in calls] == ['/api/search']


@pytest.mark.parametrize('run', [{'id': 5, 'status': 'queued'}, {'id': 5, 'status': 'running'},
    {'id': 5, 'status': 'awaiting_decision'}, {'id': 5, 'status': 'monitoring'},
    {'id': 5, 'status': 'success', 'prs': [{'state': 'open'}]}])
def test_existing_active_run_or_open_pr_is_not_requeued(monkeypatch, run):
    api, calls = client(monkeypatch, run=run)
    assert api.trigger({'bug_id': '77', 'idempotency_key': 'key'})['existing_run']
    assert [p for p, _ in calls] == ['/api/search']


@pytest.mark.parametrize('state', ['closed', 'v2c', 'unknown'])
def test_non_open_bug_never_reaches_fix_endpoint(monkeypatch, state):
    api, calls = client(monkeypatch, state=state)
    with pytest.raises(RepairPreflightError, match='not open'):
        api.trigger({'bug_id': '77', 'idempotency_key': 'key'})
    assert all(path != '/api/fix' for path, _ in calls)


def test_unconfirmed_queue_result_is_not_retried(monkeypatch):
    api, calls = client(monkeypatch, queued=False)
    with pytest.raises(ValueError, match='not queued'):
        api.trigger({'bug_id': '77', 'idempotency_key': 'key'})
    assert sum(path == '/api/fix' for path, _ in calls) == 1


def test_missing_search_row_and_bad_id_remain_unknown(monkeypatch):
    api = RepairBotAPI('https://repair/v2')
    monkeypatch.setattr(api, 'request', lambda *args: {'bugs': []})
    with pytest.raises(ValueError):
        api.lookup('77')
    with pytest.raises(ValueError):
        api.lookup('77/../../other')


def test_prime_uses_cached_states_and_refuses_stale_open_values(monkeypatch):
    import time
    api = RepairBotAPI('https://repair/v2')
    calls = []
    def request(path, payload=None):
        calls.append(path)
        if path == '/api/runs':
            return {'runs': [{'id': 1, 'bug_id': '77', 'status': 'running', 'title': 'Known bug'}]}
        return {'states': {'77': {'state': 'open', 'action': 'open', 'checked_at': time.time()},
                           '88': {'state': 'open', 'checked_at': time.time() - 4000}}}
    monkeypatch.setattr(api, 'request', request)
    api.prime(['77', '88', '99'])
    assert api.lookup('77')['state'] == 'open'
    assert api.lookup('77')['run']['id'] == 1
    assert api.lookup('88')['state'] == api.lookup('99')['state'] == 'unknown'
    assert calls == ['/api/runs', '/api/bug-states']
