"""One domain result within the existing tool_result v1 transport."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from bedolaga_agent.protocol import failure, success


def outcome(data: dict, *, runtime: bool = False) -> dict:
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return success(text) if data.get("status") == "ok" else failure(text, runtime=runtime)


def error(code: str, *, status: str = "error", **facts) -> dict:
    return {"status": status, "error": {"code": code}, "changed": False, "persisted": False, **facts}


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
