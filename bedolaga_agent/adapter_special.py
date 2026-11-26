"""Specialized native semantics that cannot be expressed as ordinary CRUD."""
from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
import stat
import re
from copy import deepcopy
from pathlib import Path

import aiohttp

from bedolaga_agent import adapter_resources as resources
from bedolaga_agent.adapter_api import AdapterFailure, segment
from bedolaga_agent.adapter_model import Plan, Step
from bedolaga_agent.adapter_validation import SCHEMAS, fields, validate_schema
from bedolaga_agent.tool_diagnostics import values_shape
from bedolaga_agent.adapter_errors import guidance

EMAIL = "/cabinet/admin/email-templates"
SPECIAL = {
    "telegram_menu_buttons": ("web", ["resource.create", "resource.patch", "resource.delete", "resource.set_enabled"]),
    "telegram_menu_rows": ("web", ["resource.create", "resource.patch", "resource.delete"]),
    "telegram_menu_order": ("web", ["resource.patch"]),
    "cabinet_bot_menu": ("local_runtime", ["resource.patch"]),
    "cabinet_logo": ("cabinet", ["resource.patch", "resource.delete"]),
    "trial_tariffs": ("cabinet", ["resource.set_enabled"]),
    "tariff_order": ("cabinet", ["resource.patch"]),
    "payment_order": ("cabinet", ["resource.patch"]),
    "email_types": ("cabinet", ["resource.set_enabled"]),
    "email_templates": ("cabinet", ["resource.patch", "resource.delete"]),
    "media": ("web", ["resource.create"]),
    "environment": ("local", ["configuration.patch", "configuration.restore"]),
    "snapshots": ("local", ["configuration.restore"]),
}


def catalog():
    return [{"section": name, "kind": "native_resource", "auth": auth, "operations": ops,
             "availability": "inspect_addressed_resource"} for name, (auth, ops) in SPECIAL.items()]


def operation_metadata(operation, section):
    params = {
        "telegram_menu_buttons": {"values": SCHEMAS["AddCustomButtonRequest" if operation == "resource.create" else "ButtonUpdateRequest"]},
        "telegram_menu_rows": {"values": SCHEMAS["AddRowRequest"] if operation == "resource.create" else {"ordered_button_ids": ["existing_button_id"]}},
        "telegram_menu_order": {"values": {"ordered_ids": ["existing_row_id"]}},
        "payment_order": {"values": {"ordered_ids": ["existing_method_id"]}},
        "tariff_order": {"values": {"ordered_ids": ["existing_tariff_id"]}},
        "email_templates": {"values": SCHEMAS["EmailTemplateUpdate"]},
        "environment": {"values": {"DECLARED_KEY": "typed value or {secret_ref: local_name}"}},
        "cabinet_bot_menu": {"values": {"rows": {"row_1": {"buttons": ["home"], "max_per_row": 1}},
            "buttons": {"home": {"labels": {"ru": "Главная"}, "enabled": True}}, "ordered_rows": ["row_1"]}},
        "media": {"path": "local_file_path", "media_type": "photo|video|document", "caption": "optional text"},
        "cabinet_logo": {"path": "local PNG/JPEG/WebP/SVG file, at most 5 MiB; object_id=current"},
    }
    if operation == "configuration.restore":
        return {"params": {"snapshot_id": "local snapshot ID", "keys": ["exact saved step key"]},
                "sources": ["settings_api", "resource_api", ".env", "native_menu"], "conflict_check": "Current addressed state must match snapshot.after."}
    name = (section or "").partition(":")[0]
    if operation not in SPECIAL.get(name, (None, []))[1]:
        raise AdapterFailure("unsupported_section_or_operation")
    if operation == "resource.set_enabled":
        return {"params": {"enabled": "boolean"}, "trial_effect": "Selecting a trial tariff clears the flag on all others."}
    if operation == "resource.delete":
        return {"params": {}, "recovery": "Deletion and external effects may not be reversible."}
    if name not in params:
        raise AdapterFailure("unsupported_section_or_operation")
    return {"params": params[name]}


