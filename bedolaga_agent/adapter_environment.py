"""Addressed dotenv changes using installed source declarations as data."""
from __future__ import annotations

import ast
import os
import re
from pathlib import Path

from bedolaga_agent.adapter_api import AdapterFailure
from bedolaga_agent.adapter_model import Plan, Step
from bedolaga_agent.adapter_validation import secret_key, setting_value
from bedolaga_agent.configuration import atomic_write

ASSIGNMENT = re.compile(r"^(\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*)(.*?)(\r?\n)?$")


def declarations(root: Path) -> dict:
    path = root / "app/config.py"
    if not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
        raise AdapterFailure("environment_schema_unavailable")
    try:
        tree = ast.parse(path.read_text("utf-8"))
    except (ValueError, SyntaxError, UnicodeError):
        raise AdapterFailure("environment_schema_unrecognized") from None
    result = {}
    for cls in tree.body:
        if not isinstance(cls, ast.ClassDef) or cls.name != "Settings":
            continue
        for node in cls.body:
            if not isinstance(node, ast.AnnAssign) or not isinstance(node.target, ast.Name):
                continue
            key, text = node.target.id, ast.unparse(node.annotation).replace(" ", "")
            optional = "None" in text or "Optional[" in text
            kind = text.replace("|None", "").replace("None|", "").removeprefix("Optional[").removesuffix("]") if optional else text
            if re.fullmatch("[A-Z][A-Z0-9_]+", key) and kind in {"str", "int", "float", "bool"}:
                result[key] = {"key": key, "type": kind, "is_optional": optional}
    if not result:
        raise AdapterFailure("environment_schema_unrecognized")
    return result


def records(path: Path, keys: list[str]) -> tuple[bytes, dict]:
    if not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
        raise AdapterFailure("environment_file_unavailable")
    raw = path.read_bytes()
    try:
        lines = raw.decode("utf-8").splitlines(keepends=True)
    except UnicodeError:
        raise AdapterFailure("environment_encoding_unsupported") from None
    result = {key: {"present": False, "value": None} for key in keys}
    for index, line in enumerate(lines):
        match = ASSIGNMENT.fullmatch(line)
        if not match or match[2] not in result:
            continue
        key, value = match[2], match[3]
        if result[key]["present"]:
            raise AdapterFailure("environment_duplicate_key")
        comment = ""
        if value.startswith(("'", '"')):
            parsed = re.fullmatch(r"(['\"])(.*?)\1(\s*(?:#.*)?)", value)
            if not parsed or any(c in parsed[2] for c in ("\\", "$", "`")):
                raise AdapterFailure("environment_value_syntax_unsupported")
            value, comment = parsed[2], parsed[3]
        else:
            parts = re.split(r"(\s+#.*)", value, maxsplit=1)
            value, comment = parts[0].rstrip(), parts[1] if len(parts) > 1 else ""
            if any(c in value for c in ("\\", "$", "`", "'", '"')):
                raise AdapterFailure("environment_value_syntax_unsupported")
        result[key] = {"present": True, "value": value, "index": index, "prefix": match[1], "comment": comment, "newline": match[4] or ""}
    return raw, result


def selected(records):
    return {k: {"present": v["present"], "value": v["value"]} for k, v in records.items()}


def encode(value) -> str:
    if type(value) is bool:
        return "true" if value else "false"
    return "" if value is None else str(value)


async def plan(owner, api, args) -> Plan:
    target, params = args["target"], args["params"]
    if target["source"] != ".env" or target["section"] != "environment" or set(params) != {"values"} or not isinstance(params["values"], dict):
        raise AdapterFailure("invalid_environment_target_or_params")
    if not api.target.get("root"):
        raise AdapterFailure("installation_root_unknown")
    root = Path(api.target["root"])
    metadata = declarations(root)
    values = {}
    for key, value in params["values"].items():
        if key not in metadata:
            raise AdapterFailure("environment_key_not_declared")
        if secret_key(key, metadata[key]):
            if not isinstance(value, dict) or set(value) != {"secret_ref"}:
                raise AdapterFailure("secret_ref_required")
            try:
                value = owner.secrets.get(value["secret_ref"])
            except (ValueError, KeyError):
                raise AdapterFailure("secret_ref_unavailable") from None
        setting_value(metadata[key], value)
        value = encode(value)
        if any(c in value for c in ("\r", "\n", "\x00", "'", "\\", "$", "`")):
            raise AdapterFailure("environment_value_requires_generic_editor")
        values[key] = value
    path = (root / ".env").resolve()
    _, before_records = records(path, list(values))
    before = selected(before_records)
    after = {k: {"present": True, "value": v} for k, v in values.items()}

    async def read():
        return selected(records(path, list(values))[1])

    async def write():
        raw, current = records(path, list(values))
        if selected(current) != before:
            raise AdapterFailure("source_conflict")
        lines = raw.decode("utf-8").splitlines(keepends=True)
        newline = "\r\n" if b"\r\n" in raw else "\n"
        for key, value in values.items():
            entry = current[key]
            if entry["present"]:
                lines[entry["index"]] = entry["prefix"] + "'" + value + "'" + entry["comment"] + entry["newline"]
            else:
                if lines and not lines[-1].endswith("\n"):
                    lines[-1] += newline
                lines.append(key + "='" + value + "'" + newline)
        old = path.stat()
        if path.read_bytes() != raw:
            raise AdapterFailure("source_conflict")
        atomic_write(path, "".join(lines).encode(), old.st_mode & 0o7777)
        if os.name == "posix":
            os.chown(path, old.st_uid, old.st_gid)
        return {"file": ".env", "addressed_keys": list(values)}

    docker = bool(api.target.get("compose_project")) or any(c.get("execution") == "docker" for c in api.target.get("components", []))
    return Plan([Step("environment", before, after, write, read, changed=before != after)], source=".env",
        warnings=["Compose/process variables can override this file. A restart does not necessarily reread container environment.",
                  "No service restart/recreate or frontend build is performed."],
        activation=[{"kind": "recreate_and_check_environment" if docker else "restart_and_check_environment", "automatic": False},
                    {"kind": "check_frontend_build_inputs_if_applicable", "automatic": False}])
