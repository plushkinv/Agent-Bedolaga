"""Generic local tools, durable identity and bounded confidential results."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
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
from bedolaga_agent.diagnostics import SQL_METADATA_LIMIT, event, token
from bedolaga_agent.processes import run
from bedolaga_agent.protocol import BASE_CAPABILITIES, failure, success
from bedolaga_agent.secrets import SecretStore
from bedolaga_agent.storage import JournalConflict, Store
from bedolaga_agent.tool_diagnostics import ArgumentFailure, closed_fields, local_io_hint

logger = logging.getLogger(__name__)
FIELDS = {
    "satellite_execute": ({"command", "timeout", "secret_env"}, {"command"}),
    "satellite_run_script": ({"script_body", "timeout", "secret_env"}, {"script_body"}),
    "satellite_write_file": ({"path", "content"}, {"path", "content"}),
    "satellite_edit_files": ({"edits"}, {"edits"}),
    "satellite_sql": ({"db_type", "query", "db_name", "db_path", "timeout", "params"}, {"db_type", "query"}),
}
SQLITE_ACTIONS = {getattr(sqlite3, "SQLITE_" + name): name for name in (
    "CREATE_INDEX", "CREATE_TABLE", "CREATE_TEMP_INDEX", "CREATE_TEMP_TABLE",
    "CREATE_TEMP_TRIGGER", "CREATE_TEMP_VIEW", "CREATE_TRIGGER", "CREATE_VIEW",
    "DELETE", "DROP_INDEX", "DROP_TABLE", "DROP_TEMP_INDEX", "DROP_TEMP_TABLE",
    "DROP_TEMP_TRIGGER", "DROP_TEMP_VIEW", "DROP_TRIGGER", "DROP_VIEW", "INSERT",
    "PRAGMA", "READ", "SELECT", "TRANSACTION", "UPDATE", "ATTACH", "DETACH",
    "ALTER_TABLE", "REINDEX", "ANALYZE", "CREATE_VTABLE", "DROP_VTABLE", "FUNCTION",
    "SAVEPOINT", "RECURSIVE")}
SQLITE_TABLE_ARGUMENT = {getattr(sqlite3, "SQLITE_" + name): position for position, names in (
    (0, ("CREATE_TABLE", "CREATE_TEMP_TABLE", "CREATE_VIEW", "CREATE_TEMP_VIEW", "DELETE",
         "DROP_TABLE", "DROP_TEMP_TABLE", "DROP_VIEW", "DROP_TEMP_VIEW", "INSERT", "READ",
         "UPDATE", "ANALYZE", "CREATE_VTABLE", "DROP_VTABLE")),
    (1, ("CREATE_INDEX", "CREATE_TEMP_INDEX", "CREATE_TRIGGER", "CREATE_TEMP_TRIGGER",
         "DROP_INDEX", "DROP_TEMP_INDEX", "DROP_TRIGGER", "DROP_TEMP_TRIGGER", "ALTER_TABLE")),
) for name in names}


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
                return failure(str(exc) + "; reconcile the original request/call identity and saved outcome; do not bypass tracking to replay a change", runtime=True)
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
            dispatched = False
            self.running[str(request_id)] = {"call_id": call_id, "pid": None}
            event(logger, "tool_started", **audit)
            try:
                if name in TOOLS:
                    request = await self.store.request(request_id)
                    binding = request["binding"]
                    if self.customization is None or CAPABILITY not in capabilities or CAPABILITY not in binding.get("capabilities", []) or (
                        binding.get("satellite_type"), binding.get("skill"), binding.get("topic")) != (
                        "bedolaga", "bedolaga_configuration", 1002):
                        outcome = domain_outcome(domain_error("bedolaga_tools_not_negotiated", status="unsupported", phase="before_write"))
                    else:
                        dispatched = True
                        outcome = await self.customization.execute(name, args, request,
                            lambda value: self.store.checkpoint_tool(request_id, call_id, value))
                else:
                    self._validate(name, args, capabilities)
                    dispatched = True
                    outcome = await self._dispatch(name, args, cwd or self.config.code_dir, str(request_id))
            except (ValueError, OSError, sqlite3.Error) as exc:
                event(logger, "tool_failed", level=logging.WARNING, exc=exc, **audit)
                # Do not echo arguments, SQL, supplied file content or credentials.
                message = str(exc) if isinstance(exc, ArgumentFailure) else local_io_hint(exc)
                message += (" No command, script, file write or SQL statement was started." if not dispatched
                            else " Inspect actual effects before any further modifying call; this error does not establish rollback.")
                outcome = ((await self.store.tool_outcome(request_id, call_id)) or domain_outcome(domain_error("adapter_runtime_failure"), runtime=True)) if name in TOOLS else failure(message[:1000])
            except Exception as exc:
                # Executor boundary converts unexpected faults; raw trace can contain secrets.
                event(logger, "tool_runtime_failed", level=logging.ERROR, exc=exc, **audit)
                if name in TOOLS:
                    saved = await self.store.tool_outcome(request_id, call_id)
                    outcome = saved or domain_outcome(domain_error("adapter_runtime_failure", status="unknown_outcome",
                        changed=None, persisted=None), runtime=True)
                else:
                    outcome = failure("Executor runtime failure: " + type(exc).__name__ +
                                      ". Inspect actual effects and service diagnostics using this request/call identity before another mutation.", runtime=True)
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
            raise ArgumentFailure("Unsupported tool or invalid arguments. Use an available negotiated tool and an arguments object.")
        allowed, required = FIELDS[name]
        if not required.issubset(args):
            raise ArgumentFailure("Missing required tool arguments. " + closed_fields(args, allowed, required, "arguments"))
        # Writer/editor schemas are closed on Hub. Other released v1 declarations
        # allow extra fields; they grant no additional execution behavior here.
        if name in {"satellite_write_file", "satellite_edit_files"} and args.keys() - allowed:
            prefix = "file_write_invalid" if name.endswith("write_file") else "file_edits_invalid"
            raise ArgumentFailure(prefix + ": " + closed_fields(args, allowed, required, "arguments"))
        if name == "satellite_edit_files" and "file_edits_v1" not in capabilities:
            raise ArgumentFailure("file_edits_v1 was not negotiated. Use only tools available in this accepted request; check capability negotiation before another edit.")
        for key in (allowed & args.keys()) - {"timeout", "edits", "secret_env", "params"}:
            if not isinstance(args[key], str):
                raise ArgumentFailure(f"Invalid string argument: {key}. Supply a string at this field; values are not converted automatically.")
        if "timeout" in args and (type(args["timeout"]) is not int or args["timeout"] <= 0):
            raise ArgumentFailure("timeout must be a positive integer, not a boolean. Supply seconds or omit it to use the default.")
        field = "params" if name == "satellite_sql" else "secret_env" if name in {"satellite_execute", "satellite_run_script"} else None
        if field is not None and field in args:
            if "secret_inputs_v1" not in capabilities:
                raise ArgumentFailure("secret_inputs_v1 was not negotiated. Use the schema for this accepted request; do not work around this by embedding secrets in code.")
            value = args[field]
            if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
                raise ArgumentFailure(f"{field} must be an object with string keys. Put named values in this object, not a list or encoded JSON string.")
            if field == "secret_env":
                if any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) for key in value):
                    raise ArgumentFailure("secret_env names must match [A-Za-z_][A-Za-z0-9_]*. Correct the environment variable name without putting the value in command source.")
                if any(not isinstance(item, str) or "\x00" in item for item in value.values()):
                    raise ArgumentFailure("secret_env values must be strings without NUL. Correct the separate environment object; empty strings and newlines are allowed.")
            else:
                if args["db_type"] != "sqlite":
                    raise ArgumentFailure("Separate wire params are supported only for SQLite. MySQL/PostgreSQL require Hub's prepared query packet; do not interpolate or retry as raw SQL.")
                if any(type(item) not in (str, int, float, bool, type(None)) or
                       (isinstance(item, float) and not math.isfinite(item)) for item in value.values()):
                    raise ArgumentFailure("params values must be strings, finite numbers, booleans or null. Bind scalar values; identifiers and SQL fragments are not parameters.")

    async def _dispatch(self, name: str, args: dict, cwd: Path, request_id: str) -> dict:
        if name == "satellite_sql":
            return await self._sql(args, request_id)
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
            raise ArgumentFailure("Empty command/script. Supply a nonempty command or script_body; no subprocess was started.")
        try:
            check(script)
        except ValueError:
            raise ArgumentFailure("Command matches the canonical catastrophic-command denylist. No subprocess was started; inspect the intended target and propose a permitted bounded operation.") from None
        environment = None
        if "secret_env" in args:
            environment = os.environ.copy()
            environment.update(args["secret_env"])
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
                               env=environment,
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
            raise ArgumentFailure("file_write_invalid: path must be nonempty and contain no NUL. Use the intended file path; relative paths use the pinned working directory.")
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
            raise ArgumentFailure("file_edits_invalid: edits must be a nonempty list of objects with path, old_text and new_text.")
        originals, contents = {}, {}
        for index, edit in enumerate(edits):
            if not isinstance(edit, dict) or set(edit) != {"path", "old_text", "new_text"} or any(not isinstance(v, str) for v in edit.values()) or not edit["old_text"]:
                raise ArgumentFailure(f"file_edits_invalid: edits[{index}] requires exactly path, nonempty old_text and new_text, all strings. No files were written.")
            path = self._path(edit["path"], cwd).resolve()
            if path not in contents:
                originals[path] = path.read_bytes()
                contents[path] = originals[path].decode("utf-8")
            old, new = edit["old_text"], edit["new_text"]
            if "\r\n" in contents[path] and "\n" not in contents[path].replace("\r\n", "") and "\r" not in old + new:
                old, new = old.replace("\n", "\r\n"), new.replace("\n", "\r\n")
            if contents[path].count(old) != 1:
                raise ArgumentFailure(f"file_edit_conflict: edits[{index}] old_text matched {contents[path].count(old)} times; reread the exact fragment and supply a unique match. No files were written.")
            contents[path] = contents[path].replace(old, new, 1)
        for path, data in originals.items():
            if path.read_bytes() != data:
                raise ArgumentFailure("file_edit_conflict: source changed after reading. Reread the addressed file and reconcile the edit. No files were written.")
        completed = []
        try:
            for path, content in contents.items():
                if content.encode() != originals[path]:
                    self._write(path, content.encode())
                    completed.append(str(path))
        except OSError as exc:
            return failure("Partial file edit; completed=" + json.dumps(completed) + "; failure=" + type(exc).__name__ +
                           ". " + local_io_hint(exc) + " Read back completed and failed files before continuing; the failed write may also have taken effect.")
        return success(json.dumps({"changed_files": completed}))

    async def _sql(self, args: dict, request_id: str) -> dict:
        kind, query, timeout = args["db_type"], args["query"], args.get("timeout", 60)
        if not query.strip():
            raise ArgumentFailure("Empty SQL query. Supply one authorized statement appropriate to the selected backend.")
        if kind == "sqlite":
            if not args.get("db_path"):
                raise ArgumentFailure("db_path is required for SQLite. Supply the existing database file; no database is created automatically.")
            return await asyncio.to_thread(self._sqlite, Path(args["db_path"]), query, timeout, args.get("params"),
                                          {"request_id": request_id, "call_id": self.running[request_id]["call_id"]})
        if kind not in {"mysql", "postgres"}:
            raise ArgumentFailure("Unsupported db_type; expected mysql, postgres or sqlite. Use the canonical postgres spelling.")
        binary = shutil.which("mysql" if kind == "mysql" else "psql")
        if not binary:
            raise ArgumentFailure("Local SQL client is not installed. Check availability of " + ("mysql" if kind == "mysql" else "psql") +
                                  " in the service environment; this does not mean the database is missing. No SQL statement was started.")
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
            argv = [binary, "--batch", "--raw", "--skip-force"]
            for key in ("host", "port", "user"):
                if connection.get(key):
                    argv.append("--" + key + "=" + str(connection[key]))
            if connection.get("password_ref"):
                environment["MYSQL_PWD"] = self.secrets.get(connection["password_ref"])
            if database:
                argv.append("--database=" + database)
        result = await run(argv, stdin=query.encode(), timeout=timeout, limit=self.config.output_bytes, env=environment)
        if result.timed_out or result.code:
            reason = "timeout" if result.timed_out else f"client exit code {result.code}"
            return failure("SQL execution failed (" + reason + "); verify actual effects before retry. Check the selected connection and retained client output; do not retry a prepared batch as raw SQL.\n" + result.output)
        return success(result.output or "OK")

    def _sqlite(self, path: Path, query: str, timeout: int, params: dict | None = None,
                audit: dict | None = None) -> dict:
        if not path.is_file():
            raise ArgumentFailure("SQLite database does not exist at db_path. Verify the existing file path; do not create a new database to bypass this refusal.")
        started = time.monotonic()
        connection = sqlite3.connect(path, timeout=timeout)
        actions, tables = set(), set()
        audit_truncated, completed = False, False

        def observe(action, first, second, database, source):
            # Never retain PRAGMA values, attached paths, SQL text or expanded bindings.
            nonlocal audit_truncated
            facts = [(actions, SQLITE_ACTIONS.get(action, str(action)))]
            if action in SQLITE_TABLE_ARGUMENT:
                table = (first, second)[SQLITE_TABLE_ARGUMENT[action]]
                if table is not None:
                    facts.append((tables, token(table)))
            for collection, value in facts:
                if len(collection) < SQL_METADATA_LIMIT or value in collection:
                    collection.add(value)
                else:
                    audit_truncated = True
            return sqlite3.SQLITE_OK

        try:
            connection.execute("PRAGMA foreign_keys=ON")
            if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
                raise ArgumentFailure("Could not enable SQLite foreign keys. Inspect the database connection; the user statement was not executed.")
            connection.set_progress_handler(lambda: time.monotonic() - started > timeout, 1000)
            connection.set_authorizer(observe)
            try:
                cursor = connection.execute(query) if params is None else connection.execute(query, params)
            except OverflowError:
                raise ArgumentFailure("SQLite could not bind parameter values. Check scalar types and the native integer range before submitting a corrected statement.") from None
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
            completed = True
            return success("\n".join(output) + ("\n[output truncated]" if truncated else "") if output else "OK")
        finally:
            event(logger, "sqlite_completed" if completed else "sqlite_failed",
                  level=logging.INFO if completed else logging.WARNING, **(audit or {}),
                  outcome="ok" if completed else "error", changed_rows=connection.total_changes,
                  sql_actions=sorted(actions), sql_tables=sorted(tables), audit_truncated=audit_truncated)
            connection.close()
