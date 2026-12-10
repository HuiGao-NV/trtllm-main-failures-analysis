import fcntl
import json
from pathlib import Path

import pytest

from slack_bot.config import Settings
from slack_bot.tools import audit_scripts, main, preview_message


def test_preview_message_retains_findings_and_handles_slashes_inside_parameters():
    groups = {'groups': [{'group_id': 'G1', 'members': [
        {'entity_name': 'path/to/test_example.py::test_case[False/True]'}]}]}
    source = '*Round*\n*G1. Example*\n• *Category:* Unresolved\n• *Action:* capture stacks\n_Report:_ path\n'
    updated, _ = preview_message(source, groups)
    assert '• *Cases:* test_example.py::test_case[False/True]' in updated
    assert '• *Category:* Unresolved' in updated and '• *Action:* capture stacks' in updated
    assert source == updated.replace('• *Cases:* test_example.py::test_case[False/True]\n', '')


def test_preview_replaces_old_line_and_caps_at_400():
    groups = {'groups': [{'group_id': 'G1', 'members': [{'entity_name': 'test_' + 'a' * 600}]}]}
    updated, index = preview_message('*G1. Error*\n• *Cases:* stale_name\nReason stays\n', groups)
    assert 'stale_name' not in updated
    assert len(index['groups'][0]['case_names_preview']) == 400
    assert index['groups'][0]['case_names_preview'].endswith('…')


def test_preview_refuses_over_budget_without_writing_output(tmp_path):
    index = tmp_path / 'groups.json'
    index.write_text(json.dumps({'groups': [{'group_id': 'G1', 'members': [{'entity_name': 'a' * 400}]}]}))
    source = tmp_path / 'message.md'
    source.write_text('*G1. Error*\n' + 'x' * 3200)
    output = tmp_path / 'out.md'
    with pytest.raises(ValueError, match='3500'):
        main(['preview-message', '--groups-json', str(index), '--message-file', str(source), '--out', str(output)])
    assert not output.exists()


def test_preview_rejects_missing_members_and_duplicate_blocks():
    with pytest.raises(ValueError, match='member'):
        preview_message('*G1. Error*', {'groups': [{'group_id': 'G1', 'members': []}]})
    with pytest.raises(ValueError, match='exactly one'):
        preview_message('*G1. Error*\n*G1. Duplicate*', {'groups': [
            {'group_id': 'G1', 'members': [{'entity_name': 'test_a'}]}]})


def test_audit_hashes_files_without_executing_and_skips_symlinks(tmp_path):
    source = tmp_path / 'helper.py'
    source.write_text("raise RuntimeError('Do not execute')\n")
    (tmp_path / 'alias.py').symlink_to(source)
    folder = tmp_path / '__pycache__'
    folder.mkdir()
    (folder / 'ignored.py').write_text('x=1')
    report = audit_scripts([tmp_path, source])
    assert report['script_count'] == 1 and report['unique_content_count'] == 1
    assert len(report['records'][0]['sha256']) == 64


def test_log_export_never_constructs_backend_or_modifies_saved_status(tmp_path, monkeypatch):
    from slack_bot import config, repair_tracking
    monkeypatch.setattr(config, 'load_settings', lambda: Settings('', '', output_dir=tmp_path))
    monkeypatch.setattr(repair_tracking, 'RepairBackend', lambda *_: pytest.fail('Must not query APIs'))
    source = tmp_path / 'state.json'
    contents = json.dumps({'version': 1, 'bugs': {'77': {'bug_id': '77', 'is_open': True,
        'status': 'open', 'cases': [{'entity_name': 'case', 'platform': 'CPU'}]}}})
    source.write_text(contents)
    output = tmp_path / 'export'
    main(['repair-log', '--state-json', str(source), '--out-dir', str(output)])
    report = json.loads((output / 'nvbug_repair_requests_log.json').read_text())
    assert report['mode'] == 'logging-only' and report['records'][0]['would_trigger'] is True
    assert source.read_text() == contents
    with open(str(source) + '.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(SystemExit):
            main(['repair-log', '--state-json', str(source), '--out-dir', str(output)])


def test_repair_inspection_calls_only_read_endpoints(tmp_path, monkeypatch):
    from slack_bot import config, tools
    monkeypatch.setattr(config, 'load_settings', lambda: Settings('', '', repair_api_url='https://repair/v2'))
    helper = tools.load_skill_script('inspect_repair_bot')
    calls = []
    def request(base, path, payload=None, timeout=120):
        calls.append(path)
        if path == '/api/search':
            return {'bugs': [{'id': '77', 'state': 'open'}]}
        return {'ok': True}
    monkeypatch.setattr(helper, 'request_json', request)
    class Response:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def read(self): return b'<html>Saved evidence</html>'
    monkeypatch.setattr(helper, 'urlopen', lambda *args, **kwargs: Response())
    main(['repair-inspect', '--out-dir', str(tmp_path), '--bug', '77'])
    assert calls == ['/api/health', '/api/runs', '/api/search']
    assert (tmp_path / 'app.js').exists() and (tmp_path / 'bug-77.json').exists()


def test_github_get_uses_relative_path_and_saves_raw_response(tmp_path, monkeypatch):
    import io
    import urllib.request
    from slack_bot import config
    monkeypatch.setattr(config, 'load_settings', lambda: Settings('', ''))
    calls = []
    def github(request, **kwargs):
        calls.append((request.full_url, request.get_method()))
        return io.BytesIO(b'{"number":123,"state":"open"}')
    monkeypatch.setattr(urllib.request, 'urlopen', github)
    output = tmp_path / 'pr.json'
    main(['github-get', '--path', 'repos/NVIDIA/TensorRT-LLM/pulls/123', '--out', str(output)])
    assert calls == [('https://api.github.com/repos/NVIDIA/TensorRT-LLM/pulls/123', 'GET')]
    assert json.loads(output.read_text())['number'] == 123
    with pytest.raises(ValueError):
        main(['github-get', '--path', 'https://other.example/api', '--out', str(output)])
    assert len(calls) == 1
