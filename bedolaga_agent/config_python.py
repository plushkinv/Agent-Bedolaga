"""Trusted local Python configuration and surgical assignment updates."""
from __future__ import annotations

from bedolaga_agent.localization import text as tr

import ast
import runpy
from pathlib import Path


def read(path: Path) -> dict:
    try:
        return runpy.run_path(str(path))
    except Exception as exc:
        line = getattr(exc, "lineno", None)
        suffix = tr('config_python.read.1', line=line) if isinstance(line, int) else ""
        raise ValueError(tr('config_python.read.2', value_0=type(exc).__name__, suffix=suffix)) from None


def patch(source: str, values: dict) -> str:
    """Preserve comments/unrelated Python; replace only changed simple values."""
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise ValueError(tr('config_python.patch.1', value_0=exc.lineno)) from None
    raw = source.encode("utf-8")
    lines = raw.splitlines(keepends=True)
    offsets, offset = [], 0
    for line in lines:
        offsets.append(offset)
        offset += len(line)
    assignments = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            assignments[node.targets[0].id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value:
            assignments[node.target.id] = node.value
    edits, additions = [], []
    for key, value in values.items():
        node = assignments.get(key)
        if node:
            start = offsets[node.lineno - 1] + node.col_offset
            end = offsets[node.end_lineno - 1] + node.end_col_offset
            edits.append((start, end, repr(value).encode("utf-8")))
        else:
            additions.append(f"{key} = {value!r}\n")
    for start, end, value in sorted(edits, reverse=True):
        raw = raw[:start] + value + raw[end:]
    result = raw.decode("utf-8")
    if additions:
        result = result.rstrip("\r\n") + "\n\n" + "".join(additions)
    return result
