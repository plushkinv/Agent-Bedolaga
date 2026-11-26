"""Owner-approved native adapter preserving unknown fields of two menu settings."""
from __future__ import annotations

import json
import os
import re
import shutil
from copy import deepcopy
from pathlib import Path

from bedolaga_agent.adapter_api import AdapterFailure
from bedolaga_agent.adapter_model import Plan, Step
from bedolaga_agent.menu_worker import KEYS, MARKER
from bedolaga_agent.processes import run

BUILTINS = {"home", "subscription", "balance", "referral", "support", "info", "admin", "language"}
LOCALES = {"ru", "en", "ua", "zh", "fa"}
DEFAULT_ROWS = {"row_" + str(i): {"id": "row_" + str(i), "buttons": buttons, "max_per_row": len(buttons)} for i, buttons in enumerate(
    [["home"], ["subscription", "balance"], ["referral", "support"], ["info", "language"], ["admin"]], 1)}
DEFAULT_STYLES = {k: {"style": "success" if k in {"subscription", "referral"} else "danger" if k == "admin" else "primary",
                      "icon_custom_emoji_id": "", "enabled": True, "labels": {}} for k in BUILTINS}


class MenuBridge:
    def __init__(self, target, *, runner=run):
        self.target, self.runner = target, runner

    async def call(self, action, before=None, after=None):
        components = [c for c in self.target.get("components", []) if c.get("kind") == "bot"]
        if len(components) != 1:
            raise AdapterFailure("menu_runtime_ambiguous_or_unavailable")
        component = components[0]
        script = Path(__file__).with_name("menu_worker.py").read_text("utf-8")
        cwd, environment = None, None
        if component.get("execution") == "docker":
            binary = shutil.which("docker")
            if not binary or not component.get("container"):
                raise AdapterFailure("menu_runtime_unavailable")
            argv = [binary, "exec", "-i", component["container"], "python", "-c", script]
        elif component.get("execution") == "systemd" and os.name == "posix":
            binary = shutil.which("systemctl")
            if not binary:
                raise AdapterFailure("menu_runtime_unavailable")
            result = await self.runner([binary, "show", component["service"], "--property=MainPID", "--value"], timeout=5)
            pid = result.output.strip()
            if result.code or not pid.isdecimal() or int(pid) <= 1:
                raise AdapterFailure("menu_runtime_unavailable")
            process = Path("/proc") / pid
            try:
                argv0 = (process / "cmdline").read_bytes().split(b"\0")[0].decode()
                cwd = (process / "cwd").resolve(strict=True)
                executable = Path(argv0)
                if not executable.is_absolute():
                    executable = cwd / executable
                if not re.fullmatch(r"python(?:3(?:\.\d+)?)?", executable.name) or not executable.is_file():
                    raise AdapterFailure("menu_python_runtime_unrecognized")
                environment = dict(part.decode().split("=", 1) for part in (process / "environ").read_bytes().split(b"\0") if b"=" in part)
                argv = [str(executable), "-c", script]
            except (OSError, UnicodeError):
                raise AdapterFailure("menu_runtime_unavailable") from None
        else:
            raise AdapterFailure("menu_runtime_unavailable")
        payload = {"action": action, **({"before": before, "after": after} if action == "apply" else {})}
        result = await self.runner(argv, cwd=cwd, env=environment, stdin=json.dumps(payload).encode(), timeout=30, limit=2 * 1024 * 1024)
        if result.code or result.timed_out or result.truncated:
            raise AdapterFailure("menu_worker_unavailable", uncertain=action == "apply")
        lines = [line[len(MARKER):] for line in result.output.splitlines() if line.startswith(MARKER)]
        try:
            data = json.loads(lines[-1]) if len(lines) == 1 else None
            if not isinstance(data, dict):
                raise ValueError()
        except ValueError:
            raise AdapterFailure("menu_worker_invalid_response", uncertain=action == "apply") from None
        if data.get("error"):
            raise AdapterFailure(data["error"], uncertain=data.get("uncertain", False))
        return data["values"]


def decoded(raw):
    try:
        values = {key: json.loads(raw[key]["raw"]) if raw[key]["present"] and raw[key]["raw"] else {} for key in KEYS}
        if any(not isinstance(v, dict) for v in values.values()):
            raise ValueError()
        return values
    except (KeyError, TypeError, ValueError):
        raise AdapterFailure("incompatible_menu_storage") from None


