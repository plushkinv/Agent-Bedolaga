"""Standalone stdlib updater copied outside the release before service stop.

Only this agent's release pointer, environment and SQLite store are managed.
The worker never opens a managed Bedolaga directory or database.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

REPOSITORY = "https://github.com/plushkinv/Agent-Bedolaga.git"
SERVICE = "bedolaga-agent.service"


def write_json(path: Path, value: dict) -> None:
    temporary = path.with_suffix(path.suffix + ".new")
    with temporary.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(temporary, 0o600)
    os.replace(temporary, path)


def command(argv: list[str], *, timeout: int = 600, cwd: Path | None = None) -> str:
    result = subprocess.run(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=timeout, text=True, encoding="utf-8", errors="replace")
    if result.returncode:
        # Never include subprocess output, config values or credentials in the receipt.
        raise RuntimeError(f"Command failed: {Path(argv[0]).name}, exit={result.returncode}")
    return result.stdout.strip()


def within(path: Path, parent: Path) -> Path:
    resolved = path.resolve()
    if not resolved.is_relative_to(parent.resolve()) or resolved == parent.resolve():
        raise ValueError("Update path escaped its agent-owned directory")
    return resolved


def check_database(path: Path) -> None:
    with contextlib.closing(sqlite3.connect(path)) as connection:
        if connection.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise RuntimeError("Agent database integrity check failed")
        if connection.execute("PRAGMA foreign_key_check").fetchone():
            raise RuntimeError("Agent database foreign-key check failed")


def database_copy(source: Path, destination: Path) -> None:
    with contextlib.closing(sqlite3.connect(source)) as src, contextlib.closing(sqlite3.connect(destination)) as dst:
        src.backup(dst)
    os.chmod(destination, 0o600)
    check_database(destination)


def database_replace(source: Path, destination: Path) -> None:
    """Only after the service is stopped; do not restore external business state."""
    replacement = destination.with_suffix(".restore")
    database_copy(source, replacement)
    for suffix in ("-wal", "-shm"):
        Path(str(destination) + suffix).unlink(missing_ok=True)
    os.replace(replacement, destination)


def point_current(code: Path, release: Path) -> None:
    within(release, code / "releases")
    pointer = code / ".current-next"
    if pointer.is_symlink():
        pointer.unlink()
    elif pointer.exists():
        raise RuntimeError("Unexpected update pointer path")
    pointer.symlink_to(release, target_is_directory=True)
    os.replace(pointer, code / "current")


def clear_pending(database: Path) -> None:
    with contextlib.closing(sqlite3.connect(database)) as connection:
        connection.execute("DELETE FROM settings WHERE key='update_pending'")
        connection.commit()


def wait_ready(state: Path, nonce: str, *, timeout: float = 120, stable: float = 10) -> None:
    deadline = time.monotonic() + timeout
    stable_since, known_pid = None, None
    while time.monotonic() < deadline:
        try:
            ready = json.loads((state / "startup-ready.json").read_text("utf-8"))
            pid = command(["systemctl", "show", SERVICE, "--property=MainPID", "--value"], timeout=10)
            active = command(["systemctl", "is-active", SERVICE], timeout=10) == "active"
            if ready.get("nonce") == nonce and str(ready.get("pid")) == pid and active:
                if known_pid != pid:
                    known_pid, stable_since = pid, time.monotonic()
                elif time.monotonic() - stable_since >= stable:
                    return
            else:
                stable_since, known_pid = None, None
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            stable_since, known_pid = None, None
        time.sleep(0.5)
    raise RuntimeError("Agent startup acknowledgement was not received")


def migrate(release: Path, candidate: Path) -> None:
    command([str(release / "venv/bin/python"), "-m", "bedolaga_agent", "migrate", "--database", str(candidate)], cwd=release)
    # Finish WAL explicitly before promotion.
    with contextlib.closing(sqlite3.connect(candidate)) as connection:
        row = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if row not in {(0, 0, 0), (0, -1, -1)}:
            raise RuntimeError("Candidate WAL checkpoint is incomplete")
        if connection.execute("PRAGMA journal_mode=DELETE").fetchone()[0].lower() != "delete":
            raise RuntimeError("Candidate WAL finalization failed")
    check_database(candidate)


def execute(job_path: Path) -> int:
    import fcntl
    job = json.loads(job_path.read_text("utf-8"))
    # New jobs carry only the pinned, nonsecret worker inputs. Old jobs retain
    # their JSON path; the worker never needs to execute Python configuration.
    config = job if "code_dir" in job and "state_dir" in job else json.loads(Path(job["config"]).read_text("utf-8"))
    expected_repository = job.get("repository", REPOSITORY)
    code, state = Path(config["code_dir"]), Path(config["state_dir"])
    within(job_path, state / "updates")
    database = state / "agent.sqlite3"
    lock = (state / "update.lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        return 2
    backup, candidate = job_path.parent / "store-before.sqlite3", job_path.parent / "store-candidate.sqlite3"
    old = Path(job["previous"])
    target = code / "releases" / job["sha"]
    changed = job.get("phase") in {"promoting", "starting", "rolling_back", "recovery_failed"} and bool(job.get("backup_sha256"))
    stopped = changed or job.get("phase") in {"stopped", "migrating"}
    try:
        if job.get("phase") in {"complete", "rolled_back", "not_started"}:
            clear_pending(database)
            (state / "update-health.json").unlink(missing_ok=True)
            return 0
        if changed or stopped:
            raise RuntimeError("Interrupted update; restoring the previous agent")
        if not re.fullmatch(r"[0-9a-f]{40}", job["sha"]):
            raise ValueError("Invalid target commit")
        repository = code / "repository"
        if command(["git", "-C", str(repository), "remote", "get-url", "origin"]) != expected_repository:
            if "repository" not in job:
                raise RuntimeError("Unexpected public repository origin")
            command(["git", "-C", str(repository), "remote", "set-url", "origin", expected_repository])
        command(["git", "-C", str(repository), "fetch", "--prune", "origin", "main"])
        command(["git", "-C", str(repository), "merge-base", "--is-ancestor", job["sha"], "origin/main"])
        if not target.exists():
            command(["git", "-C", str(repository), "worktree", "add", "--detach", str(target), job["sha"]])
        if command(["git", "-C", str(target), "rev-parse", "HEAD"]) != job["sha"]:
            raise RuntimeError("Candidate identity mismatch")
        if command(["git", "-C", str(target), "status", "--porcelain", "--untracked-files=no"]):
            raise RuntimeError("Candidate contains modified tracked files")
        command([sys.executable, "-m", "venv", str(target / "venv")])
        command([str(target / "venv/bin/python"), "-m", "pip", "install", "--require-hashes", "-r", str(target / "requirements.lock")], timeout=1200)
        with contextlib.closing(sqlite3.connect(database)) as connection:
            if connection.execute("SELECT 1 FROM requests WHERE state='active' LIMIT 1").fetchone():
                raise RuntimeError("Requests are still active; update did not start")
            if connection.execute("SELECT 1 FROM settings WHERE key LIKE 'uncertain:%' LIMIT 1").fetchone():
                raise RuntimeError("Uncertain submission requires reconciliation")
        # prepare already refused active/in-flight requests before recording
        # update_pending. New intake then exits without submission. Wait for a
        # short reader (including retention's hand-off), not for user work; a
        # maintenance read must not turn an admitted update into a failure.
        with (state / "admission.lock").open("a") as admission:
            fcntl.flock(admission, fcntl.LOCK_EX)
            command(["systemctl", "stop", SERVICE])
        stopped = True
        job["phase"] = "stopped"
        write_json(job_path, job)
        database_copy(database, backup)
        job["backup_sha256"] = hashlib.sha256(backup.read_bytes()).hexdigest()
        job["phase"] = "migrating"
        write_json(job_path, job)
        database_copy(backup, candidate)
        migrate(target, candidate)
        job["phase"] = "promoting"
        write_json(job_path, job)
        changed = True
        database_replace(candidate, database)
        point_current(code, target)
        write_json(state / "update-health.json", {"nonce": job["id"], "job": str(job_path)})
        job["phase"] = "starting"
        write_json(job_path, job)
        command(["systemctl", "start", SERVICE])
        wait_ready(state, job["id"])
        job["phase"] = "complete"
        job["completed_at"] = datetime.now(timezone.utc).isoformat()
        write_json(job_path, job)
        clear_pending(database)
        (state / "update-health.json").unlink(missing_ok=True)
        return 0
    except Exception as exc:
        job["error"] = str(exc)[:500] if isinstance(exc, (RuntimeError, ValueError)) else type(exc).__name__
        try:
            if stopped:
                command(["systemctl", "stop", SERVICE])
                job["phase"] = "rolling_back"
                write_json(job_path, job)
                if changed:
                    if not backup.exists() or hashlib.sha256(backup.read_bytes()).hexdigest() != job.get("backup_sha256"):
                        raise RuntimeError("Rollback snapshot is missing or damaged")
                    point_current(code, old)
                    database_replace(backup, database)
                clear_pending(database)
                write_json(state / "update-health.json", {"nonce": job["id"] + "-rollback", "job": str(job_path)})
                command(["systemctl", "start", SERVICE])
                wait_ready(state, job["id"] + "-rollback")
                job["phase"] = "rolled_back" if changed else "not_started"
            else:
                clear_pending(database)
                job["phase"] = "not_started"
            job["completed_at"] = datetime.now(timezone.utc).isoformat()
            write_json(job_path, job)
            (state / "update-health.json").unlink(missing_ok=True)
        except Exception as rollback_error:
            job["phase"] = "recovery_failed"
            job["recovery_error"] = type(rollback_error).__name__
            write_json(job_path, job)
        return 1 if job.get("phase") == "recovery_failed" else 0
    finally:
        lock.close()


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("job", type=Path)
    args = parser.parse_args()
    raise SystemExit(execute(args.job))


if __name__ == "__main__":
    main()
