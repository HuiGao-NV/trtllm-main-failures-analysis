"""Periodic main-break discovery with a persistent set of processed cases."""
from __future__ import annotations

import json
import hashlib
import logging
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from collections import Counter
from pathlib import Path

from .agent import AgentRequest, AgentResult, child_env
from .config import Settings
from .storage import retry_disk_full
from .round_messages import ROUND_MESSAGE_LIMIT, notification_groups, problem_summary_lines, validate_round_message
from .case_history import CaseHistory, unknown_tracking

log = logging.getLogger("slack_bot.monitor")
SKILL = "trtllm-main-failures-analysis"


def case_key(case: dict) -> tuple[str, str | None]:
    name, platform = case["entity_name"], case.get("platform")
    if not isinstance(name, str) or not name or (platform is not None and not isinstance(platform, str)):
        raise ValueError("Invalid main-break case identity")
    return name, platform


def case_directory_name(key: tuple[str, str | None]) -> str:
    """Readable, bounded directory name with the full identity in its hash."""
    name, platform = key
    clean = lambda value: re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._-") or "case"
    digest = hashlib.sha256(json.dumps(key).encode()).hexdigest()[:16]
    return f"{clean(name)[:100]}--{clean(platform or 'no-platform')[:48]}--{digest}"


def atomic_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


