import errno
import os
import subprocess

import pytest

from slack_bot.storage import cleanup_oldest_half, is_disk_full, protect_downloads, retry_disk_full


def download(root, name, age):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"downloaded")
    os.utime(path, (age, age))
    return path


def test_cleanup_deletes_oldest_half_and_preserves_reports(tmp_path):
    paths = [download(tmp_path, f"2026-01-0{i}/artifacts/result.tar.gz", i) for i in range(1, 6)]
    report = download(tmp_path, "2026-01-01/report.md", 0)
    evidence = download(tmp_path, "2026-01-01/full_error.json", 0)
    cached_summary = download(tmp_path, "2026-01-01/artifacts/summary.json", 0)
    service_log = download(tmp_path, "slack_bot/out/app.log", 0)
    deleted, freed = cleanup_oldest_half(tmp_path)
    assert (deleted, freed) == (3, 3 * len(b"downloaded"))
    assert not any(p.exists() for p in paths[:3])
    assert all(p.exists() for p in paths[3:] + [report, evidence, cached_summary, service_log])


def test_cleanup_covers_pbss_logs_downloads_and_run_archives(tmp_path):
    oldest = download(tmp_path, "2026-01-01/pbss/build/stdout.log", 1)
    newer = download(tmp_path, "2026-01-01/downloads/input.bin", 2)
    archive = download(tmp_path, "2026-01-01/build.zip", 3)
    newest = download(tmp_path, "2026-01-01/artifacts/extracted/results.xml", 4)
    assert cleanup_oldest_half(tmp_path)[0] == 2
    assert not oldest.exists() and not newer.exists()
    assert archive.exists() and newest.exists()


def test_cleanup_skips_symlinks_outside_root_and_active_runs(tmp_path):
    root = tmp_path / "output"
    external = download(tmp_path, "elsewhere/outside.zip", 0)
    old = download(root, "2026-01-01/artifacts/old.zip", 1)
    active = download(root, "2026-01-02/main-break-cases/current/artifacts/current.zip", 0)
    (old.parent / "outside.zip").symlink_to(external)
    (old.parent / "outside-dir").symlink_to(external.parent, target_is_directory=True)
    with protect_downloads(active.parents[1]):
        with protect_downloads(active.parents[1]):
            assert cleanup_oldest_half(root)[0] == 1
        assert cleanup_oldest_half(root)[0] == 0
    assert active.exists() and external.exists()
    assert cleanup_oldest_half(root)[0] == 1


def test_subprocess_disk_full_retries_once(tmp_path):
    paths = [download(tmp_path, f"2026-01-01/artifacts/{i}.zip", i) for i in range(4)]
    calls = []
    def operation():
        calls.append(1)
        return subprocess.CompletedProcess(["fetch"], 1, "", "OSError: [Errno 28] No space left on device")
    result = retry_disk_full(tmp_path, operation)
    assert result.returncode == 1 and len(calls) == 2
    assert sum(p.exists() for p in paths) == 2  # no repeated halving on retry failure


def test_oserror_disk_full_cleanup_and_retry(tmp_path):
    path = download(tmp_path, "2026-01-01/artifacts/file.zip", 1)
    calls = []
    def operation():
        calls.append(1)
        if len(calls) == 1:
            raise OSError(errno.ENOSPC, "No space left on device")
        return "saved"
    assert retry_disk_full(tmp_path, operation) == "saved"
    assert len(calls) == 2 and not path.exists()


def test_no_eligible_downloads_does_not_retry(tmp_path):
    calls = []
    def operation():
        calls.append(1)
        raise OSError(errno.ENOSPC, "No space left on device")
    with pytest.raises(OSError):
        retry_disk_full(tmp_path, operation)
    assert len(calls) == 1


def test_unrelated_errors_do_not_delete_downloads(tmp_path):
    path = download(tmp_path, "2026-01-01/artifacts/file.zip", 1)
    def operation():
        raise PermissionError(errno.EACCES, "Permission denied")
    with pytest.raises(PermissionError):
        retry_disk_full(tmp_path, operation)
    assert path.exists()
    assert not is_disk_full("ordinary failure")


def test_successful_ci_report_quoting_remote_disk_error_does_not_clean(tmp_path):
    path = download(tmp_path, "2026-01-01/artifacts/file.zip", 1)
    result = subprocess.CompletedProcess(["fetch"], 0, "CI failed: No space left on device", "")
    assert retry_disk_full(tmp_path, lambda: result) is result
    assert path.exists()


def test_failed_deletion_is_logged_without_removing_newer_files(tmp_path, monkeypatch):
    from pathlib import Path
    oldest = download(tmp_path, "2026-01-01/artifacts/old.zip", 1)
    newest = download(tmp_path, "2026-01-01/artifacts/new.zip", 2)
    original = Path.unlink
    def unlink(path, *args, **kwargs):
        if path == oldest:
            raise PermissionError("not writable")
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "unlink", unlink)
    assert cleanup_oldest_half(tmp_path) == (0, 0)
    assert oldest.exists() and newest.exists()
