"""Durable per-case bug/waive observations, independent of dashboard pruning."""
from __future__ import annotations

import fcntl
import json
import re
import copy
import threading
from datetime import datetime, timezone
from pathlib import Path

BUG_BUCKETS = ("active_nvbugs", "inactive_nvbugs", "unknown_nvbugs")
PR_BUCKETS = ("active_prs", "inactive_prs", "unknown_prs")


def tracking_references(snapshot: dict) -> tuple[set[str], set[str]]:
    bugs, prs = set(), set()
    for bucket in BUG_BUCKETS:
        for item in snapshot.get(bucket, []):
            if not isinstance(item, dict) or not item.get("bug_id"):
                raise ValueError("Malformed bug reference in history")
            bugs.add(str(item["bug_id"]))
    for bucket in PR_BUCKETS:
        for item in snapshot.get("waive_status", {}).get(bucket, []):
            if not isinstance(item, dict) or not item.get("url"):
                raise ValueError("Malformed PR reference in history")
            prs.add(item["url"])
    return bugs, prs


def unknown_tracking(case: dict, reason: str) -> dict:
    return {"entity_name": case["entity_name"], "platform": case.get("platform"),
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "nvbug_lookup_status": "unknown", "active_nvbugs": [],
            "inactive_nvbugs": [], "unknown_nvbugs": [],
            "waive_status": {"status": "unknown", "is_waived": None,
                             "active_prs": [], "inactive_prs": [], "unknown_prs": [],
                             "pr_lookup_status": "unknown"},
            "lookup_errors": [reason]}


class CaseHistory:
    def __init__(self, path: Path, write_json):
        self.path = path
        self.write_json = write_json
        self._lock = threading.Lock()

    @staticmethod
    def key(case: dict) -> str:
        return json.dumps([case["entity_name"], case.get("platform")], separators=(",", ":"))

    def _read(self) -> dict:
        if not self.path.exists():
            return {"version": 1, "cases": {}}
        data = json.loads(self.path.read_text())
        if data.get("version") != 1 or not isinstance(data.get("cases"), dict):
            raise ValueError(f"Invalid case tracking history: {self.path}")
        return data

    def record(self, case: dict, event: str, attempt: str, *, snapshot: dict | None = None, **details) -> None:
        # The monitor creates the output base before recording discoveries.
        with self._lock, open(str(self.path) + ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = self._read()
            now = datetime.now(timezone.utc).isoformat()
            entry = data["cases"].setdefault(self.key(case), {
                "entity_name": case["entity_name"], "platform": case.get("platform"),
                "entity_kind": case.get("entity_kind"), "first_seen_at": now,
                "current": unknown_tracking(case, "Tracking lookup has not run yet"), "history": [],
                "nvbug_creation_enabled": False, "waive_pr_creation_enabled": False,
            })
            if any(item["event"] == event and item["attempt"] == attempt for item in entry["history"]):
                return
            observation = {"event": event, "attempt": attempt, "recorded_at": now, **details}
            if snapshot is not None:
                if self.key(snapshot) != self.key(case):
                    raise ValueError("Tracking snapshot belongs to a different case/platform")
                observation["tracking"] = snapshot
                entry["current"] = snapshot
            entry["history"].append(observation)
            entry["last_seen_at"] = now
            data["updated_at"] = now
            self.write_json(self.path, data)

    def current(self, case: dict) -> dict:
        with self._lock:
            return self._read()["cases"].get(self.key(case), {}).get("current", unknown_tracking(case, "No previous observation"))

    def entries(self) -> dict:
        with self._lock:
            return self._read()["cases"]

    def reconcile(self, case: dict, expected_revision: str, snapshot: dict) -> str:
        """Apply verified changes only if no worker has since changed this entry."""
        with self._lock, open(str(self.path) + ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = self._read()
            key = self.key(case)
            entry = data["cases"].get(key)
            if entry is None or entry["last_seen_at"] != expected_revision:
                return "stale"
            if self.key(snapshot) != key:
                raise ValueError("Refresh snapshot belongs to another case")
            previous_bugs, previous_prs = tracking_references(entry["current"])
            checked_bugs, checked_prs = tracking_references(snapshot)
            if not previous_bugs <= checked_bugs or not previous_prs <= checked_prs:
                raise ValueError("Refresh omitted known references; refusing to prune")
            current = copy.deepcopy(snapshot)
            for bucket in BUG_BUCKETS:
                current[bucket] = [item for item in current.get(bucket, [])
                                   if not re.search(r"\bclosed\b", str(item.get("status", "")), re.I)]
            for bucket in PR_BUCKETS:
                current.setdefault("waive_status", {})[bucket] = [item for item in current.get("waive_status", {}).get(bucket, [])
                                                                 if not item.get("merged") and not item.get("merged_at")]
            bugs, prs = tracking_references(current)
            now = datetime.now(timezone.utc).isoformat()
            if not bugs and not prs:
                del data["cases"][key]
                outcome = "removed"
            else:
                entry["current"] = current
                entry["last_seen_at"] = now
                entry["history"].append({"event": "scheduled_refresh", "attempt": now,
                                          "recorded_at": now, "tracking": current})
                outcome = "updated"
            data["updated_at"] = now
            self.write_json(self.path, data)
            return outcome

    def remove_pr_reference(self, url: str) -> int:
        """Prune a merged fix PR from current tracking, retaining other references."""
        with self._lock, open(str(self.path) + ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = self._read()
            changed = 0
            timestamp = datetime.now(timezone.utc).isoformat()
            for key, entry in list(data["cases"].items()):
                current = copy.deepcopy(entry["current"])
                if url not in tracking_references(current)[1]:
                    continue
                for bucket in PR_BUCKETS:
                    waive = current.setdefault("waive_status", {})
                    waive[bucket] = [pr for pr in waive.get(bucket, []) if pr["url"] != url]
                bugs, prs = tracking_references(current)
                if not bugs and not prs:
                    del data["cases"][key]
                else:
                    current["observed_at"] = timestamp
                    entry["current"] = current
                    entry["last_seen_at"] = timestamp
                    entry["history"].append({"event": "merged_fix_pr_cleanup", "attempt": timestamp,
                                             "recorded_at": timestamp, "fix_pr_url": url,
                                             "tracking": current})
                changed += 1
            if changed:
                data["updated_at"] = timestamp
                self.write_json(self.path, data)
            return changed

    def remove_for_bug(self, bug_id: str) -> int:
        """Remove entire case entries associated with a verified merged bug fix."""
        with self._lock, open(str(self.path) + ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            data = self._read()
            keys = [key for key, entry in data["cases"].items()
                    if str(bug_id) in tracking_references(entry["current"])[0]]
            for key in keys:
                del data["cases"][key]
            if keys:
                data["updated_at"] = datetime.now(timezone.utc).isoformat()
                self.write_json(self.path, data)
            return len(keys)
