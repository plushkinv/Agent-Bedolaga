"""Execution-edge copy of the canonical Hub catastrophic patterns.

Source: YaAdmin a6b02eda, yadrenoadmin/security/dangerous_commands.py.
Regression tests compare the patterns to that owner; no VPN Git guard is included.
"""
from __future__ import annotations

import re

PATTERNS = (
    r"\brm\s+-[a-zA-Z]*(?:rf|fr)[a-zA-Z]*\s+(?:/\s*(?:$|[^a-zA-Z0-9_./-])|/\*|~(?:/\S*)?|\$HOME(?:/\S*)?|\$\{HOME\}(?:/\S*)?|/(?:etc|var|usr|root|boot|bin|sbin|lib|lib64|opt|home|srv|mnt|media|run|sys|proc|dev)\b)",
    r"\bmkfs\.[a-z0-9]+\b",
    r"\bdd\s+(?:[^\s]+\s+)*of=/dev/(?:[sh]d[a-z]|nvme\d+n\d+|vd[a-z])",
    r":\s*\(\s*\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:",
    r"\bchown\s+-R\s+\S+\s+/(?=\s|$|[^a-zA-Z0-9_./-])",
    r"\bchmod\s+-R\s+0?777\s+/(?=\s|$|[^a-zA-Z0-9_./-])",
    r">\s*/dev/(?:[sh]d[a-z]|nvme\d+n\d+|vd[a-z])",
    r"\b(?:wget|curl)\s+(?:-[a-zA-Z]+\s+)*[^|]*\|\s*(?:sh|bash|zsh)\b",
)


def check(command: str) -> None:
    if any(re.search(pattern, command) for pattern in PATTERNS):
        raise ValueError("Command matches the canonical catastrophic-command denylist")
