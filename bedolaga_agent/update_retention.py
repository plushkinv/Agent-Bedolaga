"""Rotate only agent update artifacts, under the updater's cross-process lock."""
from __future__ import annotations

from bedolaga_agent.localization import text as tr

import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import subprocess
from datetime import datetime
from pathlib import Path

from bedolaga_agent.configuration import Config
from bedolaga_agent.diagnostics import event
from bedolaga_agent.locking import FileLock
from bedolaga_agent.storage import read_update_pending
from bedolaga_agent.temporary_files import is_link

logger = logging.getLogger(__name__)
TERMINAL = {"complete", "rolled_back", "not_started"}
DEFAULT_BACKUP_COUNT = 3
DATABASE_FILES = tuple(name + suffix for name in ("store-before.sqlite3", "store-candidate.sqlite3")
                       for suffix in ("", "-wal", "-shm", "-journal"))


def backup_count(value) -> int:
    if isinstance(value, bool) or not re.fullmatch(r"[1-9][0-9]*", str(value)):
        raise ValueError(tr('update_retention.backup_count.1'))
    return int(value)


def plain_directory(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISDIR(info.st_mode) and not is_link(info)


def read_job(path: Path) -> dict:
    """Do not read receipts through directory/file links or unbounded inputs."""
    if not re.fullmatch(r"[0-9a-f]{32}", path.parent.name) or not plain_directory(path.parent):
        raise ValueError("Unrecognized update directory")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or is_link(info) or info.st_size > 65536:
        raise ValueError("Unrecognized update receipt")
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
        job = json.load(stream)
    if not isinstance(job, dict) or job.get("id") != path.parent.name or not re.fullmatch(r"[0-9a-f]{40}", str(job.get("sha", ""))):
        raise ValueError("Invalid update identity")
    return job


def git(repository: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(repository), *args], capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=120)
    if result.returncode:
        raise OSError("Update retention Git operation failed")
    return result.stdout


def release_path(path: Path, releases: Path) -> Path:
    if not path.is_absolute() or path.parent != releases or not re.fullmatch(r"[0-9a-f]{40}", path.name):
        raise ValueError("Unrecognized release path")
    if path.exists() or path.is_symlink():
        if not plain_directory(path) or path.resolve() != path:
            raise ValueError("Linked release directory")
    return path


def order(job: dict, path: Path) -> tuple[float, str]:
    stamp = job.get("completed_at") or job.get("created_at")
    if stamp is None:
        # A receipt predating both timestamp fields has only filesystem evidence.
        # Normal jobs use saved dates, never notification-write time.
        value = path.parent.stat().st_mtime
    else:
        value = datetime.fromisoformat(stamp).timestamp()
    return value, job["id"]


def _remove_job(directory: Path) -> None:
    # Recovery scans only UUID-named jobs. A crash during recursive deletion
    # leaves an explicitly retired directory, never a damaged recoverable job.
    retired = directory.with_name(".pruned-" + directory.name)
    if retired.exists() or retired.is_symlink():
        raise OSError("Retired update directory already exists")
    directory.rename(retired)
    _remove_retired(retired)


