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


def validate_schema(value, schema: dict, root: dict | None = None, path: str = "values") -> None:
    root = root or schema
    if "$ref" in schema:
        resolved = root
        for part in schema["$ref"].removeprefix("#/").split("/"):
            resolved = resolved[part.replace("~1", "/").replace("~0", "~")]
        validate_schema(value, resolved, root, path)
        return
    if "anyOf" in schema:
        for branch in schema["anyOf"]:
            try:
                validate_schema(value, branch, root, path)
                return
            except AdapterFailure:
                pass
        raise AdapterFailure("invalid_arguments:" + path)
    kind = schema.get("type")
    checks = {"object": isinstance(value, dict), "array": isinstance(value, list),
              "string": isinstance(value, str), "boolean": type(value) is bool,
              "integer": type(value) is int, "number": type(value) in {int, float} and math.isfinite(value),
              "null": value is None}
    if kind and not checks.get(kind, False):
        raise AdapterFailure("invalid_arguments:" + path)
    if "enum" in schema and value not in schema["enum"]:
        raise AdapterFailure("invalid_arguments:" + path)
    if kind == "object":
        props = schema.get("properties", {})
        if not set(schema.get("required", [])).issubset(value):
            raise AdapterFailure("missing_fields:" + path)
        if schema.get("additionalProperties") is False and value.keys() - props.keys():
            raise AdapterFailure("unknown_fields:" + path)
        if len(value) > schema.get("maxProperties", float("inf")):
            raise AdapterFailure("invalid_arguments:" + path)
        for key, child in value.items():
            if not isinstance(key, str):
                raise AdapterFailure("invalid_arguments:" + path)
            rule = props.get(key, schema.get("additionalProperties", {}))
            if isinstance(rule, dict):
                validate_schema(child, rule, root, path + "." + key)
    elif kind == "array":
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", float("inf")):
            raise AdapterFailure("invalid_arguments:" + path)
        for item in value:
            validate_schema(item, schema.get("items", {}), root, path + "[]")
    elif kind == "string":
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", float("inf")):
            raise AdapterFailure("invalid_arguments:" + path)
        if "pattern" in schema and not re.search(schema["pattern"], value):
            raise AdapterFailure("invalid_arguments:" + path)
        if schema.get("format") == "date-time":
            try:
                datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                raise AdapterFailure("invalid_arguments:" + path) from None
    elif kind in {"number", "integer"}:
        if not schema.get("minimum", -float("inf")) <= value <= schema.get("maximum", float("inf")):
            raise AdapterFailure("invalid_arguments:" + path)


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
