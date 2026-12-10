"""Independent timed reconciliation of the local bug/waive tracking history."""
from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from .agent import child_env
from .case_history import tracking_references
from .storage import retry_disk_full
from .waive_pr_merge import WaivePRMerger

log = logging.getLogger("slack_bot.tracking_refresh")


class TrackingRefresher:
    def __init__(self, settings, history, write_json):
        self.settings = settings
        self.history = history
        self.write_json = write_json
        self.stop_event = threading.Event()
        self._thread = None
        self._iteration_lock = threading.Lock()

    def start(self):
        if not self.settings.tracking_refresh_enabled or (self._thread and self._thread.is_alive()):
            return
        if self.settings.tracking_refresh_interval <= 0:
            raise ValueError("Tracking refresh interval must be positive")
        self.stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="case-tracking-refresh", daemon=True)
        self._thread.start()
        log.info("Started tracking refresh: interval=%ss waive_auto_merge=%s",
                 self.settings.tracking_refresh_interval, self.settings.waive_pr_auto_merge_enabled)

    def stop(self):
        self.stop_event.set()

    def join(self, timeout=8):
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout)

    def _loop(self):
        while not self.stop_event.is_set():
            started = time.monotonic()
            try:
                self.run_once()
            except Exception:
                log.exception("Tracking refresh failed; preserving unchecked entries")
            self.stop_event.wait(max(0, self.settings.tracking_refresh_interval - (time.monotonic() - started)))

    def _query(self, entries):
        root = self.settings.analysis_output_dir
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".tracking-refresh-", dir=root) as temporary:
            source, output = Path(temporary) / "input.json", Path(temporary) / "output.json"
            self.write_json(source, {"cases": entries})
            script = self.settings.skills_dir / "trtllm-main-failures-analysis/scripts/refresh_case_tracking.py"
            proc = subprocess.Popen([sys.executable, str(script), "--input-json", str(source), "--out", str(output)],
                                    cwd=self.settings.repo_root, env=child_env(self.settings),
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            deadline = time.monotonic() + self.settings.fetch_timeout_seconds
            while proc.poll() is None:
                if self.stop_event.wait(0.2) or time.monotonic() > deadline:
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        os.killpg(proc.pid, signal.SIGKILL)
                        proc.wait()
                    except ProcessLookupError:
                        pass
                    break
            if not output.is_file():
                raise RuntimeError("Tracking refresh returned no checkpoint; preserving history")
            payload = json.loads(output.read_text())
            if payload.get("version") != 1 or not isinstance(payload.get("cases"), dict):
                raise ValueError("Invalid tracking refresh checkpoint")
            return payload["cases"]

    def run_once(self):
        if not self._iteration_lock.acquire(blocking=False):
            return
        try:
            entries = self.history.entries()
            counts, pending = Counter(), {}
            for key, entry in entries.items():
                if self.stop_event.is_set():
                    return
                if any(tracking_references(entry["current"])):
                    pending[key] = {field: entry.get(field) for field in
                                    ("entity_name", "platform", "entity_kind", "last_seen_at", "current")}
                else:
                    outcome = retry_disk_full(self.settings.analysis_output_dir,
                        lambda: self.history.reconcile(entry, entry["last_seen_at"], entry["current"]))
                    counts[outcome] += 1
            checked = retry_disk_full(self.settings.analysis_output_dir, lambda: self._query(pending)) if pending else {}
            merger = WaivePRMerger() if self.settings.waive_pr_auto_merge_enabled else None
            merge_results = {}
            for key, result in checked.items():
                if self.stop_event.is_set():
                    return
                if key not in pending or result.get("expected_revision") != pending[key]["last_seen_at"]:
                    continue
                if result.get("error") or not isinstance(result.get("snapshot"), dict):
                    counts["failed"] += 1
                    continue
                try:
                    if merger:
                        for pr in result['snapshot'].get('waive_status', {}).get('active_prs', []):
                            url = pr['url']
                            if not pr.get('scope_verified'):
                                continue
                            if url not in merge_results:
                                try:
                                    merge_results[url] = merger.check(pr)
                                except Exception as error:
                                    merge_results[url] = {'status': 'error', 'error': str(error)}
                                    log.warning('Waive PR Merge when ready failed: %s: %s', url, error)
                            observation = merge_results[url]
                            pr['auto_merge'] = observation
                            if observation.get('merge_status'):
                                pr['merge_status'] = observation['merge_status']
                            if observation.get('merged'):
                                pr.update(merged=True, merged_at=observation['merged_at'], state='closed')
                    outcome = retry_disk_full(self.settings.analysis_output_dir, lambda: self.history.reconcile(
                        pending[key], result["expected_revision"], result["snapshot"]))
                    counts[outcome] += 1
                except ValueError:
                    counts["failed"] += 1
                    log.exception("Invalid case refresh; preserving entry %s", key)
            counts["unchecked"] += len(pending) - len(set(checked).intersection(pending))
            root = self.settings.analysis_output_dir
            summary = {"checked_at": datetime.now(timezone.utc).isoformat(), "cases_at_start": len(entries), **counts}
            self.write_json(root / "case_tracking_refresh_status.json", summary)
            if merger:
                self.write_json(root / 'waive_pr_merge_status.json', {
                    'checked_at': summary['checked_at'], 'enabled': True, 'prs': merge_results})
            log.info("Tracking history refresh: %s", dict(counts))
            return summary
        finally:
            self._iteration_lock.release()
