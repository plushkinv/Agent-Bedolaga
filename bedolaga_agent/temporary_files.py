"""Agent-local retention; recursive removal never follows directory links."""
from __future__ import annotations

import os
import stat
from datetime import datetime, timezone
from pathlib import Path


def expires_at(path: Path, days: int) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime + days * 86400, timezone.utc).isoformat()


def is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def clean_directory(root: Path, cutoff: float) -> dict[str, int]:
    """Delete regular files/links older than cutoff, and empty child directories.

    POSIX traversal is anchored to open descriptors with O_NOFOLLOW, including
    the root. Windows uses lstat/reparse-point checks. No active-request exemption
    exists; this function has no access to the request or effect journal.
    """
    counts = {"removed": 0, "failed": 0}
    try:
        info = root.lstat()
    except FileNotFoundError:
        return counts
    except OSError:
        return {"removed": 0, "failed": 1}
    if is_link(info) or not stat.S_ISDIR(info.st_mode):
        return {"removed": 0, "failed": 1}

    def visit(folder: Path, descriptor: int | None = None):
        try:
            with os.scandir(descriptor if descriptor is not None else folder) as entries:
                names = [entry.name for entry in entries]
        except OSError:
            counts["failed"] += 1
            return
        for name in names:
            path = folder / name
            try:
                info = os.stat(name, dir_fd=descriptor, follow_symlinks=False) if descriptor is not None else path.lstat()
                link = is_link(info)
                if stat.S_ISDIR(info.st_mode) and not link:
                    if descriptor is not None:
                        child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
                        try:
                            visit(path, child)
                        finally:
                            os.close(child)
                    else:
                        visit(path)
                    # A nonempty directory (including one with a failed entry) stays.
                    try:
                        os.rmdir(name, dir_fd=descriptor) if descriptor is not None else path.rmdir()
                    except OSError:
                        pass
                elif (stat.S_ISREG(info.st_mode) or link) and info.st_mtime < cutoff:
                    if descriptor is not None:
                        os.unlink(name, dir_fd=descriptor)
                    elif link and stat.S_ISDIR(info.st_mode):
                        path.rmdir()
                    else:
                        path.unlink()
                    counts["removed"] += 1
            except FileNotFoundError:
                pass  # Concurrent rotation/cleanup already removed it.
            except OSError:
                counts["failed"] += 1

    try:
        if os.name == "posix":
            descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                visit(root, descriptor)
            finally:
                os.close(descriptor)
        else:
            visit(root)
    except OSError:
        counts["failed"] += 1
    return counts