async def menu_state(api):
    observed = {}
    for key in ("MENU_LAYOUT_ENABLED", "MAIN_MENU_MODE"):
        try:
            data = await api.json("/settings/" + key)
            observed[key] = data.get("current")
        except AdapterFailure as exc:
            observed[key] = {"state": exc.code, "warnings": [exc.guidance or guidance(exc.code)]}
    active = "unknown"
    if observed["MENU_LAYOUT_ENABLED"] is True:
        active = "telegram_menu_buttons"
    elif observed["MENU_LAYOUT_ENABLED"] is False:
        active = "cabinet_bot_menu" if observed["MAIN_MENU_MODE"] == "cabinet" else "legacy_buttons" if isinstance(observed["MAIN_MENU_MODE"], str) else "unknown"
    return {"section": "telegram_menu", "active_mechanism": active, "observed": observed,
            "surface": "Telegram keyboard, not Cabinet web navigation", "automatic_switch": False,
            "warnings": ["active_mechanism is inferred from available responding-process settings, not a rendered-keyboard check."]}


async def diagnostics(api, section):
    result = []
    if not section or "menu" in section or section == "legacy_buttons":
        result.append(await menu_state(api))
    if section in {None, "settings", "environment"}:
        result.append({"section": "source_precedence", "state": "inspect_actual_deployment",
            "order": "Process/.env/Compose can shadow DB settings. Frontend build inputs need a build, not just a service restart.",
            "agent_root": "Independent from selected_installation.root; no shared cwd/process assumed."})
    if section in {None, "payments", "payment_methods"}:
        try:
            methods = await resources.listing(api, "payment_methods")
            result.append({"section": "payments", "methods": [{k: i.get(k) for k in ("method_id", "is_enabled", "is_provider_configured")} for i in methods],
                "webhook_and_payment_behavior": "not_tested"})
        except AdapterFailure as exc:
            result.append({"section": "payments", "state": exc.code, "warnings": [exc.guidance or guidance(exc.code)]})
    if section and section.partition(":")[0] in resources.PROFILES:
        try:
            items = await resources.listing(api, section)
            result.append({"section": section, "state": "observed", "count": len(items), "permission": "read only; write authorized per operation upstream"})
        except AdapterFailure as exc:
            result.append({"section": section, "state": exc.code, "warnings": [exc.guidance or guidance(exc.code)]})
    return result or [{"section": section, "state": "use_addressed_inspection"}]


