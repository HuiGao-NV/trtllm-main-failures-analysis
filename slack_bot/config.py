"""Configuration for the CI-analysis Slack bot.

Everything comes from environment variables (loaded from ``slack_bot/.env`` if
present). The Slack bot token also falls back to the credentials file that
``skills/trtllm-main-failures-analysis/scripts/post_slack_message.py`` already
uses (``~/.config/slack/credentials.json`` -> ``{"bot_token": "xoxb-..."}``),
so an existing DM setup needs only the new ``xapp-`` app-level token.
"""
from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

BOT_DIR = Path(__file__).resolve().parent
REPO_ROOT = BOT_DIR.parent
DEFAULT_CREDS_PATH = Path.home() / ".config" / "slack" / "credentials.json"


def _load_dotenv(path: Path) -> None:
    """Tiny .env loader (KEY=VALUE, '#' comments, optional quotes). Values in
    the real environment win over the file."""
    if not path.exists():
        return
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def _tokens_from_file(path: Path) -> dict[str, str]:
    """``{"bot_token": "xoxb-...", "app_token": "xapp-..."}``; both keys optional."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return {k: str(v) for k, v in data.items() if isinstance(v, str)}


def _split(value: str) -> list[str]:
    return [v for v in value.replace(",", " ").split() if v]


@dataclass
class Settings:
    slack_bot_token: str
    slack_app_token: str
    repo_root: Path = REPO_ROOT
    skills_dir: Path = REPO_ROOT / "codex_skills"
    state_dir: Path = BOT_DIR / ".state"
    log_dir: Path = BOT_DIR / "out"
    codex_bin: str = "codex"
    codex_model: str = ""
    sandbox_mode: str = "workspace-write"
    approval_mode: str = "never"
    network_access: bool = True  # CI analysis queries internal HTTP services
    timeout_seconds: int = 3600
    fetch_timeout_seconds: int = 300  # /fetch runs fetch_failures.py directly
    max_concurrent: int = 2
    progress_interval: int = 60
    allowed_users: list[str] = field(default_factory=list)  # Slack user ids; empty = anyone
    default_skill: str = "trtllm-main-failures-analysis"
    main_break_check_enabled: bool = True
    main_break_check_interval: int = 600
    main_break_check_days: int = 1
    tracking_refresh_enabled: bool = True
    tracking_refresh_interval: int = 600
    waive_pr_auto_merge_enabled: bool = False
    repair_api_url: str = ""
    repair_dispatch_enabled: bool = False
    repair_dispatch_new_only: bool = False
    repair_enabled: bool = True
    repair_interval: int = 600
    repair_timeout_seconds: int = 120
    repair_command: list[str] = field(default_factory=list)
    subscribers_file: Path | None = None
    scrub_env_keys: list[str] = field(default_factory=lambda: ["CLAUDECODE", "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN"])
    output_dir: Path | None = None

    @property
    def case_tracking_history_path(self) -> Path:
        return self.analysis_output_dir / "case_tracking_history.json"

    @property
    def analysis_output_dir(self) -> Path:
        """Artifact base; relative paths are anchored to the analysis repo."""
        path = Path(self.output_dir).expanduser() if self.output_dir is not None else self.repo_root
        if not path.is_absolute():
            path = self.repo_root / path
        return path.resolve()

    @property
    def db_path(self) -> Path:
        return self.state_dir / "slack_bot.db"

    @property
    def main_break_state_path(self) -> Path:
        return self.state_dir / "main_break_processed.json"

    @property
    def main_break_snapshot_path(self) -> Path:
        return self.state_dir / "main_break_current.json"

    @property
    def main_break_subscribers_path(self) -> Path:
        return self.subscribers_file or self.repo_root / "slack_bot" / "subscribers.json"


def load_settings(env_file: Path | None = None) -> Settings:
    _load_dotenv(env_file or BOT_DIR / ".env")
    creds = _tokens_from_file(Path(os.environ.get("SLACK_CREDENTIALS_FILE", DEFAULT_CREDS_PATH)))
    bot_token = os.environ.get("SLACK_BOT_TOKEN") or creds.get("bot_token", "")
    app_token = os.environ.get("SLACK_APP_TOKEN") or creds.get("app_token", "")
    repo_root = Path(os.environ.get("CI_ANALYSIS_REPO", REPO_ROOT)).expanduser().resolve()
    skills_dir = Path(os.environ.get("CI_ANALYSIS_SKILLS_DIR", repo_root / "codex_skills")).expanduser()
    if not skills_dir.is_absolute():
        skills_dir = repo_root / skills_dir
    sandbox_mode = os.environ.get("CODEX_SANDBOX_MODE", "workspace-write")
    if sandbox_mode not in {"read-only", "workspace-write", "danger-full-access"}:
        raise ValueError("CODEX_SANDBOX_MODE must be read-only, workspace-write or danger-full-access")
    approval_mode = os.environ.get("CODEX_APPROVAL_MODE", "never")
    if approval_mode not in {"auto-review", "never"}:
        raise ValueError("CODEX_APPROVAL_MODE must be auto-review or never")
    if approval_mode == "auto-review" and sandbox_mode != "workspace-write":
        raise ValueError("CODEX_APPROVAL_MODE=auto-review requires CODEX_SANDBOX_MODE=workspace-write")
    codex_bin = os.environ.get("CODEX_BIN") or shutil.which("codex")
    if not codex_bin:
        local_bin = Path.home() / ".local" / "bin" / "codex"
        codex_bin = str(local_bin) if local_bin.is_file() else "codex"
    repair_command = json.loads(os.environ.get("SLACK_BOT_REPAIR_COMMAND_JSON", "[]"))
    if not isinstance(repair_command, list) or any(not isinstance(part, str) or not part for part in repair_command):
        raise ValueError("SLACK_BOT_REPAIR_COMMAND_JSON must be a JSON array of nonempty command arguments")
    repair_interval = int(os.environ.get("SLACK_BOT_REPAIR_INTERVAL", "600"))
    repair_timeout = int(os.environ.get("SLACK_BOT_REPAIR_TIMEOUT", "120"))
    if repair_interval <= 0 or repair_timeout <= 0:
        raise ValueError("Repair interval and timeout must be positive")
    return Settings(
        slack_bot_token=bot_token,
        slack_app_token=app_token,
        output_dir=Path(os.environ["CI_ANALYSIS_OUTPUT_DIR"])
        if os.environ.get("CI_ANALYSIS_OUTPUT_DIR") else None,
        repo_root=repo_root,
        skills_dir=skills_dir.resolve(),
        state_dir=Path(os.environ.get("SLACK_BOT_STATE_DIR", BOT_DIR / ".state")),
        log_dir=Path(os.environ.get("SLACK_BOT_LOG_DIR", BOT_DIR / "out")),
        codex_bin=str(Path(codex_bin).expanduser()),
        codex_model=os.environ.get("CODEX_MODEL", ""),
        sandbox_mode=sandbox_mode,
        approval_mode=approval_mode,
        network_access=os.environ.get("CODEX_NETWORK_ACCESS", "true").lower() in ("1", "true", "yes", "on"),
        timeout_seconds=int(os.environ.get("CODEX_TIMEOUT_SECONDS", "3600")),
        fetch_timeout_seconds=int(os.environ.get("SLACK_BOT_FETCH_TIMEOUT", "300")),
        max_concurrent=int(os.environ.get("SLACK_BOT_MAX_CONCURRENT", "2")),
        progress_interval=int(os.environ.get("SLACK_BOT_PROGRESS_INTERVAL", "60")),
        allowed_users=_split(os.environ.get("SLACK_BOT_ALLOWED_USERS", "")),
        default_skill=os.environ.get("SLACK_BOT_DEFAULT_SKILL", "trtllm-main-failures-analysis"),
        main_break_check_enabled=os.environ.get("SLACK_BOT_MAIN_BREAK_CHECK_ENABLED", "true").lower() in ("1", "true", "yes", "on"),
        main_break_check_interval=int(os.environ.get("SLACK_BOT_MAIN_BREAK_CHECK_INTERVAL", "600")),
        main_break_check_days=int(os.environ.get("SLACK_BOT_MAIN_BREAK_CHECK_DAYS", "1")),
        tracking_refresh_enabled=os.environ.get("SLACK_BOT_TRACKING_REFRESH_ENABLED", "true").lower() in ("1", "true", "yes", "on"),
        tracking_refresh_interval=int(os.environ.get("SLACK_BOT_TRACKING_REFRESH_INTERVAL", "600")),
        waive_pr_auto_merge_enabled=os.environ.get("SLACK_BOT_WAIVE_PR_AUTO_MERGE_ENABLED", "false").lower() in ("1", "true", "yes", "on"),
        repair_enabled=os.environ.get("SLACK_BOT_REPAIR_ENABLED", "true").lower() in ("1", "true", "yes", "on"),
        repair_dispatch_enabled=os.environ.get("SLACK_BOT_REPAIR_DISPATCH_ENABLED", "false").lower() in ("1", "true", "yes", "on"),
        repair_dispatch_new_only=os.environ.get("SLACK_BOT_REPAIR_DISPATCH_NEW_ONLY", "false").lower() in ("1", "true", "yes", "on"),
        repair_api_url=os.environ.get("SLACK_BOT_REPAIR_API_URL", "").rstrip("/"),
        repair_interval=repair_interval,
        repair_timeout_seconds=repair_timeout,
        repair_command=repair_command,
        subscribers_file=Path(os.environ["SLACK_BOT_SUBSCRIBERS_FILE"]).expanduser().resolve()
        if os.environ.get("SLACK_BOT_SUBSCRIBERS_FILE") else None,
    )
