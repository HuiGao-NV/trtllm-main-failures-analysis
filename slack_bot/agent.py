"""Run Codex CLI with JSONL events, per-thread resume, and process-group cancellation.

The launcher installs Codex skills under .agents/skills. Slack instructions
are supplied as developer instructions; Slack tokens are blanked in children.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from .config import Settings
from .storage import DiskRecovery, is_disk_full, protect_downloads

SLACK_SYSTEM_PROMPT = """\
You are answering a request that arrived from Slack and your final message is \
posted back into the Slack thread verbatim.
- Write for Slack: short paragraphs, bullet lists, fenced code blocks for \
commands, errors and tables. Keep the whole reply under ~3500 characters \
unless the user asked for a full report; put long detail in files under the \
run directory and name them.
- Do not publish to Confluence, Google Sheets, or send Slack messages \
yourself unless the user's message explicitly asks for it. The bot delivers \
your reply.
- Do not ask clarifying questions you can resolve with sensible defaults; \
state the assumption instead. If something truly needs the user, end with \
one clear question.
- Never print credentials or tokens.
"""


@dataclass
class AgentResult:
    ok: bool
    text: str
    session_id: str = ""
    cost_usd: float | None = None
    duration_s: float = 0.0
    num_turns: int | None = None
    returncode: int | None = None
    stderr_tail: str = ""
    cancelled: bool = False
    timed_out: bool = False
    disk_full: bool = False


@dataclass
class AgentRequest:
    prompt: str
    skill: str | None = None
    resume_session_id: str | None = None
    slack_user: str = ""
    slack_channel: str = ""
    slack_thread_ts: str = ""
    extra_system_prompt: str = ""
    deliver_to_user: str | None = None  # also DM the final reply to this Slack user id (slash commands)
    extra: dict = field(default_factory=dict)  # worker-specific parameters (e.g. {"days": 7} for /fetch)
    cancel: threading.Event = field(default_factory=threading.Event)
    run_dir: Path | None = None  # exact destination supplied by monitor workers


def build_prompt(req: AgentRequest) -> str:
    """Translate the Slack /skill command to a Codex $skill invocation."""
    body = req.prompt.strip()
    if req.skill:
        return f"${req.skill} {body}".strip()
    return body


def build_system_prompt(req: AgentRequest, skills_summary: str, run_dir: Path | None = None, auto_review: bool = False) -> str:
    parts = [SLACK_SYSTEM_PROMPT.strip()]
    if auto_review:
        parts.append(
            "Automatic approval review is enabled. If a necessary shell command fails "
            "because the sandbox cannot initialize, retry that same command using "
            "sandbox_permissions=require_escalated with a specific justification. "
            "Automatic review will decide whether it is permitted. If review rejects "
            "the action, report the blocker and stop dependent work. Do not disable "
            "sandboxing or bypass approvals."
        )
    if run_dir is not None:
        parts.append(
            f"Analysis run directory (RUN_DIR): {run_dir}. Save all analysis materials, "
            "query responses, downloads, evidence, intermediate files and the full Markdown "
            "report inside this directory. Pass it to skill scripts and delegated workers; "
            "use explicit output flags rather than script defaults. Include the saved report "
            "path in your reply. This replaces the skill's default dated run directory."
        )
    if skills_summary:
        parts.append("Skills available in this repository (read their SKILL.md when relevant):\n" + skills_summary)
    if req.slack_user or req.slack_channel:
        parts.append(
            f"Slack context: requester <@{req.slack_user}>, channel {req.slack_channel}, thread {req.slack_thread_ts}."
        )
    if req.extra_system_prompt:
        parts.append(req.extra_system_prompt.strip())
    return "\n\n".join(parts)


def build_command(settings: Settings, req: AgentRequest, system_prompt: str) -> list[str]:
    cmd = [
        settings.codex_bin,
        "--config", f"developer_instructions={json.dumps(system_prompt)}",
        "--config", f"sandbox_workspace_write.network_access={str(settings.network_access).lower()}",
    ]
    if settings.approval_mode == "auto-review":
        cmd += ["--approve-for-me"]  # implies workspace-write; conflicts with --sandbox
    else:
        cmd += ["--ask-for-approval", "never", "--sandbox", settings.sandbox_mode]
    cmd += ["--add-dir", str(settings.analysis_output_dir)]
    if req.run_dir is not None and not req.run_dir.is_relative_to(settings.analysis_output_dir):
        cmd += ["--add-dir", str(req.run_dir)]
    if settings.codex_model:
        cmd += ["--model", settings.codex_model]
    cmd += ["exec"]
    if req.resume_session_id:
        cmd += ["resume", req.resume_session_id]
    cmd += ["--json", "-"]  # prompt via stdin, avoiding argv size limits
    return cmd


def child_env(settings: Settings, base: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(base if base is not None else os.environ)
    for key in settings.scrub_env_keys:
        env.pop(key, None)
    # Slack tokens must not leak into skill scripts even via inheritance
    env["SLACK_BOT_TOKEN"] = ""
    env["SLACK_APP_TOKEN"] = ""
    env["CI_ANALYSIS_OUTPUT_DIR"] = str(settings.analysis_output_dir)
    # Skills invoke gh and other tools installed alongside Codex.
    local_bin = str(Path.home() / ".local" / "bin")
    env["PATH"] = env.get("PATH", os.defpath) + os.pathsep + local_bin
    # Preserve RUN_DIR and internal-network credentials in model-run commands.
    # Codex's shell environment policy still controls sensitive variable filtering.
    # Do not inherit an unrelated interactive session's run directory.
    env.pop("RUN_DIR", None)
    return env


def parse_output(stdout: str) -> dict:
    """Read Codex events; never use tool output or reasoning as the Slack reply."""
    result = {"result": "", "session_id": "", "num_turns": 0, "is_error": False}
    errors = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue  # tolerate CLI startup noise and incomplete last events
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        if kind == "thread.started":
            result["session_id"] = event.get("thread_id", "")
        elif kind == "item.completed":
            item = event.get("item") or {}
            if item.get("type") == "agent_message" and item.get("text"):
                result["result"] = item["text"]
        elif kind == "turn.completed":
            result["num_turns"] += 1
            result["usage"] = event.get("usage")
            result["is_error"] = False
        elif kind in {"turn.failed", "error"}:
            error = event.get("error") or event
            errors.append(error.get("message", "Codex turn failed."))
            result["is_error"] = True
    if result["is_error"]:
        result["result"] = errors[-1] if errors else "Codex turn failed."
    elif not result["num_turns"] or not result["result"]:
        result.update(is_error=True, result="Codex returned no completed final reply.")
    return result


def _kill_group(proc: subprocess.Popen, sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass


def run_agent(settings: Settings, req: AgentRequest, skills_summary: str = "", log_path: Path | None = None) -> AgentResult:
    run_dir = (req.run_dir or settings.analysis_output_dir / datetime.now(timezone.utc).strftime("%Y-%m-%d")).resolve()
    req = replace(req, run_dir=run_dir)
    recovery = DiskRecovery(settings.analysis_output_dir)
    with protect_downloads(run_dir):
        for attempt in range(2):
            try:
                result = _run_agent_once(settings, req, skills_summary, log_path, recovery)
            except OSError as error:
                if attempt == 0 and recovery.recover(error):
                    continue
                return AgentResult(False, f"Analysis could not write its files: {error}", disk_full=is_disk_full(error))
            if result.cancelled or result.timed_out or req.cancel.is_set():
                return result
            if not result.disk_full:
                return result
            if attempt == 0 and (recovery.recovered or recovery.recover("No space left on device")):
                req = replace(req, resume_session_id=result.session_id or req.resume_session_id,
                              prompt=("The bot removed the oldest half of eligible cached downloads "
                                      "after a disk-full error. Continue the original request below "
                                      "from its saved progress. Retry only failed or incomplete steps; "
                                      "do not repeat completed external actions. If space is still "
                                      "exhausted, report the blocker and stop.\n\n" + req.prompt))
                continue
            result.ok = False
            result.text += "\nDisk space remains exhausted; no further automatic cleanup or retry was performed."
            return result


def _run_agent_once(settings: Settings, req: AgentRequest, skills_summary: str,
                    log_path: Path | None, recovery: DiskRecovery) -> AgentResult:
    env = child_env(settings)
    if shutil.which(settings.codex_bin, path=env["PATH"]) is None:
        return AgentResult(ok=False, text=f"`{settings.codex_bin}` not found on PATH for the bot process.")

    run_dir = (req.run_dir or settings.analysis_output_dir / datetime.now(timezone.utc).strftime("%Y-%m-%d")).resolve()
    run_dir.mkdir(parents=True, exist_ok=True)
    system_prompt = build_system_prompt(req, skills_summary, run_dir, auto_review=settings.approval_mode == "auto-review")
    cmd = build_command(settings, req, system_prompt)
    started = time.monotonic()
    if log_path:
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
    log = open(log_path, "a") if log_path else None
    if log:
        log.write(f"\n=== {time.strftime('%Y-%m-%dT%H:%M:%S')} prompt={build_prompt(req)!r} resume={req.resume_session_id}\n")
        log.flush()

    env["RUN_DIR"] = str(run_dir)
    proc = subprocess.Popen(
        cmd,
        cwd=str(settings.repo_root),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )

    out_chunks: list[str] = []
    disk_full = threading.Event()

    def _reader() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            out_chunks.append(line)
            try:
                event = json.loads(line)
                item = event.get("item") or {}
                if (item.get("type") == "command_execution" and item.get("exit_code") not in (None, 0)
                        and is_disk_full(item.get("aggregated_output", ""))):
                    disk_full.set()
                elif event.get("type") in {"error", "turn.failed"} and is_disk_full(event):
                    disk_full.set()
            except (ValueError, AttributeError):
                pass

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()
    stderr_lines = deque(maxlen=100)

    def _stderr_reader() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            stderr_lines.append(line)
            if is_disk_full(line):
                disk_full.set()
            if log:
                try:
                    log.write(line)
                    log.flush()
                except OSError as error:
                    if is_disk_full(error):
                        disk_full.set()

    stderr_reader = threading.Thread(target=_stderr_reader, daemon=True)
    stderr_reader.start()
    assert proc.stdin is not None
    try:
        proc.stdin.write(build_prompt(req))
        proc.stdin.close()
    except BrokenPipeError:
        pass

    timed_out = cancelled = False
    deadline = started + settings.timeout_seconds
    while proc.poll() is None:
        if req.cancel.is_set():
            cancelled = True
            break
        if time.monotonic() > deadline:
            timed_out = True
            break
        if disk_full.is_set():
            recovery.recover("No space left on device")
        time.sleep(0.5)

    if cancelled or timed_out:
        _kill_group(proc, signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            _kill_group(proc, signal.SIGKILL)
            proc.wait()

    reader.join(timeout=5)
    stderr_reader.join(timeout=5)
    stderr_tail = "".join(stderr_lines)[-2000:]
    if log:
        try:
            log.close()
        except OSError as error:
            if is_disk_full(error):
                disk_full.set()

    duration = time.monotonic() - started
    data = parse_output("".join(out_chunks))
    text = (data.get("result") or "").strip()
    session_id = data.get("session_id") or req.resume_session_id or ""

    if cancelled:
        return AgentResult(False, "Cancelled.", session_id, duration_s=duration, cancelled=True, returncode=proc.returncode)
    if timed_out:
        return AgentResult(
            False,
            f"Timed out after {settings.timeout_seconds // 60} min. Partial output, if any, is in the bot log.",
            session_id,
            duration_s=duration,
            timed_out=True,
            returncode=proc.returncode,
        )
    is_error = bool(data.get("is_error")) or proc.returncode not in (0, None)
    if is_error and proc.returncode not in (0, None):
        text = f"Codex exited with code {proc.returncode}.\n{text}"
        if stderr_tail.strip():
            text += f"\n```{stderr_tail.strip()[-1500:]}```"
    return AgentResult(
        ok=not is_error,
        text=text or "(empty reply)",
        session_id=session_id,
        cost_usd=data.get("total_cost_usd"),
        duration_s=duration,
        num_turns=data.get("num_turns"),
        returncode=proc.returncode,
        stderr_tail=stderr_tail,
        disk_full=disk_full.is_set() or (is_error and is_disk_full(text)),
    )
