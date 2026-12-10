import json
import sys
from pathlib import Path

import pytest

from slack_bot.agent import AgentRequest, build_command, build_prompt, build_system_prompt, child_env, parse_output, run_agent
from slack_bot.config import Settings


def _settings(tmp_path: Path, **kw) -> Settings:
    base = dict(
        slack_bot_token="xoxb-test", slack_app_token="xapp-test",
        repo_root=tmp_path, skills_dir=tmp_path / "codex_skills",
        state_dir=tmp_path / ".state", log_dir=tmp_path / "out", timeout_seconds=5,
    )
    base.update(kw)
    return Settings(**base)


def _events(text="hello **world**", session="sess-1"):
    return [
        {"type": "thread.started", "thread_id": session},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
        {"type": "turn.completed", "usage": {"input_tokens": 12, "output_tokens": 3}},
    ]


def _jsonl(events):
    return "\n".join(json.dumps(event) for event in events)


def test_build_prompt_prefixes_skill():
    assert build_prompt(AgentRequest(prompt="review x", skill="trtllm-main-failures-analysis")) == "$trtllm-main-failures-analysis review x"
    assert build_prompt(AgentRequest(prompt="plain q")) == "plain q"


@pytest.mark.parametrize("resume", [None, "abc-123"])
def test_build_command_flags(tmp_path, resume):
    s = _settings(tmp_path, codex_model="test-model", output_dir=tmp_path / "external results")
    req = AgentRequest(prompt="q", resume_session_id=resume)
    cmd = build_command(s, req, "SYS\nwith quotes: \"x\"")
    assert cmd[0] == "codex"
    assert cmd[cmd.index("--ask-for-approval") + 1] == "never"
    assert cmd[cmd.index("--sandbox") + 1] == "workspace-write"
    configs = [cmd[i + 1] for i, v in enumerate(cmd) if v == "--config"]
    assert 'developer_instructions="SYS\\nwith quotes: \\"x\\""' in configs
    assert "sandbox_workspace_write.network_access=true" in configs
    assert cmd[cmd.index("--model") + 1] == "test-model"
    assert cmd[cmd.index("--add-dir") + 1] == str(s.analysis_output_dir)
    assert cmd[cmd.index("exec") + 1:] == (["resume", resume] if resume else []) + ["--json", "-"]


def test_system_prompt_mentions_slack_rules_and_skills():
    sp = build_system_prompt(AgentRequest(prompt="q", slack_user="U1", slack_channel="C1", slack_thread_ts="1.2"), "- $a: b")
    assert "Do not publish to Confluence" in sp
    assert "- $a: b" in sp and "<@U1>" in sp


@pytest.mark.parametrize("resume", [None, "existing-session"])
def test_auto_review_command_uses_compatible_flags(tmp_path, resume):
    settings = _settings(tmp_path, approval_mode="auto-review")
    cmd = build_command(settings, AgentRequest("q", resume_session_id=resume), "SYS")
    assert "--approve-for-me" in cmd
    assert "--ask-for-approval" not in cmd and "--sandbox" not in cmd
    assert "--dangerously-bypass-approvals-and-sandbox" not in cmd
    assert cmd[cmd.index("exec") + 1:] == (["resume", resume] if resume else []) + ["--json", "-"]


def test_auto_review_prompt_preserves_review_boundary():
    assert "require_escalated" not in build_system_prompt(AgentRequest("q"), "")
    prompt = build_system_prompt(AgentRequest("q"), "", auto_review=True)
    assert "sandbox_permissions=require_escalated" in prompt
    assert "If review rejects" in prompt


def test_child_env_scrubs(tmp_path):
    env = child_env(_settings(tmp_path), {"CLAUDECODE": "1", "SLACK_BOT_TOKEN": "xoxb", "PATH": "/bin", "GITHUB_TOKEN": "gh"})
    assert "CLAUDECODE" not in env
    assert env["SLACK_BOT_TOKEN"] == "" and env["SLACK_APP_TOKEN"] == ""
    assert env["PATH"].startswith("/bin:") and env["GITHUB_TOKEN"] == "gh"


def test_parse_output_jsonl_excludes_tools_and_reasoning():
    events = _events()
    events[2:2] = [
        {"type": "item.completed", "item": {"type": "command_execution", "aggregated_output": "private tool output"}},
        {"type": "item.completed", "item": {"type": "reasoning", "text": "private reasoning"}},
    ]
    d = parse_output("startup noise\n" + _jsonl(events) + "\n{incomplete")
    assert d["result"] == "hello **world**" and d["session_id"] == "sess-1"
    assert d["num_turns"] == 1 and not d["is_error"]
    assert d["usage"]["input_tokens"] == 12
    assert d.get("total_cost_usd") is None


