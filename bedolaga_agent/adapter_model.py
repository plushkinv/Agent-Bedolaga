"""One domain result within the existing tool_result v1 transport."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from bedolaga_agent.protocol import failure, success
from bedolaga_agent.adapter_errors import guidance


def outcome(data: dict, *, runtime: bool = False) -> dict:
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return success(text) if data.get("status") == "ok" else failure(text, runtime=runtime)


def explain(data: dict, code: str, detail: str | None = None, *, phase: str | None = None) -> dict:
    """Append guidance without reclassifying effects or changing journal facts."""
    notes = [detail or guidance(code)]
    if phase == "before_write":
        notes.append("No managed settings or resources were written by this call.")
    elif phase == "write":
        notes.append("Inspect completed/remaining steps and actual state before another mutation; this error is not a rollback receipt.")
    elif phase == "verify":
        notes.append("A write was acknowledged before this verification failure. Check actual state; do not repeat the write to verify it.")
    existing = data.setdefault("warnings", [])
    existing.extend(note for note in notes if note not in existing)
    return data


def error(code: str, *, status: str = "error", detail: str | None = None, phase: str | None = None, **facts) -> dict:
    return explain({"status": status, "error": {"code": code}, "changed": False, "persisted": False, **facts},
                   code, detail, phase=phase)


def subset(actual, expected) -> bool:
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(k in actual and subset(actual[k], v) for k, v in expected.items())
    return actual == expected


@dataclass
class Step:
    key: str
    before: object
    after: object
    write: Callable[[], Awaitable[object]]
    read: Callable[[], Awaitable[object]]
    # False for create/delete/masked secrets or externally irreversible effects.
    recoverable: bool = True
    verification: str = "stored"
    private: bool = False
    changed: bool = True


@dataclass
class Plan:
    steps: list[Step] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    activation: list[dict] = field(default_factory=lambda: [{"kind": "verify_behavior", "state": "not_tested"}])
    source: str = "api"
    notices: list[str] = field(default_factory=list)
