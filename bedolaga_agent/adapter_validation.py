"""Validate installed adapter fields against reviewed upstream interface data."""
from __future__ import annotations

import json
import math
import re
from datetime import datetime
from pathlib import Path

from bedolaga_agent.adapter_api import AdapterFailure

CONTRACT = json.loads(Path(__file__).with_name("adapter_schemas.json").read_text("utf-8"))
SCHEMAS = CONTRACT["schemas"]


def validate_schema(value, schema: dict, root: dict | None = None, path: str = "values", *, display_path: str | None = None) -> None:
    root = root or schema
    display_path = display_path or path

    def reject(code, rule):
        raise AdapterFailure(code + ":" + path, guidance=f"{display_path} {rule} Correct this field using the addressed operation schema.")

    if "$ref" in schema:
        resolved = root
        for part in schema["$ref"].removeprefix("#/").split("/"):
            resolved = resolved[part.replace("~1", "/").replace("~0", "~")]
        validate_schema(value, resolved, root, path, display_path=display_path)
        return
    if "anyOf" in schema:
        for branch in schema["anyOf"]:
            try:
                validate_schema(value, branch, root, path, display_path=display_path)
                return
            except AdapterFailure:
                pass
        reject("invalid_arguments", "must match one complete allowed variant (including null only when declared).")
    kind = schema.get("type")
    checks = {"object": isinstance(value, dict), "array": isinstance(value, list),
              "string": isinstance(value, str), "boolean": type(value) is bool,
              "integer": type(value) is int, "number": type(value) in {int, float} and math.isfinite(value),
              "null": value is None}
    if kind and not checks.get(kind, False):
        detail = " Booleans are not numbers." if kind in {"number", "integer"} else ""
        reject("invalid_arguments", f"must have JSON type {kind}.{detail}")
    if "enum" in schema and value not in schema["enum"]:
        reject("invalid_arguments", "must use a permitted enum value: " + json.dumps(schema["enum"], ensure_ascii=True) + ".")
    if kind == "object":
        props = schema.get("properties", {})
        if not set(schema.get("required", [])).issubset(value):
            reject("missing_fields", "is missing required fields: " + ", ".join(sorted(set(schema["required"]) - value.keys())) + ".")
        if schema.get("additionalProperties") is False and value.keys() - props.keys():
            reject("unknown_fields", "contains unsupported fields; allowed fields: " + ", ".join(sorted(props)) + ".")
        if len(value) > schema.get("maxProperties", float("inf")):
            reject("invalid_arguments", f"must contain at most {schema['maxProperties']} properties.")
        for key, child in value.items():
            if not isinstance(key, str):
                reject("invalid_arguments", "must have string property names.")
            rule = props.get(key, schema.get("additionalProperties", {}))
            if isinstance(rule, dict):
                validate_schema(child, rule, root, path + "." + key,
                                display_path=display_path + "." + (key if key in props else "<entry>"))
    elif kind == "array":
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", float("inf")):
            reject("invalid_arguments", f"must contain {schema.get('minItems', 0)}..{schema.get('maxItems', 'unbounded')} items.")
        for item in value:
            validate_schema(item, schema.get("items", {}), root, path + "[]", display_path=display_path + "[]")
    elif kind == "string":
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", float("inf")):
            reject("invalid_arguments", f"must have length {schema.get('minLength', 0)}..{schema.get('maxLength', 'unbounded')}.")
        if "pattern" in schema and not re.search(schema["pattern"], value):
            reject("invalid_arguments", f"must match the pattern {schema['pattern']}.")
        if schema.get("format") == "date-time":
            try:
                datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                reject("invalid_arguments", "must be an ISO date-time, for example 2000-01-01T00:00:00Z.")
    elif kind in {"number", "integer"}:
        if not schema.get("minimum", -float("inf")) <= value <= schema.get("maximum", float("inf")):
            reject("invalid_arguments", f"must be in the range {schema.get('minimum', '-unbounded')}..{schema.get('maximum', 'unbounded')}.")


def fields(name: str, values: dict, *, partial: bool = False) -> dict:
    schema = SCHEMAS[name]
    if partial:
        schema = {**schema, "required": []}
    validate_schema(values, schema)
    return values.copy()


def secret_key(key: str, definition: dict | None = None) -> bool:
    definition = definition or {}
    return bool(definition.get("is_secret")) or (
        definition.get("type", "str") in {"str", "optional[str]"} and
        (key.upper() in {"DATABASE_URL", "REDIS_URL"} or
         any(part in key.upper() for part in ("TOKEN", "SECRET", "PASSWORD", "PASSPHRASE", "KEY"))))


def setting_value(definition: dict, value):
    kind = definition.get("type")
    optional = definition.get("is_optional", False) or isinstance(kind, str) and kind.startswith("optional[")
    if value is None and optional:
        return value
    kind = kind[9:-1] if isinstance(kind, str) and kind.startswith("optional[") else kind
    expected = {"str": "string", "int": "integer", "float": "number", "bool": "boolean"}.get(kind)
    if not expected:
        raise AdapterFailure("unsupported_setting_type")
    validate_schema(value, {"type": expected})
    choices = definition.get("choices") or []
    def choice_key(v):
        return str(v).lower() if isinstance(v, bool) else str(v)
    if choices and choice_key(value) not in [choice_key(choice["value"]) for choice in choices]:
        raise AdapterFailure("invalid_setting_choice")
    return value