class MainBreakMonitor:
    def __init__(self, settings: Settings, analyze, notify=None):
        self.settings = settings
        self.analyze = analyze
        self.notify = notify
        self.stop_event = threading.Event()
        self._iteration_lock = threading.Lock()
        self._request_lock = threading.Lock()
        self._request: AgentRequest | None = None
        self._thread: threading.Thread | None = None
        self._worker: threading.Thread | None = None
        self._state_lock = threading.Lock()
        self._current: dict = {}
        self._generation = 0
        self._jobs: set = set()
        self._queue: queue.Queue = queue.Queue()
        self._rounds: dict = {}
        self.case_history = CaseHistory(settings.case_tracking_history_path, self._write_json)

    def start(self) -> None:
        if not self.settings.main_break_check_enabled or (self._thread and self._thread.is_alive()):
            return
        if self.settings.main_break_check_interval <= 0:
            raise ValueError("Main-break check interval must be positive")
        if self.settings.main_break_check_days not in (1, 2, 7, 30):
            raise ValueError("Main-break lookback must be 1, 2, 7 or 30 days")
        self._organize_legacy_files()
        self.stop_event.clear()
        log.info("Starting main-break monitor: interval=%ss, lookback=%sd", self.settings.main_break_check_interval, self.settings.main_break_check_days)
        self._worker = threading.Thread(target=self._work, name="main-break-analysis", daemon=True)
        self._worker.start()
        self._thread = threading.Thread(target=self._loop, name="main-break-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.stop_event.set()
        with self._request_lock:
            if self._request:
                self._request.cancel.set()

    def join(self, timeout: float = 12) -> None:
        """Allow a cancelled agent to terminate its subprocess group."""
        if self._worker and self._worker is not threading.current_thread():
            self._worker.join(timeout=timeout)

    def _loop(self) -> None:
        # Poll independently of the serial analysis worker, so a long analysis
        # does not delay discovery or removal of disappeared cases.
        while not self.stop_event.is_set():
            deadline = time.monotonic() + self.settings.main_break_check_interval
            try:
                self.run_once(background=True)
            except Exception:
                log.exception("Main-break check failed; retrying next interval")
            self.stop_event.wait(max(0, deadline - time.monotonic()))

    def _work(self) -> None:
        while not self.stop_event.is_set():
            try:
                task = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._execute(task)
            except Exception:
                log.exception("Main-break analysis failed; retrying next interval")
            finally:
                with self._state_lock:
                    self._jobs.discard((task[0], task[1]))
                self._queue.task_done()

    def _write_json(self, path: Path, data: dict) -> None:
        retry_disk_full(self.settings.analysis_output_dir, lambda: atomic_json(path, data))

    def _record_history(self, case: dict, event: str, attempt: str, **details) -> None:
        retry_disk_full(self.settings.analysis_output_dir,
                        lambda: self.case_history.record(case, event, attempt, **details))

    def _collect_case_tracking(self, case: dict, directory: Path, previous: dict, phase: str) -> dict:
        """Run the read-only helper; unavailable services produce explicit unknowns."""
        source = directory / "tracking_previous.json"
        output = directory / f"{phase}.json"
        self._write_json(source, previous)
        script = self.settings.skills_dir / SKILL / "scripts" / "fetch_case_tracking.py"
        try:
            proc = retry_disk_full(self.settings.analysis_output_dir, lambda: subprocess.run(
                [sys.executable, str(script), "--input-json", str(directory / "input.json"),
                 "--previous-json", str(source), "--case-dir", str(directory), "--out", str(output)],
                cwd=self.settings.repo_root, env=child_env(self.settings), capture_output=True,
                text=True, timeout=self.settings.fetch_timeout_seconds))
            if proc.returncode:
                raise RuntimeError(f"Tracking helper exited {proc.returncode}")
            snapshot = json.loads(output.read_text())
            if case_key(snapshot) != case_key(case) or not isinstance(snapshot.get("active_nvbugs"), list) or not isinstance(snapshot.get("waive_status"), dict):
                raise ValueError("Tracking helper returned an invalid case observation")
            return snapshot
        except Exception as error:
            log.warning("Read-only tracking unavailable for %r: %s", case_key(case), type(error).__name__)
            snapshot = unknown_tracking(case, type(error).__name__)
            snapshot["unknown_nvbugs"] = previous.get("active_nvbugs", []) + previous.get("unknown_nvbugs", [])
            snapshot["waive_status"]["unknown_prs"] = (previous.get("waive_status", {}).get("active_prs", [])
                                                       + previous.get("waive_status", {}).get("unknown_prs", []))
            return snapshot

    def _refresh_case_tracking(self, case: dict, directory: Path, phase: str) -> dict:
        snapshot = self._collect_case_tracking(case, directory, self.case_history.current(case), phase)
        self._write_json(directory / f"{phase}.json", snapshot)
        self._write_json(directory / "tracking_status.json", snapshot)
        self._record_history(case, phase, str(directory), snapshot=snapshot,
                             snapshot_file=str(directory / f"{phase}.json"))
        return snapshot

    def _read_processed(self) -> dict:
        path = self.settings.main_break_state_path
        if not path.exists():
            return {}
        data = json.loads(path.read_text())
        if data.get("version") != 1 or not isinstance(data.get("cases"), list):
            raise ValueError(f"Invalid processed-case record: {path}")
        return {case_key(case): case for case in data["cases"]}

    def _notify(self, event: str, cases: list[dict], **kwargs) -> None:
        if self.notify is not None:
            try:
                self.notify(event, cases, **kwargs)
            except Exception:
                log.exception("Subscriber notification failed for %s", event)

    def _save_processed(self, cases: dict) -> None:
        self._write_json(self.settings.main_break_state_path, {
            "version": 1, "updated_at": datetime.now(timezone.utc).isoformat(),
            "cases": list(cases.values()),
        })

    def _organize_legacy_files(self) -> None:
        """Move the monitor's old flat files and keep processed links valid."""
        processed = self._read_processed()
        moved = 0
        for date_dir in self.settings.analysis_output_dir.glob("20??-??-??"):
            if not date_dir.is_dir():
                continue
            for source in date_dir.glob("main-break-*.json"):
                match = re.fullmatch(r"main-break-(\d{6}_\d{6})-\d+", source.stem)
                if not match:
                    continue
                data = json.loads(source.read_text())
                groups = data.get("main_broken_groups", [])
                if len(groups) != 1:
                    continue
                key = case_key(groups[0])
                destination = date_dir / "main-break-cases" / case_directory_name(key) / match[1]
                stem = source.stem
                files = [(source, destination / "input.json"),
                         (date_dir / f"{stem}.log", destination / "analysis.log"),
                         (date_dir / f"{stem}-report.md", destination / "report.md"),
                         (date_dir / f"{stem}-result.json", destination / "result.json")]
                # Persist new references before moving files. If interrupted,
                # startup can finish the moves using the still-present input.
                record = processed.get(key)
                old_result = str(date_dir / f"{stem}-result.json")
                if record and record.get("result_file") == old_result:
                    record.update(case_dir=str(destination), result_file=str(destination / "result.json"))
                    self._save_processed(processed)
                retry_disk_full(self.settings.analysis_output_dir, lambda: destination.mkdir(parents=True, exist_ok=True))
                # Move the identifying input last, so interrupted migrations
                # remain discoverable. Existing targets are never overwritten.
                for old, new in files[1:] + files[:1]:
                    if old.exists():
                        if new.exists():
                            raise FileExistsError(f"Refusing to overwrite existing case artifact: {new}")
                        old.rename(new)
                        moved += 1
                # Keep this attempt's report links usable after relocation.
                for document in (destination / "result.json", destination / "report.md"):
                    if not document.exists():
                        continue
                    content = document.read_text()
                    for old, new in files:
                        content = content.replace(str(old), str(new))
                        content = content.replace(str(old.relative_to(self.settings.analysis_output_dir)),
                                                  str(new.relative_to(self.settings.analysis_output_dir)))
                    retry_disk_full(self.settings.analysis_output_dir, lambda: document.write_text(content))
        if moved:
            log.info("Organized %d legacy monitor files into case directories", moved)

    def _fetch(self, path: Path) -> dict:
        # Download separately so a failed/partial response cannot overwrite the
        # last valid snapshot. Only the validated payload is committed later.
        retry_disk_full(self.settings.analysis_output_dir, lambda: path.parent.mkdir(parents=True, exist_ok=True))
        with tempfile.TemporaryDirectory(prefix="main-break-fetch-", dir=path.parent) as temp_dir:
            return self._fetch_response(Path(temp_dir) / "response.json")

    def _fetch_response(self, path: Path) -> dict:
        script = self.settings.skills_dir / SKILL / "scripts" / "fetch_failures.py"
        result = retry_disk_full(self.settings.analysis_output_dir, lambda: subprocess.run(
            [sys.executable, str(script), "--days", str(self.settings.main_break_check_days),
             "--include-stages", "--out", str(path)],
            cwd=self.settings.repo_root, env=child_env(self.settings),
            capture_output=True, text=True, timeout=self.settings.fetch_timeout_seconds,
        ))
        if result.returncode:
            raise RuntimeError(f"Main-break query failed: {result.stderr[-2000:]}")
        data = json.loads(path.read_text())
        if not isinstance(data, dict) or not isinstance(data.get("main_broken_groups"), list):
            raise ValueError("Main-break query did not return a case list")
        window = data.get("window")
        if not data.get("generated_at") or not isinstance(window, dict) or not window.get("start") or not window.get("end"):
            raise ValueError("Main-break query lacks snapshot metadata; refusing to prune records")
        return data

    def run_once(self, *, background: bool = False) -> dict | None:
        if not self._iteration_lock.acquire(blocking=False):
            return
        try:
            return self._run_once(background)
        finally:
            self._iteration_lock.release()

    def _run_once(self, background: bool) -> dict | None:
        if self.stop_event.is_set():
            return
        now = datetime.now(timezone.utc)
        run_dir = self.settings.analysis_output_dir / now.strftime("%Y-%m-%d")
        retry_disk_full(self.settings.analysis_output_dir, lambda: run_dir.mkdir(parents=True, exist_ok=True))
        stamp = now.strftime("%H%M%S_%f")
        # Read before _fetch replaces the snapshot. Persisted identities also
        # prevent a restart or an analysis retry from looking like discovery.
        previous = set(self._current)
        if self.settings.main_break_snapshot_path.exists():
            try:
                snapshot = json.loads(self.settings.main_break_snapshot_path.read_text())
                previous = {case_key(case) for case in snapshot['main_broken_groups']}
            except (OSError, ValueError, KeyError, TypeError):
                log.warning("Cannot read previous discovery snapshot; using in-memory identities")
        payload = self._fetch(self.settings.main_break_snapshot_path)
        # Validate the entire response before pruning the local record.
        current = {case_key(case): case for case in payload["main_broken_groups"]}
        if self.stop_event.is_set():
            return
        self._write_json(self.settings.main_break_snapshot_path, payload)
        with self._state_lock:
            processed = self._read_processed()
            retained = {key: record for key, record in processed.items() if key in current}
            generations = {}
            for key in current:
                if key in self._current:
                    generations[key] = self._current[key]
                else:
                    self._generation += 1
                    generations[key] = self._generation
            self._current = generations
            round_id = f"{run_dir.name}/{stamp}"
            tasks = [(key, generations[key], case, payload, run_dir, stamp, index, round_id)
                     for index, (key, case) in enumerate(current.items())
                     if key not in retained and (key, generations[key]) not in self._jobs]
            for key, _, case, _, task_dir, task_stamp, _, task_round in tasks:
                case_dir = task_dir / "main-break-cases" / case_directory_name(key) / task_stamp
                self._record_history(case, "discovered", str(case_dir), round_id=task_round,
                                     case_dir=str(case_dir))
            self._save_processed(retained)
            self._jobs.update((task[0], task[1]) for task in tasks)
            if tasks:
                self._rounds[round_id] = {
                    "remaining": len(tasks), "results": [],
                    "directory": run_dir / "main-break-rounds" / stamp,
                }
            log.info("Main breaks: %d current, %d new, %d removed", len(current), len(tasks), len(processed) - len(retained))
            reports = [Path(record['case_dir']) / 'report.md' for record in retained.values()
                       if record.get('case_dir') and (Path(record['case_dir']) / 'report.md').is_file()]
            latest_report = max(reports, key=lambda p: p.stat().st_mtime) if reports else None
            summary = {"status": "completed", "current": len(current), "new": len(set(current) - previous),
                       "removed": len(previous - set(current)), "completed": len(retained),
                       "pending": len(current) - len(retained),
                       "latest_report": str(latest_report) if latest_report else None}
        for task in tasks:
            if background:
                self._queue.put(task)
            else:
                try:
                    self._execute(task)
                finally:
                    with self._state_lock:
                        self._jobs.discard((task[0], task[1]))
        return summary

    def _execute(self, task) -> None:
        outcome = self._process(*task[:-1])
        self._finish_round(task[-1], outcome)

    def _dump_round_groups(self, directory: Path) -> dict:
        """The service owns the dump command; it never supplies --apply."""
        script = self.settings.skills_dir / SKILL / "scripts" / "ensure_waive_bugs.py"
        output = directory / "failure_groups.json"
        command = [sys.executable, str(script),
                   "--actions-json", str(directory / "actions_for_groups.json"),
                   "--analyses-json", str(directory / "analyses_for_groups.json"),
                   "--executions-json", str(directory / "executions_for_groups.json"),
                   "--out", str(output)]
        result = retry_disk_full(self.settings.analysis_output_dir, lambda: subprocess.run(command, cwd=self.settings.repo_root,
                                env=child_env(self.settings), capture_output=True,
                                text=True, timeout=60))
        retry_disk_full(self.settings.analysis_output_dir, lambda: (directory / "group_dump.log").write_text(result.stdout + result.stderr))
        if result.returncode:
            raise RuntimeError("Failure group dump failed; see group_dump.log")
        data = json.loads(output.read_text())
        if data.get("mode") != "logging-only" or data.get("external_actions_performed") is not False:
            raise ValueError("Group dump lacks logging-only receipt")
        if not isinstance(data.get("results"), list):
            raise ValueError("Group dump lacks results list")
        return {"groups_file": str(output), "groups_report": str(output.with_suffix(".md")),
                "group_count": sum(r.get("status") == "logged" for r in data["results"]),
                "nvbug_creation_enabled": False, "waive_pr_creation_enabled": False}

    def _track_round(self, results: list[dict], directory: Path) -> dict:
        """Log failure groups once, after all per-case analysis has finished."""
        candidates = []
        for case in results:
            if (case.get("entity_kind") == "stage" or case.get("status") != "completed"
                    or not case.get("case_dir")):
                continue
            for path in Path(case["case_dir"]).glob("actions*.json"):
                try:
                    data = json.loads(path.read_text())
                    actions = data if isinstance(data, list) else data.get("results", [data])
                    if any(a.get("action") in {"propose-waive", "propose-temporary-waive"}
                           for record in actions for a in record.get("actions", [])):
                        candidates.append(str(path))
                except (OSError, ValueError, TypeError, AttributeError):
                    log.warning("Cannot read round tracking actions: %s", path)
        if not candidates:
            for name in ("actions", "analyses", "executions"):
                self._write_json(directory / f"{name}_for_groups.json", {"results": []})
            try:
                return {"status": "not-needed", **self._dump_round_groups(directory)}
            except Exception as error:
                log.exception("Empty failure group dump failed")
                return {"status": "failed", "analysis": str(error),
                        "nvbug_creation_enabled": False, "waive_pr_creation_enabled": False}
        index = directory / "tracking_inputs.json"
        self._write_json(index, {"cases": [case for case in results if case.get("entity_kind") != "stage"],
                            "action_files": candidates})
        req = AgentRequest(skill=SKILL, run_dir=directory, prompt=(
            f"Read {self.settings.skills_dir / SKILL / 'SKILL.md'}. Execute ONLY Step 8 "
            f"for this completed periodic round. Input index: {index}. Read the completed "
            f"case analyses/actions/executions and verified full errors in those folders. "
            "First drop every stage-level failure. Only test-level failures enter Step 8. "
            "Preserve entity_kind from detection inputs in all consolidated records. "
            "Group eligible recommended-waive test cases by verified error_signature and mechanism "
            "across the whole round, preserving (entity_name, platform). Prepare consolidated "
            "inputs named actions_for_groups.json, analyses_for_groups.json, and "
            "executions_for_groups.json (each containing a results array). Analyses must "
            "include verified error_signature, full_error, reasoning and evidence files. "
            "The service will execute the logging-only dump itself; do not run mutation commands. "
            f"Write round grouping artifacts under {directory}; "
            "save a summary as tracking_report.md. Do not access the bug/waive registry. "
            "Do not query, create or link nvbugs, preview or create waive PRs, merge PRs, "
            "publish pages, send Slack, redo case analyses, or edit processed-case state. "
            "Step 8 now logs failure groups only; previous bug/PR creation authorization "
            "is superseded."
        ))
        with self._request_lock:
            if self.stop_event.is_set():
                return {"status": "cancelled"}
            self._request = req
        try:
            result = self.analyze(req, directory / "tracking.log")
            status = ("cancelled" if result.cancelled or req.cancel.is_set() else
                      "timed_out" if result.timed_out else "completed" if result.ok else "failed")
            outcome = {"status": status, "analysis": result.text, "session_id": result.session_id,
                       "nvbug_creation_enabled": False, "waive_pr_creation_enabled": False}
            if status == "completed":
                outcome.update(self._dump_round_groups(directory))
            return outcome
        except Exception as error:
            log.exception("Grouped round tracking failed")
            return {"status": "failed", "analysis": f"Grouping raised {type(error).__name__}; see log.",
                    "nvbug_creation_enabled": False, "waive_pr_creation_enabled": False}
        finally:
            with self._request_lock:
                self._request = None

    def _compose_round_message(self, results: list[dict], directory: Path,
                               report_path: Path, round_id: str) -> dict:
        """Draft the subscriber payload using the skill's Step 11 instructions."""
        date = round_id.split("/", 1)[0]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        message_path = directory / f"slack_message_{date}.md"
        grouped = notification_groups(results, directory)
        groups_path = directory / "notification_groups.json"
        self._write_json(groups_path, {"round_id": round_id, **grouped})
        req = AgentRequest(skill=SKILL, run_dir=directory, prompt=(
            f"Read {self.settings.skills_dir / SKILL / 'SKILL.md'} and execute ONLY "
            f"Step 11 message composition for completed periodic round {round_id}. "
            f"Read {directory / 'result.json'}, the combined report {report_path}, "
            "and the per-case analysis/actions, full errors, PR/build maps, involved-commit "
            "and rebase snippets referenced there. "
            f"Read the service's notification grouping index {groups_path}. It covers ALL "
            "cases in this round, independently of Step 8 waive eligibility. Use exactly "
            "these groups: combine all member cases of the same verified error into ONE "
            "block; keep different or unverified errors in separate blocks. Do not merge "
            "unknown failures merely because their status is the same. "
            "Write ONE consolidated Slack mrkdwn message containing ALL groups. "
            "Start each group block on a new line as '*G1. <error label>*', '*G2. <error label>*', "
            "etc., using the exact group_id from the index once each. For each block, include "
            "a line exactly matching '• *Cases:* <case_names_preview>' from that group in the index. "
            "The case-name preview must be no more than 400 characters; never replace it with only a count. "
            "Include platforms, total member count and a report reference for the full names separately, "
            "and the skill's Step 11 fields with Waived, Type, Reason, "
            "Introducing PRs and Fix PR. Each group must have nonempty lines exactly labelled "
            "'• *Introducing PRs:*', '• *Fix PR:*' and '• *Reason:*'. "
            "Introducing PRs are causal PRs, not victim PRs whose builds failed. For a semantic "
            "conflict give both PRs and explain what each changed and why they fail together. "
            "Fix PR must include merged/open-proposed status; distinguish source repair from "
            "executed recovery. Use 'Not identified' or 'Not attributed (infrastructure)' "
            "when evidence is absent. These summary fields are required in addition to "
            "PRs / builds, Action, Status and Error; generated involved-commit/rebase snippets "
            "when applicable; state the shared error once and preserve any different member "
            "causes, statuses or actions. Include round counts and combined report path. Counts and cases must "
            "describe this round's results, not every detection in the full snapshot. "
            "Preserve every proposed action for shown cases in priority order separated by '; '. "
            "Represent failed/timed-out/skipped investigations honestly without inventing "
            "causes, bug IDs, commits or fixes. Step 8 only logs test-level groups and all "
            "nvbug/waive-PR creation remains disabled. Stage analyses, if present in this "
            "round, remain in this message's grouping index. "
            f"Keep the entire message at most {ROUND_MESSAGE_LIMIT} characters and include ALL groups. "
            "Compress repeated member details and PR/build lists before shortening group "
            "descriptions; never drop an entire group or create separate messages. "
            f"Write ONLY the finished message to {message_path} (no outer code fence). "
            "Do not send Slack, resolve recipients, publish pages, run analyses, create "
            "bugs/PRs, or alter processed-case state. The bot handles delivery to subscribers "
            "after validating and saving this exact message artifact. Return its path."
        ))
        with self._request_lock:
            if self.stop_event.is_set():
                return {"status": "cancelled"}
            self._request = req
        try:
            result = self.analyze(req, directory / "message.log")
            if result.cancelled or req.cancel.is_set():
                return {"status": "cancelled"}
            if not result.ok or result.timed_out:
                return {"status": "timed_out" if result.timed_out else "failed",
                        "analysis": result.text}
            message = message_path.read_text(encoding="utf-8")
            validate_round_message(message, grouped, require_summary_fields=True)
            return {"status": "ready", "message_path": str(message_path),
                    "session_id": result.session_id, "groups_file": str(groups_path),
                    "group_count": grouped["group_count"]}
        except Exception as error:
            log.exception("Skill Step11 message composition failed")
            return {"status": "failed", "analysis": str(error)}
        finally:
            with self._request_lock:
                self._request = None

    def _finish_round(self, round_id: str, outcome: dict) -> None:
        with self._state_lock:
            batch = self._rounds[round_id]
            batch["results"].append(outcome)
            batch["remaining"] -= 1
            if batch["remaining"]:
                return
            self._rounds.pop(round_id)
        results = batch["results"]
        if self.stop_event.is_set() or any(case["status"] == "cancelled" for case in results):
            return
        directory = batch["directory"]
        tracking = self._track_round(results, directory)
        if self.stop_event.is_set() or tracking["status"] == "cancelled":
            return
        completed = datetime.now(timezone.utc).isoformat()
        self._write_json(directory / "result.json", {
            "round_id": round_id, "skill": SKILL, "completed_at": completed,
            "results": results, "tracking": tracking,
        })
        counts = Counter(case["status"] for case in results)
        lines = [f"# TRT-LLM main-break analysis round — {round_id}",
                 f"Completed: {completed}. Skill: `{SKILL}`.", "",
                 f"Cases: {len(results)}. " + "; ".join(f"{status}: {count}" for status, count in counts.items()), ""]
        grouped = notification_groups(results, directory)
        lines += problem_summary_lines(grouped)
        for case in results:
            lines += [f"## {case['entity_name']} ({case.get('platform') or 'stage'})",
                      f"Status: {case['status']}", ""]
            case_dir = Path(case["case_dir"]) if case.get("case_dir") else None
            report = case_dir / "report.md" if case_dir else None
            if report and report.is_file():
                lines += [report.read_text(), "", f"Source report: [{report.name}]({report})"]
            else:
                lines += [case.get("analysis") or "No analysis output."]
            if case_dir:
                lines += [f"Evidence: `{case_dir}`"]
            if case.get("result_file"):
                lines += [f"Result: [{Path(case['result_file']).name}]({case['result_file']})"]
            lines += [""]
        if tracking.get("groups_file"):
            lines += [f"Failure groups: [{Path(tracking['groups_file']).name}]({tracking['groups_file']})",
                      f"Groups: {tracking['group_count']}. NVBug creation: disabled. Waive PR creation: disabled.", ""]
        if tracking["status"] != "not-needed":
            lines += ["## Failure groups (logging only)",
                      f"Status: {tracking['status']}", tracking.get("analysis", ""), ""]
            tracking_report = directory / "tracking_report.md"
            if tracking_report.is_file():
                lines += [tracking_report.read_text(), ""]
        report_path = directory / "report.md"
        retry_disk_full(self.settings.analysis_output_dir, lambda: report_path.write_text("\n".join(lines)))
        log.info("Main-break round finished: round=%s, cases=%s, report=%s", round_id, len(results), report_path)
        message = self._compose_round_message(results, directory, report_path, round_id)
        if self.stop_event.is_set() or message["status"] == "cancelled":
            return
        self._write_json(directory / "result.json", {
            "round_id": round_id, "skill": SKILL,
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "results": results, "tracking": tracking, "message": message,
        })
        if message["status"] == "ready":
            self._notify("round_completed", results, report_path=report_path, round_id=round_id,
                         message_path=Path(message["message_path"]))
        else:
            log.error("Round %s subscriber notification deferred: Step11 message %s", round_id, message["status"])

    def _process(self, key, generation, case, payload, run_dir, stamp, index) -> dict:
        outcome = {"entity_name": case["entity_name"], "platform": case.get("platform"),
                   "entity_kind": case.get("entity_kind")}
        with self._state_lock:
            if self.stop_event.is_set() or self._current.get(key) != generation:
                return {**outcome, "status": "cancelled" if self.stop_event.is_set() else "skipped",
                        "analysis": "Case disappeared before its analysis started."}
        try:
            # Separate calls give each successful case its own durable checkpoint.
            # Failed/cancelled cases remain new and are retried next iteration.
            case_dir = run_dir / "main-break-cases" / case_directory_name(key) / stamp
            case_path = case_dir / "input.json"
            log_path = case_dir / "analysis.log"
            outcome["case_dir"] = str(case_dir)
            outcome["history_file"] = str(self.settings.case_tracking_history_path)
            self._write_json(case_path, {**payload, "main_broken_groups": [case]})
            self._refresh_case_tracking(case, case_dir, "tracking_before_analysis")
            req = AgentRequest(
                skill=SKILL,
                run_dir=case_dir,
                prompt=(
                    f"Read and follow the trtllm-main-failures-analysis skill at "
                    f"{self.settings.skills_dir / SKILL / 'SKILL.md'}. "
                    f"Periodic main-break check. Analyze ONLY the one case/platform in {case_path}. "
                    f"Use that JSON as the already-fetched detection input; do not refetch the full "
                    f"incident list or analyze any other cases. The query window is the last "
                    f"{self.settings.main_break_check_days} day(s). Follow the skill's investigation "
                    f"and action-recording steps for this case, including stage recovery if applicable. "
                    f"Set RUN_DIR={case_dir}. Write ALL files for this case (execution details, "
                    f"full errors, verification, analyses, actions, downloads and the report) inside "
                    f"that directory, including files written by skill scripts or delegated workers. "
                    f"This overrides the skill's default date-only RUN_DIR. Save the report as "
                    f"{case_dir / 'report.md'}. "
                    "Its Summary must name the failed tests/platforms, introducing PRs "
                    "(both sides for a semantic conflict), fix PR and merged/open-proposed "
                    "status, and a concise failure mechanism. Record verified PR numbers "
                    "in analysis JSON as attributed_pr or early_pr/late_pr, plus fix_pr "
                    "and fix_pr_state when known; do not substitute affected PRs or infer "
                    "unknown PRs. Preserve recovered failed-case names for stage analyses. "
                    f"Read {case_dir / 'tracking_status.json'} for existing active NVBugs, current "
                    "waive status and open waive PRs before proposing actions. Unknown lookup "
                    "status is not proof that no bug/PR exists. Preserve existing tracking "
                    "references in your analysis/actions and record any newly found waive PR "
                    "using the explicit waive_pr_url field. The service maintains the durable "
                    f"history at {self.settings.case_tracking_history_path}; do not edit it. "
                    "Defer Step 8: do not create/link nvbugs or create waive PRs in this "
                    "per-case worker. Record an evidence-based error_signature, full_error, "
                    "analysis and recommended actions. The round finalizer groups all cases "
                    "and performs Step 8 once after case analysis finishes. "
                    "Report-only publishing: do not publish to Confluence or Sheets, send Slack messages, "
                    "or edit the monitor's processed-case record. Return your analysis and artifact paths."
                ),
            )
            with self._request_lock:
                if self.stop_event.is_set():
                    return {**outcome, "status": "cancelled", "analysis": "Stopped before analysis."}
                self._request = req
            try:
                log.info("Analyzing main-break case %r; log=%s", key, log_path)
                result: AgentResult = self.analyze(req, log_path)
            except Exception as error:
                log.exception("Analysis failed for %r; leaving case unprocessed", case_key(case))
                self._record_history(case, "analysis_failed", str(case_dir), error_type=type(error).__name__)
                return {**outcome, "status": "failed", "analysis": f"Analysis worker raised {type(error).__name__}; see service log."}
            finally:
                with self._request_lock:
                    self._request = None
            result_path = case_dir / "result.json"
            if not self.stop_event.is_set() and not req.cancel.is_set() and not result.cancelled:
                self._refresh_case_tracking(case, case_dir, "tracking_after_analysis")
            status = ("cancelled" if req.cancel.is_set() or result.cancelled else
                      "timed_out" if result.timed_out else "completed" if result.ok else "failed")
            self._record_history(case, "analysis_" + status, str(case_dir), result_file=str(result_path))
            self._write_json(result_path, {
                "entity_name": case["entity_name"], "platform": case.get("platform"),
                "ok": result.ok, "cancelled": result.cancelled, "timed_out": result.timed_out,
                "analysis": result.text, "session_id": result.session_id,
                "skill": SKILL,
                "history_file": str(self.settings.case_tracking_history_path),
                "tracking_file": str(case_dir / "tracking_status.json"),
            })
            log.info("Main-break analysis finished: case=%r, ok=%s, cancelled=%s, timed_out=%s, result=%s", key, result.ok, result.cancelled, result.timed_out, result_path)
            if result.ok and not result.cancelled and not result.timed_out and not req.cancel.is_set():
                with self._state_lock:
                    # A disappearance invalidates even an in-flight analysis.
                    # Reappearance has a new generation and must be analyzed again.
                    if self._current.get(key) == generation:
                        processed = self._read_processed()
                        processed[key] = {
                            "entity_name": case["entity_name"], "platform": case.get("platform"),
                            "entity_kind": case.get("entity_kind"),
                            "processed_at": datetime.now(timezone.utc).isoformat(),
                            "result_file": str(result_path),
                            "case_dir": str(case_dir),
                            "history_file": str(self.settings.case_tracking_history_path),
                        }
                        self._save_processed(processed)
            else:
                log.warning("Analysis unsuccessful for %r; retrying next check", case_key(case))
            status = ("cancelled" if req.cancel.is_set() or result.cancelled else
                      "timed_out" if result.timed_out else "completed" if result.ok else "failed")
            return {**outcome, "status": status, "analysis": result.text, "result_file": str(result_path)}
        except Exception as error:
            log.exception("Could not process main-break case %r", key)
            return {**outcome, "status": "failed", "analysis": f"Case processing raised {type(error).__name__}; see service log."}
