"""Generic local tools, durable identity and bounded confidential results."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from bedolaga_agent.configuration import Config, atomic_write, private_dir
from bedolaga_agent.customization_contract import CAPABILITY, TOOLS, TARGETS
from bedolaga_agent.adapter_model import error as domain_error, outcome as domain_outcome
from bedolaga_agent.danger import check
from bedolaga_agent.diagnostics import event
from bedolaga_agent.processes import run
from bedolaga_agent.protocol import BASE_CAPABILITIES, failure, success
from bedolaga_agent.secrets import SecretStore
from bedolaga_agent.storage import JournalConflict, Store

logger = logging.getLogger(__name__)
FIELDS = {
    "satellite_execute": ({"command", "timeout"}, {"command"}),
    "satellite_run_script": ({"script_body", "timeout"}, {"script_body"}),
    "satellite_write_file": ({"path", "content"}, {"path", "content"}),
    "satellite_edit_files": ({"edits"}, {"edits"}),
    "satellite_sql": ({"db_type", "query", "db_name", "db_path", "timeout"}, {"db_type", "query"}),
}


def outcome_metadata(name: str, outcome: dict) -> dict:
    facts = {"outcome": "error" if outcome.get("error") else "ok"}
    if name in TOOLS:
        try:
            data = json.loads(outcome.get("error") or outcome.get("result") or "{}")
            status = data.get("status")
            if status in {"ok", "error", "partial", "unsupported", "unknown_outcome"}:
                facts["outcome"] = status
            if isinstance(data.get("error"), dict) and isinstance(data["error"].get("code"), str):
                facts["reason"] = data["error"]["code"]
            if data.get("operation") in TARGETS:
                facts["operation"] = data["operation"]
        except (ValueError, AttributeError, TypeError):
            pass
    return facts


class Executors:
    def __init__(self, config: Config, store: Store, secrets: SecretStore, customization=None):
        self.config, self.store, self.secrets = config, store, secrets
        self.running: dict[str, dict[str, Any]] = {}
        self.locks: dict[tuple[str, str], asyncio.Lock] = {}
        self.file_lock = asyncio.Lock()
        self.capabilities = set(BASE_CAPABILITIES)
        self.customization = customization
        if customization is not None:
            self.capabilities.add(CAPABILITY)

    async def execute(self, request_id: int | str, call_id: str, name: str, args: dict,
                      *, capabilities: list[str], cwd: Path | None = None) -> dict:
        key = (str(request_id), call_id)
        audit = {"request_id": request_id, "call_id": call_id, "tool": name if name in FIELDS or name in TOOLS else "unsupported"}
        async with self.locks.setdefault(key, asyncio.Lock()):
            try:
                state, cached = await self.store.begin_tool(request_id, call_id, name, args)
            except JournalConflict as exc:
                event(logger, "tool_identity_conflict", level=logging.WARNING, **audit)
                return failure(str(exc), runtime=True)
            if cached is not None:
                event(logger, "tool_result_reused", level=logging.WARNING if cached.get("error") else logging.INFO,
                      **outcome_metadata(name, cached), **audit)
                return cached
            if state != "new":
                event(logger, "tool_execution_unknown", level=logging.WARNING, outcome="unknown_outcome", **audit)
                if name in TOOLS:
                    return domain_outcome(domain_error("interrupted_operation", status="unknown_outcome", changed=None,
                        persisted=None, next_step="Inspect actual state; do not repeat this mutation."), runtime=True)
                return failure("unknown_outcome: execution was interrupted; inspect actual state before any new mutation", runtime=True)
            started = time.monotonic()
            self.running[str(request_id)] = {"call_id": call_id, "pid": None}
            event(logger, "tool_started", **audit)
            try:
                if name in TOOLS:
                    request = await self.store.request(request_id)
                    binding = request["binding"]
                    if self.customization is None or CAPABILITY not in capabilities or CAPABILITY not in binding.get("capabilities", []) or (
                        binding.get("satellite_type"), binding.get("skill"), binding.get("topic")) != (
                        "bedolaga", "bedolaga_configuration", 1002):
                        outcome = domain_outcome(domain_error("bedolaga_tools_not_negotiated", status="unsupported"))
                    else:
                        outcome = await self.customization.execute(name, args, request,
                            lambda value: self.store.checkpoint_tool(request_id, call_id, value))
                else:
                    self._validate(name, args, capabilities)
                    outcome = await self._dispatch(name, args, cwd or self.config.code_dir, str(request_id))
            except (ValueError, OSError, sqlite3.Error) as exc:
                event(logger, "tool_failed", level=logging.WARNING, exc=exc, **audit)
                # Do not echo arguments, SQL, supplied file content or credentials.
                message = str(exc) if isinstance(exc, ValueError) else type(exc).__name__ + ": operation failed; check local target and permissions"
                outcome = ((await self.store.tool_outcome(request_id, call_id)) or domain_outcome(domain_error("adapter_runtime_failure"), runtime=True)) if name in TOOLS else failure(message[:1000])
            except Exception as exc:
                # Executor boundary converts unexpected faults; raw trace can contain secrets.
                event(logger, "tool_runtime_failed", level=logging.ERROR, exc=exc, **audit)
                if name in TOOLS:
                    saved = await self.store.tool_outcome(request_id, call_id)
                    outcome = saved or domain_outcome(domain_error("adapter_runtime_failure", status="unknown_outcome",
                        changed=None, persisted=None), runtime=True)
                else:
                    outcome = failure("Executor runtime failure: " + type(exc).__name__, runtime=True)
            finally:
                self.running.pop(str(request_id), None)
            await self.store.finish_tool(request_id, call_id, outcome)
            event(logger, "tool_finished", level=logging.WARNING if outcome.get("error") else logging.INFO,
                  duration=round(time.monotonic() - started, 3), **outcome_metadata(name, outcome),
                  failure_kind=outcome.get("failure_kind"), **audit)
            return outcome

    @staticmethod
    def _validate(name: str, args: dict, capabilities: list[str]) -> None:
        if name not in FIELDS or not isinstance(args, dict):
            raise ValueError("Unsupported tool or invalid arguments")
        allowed, required = FIELDS[name]
        if not required.issubset(args):
            raise ValueError("Missing required tool arguments")
        # Writer/editor schemas are closed on Hub. Other released v1 declarations
        # allow extra fields; they grant no additional execution behavior here.
        if name in {"satellite_write_file", "satellite_edit_files"} and args.keys() - allowed:
            raise ValueError("file_write_invalid: unknown argument" if name.endswith("write_file") else "file_edits_invalid: unknown argument")
        if name == "satellite_edit_files" and "file_edits_v1" not in capabilities:
            raise ValueError("file_edits_v1 was not negotiated")
        for key in (allowed & args.keys()) - {"timeout", "edits"}:
            if not isinstance(args[key], str):
                raise ValueError(f"Invalid string argument: {key}")
        if "timeout" in args and (type(args["timeout"]) is not int or args["timeout"] <= 0):
            raise ValueError("timeout must be a positive integer")

    async def _dispatch(self, name: str, args: dict, cwd: Path, request_id: str) -> dict:
        if name == "satellite_sql":
            return await self._sql(args)
        if name == "satellite_edit_files":
            async with self.file_lock:
                return await asyncio.to_thread(self._edit, args["edits"], cwd)
        if name == "satellite_write_file":
            path = self._path(args["path"], cwd)
            async with self.file_lock:
                await asyncio.to_thread(self._write, path, args["content"].encode())
            return success(f"File written: {path}")
        script = args["script_body"] if name == "satellite_run_script" else args["command"]
        if not script.strip():
            raise ValueError("Empty command/script")
        check(script)
        temporary = None
        if name == "satellite_run_script":
            private_dir(self.config.temporary_dir)
            temporary = self.config.temporary_dir / ("agent_job_" + uuid.uuid4().hex + ".sh")
            atomic_write(temporary, ("#!/bin/bash\nset -euo pipefail\n" + script).encode(), 0o700)
            argv = [str(temporary)]
        else:
            argv = ["/bin/bash", "-c", script]
        try:
            result = await run(argv, cwd=cwd, timeout=args.get("timeout", 60), limit=self.config.output_bytes,
                               started=lambda pid: self.running[request_id].update(pid=pid))
            event(logger, "subprocess_finished", level=logging.WARNING if result.code or result.timed_out else logging.INFO,
                  request_id=request_id, call_id=self.running[request_id]["call_id"], exit_code=result.code, timed_out=result.timed_out)
            text = result.output + f"\n[exit_code={result.code}]"
            if result.timed_out:
                return failure("Command timed out; effects may have occurred. Inspect state before repeating.\n" + text)
            # As in the canonical shell example, nonzero exit is captured output;
            # infrastructure/timeout failures use the typed failure branch.
            return success(text)
        finally:
            if temporary:
                temporary.unlink(missing_ok=True)

    @staticmethod
    def _path(value: str, cwd: Path) -> Path:
        if not value or "\x00" in value:
            raise ValueError("file_write_invalid: path must not be empty")
        path = Path(value)
        return path if path.is_absolute() else cwd / path

    @staticmethod
    def _write(path: Path, data: bytes) -> None:
        path = path.resolve()
        old = path.stat() if path.exists() else None
        atomic_write(path, data, old.st_mode & 0o7777 if old else 0o600)
        if old and os.name == "posix":
            os.chown(path, old.st_uid, old.st_gid)

    def _edit(self, edits: list, cwd: Path) -> dict:
        if not isinstance(edits, list) or not edits:
            raise ValueError("file_edits_invalid: edits must be a nonempty list")
        originals, contents = {}, {}
        for index, edit in enumerate(edits):
            if not isinstance(edit, dict) or set(edit) != {"path", "old_text", "new_text"} or any(not isinstance(v, str) for v in edit.values()) or not edit["old_text"]:
                raise ValueError(f"file_edits_invalid: edits[{index}] requires path, nonempty old_text and new_text")
            path = self._path(edit["path"], cwd).resolve()
            if path not in contents:
                originals[path] = path.read_bytes()
                contents[path] = originals[path].decode("utf-8")
            old, new = edit["old_text"], edit["new_text"]
            if "\r\n" in contents[path] and "\n" not in contents[path].replace("\r\n", "") and "\r" not in old + new:
                old, new = old.replace("\n", "\r\n"), new.replace("\n", "\r\n")
            if contents[path].count(old) != 1:
                raise ValueError(f"file_edit_conflict: edits[{index}] in {path}; reread the exact fragment")
            contents[path] = contents[path].replace(old, new, 1)
        for path, data in originals.items():
            if path.read_bytes() != data:
                raise ValueError(f"file_edit_conflict: source changed: {path}")
        completed = []
        try:
            for path, content in contents.items():
                if content.encode() != originals[path]:
                    self._write(path, content.encode())
                    completed.append(str(path))
        except OSError as exc:
            return failure("Partial file edit; completed=" + json.dumps(completed) + "; failure=" + type(exc).__name__)
        return success(json.dumps({"changed_files": completed}))

    async def _sql(self, args: dict) -> dict:
        kind, query, timeout = args["db_type"], args["query"], args.get("timeout", 60)
        if not query.strip():
            raise ValueError("Empty SQL query")
        if kind == "sqlite":
            if not args.get("db_path"):
                raise ValueError("db_path is required for SQLite")
            return await asyncio.to_thread(self._sqlite, Path(args["db_path"]), query, timeout)
        if kind not in {"mysql", "postgres"}:
            raise ValueError("Unsupported db_type; expected mysql, postgres or sqlite")
        binary = shutil.which("mysql" if kind == "mysql" else "psql")
        if not binary:
            raise ValueError("Local SQL client is not installed")
        connection = await self.store.get("sql:" + kind, {})
        environment = os.environ.copy()
        database = args.get("db_name") or connection.get("database")
        if kind == "postgres":
            argv = [binary, "-X", "--no-align", "--set=ON_ERROR_STOP=1"]
            for key, variable in (("host", "PGHOST"), ("port", "PGPORT"), ("user", "PGUSER")):
                if connection.get(key):
                    environment[variable] = str(connection[key])
            if connection.get("password_ref"):
                environment["PGPASSWORD"] = self.secrets.get(connection["password_ref"])
            if database:
                argv.append("--dbname=" + database)
        else:
            argv = [binary, "--batch", "--raw"]
            for key in ("host", "port", "user"):
                if connection.get(key):
                    argv.append("--" + key + "=" + str(connection[key]))
            if connection.get("password_ref"):
                environment["MYSQL_PWD"] = self.secrets.get(connection["password_ref"])
            if database:
                argv.append("--database=" + database)
        result = await run(argv, stdin=query.encode(), timeout=timeout, limit=self.config.output_bytes, env=environment)
        if result.timed_out or result.code:
            return failure("SQL execution failed; verify actual effects before retry.\n" + result.output)
        return success(result.output or "OK")

    def _sqlite(self, path: Path, query: str, timeout: int) -> dict:
        if not path.is_file():
            raise ValueError("SQLite database does not exist")
        started = time.monotonic()
        connection = sqlite3.connect(path, timeout=timeout)
        try:
            connection.execute("PRAGMA foreign_keys=ON")
            if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
                raise ValueError("Could not enable SQLite foreign keys")
            connection.set_progress_handler(lambda: time.monotonic() - started > timeout, 1000)
            cursor = connection.execute(query)
            output, size, truncated = [], 0, False
            if cursor.description:
                output.append(" | ".join(d[0] for d in cursor.description))
                for row in cursor:
                    text = " | ".join("NULL" if value is None else str(value) for value in row)
                    if size + len(text.encode()) <= self.config.output_bytes:
                        output.append(text)
                        size += len(text.encode()) + 1
                    else:
                        truncated = True
            connection.commit()
            event(logger, "sqlite_completed", changed_rows=connection.total_changes)
            return success("\n".join(output) + ("\n[output truncated]" if truncated else "") if output else "OK")
        finally:
            connection.close()
