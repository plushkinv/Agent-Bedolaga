"""Local validation of the Hub-owned Bedolaga v1 input shapes.

Installed params are validated by adapters, never interpreted as code or URLs.
Canonical owner: YaAdmin/docs/satellite_protocol.md, Bedolaga tools v1.
"""
from __future__ import annotations

INSPECT = "satellite_customization_inspect"
APPLY = "satellite_customization_apply"
TOOLS = frozenset({INSPECT, APPLY})
CAPABILITY = "bedolaga_tools_v1"
TARGETS = {
    "settings.patch": {"section"}, "settings.reset": {"section"},
    "resource.create": {"section"},
    "resource.patch": {"section", "object_id"},
    "resource.delete": {"section", "object_id"},
    "resource.set_enabled": {"section", "object_id"},
    "configuration.patch": {"section", "source"},
    "configuration.restore": {"section", "source"},
}


def closed(value: object, allowed: set[str], required: set[str], path: str) -> None:
    if not isinstance(value, dict) or not required.issubset(value) or value.keys() - allowed:
        raise ValueError(f"invalid_arguments: {path} has missing, unknown or incompatible fields")


def text(value: object, path: str) -> None:
    if not isinstance(value, str) or not value:
        raise ValueError(f"invalid_arguments: {path} must be a nonempty string")


def validate_inspect(args: dict) -> None:
    if not isinstance(args, dict) or not isinstance(args.get("scope"), str):
        raise ValueError("invalid_arguments: scope is required")
    scope = args["scope"]
    page = {"query", "cursor", "limit"}
    allowed, required = {"scope"}, {"scope"}
    if scope in {"catalog", "diagnostics"}:
        allowed |= {"section"} | page
    elif scope == "settings":
        allowed |= {"section"} | ({"key"} if "key" in args else page)
    elif scope == "resources":
        allowed |= {"section"} | ({"object_id"} if "object_id" in args else page)
        required.add("section")
    elif scope == "operation":
        allowed |= {"section", "key"}
        required.add("key")
    elif scope != "overview":
        raise ValueError("invalid_arguments: unsupported Bedolaga scope")
    closed(args, allowed, required, "arguments")
    for key in args.keys() - {"cursor", "limit"}:
        text(args[key], key)
    for key, minimum, maximum in (("cursor", 0, None), ("limit", 1, 100)):
        if key in args and (type(args[key]) is not int or args[key] < minimum or
                            (maximum is not None and args[key] > maximum)):
            raise ValueError(f"invalid_arguments: {key} is outside its integer bounds")


def validate_apply(args: dict) -> None:
    closed(args, {"operation", "target", "params", "dry_run"}, {"operation", "target", "params"}, "arguments")
    operation = args["operation"]
    if not isinstance(operation, str) or operation not in TARGETS:
        raise ValueError("invalid_arguments: unsupported Bedolaga operation")
    target = TARGETS[operation]
    closed(args["target"], target, target, "target")
    for key, value in args["target"].items():
        text(value, "target." + key)
    if not isinstance(args["params"], dict):
        raise ValueError("invalid_arguments: params must be an object")
    if "dry_run" in args and type(args["dry_run"]) is not bool:
        raise ValueError("invalid_arguments: dry_run must be a boolean")


def validate(name: str, args: dict) -> None:
    if name == INSPECT:
        validate_inspect(args)
    elif name == APPLY:
        validate_apply(args)
    else:
        raise ValueError("invalid_arguments: unknown customization tool")