@pytest.mark.parametrize("events", [[], [{"type": "thread.started", "thread_id": "s"}], [{"type": "turn.completed"}]])
def test_incomplete_or_empty_output_is_not_success(events):
    assert parse_output(_jsonl(events))["is_error"]


@pytest.mark.parametrize("kind", ["error", "turn.failed"])
def test_parse_failure_events(kind):
    event = {"type": kind, "error": {"message": "Rate limit"}} if kind == "turn.failed" else {"type": kind, "message": "Rate limit"}
    d = parse_output(_jsonl(_events()[:3] + [event]))
    assert d["is_error"] and d["result"] == "Rate limit"


def test_recovered_stream_error_does_not_fail_completed_turn():
    assert not parse_output(_jsonl([{"type": "error", "message": "retrying"}] + _events()))["is_error"]


def _fake_codex(tmp_path: Path, body: str) -> str:
    script = tmp_path / "fake_codex.py"
    script.write_text(body)
    wrapper = tmp_path / "codex"
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} {script} \"$@\"\n")
    wrapper.chmod(0o755)
    return str(wrapper)


def test_run_agent_success_and_stdin(tmp_path):
    output = _jsonl(_events())
    bin_ = _fake_codex(tmp_path, f"import sys\nassert sys.stdin.read() == '$example analyze'\nprint({output!r})\n")
    res = run_agent(_settings(tmp_path, codex_bin=bin_), AgentRequest(prompt="analyze", skill="example"), log_path=tmp_path / "out" / "x.log")
    assert res.ok and res.text == "hello **world**" and res.session_id == "sess-1"
    assert res.cost_usd is None and res.num_turns == 1


def test_custom_destination_reaches_child_and_preserves_case_directory(tmp_path):
    destination = tmp_path / "external results"
    run_dir = destination / "2026-11-06" / "main-break-cases" / "case" / "attempt"
    output = _jsonl(_events("Saved", "custom"))
    bin_ = _fake_codex(tmp_path, '''import json, os, sys
from pathlib import Path
sys.stdin.read()
run_dir = Path(os.environ["RUN_DIR"])
assert run_dir.is_dir()
assert os.environ["CI_ANALYSIS_OUTPUT_DIR"] == str(run_dir.parents[3])
assert any(str(run_dir) in arg for arg in sys.argv if arg.startswith("developer_instructions="))
assert sys.argv[sys.argv.index("--add-dir") + 1] == os.environ["CI_ANALYSIS_OUTPUT_DIR"]
(run_dir / "evidence.json").write_text('{}')
(run_dir / "report.md").write_text('Saved analysis')
''' + f"print({output!r})\n")
    result = run_agent(
        _settings(tmp_path, codex_bin=bin_, output_dir=destination),
        AgentRequest(prompt="analyze", run_dir=run_dir), log_path=run_dir / "analysis.log",
    )
    assert result.ok, result.text
    assert (run_dir / "report.md").read_text() == "Saved analysis"
    assert (run_dir / "evidence.json").exists() and (run_dir / "analysis.log").exists()
    assert not list(tmp_path.glob("20??-??-??"))


def test_child_env_uses_configured_base_and_clears_stale_run_dir(tmp_path):
    env = child_env(_settings(tmp_path, output_dir=Path("results")), {"RUN_DIR": "/stale/run", "CI_ANALYSIS_OUTPUT_DIR": "/stale/base"})
    assert env["CI_ANALYSIS_OUTPUT_DIR"] == str(tmp_path / "results")
    assert "RUN_DIR" not in env


def test_resume_retains_session_id_when_cli_omits_thread_started(tmp_path):
    output = _jsonl(_events("follow-up")[1:])
    bin_ = _fake_codex(tmp_path, f"import sys\nassert 'resume' in sys.argv and 'existing' in sys.argv\nsys.stdin.read()\nprint({output!r})\n")
    res = run_agent(_settings(tmp_path, codex_bin=bin_), AgentRequest(prompt="next", resume_session_id="existing"))
    assert res.ok and res.session_id == "existing" and res.text == "follow-up"


def test_run_agent_error_exit(tmp_path):
    bin_ = _fake_codex(tmp_path, "import sys\nsys.stderr.write('boom\\n')\nsys.exit(2)\n")
    res = run_agent(_settings(tmp_path, codex_bin=bin_), AgentRequest(prompt="q"), log_path=tmp_path / "error.log")
    assert not res.ok and "code 2" in res.text and "boom" in res.text


