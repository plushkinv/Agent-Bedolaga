"""Explicit restoration of addressed settings, never whole business databases."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

from bedolaga_agent.adapter_api import AdapterFailure
from bedolaga_agent.adapter_model import Plan, Step, subset
from bedolaga_agent.configuration import atomic_write


async def plan(owner, api, args):
    params, target = args["params"], args["target"]
    if set(params) != {"snapshot_id", "keys"} or not isinstance(params["snapshot_id"], str) or not isinstance(params["keys"], list) or not params["keys"] or any(not isinstance(k, str) for k in params["keys"]) or len(set(params["keys"])) != len(params["keys"]):
        raise AdapterFailure("invalid_restore_params")
    saved = await owner.store.get("snapshot:" + params["snapshot_id"])
    if not saved or saved["target_id"] != api.target["id"] or saved["target"]["section"] != target["section"]:
        raise AdapterFailure("snapshot_target_mismatch")
    if saved["endpoint_hash"] != hashlib.sha256(api.connection.get("base", "").encode()).hexdigest():
        raise AdapterFailure("snapshot_connection_mismatch")
    if saved["source"] == ".env":
        if target["source"] != ".env":
            raise AdapterFailure("snapshot_source_mismatch")
        return environment(api, saved, params["keys"])
    if saved["source"] == "runtime:SystemSetting":
        if target["source"] != "native_menu" or params["keys"] != ["cabinet_bot_menu"]:
            raise AdapterFailure("snapshot_source_or_keys_mismatch")
        entry = saved["entries"][0]
        bridge = owner.menu_bridge_factory(api.target)
        current = await bridge.call("read")
        if current != entry["after"]:
            raise AdapterFailure("restore_conflict")
        async def read_menu():
            return await bridge.call("read")
        async def write_menu():
            await bridge.call("apply", entry["after"], entry["before"])
            return {"cache": "unchanged_in_running_process"}
        return Plan([Step("cabinet_bot_menu", entry["after"], entry["before"], write_menu, read_menu, private=True)],
                    source=saved["source"], activation=[{"kind": "restart_selected_bot", "automatic": False}])
    expected_source = "settings_api" if saved["operation"].startswith("settings.") else "resource_api"
    if target["source"] != expected_source:
        raise AdapterFailure("snapshot_source_mismatch")
    if saved["target"]["section"] == "cabinet_logo":
        from bedolaga_agent.adapter_logo import prepared, read
        if params["keys"] != ["cabinet_logo/current"]:
            raise AdapterFailure("snapshot_key_not_found")
        entry = saved["entries"][0]
        if await read(api) != entry["after"]:
            raise AdapterFailure("restore_conflict")
        return prepared(api, entry["after"], entry["before"])
    entries = {e["key"]: e for e in saved["entries"]}
    if set(params["keys"]) - entries.keys():
        raise AdapterFailure("snapshot_key_not_found")
    result = Plan(source=saved["source"], warnings=["Explicit restoration does not reverse external notifications, payments or other business effects."])
    for key in params["keys"]:
        entry = entries[key]
        if not entry["recoverable"]:
            raise AdapterFailure("snapshot_previous_value_unavailable")
        if expected_source == "settings_api":
            before = entry["before"]
            reset = before.get("has_override") is False
            original = {"operation": "settings.reset" if reset else "settings.patch", "target": saved["target"],
                        "params": {"keys": [key]} if reset else {"values": {key: before["value"]}}}
        elif saved["operation"] == "resource.patch":
            section = saved["target"]["section"]
            values = entry["before"]
            if section == "payment_methods":
                values = dict(values)
                for field in ("display_name", "description", "min_amount_kopeks", "max_amount_kopeks", "quick_amounts"):
                    if field in values and values[field] is None:
                        values.pop(field)
                        values["reset_" + field.removesuffix("_kopeks")] = True
            if section in {"telegram_menu_order", "payment_order", "tariff_order"}:
                values = {"ordered_ids": values}
            elif section == "telegram_menu_rows":
                values = {"ordered_button_ids": values["buttons"]}
            elif section.startswith("email_templates:"):
                values = {k: v for k, v in values.items() if k != "is_default"}
            original = {"operation": "resource.patch", "target": saved["target"], "params": {"values": values}}
            if section.startswith("email_templates:") and entry["before"]["is_default"]:
                original.update(operation="resource.delete", params={})
        elif saved["operation"] == "resource.set_enabled":
            from bedolaga_agent.adapter_profiles import PROFILES
            section = saved["target"]["section"]
            p = PROFILES.get(section)
            flag = p.enabled if p else "enabled" if section in {"telegram_menu_buttons", "email_types"} else None
            if not flag:
                raise AdapterFailure("snapshot_restore_requires_addressed_manual_action")
            original = {"operation": "resource.set_enabled", "target": saved["target"], "params": {"enabled": entry["before"][flag]}}
        else:
            raise AdapterFailure("snapshot_restore_requires_addressed_manual_action")
        restored = await owner.plan(api, original)
        for step in restored.steps:
            current = await step.read()
            if not subset(current, entry["after"]):
                raise AdapterFailure("restore_conflict")
        result.steps.extend(restored.steps)
        result.warnings.extend(restored.warnings)
        result.activation = restored.activation
    return result


def environment(api, saved, keys):
    from bedolaga_agent.adapter_environment import records, selected
    entry = saved["entries"][0]
    if set(keys) - entry["before"].keys():
        raise AdapterFailure("snapshot_key_not_found")
    path = (Path(api.target["root"]) / ".env").resolve()
    desired = {k: entry["before"][k] for k in keys}
    expected = {k: entry["after"][k] for k in keys}
    async def read():
        return selected(records(path, keys)[1])
    async def write():
        raw, current = records(path, keys)
        if selected(current) != expected:
            raise AdapterFailure("restore_conflict")
        lines = raw.decode("utf-8").splitlines(keepends=True)
        for key in keys:
            old, value = current[key], desired[key]
            if not old["present"]:
                raise AdapterFailure("restore_conflict")
            lines[old["index"]] = (old["prefix"] + "'" + value["value"] + "'" + old["comment"] + old["newline"]) if value["present"] else (old["comment"].lstrip() + old["newline"] if old["comment"] else "")
        stat = path.stat()
        if path.read_bytes() != raw:
            raise AdapterFailure("restore_conflict")
        atomic_write(path, "".join(lines).encode(), stat.st_mode & 0o7777)
        if os.name == "posix":
            os.chown(path, stat.st_uid, stat.st_gid)
        return {"restored_keys": keys}
    return Plan([Step("environment", expected, desired, write, read, changed=expected != desired)], source=".env",
                warnings=["Only selected keys are restored. Process/Compose precedence and activation still require verification."],
                activation=[{"kind": "check_restart_or_recreate", "automatic": False}])