def change(raw, values):
    if not isinstance(values, dict) or values.keys() - {"rows", "buttons", "ordered_rows"}:
        raise AdapterFailure("invalid_menu_params")
    if any(k in values and not isinstance(values[k], dict) for k in ("rows", "buttons")):
        raise AdapterFailure("invalid_menu_params")
    if not any(values.values()):
        return deepcopy(raw)
    data = decoded(raw)
    layout, styles = data[KEYS[0]], data[KEYS[1]]
    # Materialize only the native defaults when the initial layout is absent.
    if (values.get("rows") or values.get("ordered_rows")) and not any(k.startswith("row_") for k in layout):
        layout.update(deepcopy(DEFAULT_ROWS))
    for identity, patch in values.get("rows", {}).items():
        if not re.fullmatch(r"row_[1-9][0-9]*", identity) or not isinstance(patch, dict) or patch.keys() - {"buttons", "max_per_row"}:
            raise AdapterFailure("invalid_menu_row", guidance="values.rows keys must match row_[1-9][0-9]*; each patch may contain only buttons and max_per_row.")
        previous = layout.get(identity, {"id": identity, "buttons": [], "max_per_row": 1})
        row = {**previous, **patch}
        widths, button_limit = {1, 2, 3}, 8
        if type(row.get("max_per_row")) is not int or row["max_per_row"] not in widths or not isinstance(row.get("buttons"), list) or not 1 <= len(row["buttons"]) <= button_limit or any(not isinstance(b, str) for b in row["buttons"]):
            raise AdapterFailure("invalid_menu_row", guidance=f"A row needs 1..{button_limit} string button IDs and integer max_per_row in {sorted(widths)}. Inspect existing button IDs before correcting the row.")
        layout[identity] = row
    for identity, patch in values.get("buttons", {}).items():
        if not isinstance(patch, dict) or patch.keys() - {"style", "icon_custom_emoji_id", "enabled", "labels", "url", "open_in"}:
            raise AdapterFailure("invalid_menu_button")
        custom = identity.startswith("custom_")
        if identity not in BUILTINS and not custom:
            raise AdapterFailure("unknown_menu_button")
        if not custom and patch.keys() & {"url", "open_in"}:
            raise AdapterFailure("builtin_button_url_not_editable")
        mapping = layout.setdefault("custom_buttons", {}) if custom else styles
        previous = mapping.get(identity, {"id": identity} if custom else {})
        updated = {**previous, **patch}
        if "labels" in patch:
            label_limit = 100
            if not isinstance(patch["labels"], dict) or any(k not in LOCALES or not isinstance(v, str) or len(v.strip()) > label_limit for k, v in patch["labels"].items()):
                raise AdapterFailure("invalid_menu_label", guidance=f"labels must be an object with locale keys {', '.join(sorted(LOCALES))} and string values of at most {label_limit} characters after trimming. Preserve other locales.")
            updated["labels"] = {**previous.get("labels", {}), **{k: v.strip() for k, v in patch["labels"].items()}}
        styles_allowed = {"primary", "success", "danger", "default"}
        if updated.get("style", "primary") not in styles_allowed or type(updated.get("enabled", True)) is not bool or not isinstance(updated.get("icon_custom_emoji_id", ""), str):
            raise AdapterFailure("invalid_menu_style", guidance=f"Button style must be one of {', '.join(sorted(styles_allowed))}; enabled must be boolean and icon_custom_emoji_id a string.")
        if custom and (not isinstance(updated.get("url"), str) or not updated["url"].startswith(("http://", "https://", "tg://")) or updated.get("open_in", "external") not in {"external", "webapp"} or updated.get("open_in") == "webapp" and not updated["url"].startswith("https://")):
            raise AdapterFailure("invalid_menu_url")
        mapping[identity] = updated
    if "ordered_rows" in values:
        from bedolaga_agent.adapter_special import ordered_ids
        existing = sorted((k for k in layout if re.fullmatch(r"row_[1-9][0-9]*", k)), key=lambda k: int(k[4:]))
        order = ordered_ids(values["ordered_rows"], existing)
        reordered = [deepcopy(layout[k]) for k in order]
        for key, row in zip(existing, reordered):
            layout[key] = row
    # Only changed rows are checked against currently known buttons; unrelated
    # future rows/fields remain byte-for-byte semantic JSON data.
    known = BUILTINS | layout.get("custom_buttons", {}).keys()
    for identity in values.get("rows", {}):
        if any(b not in known for b in layout[identity]["buttons"]):
            raise AdapterFailure("unknown_menu_button_reference")
    return {k: {"present": True, "raw": json.dumps(v, ensure_ascii=False, separators=(",", ":"))} if v != decoded(raw)[k] else raw[k] for k, v in data.items()}


async def plan(owner, api, args):
    if args["operation"] != "resource.patch" or args["target"].get("object_id") != "current" or set(args["params"]) != {"values"}:
        raise AdapterFailure("invalid_menu_operation")
    bridge = owner.menu_bridge_factory(api.target)
    before = await bridge.call("read")
    after = change(before, args["params"]["values"])
    async def read():
        return await bridge.call("read")
    async def write():
        await bridge.call("apply", before, after)
        return {"rows": list(KEYS), "cache": "unchanged_in_running_process"}
    return Plan([Step("cabinet_bot_menu", before, after, write, read, private=True, changed=before != after)], source="runtime:SystemSetting",
        warnings=["Only CABINET_MENU_LAYOUT and CABINET_BUTTON_STYLES are changed; unknown fields are preserved.",
                  "Bot 5.1.1 reloads these caches on startup. This worker cannot refresh another process's cache.",
                  "No restart is performed. Stored success is not active-menu verification."],
        activation=[{"kind": "restart_selected_bot", "automatic": False}, {"kind": "read_cached_menu_api_and_test_keyboard", "state": "not_tested"}])