def test_stderr_is_drained_while_running(tmp_path):
    output = _jsonl(_events())
    bin_ = _fake_codex(tmp_path, f"import sys\nsys.stdin.read()\nsys.stderr.write('x' * 200000 + '\\n')\nprint({output!r})\n")
    res = run_agent(_settings(tmp_path, codex_bin=bin_), AgentRequest(prompt="q"))
    assert res.ok and len(res.stderr_tail) <= 2000


def test_run_agent_timeout(tmp_path):
    bin_ = _fake_codex(tmp_path, "import time\ntime.sleep(30)\n")
    res = run_agent(_settings(tmp_path, codex_bin=bin_, timeout_seconds=1), AgentRequest(prompt="q"))
    assert res.timed_out and not res.ok and res.duration_s < 15


def test_run_agent_cancel(tmp_path):
    import threading
    bin_ = _fake_codex(tmp_path, "import time\ntime.sleep(30)\n")
    req = AgentRequest(prompt="q")
    threading.Timer(0.7, req.cancel.set).start()
    res = run_agent(_settings(tmp_path, codex_bin=bin_, timeout_seconds=20), req)
    assert res.cancelled and res.duration_s < 15


def test_missing_binary(tmp_path):
    res = run_agent(_settings(tmp_path, codex_bin="definitely-not-a-binary-xyz"), AgentRequest(prompt="q"))
    assert not res.ok and "not found" in res.text


def test_disk_full_from_tool_output_cleans_old_downloads_and_resumes(tmp_path):
    from slack_bot.tests.test_storage import download

    old = [download(tmp_path, f"2026-01-01/artifacts/{i}.zip", i) for i in range(4)]
    run_dir = tmp_path / "2026-11-11/current"
    active = download(run_dir, "artifacts/active.zip", 0)
    failure = _events("Download could not finish")
    failure.insert(2, {"type": "item.completed", "item": {
        "type": "command_execution", "exit_code": 1,
        "aggregated_output": "OSError: [Errno 28] No space left on device",
    }})
    success = _jsonl(_events("Report complete"))
    bin_ = _fake_codex(tmp_path, f'''import sys, time
from pathlib import Path
prompt = sys.stdin.read()
if "resume" in sys.argv:
    assert "sess-1" in sys.argv
    assert "Retry only failed or incomplete steps" in prompt
    assert Path({str(active)!r}).exists()
    print({success!r})
else:
    print({_jsonl(failure)!r}, flush=True)
    deadline = time.monotonic() + 4
    while Path({str(old[0])!r}).exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not Path({str(old[0])!r}).exists(), "streamed disk-full error was not handled while running"
''')
    result = run_agent(_settings(tmp_path, codex_bin=bin_), AgentRequest("analyze", run_dir=run_dir))
    assert result.ok and result.text == "Report complete"
    assert [p.exists() for p in old] == [False, False, True, True]
    assert active.exists()


def test_repeated_disk_full_does_not_keep_halving_downloads(tmp_path, monkeypatch):
    from slack_bot import agent
    from slack_bot.tests.test_storage import download

    old = [download(tmp_path, f"2026-01-01/artifacts/{i}.zip", i) for i in range(4)]
    calls = []
    def run_once(settings, req, summary, log_path, recovery):
        calls.append(req)
        return agent.AgentResult(True, "No space left on device", session_id="s1", disk_full=True)
    monkeypatch.setattr(agent, "_run_agent_once", run_once)
    result = run_agent(_settings(tmp_path), AgentRequest("analyze"))
    assert not result.ok and result.disk_full
    assert len(calls) == 2 and calls[1].resume_session_id == "s1"
    assert sum(p.exists() for p in old) == 2


def test_disk_full_without_eligible_downloads_reports_failure(tmp_path, monkeypatch):
    from slack_bot import agent
    calls = []
    def run_once(*args):
        calls.append(1)
        return agent.AgentResult(True, "No space left on device", disk_full=True)
    monkeypatch.setattr(agent, "_run_agent_once", run_once)
    result = run_agent(_settings(tmp_path), AgentRequest("analyze"))
    assert not result.ok and len(calls) == 1


def test_successful_report_about_remote_disk_full_does_not_delete_downloads(tmp_path):
    from slack_bot.tests.test_storage import download

    old = download(tmp_path, "2026-01-01/artifacts/file.zip", 1)
    events = _events("CI root cause: No space left on device on the remote Jenkins node")
    events.insert(2, {"type": "item.completed", "item": {
        "type": "command_execution", "exit_code": 0,
        "aggregated_output": "CI log: No space left on device",
    }})
    bin_ = _fake_codex(tmp_path, f"import sys\nsys.stdin.read()\nprint({_jsonl(events)!r})\n")
    result = run_agent(_settings(tmp_path, codex_bin=bin_), AgentRequest("analyze"))
    assert result.ok and not result.disk_full and old.exists()
