"""Bounded operational metadata and synchronized local diagnostic files."""
from __future__ import annotations

from bedolaga_agent.localization import text as tr

import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TYPE_CHECKING

from bedolaga_agent.configuration import Config, atomic_write, private_dir
from bedolaga_agent.temporary_files import clean_directory, expires_at, is_link

if TYPE_CHECKING:
    from bedolaga_agent.hub import Upload

LOG_BYTES = 1024 * 1024
LOG_PARTS = 3
SQL_METADATA_LIMIT = 32
FIELDS = {"request_id", "call_id", "tool", "mode", "topic", "outcome", "failure_kind",
          "duration", "exit_code", "timed_out", "status", "endpoint", "method", "attempt",
          "ambiguous", "reason", "changed_rows", "removed", "failed", "files", "bytes",
          "phase", "job_id", "sha", "count", "operation", "section",
          "sql_actions", "sql_tables", "audit_truncated"}
logger = logging.getLogger(__name__)


def token(value) -> str:
    text = str(value)
    return text if re.fullmatch(r"[A-Za-z0-9_.:/-]{1,128}", text) and "://" not in text else "[omitted]"


def event(log: logging.Logger, action: str, *, level=logging.INFO, exc: BaseException | None = None, **fields) -> None:
    """Only call with operational metadata, never payloads/arguments/output."""
    metadata = {key: value if isinstance(value, (int, float, bool)) or value is None else token(value)
                for key, value in fields.items() if key in FIELDS}
    for key in ("sql_actions", "sql_tables"):
        if key in fields and isinstance(fields[key], (list, tuple)):
            metadata[key] = [token(value) for value in fields[key][:SQL_METADATA_LIMIT]]
    log.log(level, action, extra={"agent_event": {"event": token(action), **metadata}},
            exc_info=(type(exc), exc, exc.__traceback__) if exc else None)


class SafeFormatter(logging.Formatter):
    """Never format arbitrary library messages, exception values or frame locals.

    Unknown messages still identify severity/component/location/exception class.
    HTTP and executor boundaries separately emit explicit safe reason/status data.
    """
    def format(self, record):
        data = dict(getattr(record, "agent_event", {"event": "unstructured_event", "line": record.lineno}))
        if record.exc_info:
            kind, _, frame = record.exc_info
            data["exception"] = token(kind.__name__) if kind else "unknown"
            frames = []
            while frame is not None:
                frames.append(f"{token(Path(frame.tb_frame.f_code.co_filename).name)}:{frame.tb_lineno}:{token(frame.tb_frame.f_code.co_name)}")
                frame = frame.tb_next
            data["frames"] = frames[-8:]
        stamp = datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds")
        return f"[{stamp}] [{record.levelname}] [{token(record.name)}] " + json.dumps(data, ensure_ascii=True, separators=(",", ":"))


def console_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(SafeFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)


class PrivateLogHandler(RotatingFileHandler):
    def _open(self):
        # O_NOFOLLOW also rejects an unexpected symlink at the current filename.
        if is_link(Path(self.baseFilename).parent.lstat()):
            raise OSError("Linked diagnostic directory")
        descriptor = os.open(self.baseFilename, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        if hasattr(os, "fchmod"):
            os.fchmod(descriptor, 0o600)
        else:
            os.chmod(self.baseFilename, 0o600)
        return os.fdopen(descriptor, "a", encoding="utf-8")

    def handleError(self, record):
        # logging's default development diagnostic dumps the original args/exception.
        # Keep disk failures visible on stderr without exposing the rejected record.
        import sys
        sys.stderr.write("Agent diagnostic file write failed. Check disk space and permissions.\n")


class LogFiles:
    def __init__(self, config: Config):
        self.config = config
        self.directory = config.code_dir.absolute() / "logs"
        self.exports = config.temporary_dir.absolute() / "log_exports"
        self.path = self.directory / "bot.log"
        self.handler = PrivateLogHandler(self.path, maxBytes=LOG_BYTES, backupCount=LOG_PARTS, encoding="utf-8", delay=True)
        self.handler.setFormatter(SafeFormatter())

    def start(self) -> None:
        private_dir(self.directory)
        if is_link(self.directory.lstat()):
            raise ValueError(tr('diagnostics.start.1'))
        logging.getLogger().addHandler(self.handler)

    def close(self) -> None:
        logging.getLogger().removeHandler(self.handler)
        self.handler.close()

    def cleanup(self, *, now: float | None = None) -> dict[str, int]:
        cutoff = (time.time() if now is None else now) - self.config.upload_retention_days * 86400
        # A handler lock covers emit/rotation as well as export, clear and GC.
        self.handler.acquire()
        try:
            if self.handler.stream:
                self.handler.stream.close()
                self.handler.stream = None
            results = [clean_directory(self.config.temporary_dir.absolute(), cutoff), clean_directory(self.directory, cutoff)]
        finally:
            self.handler.release()
        return {key: sum(item[key] for item in results) for key in ("removed", "failed")}

    def snapshot(self, *, errors: bool = False) -> Upload | None:
        from bedolaga_agent.hub import Upload
        self.handler.acquire()
        try:
            self.handler.flush()
            if not self.path.exists():
                return None
            if is_link(self.directory.lstat()) or is_link(self.path.lstat()):
                raise ValueError(tr('diagnostics.snapshot.1'))
            # Current part only; never concatenate rotated files or truncate silently.
            with self.path.open("rb") as stream:
                content = stream.read(10 * 1024 * 1024 + 1)
            if len(content) > 10 * 1024 * 1024:
                raise ValueError(tr('diagnostics.snapshot.2'))
            if errors:
                content = b"".join(line for line in content.splitlines(keepends=True)
                                   if re.match(rb"^\[[^\]]+\] \[(WARNING|ERROR|CRITICAL)\] ", line))
            if not content.strip():
                return None
            private_dir(self.config.temporary_dir.absolute())
            if is_link(self.config.temporary_dir.absolute().lstat()):
                raise ValueError(tr('diagnostics.snapshot.3'))
            private_dir(self.exports)
            if is_link(self.exports.lstat()):
                raise ValueError(tr('diagnostics.snapshot.4'))
            path = self.exports / (uuid.uuid4().hex + ".log")
            atomic_write(path, content)
            return Upload(path, "errors.log" if errors else "bot.log", expires_at=expires_at(path, self.config.upload_retention_days))
        finally:
            self.handler.release()

    def clear(self) -> dict[str, int]:
        self.handler.acquire()
        try:
            if self.handler.stream:
                self.handler.stream.close()
                self.handler.stream = None
            results = [clean_directory(self.directory, float("inf")), clean_directory(self.exports, float("inf"))]
        finally:
            self.handler.release()
        counts = {key: sum(item[key] for item in results) for key in ("removed", "failed")}
        event(logger, "logs_cleared", level=logging.WARNING if counts["failed"] else logging.INFO, **counts)
        return counts
