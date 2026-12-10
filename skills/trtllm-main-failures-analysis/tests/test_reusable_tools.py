"""Verify both skill distributions work without the Slack bot package."""
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize('distribution', ['skills', 'codex_skills'])
def test_scripts_work_from_standalone_skill_copy(tmp_path, distribution):
    source = ROOT / distribution / 'trtllm-main-failures-analysis/scripts'
    scripts = tmp_path / 'standalone skill' / 'scripts'
    shutil.copytree(source, scripts, ignore=shutil.ignore_patterns('__pycache__'))
    for name in ['slack_message_preview.py', 'github_evidence.py', 'inspect_repair_bot.py']:
        result = subprocess.run([sys.executable, str(scripts / name), '--help'],
                                cwd=tmp_path, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        assert 'slack_bot' not in (scripts / name).read_text()
    groups = tmp_path / 'groups.json'
    groups.write_text(json.dumps({'groups': [{'group_id': 'G1', 'members': [
        {'entity_name': 'dir/test_one.py::test_method[False/True]'}]}]}))
    original = '*G1. Error*\n• *Category:* Unresolved\n• *Action:* investigate\n'
    message = tmp_path / 'message.md'
    message.write_text(original)
    output = tmp_path / 'new message.md'
    result = subprocess.run([sys.executable, str(scripts / 'slack_message_preview.py'),
        '--groups-json', str(groups), '--message-file', str(message), '--out', str(output)],
        cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert '• *Cases:* test_one.py::test_method[False/True]' in output.read_text()
    assert message.read_text() == original


@pytest.mark.parametrize('distribution', ['skills', 'codex_skills'])
def test_inspector_refuses_write_endpoints_without_network(distribution, monkeypatch):
    path = ROOT / distribution / 'trtllm-main-failures-analysis/scripts/inspect_repair_bot.py'
    spec = importlib.util.spec_from_file_location('inspector', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, 'urlopen', lambda *_: pytest.fail('Must not access a write endpoint'))
    for endpoint in ['/api/fix', '/api/runs/1/cancel', '/api/runs/1/monitor']:
        with pytest.raises(ValueError, match='read-only'):
            module.request_json('https://repair/v2', endpoint, {})