async def inspect(owner, api, args):
    section, _, suffix = args["section"].partition(":")
    identity = args.get("object_id")
    if section in {"telegram_menu_buttons", "telegram_menu_rows", "telegram_menu_order"}:
        menu = await api.json("/menu-layout")
        if not isinstance(menu.get("buttons"), dict) or not isinstance(menu.get("rows"), list):
            raise AdapterFailure("incompatible_menu")
        items = [{**v, "object_id": k} for k, v in menu["buttons"].items()] if section.endswith("buttons") else (
            [{**v, "object_id": v["id"]} for v in menu["rows"]] if section.endswith("rows") else [{"object_id": "current", "ordered_ids": [r["id"] for r in menu["rows"]]}])
    elif section == "cabinet_bot_menu":
        items = [{"object_id": "current", **await api.json("/cabinet/admin/menu-layout", auth="cabinet"),
                  "source": "responding_process_cache", "write_path": "two verified native SystemSetting rows",
                  "activation": "restart selected bot separately; cache reload on startup"}]
    elif section == "cabinet_logo":
        branding = await api.json("/cabinet/branding", auth="cabinet")
        items = [{"object_id": "current", **{k: branding.get(k) for k in ("has_custom_logo", "logo_url", "logo_letter")}}]
    elif section in {"trial_tariffs", "tariff_order", "payment_order"}:
        data = await resources.listing(api, "payment_methods" if section == "payment_order" else "tariffs")
        items = [{"object_id": i["object_id"], "is_trial_available": i.get("is_trial_available"), "name": i.get("name")} for i in data] if section == "trial_tariffs" else [{"object_id": "current", "ordered_ids": [i["object_id"] for i in data]}]
    elif section == "email_types":
        data = await api.json(EMAIL, auth="cabinet")
        items = [{**i, "object_id": i["type"]} for i in data["items"]]
    elif section == "email_templates":
        if not suffix:
            raise AdapterFailure("section_requires_email_type:email_templates:TYPE")
        data = await api.json(EMAIL + "/" + segment(suffix), auth="cabinet")
        items = [{**v, "object_id": k, "context_vars": data["context_vars"], "required_vars": data["required_vars"],
                  "common_context_vars": data["common_context_vars"]} for k, v in data["languages"].items()]
    elif section == "environment":
        from bedolaga_agent.adapter_environment import declarations, records, selected
        root = Path(api.target.get("root") or "/missing-agent-target")
        definitions = declarations(root)
        _, values = records(root / ".env", [identity] if identity else list(definitions))
        items = []
        from bedolaga_agent.adapter_validation import secret_key
        for key, definition in definitions.items():
            if identity and key != identity:
                continue
            value = values[key]
            items.append({"object_id": key, **definition, "present": value["present"], "source": ".env",
                          **({"configured": bool(value["value"]), "is_secret": True} if secret_key(key, definition) else {"value": value["value"]})})
    elif section == "snapshots":
        items = [{"object_id": v["id"], "created": v["created"], "target": v["target"], "unresolved": v["unresolved"],
                  "keys": [{"key": e["key"], "recoverable": e["recoverable"]} for e in v["entries"]]}
                 for v in (await owner.store.prefix("snapshot:")).values() if v["target_id"] == api.target["id"]]
    elif section == "media":
        return {"upload": operation_metadata("resource.create", "media"), "inventory": "Telegram has no media listing API; use the completed upload's file_id."}
    else:
        raise AdapterFailure("unsupported_section")
    if identity:
        item = next((i for i in items if i["object_id"] == identity), None)
        if item is None:
            raise AdapterFailure("not_found")
        return {"resource": item}
    return owner.page(items, args)


def values(params):
    if set(params) != {"values"} or not isinstance(params["values"], dict):
        raise AdapterFailure("invalid_arguments", guidance=values_shape(params))
    return deepcopy(params["values"])


def ordered_ids(value, existing):
    if not isinstance(value, list) or any(not isinstance(i, str) for i in value) or len(set(value)) != len(value) or set(value) - set(existing):
        raise AdapterFailure("invalid_order")
    return value + [i for i in existing if i not in value]


