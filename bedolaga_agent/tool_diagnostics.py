"""Small, value-free explanations; never validate, repair or execute a call."""
from __future__ import annotations

import errno
import sqlite3


class ArgumentFailure(ValueError):
    """A trusted explanation produced at an existing validation refusal."""


def closed_fields(value, allowed, required, path):
    """Describe a failed closed-object check using contract field names only."""
    if not isinstance(value, dict):
        return f"{path} must be an object. Supply the fields required by this operation."
    missing = sorted(required - value.keys())
    if missing:
        return f"{path} is missing required fields: {', '.join(missing)}. Supply them at this level."
    return f"{path} contains unexpected fields. Allowed fields: {', '.join(sorted(allowed)) or '(none)'}. Remove other fields from this object."


def values_shape(params):
    if 'values' not in params or not isinstance(params['values'], dict):
        return "This operation requires params.values to be an object. Put setting or resource fields inside params.values."
    if 'section' in params:
        return "params.section is not allowed. Use target.section; params may contain only values."
    return "params may contain only values, an object of addressed fields. Remove other fields from params."


def local_io_hint(exc):
    """Use native exception classes/codes, never filenames or raw exception text."""
    if isinstance(exc, FileNotFoundError):
        return "A required local path or executable was not found. Check the selected working directory and the addressed path or executable."
    if isinstance(exc, PermissionError):
        return "Local access was denied. Check access to the addressed path for the service account; do not broaden permissions indiscriminately."
    if isinstance(exc, (IsADirectoryError, NotADirectoryError)):
        return "A file/directory component has the wrong kind. Inspect the addressed path and choose the intended file."
    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
        return "The local filesystem reported no free space. Check capacity and inodes on the target filesystem before continuing."
    if isinstance(exc, sqlite3.IntegrityError):
        return "SQLite rejected a constraint. Inspect the actual table constraints and referenced rows before correcting the statement."
    if isinstance(exc, (sqlite3.ProgrammingError, sqlite3.InterfaceError, OverflowError)):
        return "SQLite could not execute or bind the statement. Check one-statement syntax, named parameters and supported scalar ranges."
    if isinstance(exc, sqlite3.Error):
        return "SQLite execution failed. Check the existing database, schema, lock state and timeout; the error alone does not establish rollback."
    if isinstance(exc, UnicodeError):
        return "The addressed file could not be decoded as UTF-8. Inspect its encoding before choosing an authorized edit."
    return "Local execution failed. Inspect the addressed state and service diagnostics using the request/call identifiers; the cause is not established."
