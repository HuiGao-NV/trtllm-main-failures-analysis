"""Bounded disk-full recovery for regenerable analysis downloads."""
from __future__ import annotations

import errno
import logging
import os
import re
import stat
import subprocess
import threading
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

log = logging.getLogger("slack_bot.storage")
_lock = threading.RLock()
_active: Counter[Path] = Counter()
_cache_dirs = {"artifacts", "downloads", "downloaded-materials", "pbss"}
_archives = (".tar.gz", ".tgz", ".tar", ".zip", ".tar.bz2", ".tar.xz", ".gz", ".zst")


def is_disk_full(value) -> bool:
    if isinstance(value, OSError) and value.errno == errno.ENOSPC:
        return True
    return bool(re.search(r"no space left on device|\benospc\b|\berrno\s*28\b", str(value), re.I))


@contextmanager
def protect_downloads(directory: Path):
    """Exclude this worker's run and its descendants from concurrent cleanup."""
    directory = directory.resolve()
    with _lock:
        _active[directory] += 1
    try:
        yield
    finally:
        with _lock:
            _active[directory] -= 1
            if not _active[directory]:
                del _active[directory]


def cleanup_oldest_half(output_dir: Path) -> tuple[int, int]:
    """Delete the oldest ceil(N/2) eligible downloads, ordered by mtime/path.

    Only dated run trees and named download caches are scanned. Reports,
    structured analysis, symlinks and active run trees are retained.
    """
    root = output_dir.resolve()
    with _lock:
        candidates = []
        for parent, directories, files in os.walk(root, followlinks=False):
            parent = Path(parent)
            directories[:] = sorted(
                name for name in directories
                if not (parent / name).is_symlink()
                and not any((parent / name).is_relative_to(active) for active in _active)
                and (parent != root or name in _cache_dirs or re.fullmatch(r"20\d\d-\d\d-\d\d", name))
            )
            if any(parent.is_relative_to(active) for active in _active):
                directories[:] = []
                continue
            if parent == root:
                continue
            for name in files:
                path = parent / name
                relative = path.relative_to(root)
                # JSON/Markdown are retained even if someone saves a summary in a cache.
                if path.suffix.lower() in {".json", ".jsonl", ".md"}:
                    continue
                if not (_cache_dirs.intersection(relative.parts[:-1]) or name.lower().endswith(_archives)):
                    continue
                try:
                    info = path.lstat()
                except OSError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    candidates.append((info.st_mtime_ns, str(path), info))
        candidates.sort(key=lambda entry: entry[:2])
        deleted = freed = 0
        for _, name, previous in candidates[: (len(candidates) + 1) // 2]:
            path = Path(name)
            try:
                current = path.lstat()
                # Skip files changed or replaced since the scan, including active downloads.
                if ((current.st_ino, current.st_dev, current.st_mtime_ns, current.st_size)
                        != (previous.st_ino, previous.st_dev, previous.st_mtime_ns, previous.st_size)
                        or not stat.S_ISREG(current.st_mode)
                        or any(p.is_symlink() for p in path.parents if p != root and p.is_relative_to(root))):
                    continue
                path.unlink()
                deleted += 1
                freed += current.st_size
            except FileNotFoundError:
                continue
            except OSError as error:
                log.warning("Cannot remove old download %s: %s", path, error)
        log.warning("Disk-full cleanup: deleted %d/%d eligible downloads; reclaimed %d bytes under %s",
                    deleted, len(candidates), freed, root)
        return deleted, freed


class DiskRecovery:
    """At most one cleanup per operation, even when errors repeat."""
    def __init__(self, output_dir: Path):
        self.output_dir = output_dir
        self.attempted = False
        self.recovered = False

    def recover(self, error) -> bool:
        if self.attempted or not is_disk_full(error):
            return False
        self.attempted = True
        deleted, _ = cleanup_oldest_half(self.output_dir)
        self.recovered = deleted > 0
        return self.recovered


def retry_disk_full(output_dir: Path, operation):
    """Retry an idempotent local operation once after a useful cleanup."""
    recovery = DiskRecovery(output_dir)
    try:
        result = operation()
    except OSError as error:
        if not recovery.recover(error):
            raise
        return operation()
    if isinstance(result, subprocess.CompletedProcess) and result.returncode and is_disk_full(
        (result.stdout or "") + (result.stderr or "")
    ) and recovery.recover("No space left on device"):
        return operation()
    return result
