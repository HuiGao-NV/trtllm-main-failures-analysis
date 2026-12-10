import json
from pathlib import Path

import pytest

from slack_bot.config import load_settings


@pytest.mark.parametrize("value", [None, "", "results with spaces", "~/analysis results"])
def test_output_directory_settings(tmp_path, monkeypatch, value):
    monkeypatch.setenv("CI_ANALYSIS_REPO", str(tmp_path))
    if value is None:
        monkeypatch.delenv("CI_ANALYSIS_OUTPUT_DIR", raising=False)
    else:
        monkeypatch.setenv("CI_ANALYSIS_OUTPUT_DIR", value)
    settings = load_settings(env_file=tmp_path / "missing.env")
    expected = (Path(value).expanduser() if value else tmp_path)
    if not expected.is_absolute():
        expected = tmp_path / expected
    assert settings.analysis_output_dir == expected.resolve()


def test_output_directory_from_dotenv(tmp_path, monkeypatch):
    monkeypatch.delenv("CI_ANALYSIS_OUTPUT_DIR", raising=False)
    dest = tmp_path / "external results"
    env_file = tmp_path / ".env"
    env_file.write_text(f'CI_ANALYSIS_OUTPUT_DIR="{dest}"\n')
    assert load_settings(env_file).analysis_output_dir == dest


def test_tokens_from_credentials_file(tmp_path, monkeypatch):
    creds = tmp_path / "credentials.json"
    creds.write_text(json.dumps({"bot_token": "xoxb-file", "app_token": "xapp-file"}))
    for k in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SLACK_CREDENTIALS_FILE", str(creds))
    s = load_settings(env_file=tmp_path / "nonexistent.env")
    assert s.slack_bot_token == "xoxb-file" and s.slack_app_token == "xapp-file"


