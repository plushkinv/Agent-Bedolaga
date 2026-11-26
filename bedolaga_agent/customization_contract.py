"""Local validation of the Hub-owned Bedolaga v1 input shapes.

Installed params are validated by adapters, never interpreted as code or URLs.
Canonical owner: YaAdmin/docs/satellite_protocol.md, Bedolaga tools v1.
"""
from __future__ import annotations

from bedolaga_agent.tool_diagnostics import ArgumentFailure, closed_fields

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
        raise ArgumentFailure(closed_fields(value, allowed, required, path))


def text(value: object, path: str) -> None:
    if not isinstance(value, str) or not value:
        raise ArgumentFailure(f"{path} must be a nonempty string. Use the exact address from inspection.")


def validate_inspect(args: dict) -> None:
    if not isinstance(args, dict) or not isinstance(args.get("scope"), str):
        raise ArgumentFailure("scope is required and must be a string. Choose overview, catalog, diagnostics, settings, resources or operation.")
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
        raise ArgumentFailure("Unsupported Bedolaga scope. Choose overview, catalog, diagnostics, settings, resources or operation.")
    try:
        closed(args, allowed, required, "arguments")
    except ArgumentFailure:
        exact = "key" if scope == "settings" else "object_id" if scope == "resources" else None
        conflicts = sorted(page & args.keys()) if exact in args else []
        if conflicts and required.issubset(args):
            raise ArgumentFailure(f"{exact} cannot be combined with {', '.join(conflicts)}. For one item remove list fields; for a list remove {exact}.") from None
        raise
    for key in args.keys() - {"cursor", "limit"}:
        text(args[key], key)
    for key, minimum, maximum in (("cursor", 0, None), ("limit", 1, 100)):
        if key in args and (type(args[key]) is not int or args[key] < minimum or
                            (maximum is not None and args[key] > maximum)):
            bound = f"{minimum}..{maximum}" if maximum is not None else f">= {minimum}"
            raise ArgumentFailure(f"{key} must be an integer {bound}, not a boolean. Correct this field.")


def validate_apply(args: dict) -> None:
    closed(args, {"operation", "target", "params", "dry_run"}, {"operation", "target", "params"}, "arguments")
    operation = args["operation"]
    if not isinstance(operation, str) or operation not in TARGETS:
        raise ArgumentFailure("Unsupported Bedolaga operation. Inspect scope=operation with a supported operation from scope=catalog.")
    target = TARGETS[operation]
    closed(args["target"], target, target, "target")
    for key, value in args["target"].items():
        text(value, "target." + key)
    if not isinstance(args["params"], dict):
        raise ArgumentFailure("params must be an object. Inspect the addressed operation for its fields.")
    if "dry_run" in args and type(args["dry_run"]) is not bool:
        raise ArgumentFailure("dry_run must be a boolean. Use true for planning or false for the authorized change.")


def validate(name: str, args: dict) -> None:
    if name == INSPECT:
        validate_inspect(args)
    elif name == APPLY:
        validate_apply(args)
    else:
        raise ArgumentFailure("Unknown customization tool. Use the negotiated satellite_customization_inspect or satellite_customization_apply.")
