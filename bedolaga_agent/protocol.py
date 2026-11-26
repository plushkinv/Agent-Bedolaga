"""Local wire models. Canonical schemas remain owned by YaAdmin Hub."""
from __future__ import annotations

from bedolaga_agent.localization import text as tr

from dataclasses import dataclass
from typing import Any
from uuid import UUID

MODES = {"administration": "protocol.labels.1", "bedolaga_setup": "protocol.labels.2"}
BASE_CAPABILITIES = {"progress_events", "rich_messages_v1", "runtime_context_v1", "knowledge_version_v1", "file_edits_v1", "secret_inputs_v1"}


@dataclass(frozen=True)
class ModeBinding:
    topic: int
    skill: str
    html: bool = False


@dataclass(frozen=True)
class HubBinding:
    """Explicit, agreed integration profile; tests inject their mock profile."""
    satellite_type: str
    modes: dict[str, ModeBinding]


PRODUCTION_BINDING = HubBinding("bedolaga", {
    "administration": ModeBinding(0, "remnawave_bedolaga"),
    "bedolaga_setup": ModeBinding(1002, "bedolaga_configuration", html=True),
})


def mode_binding(binding: HubBinding | None, mode: str) -> ModeBinding:
    if binding is None or mode not in binding.modes:
        raise HubError("incompatible", tr('protocol.mode_binding.1'))
    lane = binding.modes[mode]
    if binding.satellite_type == "bedolaga" and lane != PRODUCTION_BINDING.modes.get(mode):
        raise HubError("incompatible", tr('protocol.mode_binding.2'))
    return lane


def application_identity(value: Any) -> str:
    """Validate the stored identity without normalizing or replacing it."""
    try:
        parsed = UUID(value) if isinstance(value, str) else None
    except ValueError:
        parsed = None
    if parsed is None or parsed.version != 4 or str(parsed) != value:
        raise ValueError(tr("storage.identity_invalid"))
    return value


class HubError(RuntimeError):
    def __init__(self, kind: str, message: str, *, ambiguous: bool = False):
        super().__init__(message)
        self.kind = kind
        self.ambiguous = ambiguous


def success(text: str) -> dict[str, Any]:
    return {"result": text, "error": None, "outcome_schema_version": 1}


def failure(text: str, *, runtime: bool = False, retryable: bool = False) -> dict[str, Any]:
    return {"result": "", "error": text, "outcome_schema_version": 1,
            "failure_kind": "tool_runtime_failed" if runtime else "operation_failed", "retryable": retryable}
