import importlib.util
import io
import json
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode

import pytest


ROOT = Path(__file__).resolve().parents[3]
VISIBILITY_ERROR = 'The listed users and repositories cannot be searched either because the resources do not exist or you do not have permission to view them.'


@pytest.fixture(params=['skills', 'codex_skills'])
def github(request, monkeypatch):
    path = ROOT / request.param / 'trtllm-main-failures-analysis/scripts/github_config.py'
    spec = importlib.util.spec_from_file_location('github_search_test', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, 'load_token', lambda: 'test-secret')
    return module


def failure(request, code=422, message=VISIBILITY_ERROR):
    return HTTPError(request.full_url, code, 'Unprocessable Entity', {},
                     io.BytesIO(json.dumps({'message': 'Validation Failed',
                                           'errors': [{'message': message}]}).encode()))


def test_public_search_visibility_rejection_retries_without_token(github, monkeypatch):
    calls = []
    def urlopen(request, timeout):
        calls.append(request)
        if '/repos/' in request.full_url:
            return io.BytesIO(b'{"private": false}')
        if request.has_header('Authorization'):
            raise failure(request)
        return io.BytesIO(b'{"total_count": 1, "items": [{"number": 7}]}')
    monkeypatch.setattr('urllib.request.urlopen', urlopen)
    path = 'search/issues?' + urlencode({'q': 'repo:NVIDIA/TensorRT-LLM is:pr "KVCacheLayerSpec"'})
    assert github.read_github_json(path)['items'] == [{'number': 7}]
    assert len(calls) == 3
    assert calls[0].full_url == calls[2].full_url
    assert calls[1].has_header('Authorization')
    assert not calls[2].has_header('Authorization')


def test_private_repository_does_not_retry_anonymously(github, monkeypatch):
    calls = []
    def urlopen(request, timeout):
        calls.append(request)
        if '/repos/' in request.full_url:
            return io.BytesIO(b'{"private": true}')
        raise failure(request)
    monkeypatch.setattr('urllib.request.urlopen', urlopen)
    with pytest.raises(HTTPError) as caught:
        github.read_github_json('search/issues?' + urlencode({'q': 'repo:owner/private is:pr'}))
    assert len(calls) == 2
    assert VISIBILITY_ERROR in str(caught.value)
    assert 'test-secret' not in str(caught.value)


@pytest.mark.parametrize('path,code,message', [
    ('search/issues?q=repo:owner/repo', 422, 'Invalid date syntax'),
    ('search/issues?q=repo:owner/repo', 403, 'Rate limit exceeded'),
    ('search/code?q=repo:owner/repo', 422, VISIBILITY_ERROR),
    ('search/issues?q=is:pr', 422, VISIBILITY_ERROR),
])
def test_other_errors_keep_details_without_anonymous_retry(github, monkeypatch, path, code, message):
    calls = []
    def urlopen(request, timeout):
        calls.append(request)
        raise failure(request, code, message)
    monkeypatch.setattr('urllib.request.urlopen', urlopen)
    with pytest.raises(HTTPError) as caught:
        github.read_github_json(path)
    assert len(calls) == 1
    assert caught.value.api_path == path
    assert message in str(caught.value)
    assert message in caught.value.read().decode()


def test_evidence_cli_saves_failed_request_details(tmp_path, monkeypatch):
    scripts = ROOT / 'codex_skills/trtllm-main-failures-analysis/scripts'
    monkeypatch.syspath_prepend(str(scripts))
    spec = importlib.util.spec_from_file_location('github_evidence_test', scripts / 'github_evidence.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    def fail(*_):
        error = HTTPError('https://api.github.com/search/issues', 422, 'Validation Failed', {}, None)
        error.response_body = '{"message": "Validation Failed"}'
        raise error
    monkeypatch.setattr(module, 'github_get', fail)
    output = tmp_path / 'evidence.json'
    assert module.main(['--path', 'search/issues?q=bad', '--out', str(output)]) == 1
    data = json.loads(output.read_text())['error']
    assert data['status'] == 422
    assert data['path'] == 'search/issues?q=bad'
    assert 'Validation Failed' in data['response']