async def plan(owner, api, args):
    op, target, params = args["operation"], args["target"], args["params"]
    section, _, suffix = target["section"].partition(":")
    object_id = target.get("object_id")
    if op == "configuration.restore":
        from bedolaga_agent.adapter_restore import plan as restore
        return await restore(owner, api, args)
    if op == "configuration.patch" and section == "environment":
        from bedolaga_agent.adapter_environment import plan as environment
        return await environment(owner, api, args)
    if op not in SPECIAL.get(section, (None, []))[1]:
        raise AdapterFailure("unsupported_operation")
    if section == "media":
        return await media_plan(api, target, params)
    if section == "cabinet_bot_menu":
        from bedolaga_agent.adapter_cabinet_menu import plan as cabinet_menu
        return await cabinet_menu(owner, api, args)
    if section == "cabinet_logo":
        from bedolaga_agent.adapter_logo import plan as logo
        return await logo(api, args)
    if section.startswith("telegram_menu_"):
        return await menu_plan(api, op, target, params)
    if section == "trial_tariffs":
        if set(params) != {"enabled"} or type(params["enabled"]) is not bool:
            raise AdapterFailure("invalid_arguments", guidance="Trial enablement requires only params.enabled as a boolean. Keep the tariff object_id in target.")
        async def read():
            return {i["object_id"]: i["is_trial_available"] for i in await resources.listing(api, "tariffs")}
        before = await read()
        if object_id not in before:
            raise AdapterFailure("not_found")
        after = {k: k == object_id for k in before} if params["enabled"] else {**before, object_id: False}
        async def write():
            await api.request("POST", "/cabinet/admin/tariffs/" + segment(object_id) + "/trial", auth="cabinet", readonly=False)
            return {"addressed_id": object_id, "other_trial_flags_cleared": params["enabled"]}
        return Plan([Step("trial_tariffs", before, after, write, read, recoverable=False, changed=before[object_id] != params["enabled"])],
            warnings=["Enabling clears trial flags on all tariffs in a separate upstream commit; no automatic retry or rollback."], source="cabinet:tariffs/trial")
    if section in {"payment_order", "tariff_order"}:
        data = values(params)
        if object_id != "current" or set(data) != {"ordered_ids"}:
            raise AdapterFailure("invalid_arguments", guidance="Order changes require target.object_id=current and only params.values.ordered_ids. Use existing string IDs from inspection.")
        resource = "payment_methods" if section == "payment_order" else "tariffs"
        async def read():
            return [i["object_id"] for i in await resources.listing(api, resource)]
        before = await read()
        after = ordered_ids(data["ordered_ids"], before)
        async def write():
            await api.request("PUT", resources.PROFILES[resource].path + "/order", auth="cabinet",
                body={"method_ids" if resource == "payment_methods" else "tariff_ids": after if resource == "payment_methods" else [int(i) for i in after]}, readonly=False)
            return {"ordered_ids": after}
        return Plan([Step(section, before, after, write, read, changed=before != after)], source="cabinet:" + resource + "/order")
    if section in {"email_types", "email_templates"}:
        return await email_plan(api, op, target, params)
    raise AdapterFailure("unsupported_operation")