def test_env_overrides_file_and_dotenv_fills_gaps(tmp_path, monkeypatch):
    creds = tmp_path / "credentials.json"
    creds.write_text(json.dumps({"bot_token": "xoxb-file", "app_token": "xapp-file"}))
    monkeypatch.setenv("SLACK_CREDENTIALS_FILE", str(creds))
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-env")
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("CODEX_TIMEOUT_SECONDS", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text('CODEX_TIMEOUT_SECONDS="120"\n# comment\nSLACK_APP_TOKEN=xapp-dotenv\n')
    s = load_settings(env_file=env_file)
    assert s.slack_app_token == "xapp-env"  # real env wins over .env
    assert s.slack_bot_token == "xoxb-file"
    assert s.timeout_seconds == 120


def test_missing_everything_is_empty(tmp_path, monkeypatch):
    for k in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SLACK_CREDENTIALS_FILE", str(tmp_path / "nope.json"))
    s = load_settings(env_file=tmp_path / "nonexistent.env")
    assert s.slack_bot_token == "" and s.slack_app_token == ""


def test_periodic_check_settings(tmp_path, monkeypatch):
    for key in ("SLACK_BOT_MAIN_BREAK_CHECK_ENABLED", "SLACK_BOT_MAIN_BREAK_CHECK_INTERVAL", "SLACK_BOT_MAIN_BREAK_CHECK_DAYS"):
        monkeypatch.delenv(key, raising=False)
    s = load_settings(env_file=tmp_path / "nonexistent.env")
    assert s.main_break_check_enabled and s.main_break_check_interval == 600
    assert s.main_break_check_days == 1
    assert s.main_break_state_path == s.state_dir / "main_break_processed.json"
    monkeypatch.setenv("SLACK_BOT_MAIN_BREAK_CHECK_ENABLED", "false")
    monkeypatch.setenv("SLACK_BOT_MAIN_BREAK_CHECK_INTERVAL", "60")
    monkeypatch.setenv("SLACK_BOT_MAIN_BREAK_CHECK_DAYS", "7")
    s = load_settings(env_file=tmp_path / "nonexistent.env")
    assert not s.main_break_check_enabled
    assert s.main_break_check_interval == 60 and s.main_break_check_days == 7


def test_subscriber_file_settings(tmp_path, monkeypatch):
    monkeypatch.delenv('SLACK_BOT_SUBSCRIBERS_FILE', raising=False)
    monkeypatch.setenv('CI_ANALYSIS_REPO', str(tmp_path))
    s = load_settings(env_file=tmp_path / 'nonexistent.env')
    assert s.main_break_subscribers_path == tmp_path / 'slack_bot' / 'subscribers.json'
    custom = tmp_path / 'custom-subscribers.json'
    monkeypatch.setenv('SLACK_BOT_SUBSCRIBERS_FILE', str(custom))
    s = load_settings(env_file=tmp_path / 'nonexistent.env')
    assert s.main_break_subscribers_path == custom


def test_codex_configuration_and_skill_defaults(tmp_path, monkeypatch):
    monkeypatch.setenv("CI_ANALYSIS_REPO", str(tmp_path))
    monkeypatch.delenv("CI_ANALYSIS_SKILLS_DIR", raising=False)
    monkeypatch.setenv("CODEX_BIN", "~/custom-bin/codex")
    monkeypatch.setenv("CODEX_MODEL", "test-model")
    monkeypatch.setenv("CODEX_SANDBOX_MODE", "workspace-write")
    monkeypatch.setenv("CODEX_NETWORK_ACCESS", "false")
    s = load_settings(tmp_path / "missing.env")
    assert s.skills_dir == tmp_path / "codex_skills"
    assert s.codex_bin == str(Path.home() / "custom-bin/codex")
    assert s.codex_model == "test-model" and s.sandbox_mode == "workspace-write"
    assert not s.network_access


def test_invalid_sandbox_setting_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_SANDBOX_MODE", "invalid")
    with pytest.raises(ValueError, match="CODEX_SANDBOX_MODE"):
        load_settings(tmp_path / "missing.env")


def test_auto_review_config_requires_workspace_sandbox(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_APPROVAL_MODE", "auto-review")
    monkeypatch.setenv("CODEX_SANDBOX_MODE", "workspace-write")
    assert load_settings(tmp_path / "missing.env").approval_mode == "auto-review"
    monkeypatch.setenv("CODEX_SANDBOX_MODE", "read-only")
    with pytest.raises(ValueError, match="requires"):
        load_settings(tmp_path / "missing.env")


def test_invalid_approval_mode_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_APPROVAL_MODE", "invalid")
    with pytest.raises(ValueError, match="CODEX_APPROVAL_MODE"):
        load_settings(tmp_path / "missing.env")


def test_tracking_refresh_settings(tmp_path, monkeypatch):
    monkeypatch.setenv('SLACK_BOT_TRACKING_REFRESH_ENABLED', 'false')
    monkeypatch.setenv('SLACK_BOT_TRACKING_REFRESH_INTERVAL', '900')
    settings = load_settings(tmp_path / 'missing.env')
    assert not settings.tracking_refresh_enabled
    assert settings.tracking_refresh_interval == 900


def test_new_bug_repair_dispatch_configuration(tmp_path, monkeypatch):
    monkeypatch.setenv('SLACK_BOT_REPAIR_DISPATCH_ENABLED', 'true')
    monkeypatch.setenv('SLACK_BOT_REPAIR_DISPATCH_NEW_ONLY', 'true')
    settings = load_settings(tmp_path / 'missing.env')
    assert settings.repair_dispatch_enabled and settings.repair_dispatch_new_only


def test_waive_pr_auto_merge_configuration(tmp_path, monkeypatch):
    monkeypatch.setenv('SLACK_BOT_WAIVE_PR_AUTO_MERGE_ENABLED', 'true')
    assert load_settings(tmp_path / 'missing.env').waive_pr_auto_merge_enabled