def _remove_retired(directory: Path) -> None:
    if not plain_directory(directory):
        raise OSError("Linked retired update directory")
    # Make the retirement name durable before deleting the receipt/runner.
    descriptor = os.open(directory.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    shutil.rmtree(directory)


def clean_worktree(status: str) -> bool:
    for entry in status.split("\0"):
        if not entry:
            continue
        path = Path(entry[3:].rstrip("/"))
        generated = path.parts and (path.parts[0] == "venv" or "__pycache__" in path.parts)
        if not entry.startswith("!! ") or not generated:
            return False
    return True


def prune_updates(config: Config, count: int = DEFAULT_BACKUP_COUNT) -> dict:
    counts = {"removed": 0, "failed": 0}
    count = backup_count(count)
    try:
        if not (config.state_dir / "updates").exists():
            return counts
        if read_update_pending(config.database):
            return {**counts, "reason": "update_pending"}
        # Admission coordinates the short hand-off only, not file deletion.
        # Once update.lock is held, prepare cannot create/start another worker.
        # An already admitted worker is left entirely alone, including the gap
        # between systemctl --no-block and its first lock acquisition.
        with FileLock(config.state_dir / "admission.lock", shared=True, blocking=False):
            health = config.state_dir / "update-health.json"
            if read_update_pending(config.database) or health.exists() or health.is_symlink():
                return {**counts, "reason": "update_pending"}
            guard = FileLock(config.state_dir / "update.lock", blocking=False)
            guard.__enter__()
        try:
            return _prune_locked(config, count, counts)
        finally:
            guard.__exit__()
    except BlockingIOError:
        return {**counts, "reason": "update_locked"}
    except (OSError, ValueError, TypeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        counts["failed"] += 1
        event(logger, "update_retention_failed", level=logging.WARNING, exc=exc)
        return counts


def _prune_locked(config: Config, count: int, counts: dict) -> dict:
    code, state = config.code_dir.absolute(), config.state_dir.absolute()
    root, releases = state / "updates", code / "releases"
    if not root.exists():
        return counts
    if any(not plain_directory(path) for path in (code, state, root, releases)):
        raise ValueError("Linked update layout")
    code, root, releases = code.resolve(), root.resolve(), releases.resolve()
    current = release_path((code / "current").resolve(strict=True), releases)
    records = []
    for directory in root.iterdir():
        if not re.fullmatch(r"[0-9a-f]{32}", directory.name):
            continue
        path = directory / "job.json"
        job = read_job(path)
        previous = release_path(Path(job.get("previous", "")), releases)
        target = release_path(releases / job["sha"], releases)
        if not isinstance(job.get("phase"), str):
            raise ValueError("Invalid update phase")
        # Validate every receipt before deleting anything. Unreadable ownership
        # evidence may refer to any retained version, so it must stop this sweep.
        present = []
        for name in DATABASE_FILES:
            item = directory / name
            if item.exists() or item.is_symlink():
                info = item.lstat()
                if not stat.S_ISREG(info.st_mode) or is_link(info):
                    raise ValueError("Linked update snapshot")
                present.append(item)
        records.append({"job": job, "path": path, "versions": {previous, target},
                        "files": present, "order": order(job, path)})
    terminal = sorted((r for r in records if r["job"]["phase"] in TERMINAL),
                      key=lambda r: r["order"], reverse=True)
    retained = {r["job"]["id"] for r in [r for r in terminal if r["files"]][:count]}
    # Keep a bounded recent set of small receipts too; pre-snapshot failures do
    # not displace actual backups. Undelivered text receipts remain until sent.
    receipts = retained | {r["job"]["id"] for r in terminal[:count]}
    protected = {current}
    for record in records:
        job, path = record["job"], record["path"]
        if job["phase"] not in TERMINAL or job["id"] in retained:
            protected.update(record["versions"])
            continue
        try:
            for item in record["files"]:
                item.unlink()
                counts["removed"] += 1
            if job.get("notified") and job["id"] not in receipts:
                _remove_job(path.parent)
                counts["removed"] += 1
            if record["files"]:
                event(logger, "update_backup_pruned", job_id=job["id"])
        except OSError as exc:
            protected.update(record["versions"])
            counts["failed"] += 1
            event(logger, "update_retention_failed", level=logging.WARNING, job_id=job["id"], exc=exc)
    # Resume only directories already retired by this collector; never arbitrary
    # directories or symlinks, and never an active job after a partial deletion.
    for directory in root.iterdir():
        if re.fullmatch(r"\.pruned-[0-9a-f]{32}", directory.name):
            try:
                _remove_retired(directory)
                counts["removed"] += 1
            except OSError as exc:
                counts["failed"] += 1
                event(logger, "update_retention_failed", level=logging.WARNING, exc=exc)
    candidates = [path for path in releases.iterdir()
                  if re.fullmatch(r"[0-9a-f]{40}", path.name) and path not in protected]
    if not candidates:
        return counts
    repository = code / "repository"
    if not plain_directory(repository):
        raise ValueError("Linked update repository")
    registered = {Path(field[9:]) for field in git(repository, "worktree", "list", "--porcelain", "-z").split("\0")
                  if field.startswith("worktree ")}
    for path in candidates:
        try:
            release_path(path, releases)
            if path not in registered:
                raise ValueError("Unregistered release directory")
            status = git(path, "status", "--porcelain", "-z", "--untracked-files=normal", "--ignored=matching")
            if git(path, "rev-parse", "HEAD").strip() != path.name or not clean_worktree(status):
                raise ValueError("Modified release directory")
            # --force is needed for the ignored per-version venv. A locked
            # worktree still refuses a single --force and is left for diagnosis.
            git(repository, "worktree", "remove", "--force", str(path))
            counts["removed"] += 1
            event(logger, "update_release_pruned", sha=path.name)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            counts["failed"] += 1
            event(logger, "update_retention_failed", level=logging.WARNING, sha=path.name, exc=exc)
    return counts