async def menu_plan(api, op, target, params):
    section, identity = target["section"], target.get("object_id")
    menu = await api.json("/menu-layout")
    active = await menu_state(api)
    notes = ["Active Telegram mechanism: " + active["active_mechanism"] + "; this operation does not change it.",
             *active["warnings"],
             "Read-back is menu configuration, not a rendered Telegram keyboard."]
    create, delete = op == "resource.create", op == "resource.delete"
    if op == "resource.set_enabled":
        if set(params) != {"enabled"} or type(params["enabled"]) is not bool:
            raise AdapterFailure("invalid_arguments", guidance="Button enablement requires only params.enabled as a boolean. Keep the button address in target.")
        data = {"enabled": params["enabled"]}
    elif delete:
        if params:
            raise AdapterFailure("invalid_arguments", guidance="Menu deletion requires an empty params object. Keep the addressed row/button in target.")
        data = {}
    else:
        data = values(params)
    query = None
    if section == "telegram_menu_buttons":
        current = menu["buttons"].get(identity)
        if create:
            fields("AddCustomButtonRequest", data)
            identity = data["id"]
            if identity in menu["buttons"] or data["type"] == "builtin":
                raise AdapterFailure("button_exists_or_builtin_creation")
        elif current is None:
            raise AdapterFailure("not_found")
        elif not delete:
            fields("ButtonUpdateRequest", data)
            for key in ("text", "conditions"):
                if isinstance(data.get(key), dict) and isinstance(current.get(key), dict):
                    data[key] = {**current[key], **data[key]}
        before = None if create else current if delete else {k: current.get(k) for k in data}
        after = None if delete else {k: v for k, v in data.items() if k not in {"id", "row_id"}}
        async def read():
            item = (await api.json("/menu-layout"))["buttons"].get(identity)
            return item if delete or item is None else {k: item.get(k) for k in after}
        path = "/menu-layout/buttons" + ("" if create else "/" + segment(identity))
        method = "POST" if create else "DELETE" if delete else "PATCH"
    elif section == "telegram_menu_order":
        if identity != "current" or set(data) != {"ordered_ids"}:
            raise AdapterFailure("invalid_arguments", guidance="Menu row ordering requires target.object_id=current and only params.values.ordered_ids, using existing row IDs.")
        before = [r["id"] for r in menu["rows"]]
        after = ordered_ids(data["ordered_ids"], before)
        data = {"ordered_ids": after}
        path, method = "/menu-layout/rows/reorder", "POST"
        async def read():
            return [r["id"] for r in (await api.json("/menu-layout"))["rows"]]
    else:
        current = next((r for r in menu["rows"] if r["id"] == identity), None)
        if create:
            fields("AddRowRequest", data)
            identity = data["id"]
            if any(r["id"] == identity for r in menu["rows"]):
                raise AdapterFailure("row_exists")
            before, after = None, {k: v for k, v in data.items() if k != "position"}
            path, method = "/menu-layout/rows", "POST"
        elif current is None:
            raise AdapterFailure("not_found")
        elif delete:
            before, after = current, None
            path, method = "/menu-layout/rows/" + segment(identity), "DELETE"
        else:
            if set(data) != {"ordered_button_ids"}:
                raise AdapterFailure("invalid_arguments", guidance="A row patch requires only params.values.ordered_button_ids. Read the addressed row and supply its existing button IDs.")
            ordered = ordered_ids(data["ordered_button_ids"], current["buttons"])
            before, after = {"buttons": current["buttons"]}, {"buttons": ordered}
            data = {"ordered_button_ids": ordered}
            path, method = "/menu-layout/rows/" + segment(identity) + "/reorder-buttons", "POST"
        async def read():
            item = next((r for r in (await api.json("/menu-layout"))["rows"] if r["id"] == identity), None)
            return item if item is None or delete else {k: item.get(k) for k in after}
    async def write():
        await api.request(method, path, body=None if delete else data, readonly=False)
        return {"object_id": identity}
    return Plan([Step(section + "/" + str(identity), before, after, write, read, recoverable=not create and not delete, changed=before != after)], warnings=notes, source="web:/menu-layout")


async def email_plan(api, op, target, params):
    section, _, notification = target["section"].partition(":")
    identity = target["object_id"]
    notification = identity if section == "email_types" else notification
    if not notification:
        raise AdapterFailure("email_type_required")
    path = EMAIL + "/" + segment(notification)
    current = await api.json(path, auth="cabinet")
    if section == "email_types":
        if set(params) != {"enabled"} or type(params["enabled"]) is not bool:
            raise AdapterFailure("invalid_arguments", guidance="Email type enablement requires only params.enabled as a boolean. Keep the observed type address in target.")
        if not params["enabled"] and current.get("can_disable") is False:
            raise AdapterFailure("email_type_cannot_be_disabled")
        before, after = {"enabled": current["enabled"]}, params.copy()
        async def read():
            return {"enabled": (await api.json(path, auth="cabinet"))["enabled"]}
        address, method, body = path + "/enabled", "PATCH", after
    else:
        if identity not in current["languages"]:
            raise AdapterFailure("unsupported_language")
        previous = current["languages"][identity]
        before = {k: previous[k] for k in ("subject", "body_html", "is_default")}
        if op == "resource.delete":
            if params:
                raise AdapterFailure("invalid_arguments", guidance="Template reset by resource.delete requires an empty params object. Keep the template type and language in target.")
            after = {"subject": previous["default_subject"], "body_html": previous["default_body_html"], "is_default": True}
            method, body = "DELETE", None
        else:
            data = fields("EmailTemplateUpdate", values(params), partial=True)
            body = {k: data.get(k, previous[k]) for k in ("subject", "body_html")}
            if notification == "email_layout":
                body["subject"] = "email_layout"
                if "{content}" not in body["body_html"]:
                    raise AdapterFailure("email_layout_content_required")
            fields("EmailTemplateUpdate", body)
            available = set(current.get("context_vars", {})) | set(current.get("common_context_vars", {}))
            # Native legacy aliases are accepted alongside the runtime catalogue.
            available |= {"new_end_date", "end_date", "amount", "balance", "formatted_required", "reason"}
            used = set(re.findall(r"\{([a-z_]+)\}", body["subject"] + body["body_html"]))
            if set(current.get("required_vars", [])) - used or used - available:
                raise AdapterFailure("email_placeholder_mismatch")
            after, method = {**body, "is_default": False}, "PUT"
        async def read():
            item = (await api.json(path, auth="cabinet"))["languages"][identity]
            return {k: item[k] for k in ("subject", "body_html", "is_default")}
        address = path + "/" + segment(identity)
    async def write():
        await api.request(method, address, auth="cabinet", body=body, readonly=False)
        return {"notification_type": notification, "language": identity if section == "email_templates" else None}
    return Plan([Step(target["section"] + "/" + identity, before, after, write, read, changed=before != after)],
        warnings=["Saving a template/enablement does not send a test message or broadcast."], source="cabinet:" + EMAIL)


async def media_plan(api, target, params):
    if params.keys() - {"path", "media_type", "caption"} or not {"path", "media_type"}.issubset(params) or any(not isinstance(v, str) for v in params.values()):
        raise AdapterFailure("invalid_media_params")
    if params["media_type"] not in {"photo", "video", "document"}:
        raise AdapterFailure("invalid_media_type")
    path = Path(params["path"])
    if not path.is_absolute():
        if not api.target.get("root"):
            raise AdapterFailure("installation_root_unknown")
        path = Path(api.target["root"]) / path
    try:
        info = path.stat()
    except FileNotFoundError:
        raise AdapterFailure("local_file_missing_upload_again") from None
    if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
        raise AdapterFailure("media_file_unavailable")
    def digest():
        try:
            with path.open("rb") as stream:
                return hashlib.file_digest(stream, "sha256").hexdigest()
        except FileNotFoundError:
            raise AdapterFailure("local_file_missing_upload_again") from None
    expected, size = await asyncio.to_thread(digest), info.st_size
    state = {"file_id": None}
    async def read():
        if state["file_id"] is None:
            return None
        result = await api.file_digest("/media/" + segment(state["file_id"]), limit=max(size * 4, 1024 * 1024))
        return result
    async def write():
        if await asyncio.to_thread(digest) != expected:
            raise AdapterFailure("source_conflict")
        try:
            source = path.open("rb")
        except FileNotFoundError:
            raise AdapterFailure("local_file_missing_upload_again") from None
        with source as stream:
            form = aiohttp.FormData()
            form.add_field("file", stream, filename=path.name, content_type=mimetypes.guess_type(path.name)[0] or "application/octet-stream")
            form.add_field("media_type", params["media_type"])
            if "caption" in params:
                form.add_field("caption", params["caption"])
            result = await api.request("POST", "/upload", form=form, readonly=False)
        if not isinstance(result, dict) or not result.get("file_id"):
            raise AdapterFailure("media_identity_unknown", uncertain=True)
        state["file_id"] = result["file_id"]
        return {k: result.get(k) for k in ("file_id", "file_unique_id", "media_type")}
    after = {"sha256": expected, "available": True} if params["media_type"] == "document" else {"available": True}
    return Plan([Step("media/upload", None, after, write, read, recoverable=False, verification="downloaded_bytes" if params["media_type"] == "document" else "availability_only")],
        warnings=["The native upload sends media to Bedolaga's configured admin chat. Photos/videos may be transformed by Telegram.",
                  "The resulting file_id must be assigned to the addressed setting/resource separately."], source="web:/upload")
