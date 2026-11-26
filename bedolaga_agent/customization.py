"""Bedolaga inspect/apply executors sharing the existing durable tool journal."""
from __future__ import annotations

from bedolaga_agent.localization import text as tr

import asyncio
import hashlib
import json
import time
import uuid
from datetime import datetime, timezone

from bedolaga_agent import adapter_resources as resources
from bedolaga_agent import adapter_readonly as readonly
from bedolaga_agent.adapter_api import API, AdapterFailure, segment
from bedolaga_agent.adapter_model import Plan, Step, error, explain, outcome, subset
from bedolaga_agent.adapter_profiles import LANGUAGE_SECTIONS, PROFILES
from bedolaga_agent.adapter_validation import SCHEMAS, secret_key, setting_value
from bedolaga_agent.customization_contract import APPLY, INSPECT, TARGETS, validate
from bedolaga_agent.tool_diagnostics import ArgumentFailure, values_shape


def redacted(value, key=""):
    if secret_key(key) and key not in {"key", "keys"}:
        if isinstance(value, dict) and {"present", "value"}.issubset(value):
            return {"configured": bool(value["present"] and value["value"]), "redacted": True}
        return {"configured": value is not None and value != "", "redacted": True}
    if isinstance(value, dict):
        return {k: redacted(v, k) for k, v in value.items() if k not in {"recent_uses", "user", "subscription", "created_by"}}
    if isinstance(value, list):
        return [redacted(v) for v in value]
    return value


class Customization:
    def __init__(self, config, store, secrets, connections, *, notify=None):
        self.config, self.store, self.secrets, self.connections = config, store, secrets, connections
        self.notify = notify
        self.locks: dict[str, asyncio.Lock] = {}
        from bedolaga_agent.adapter_cabinet_menu import MenuBridge
        self.menu_bridge_factory = MenuBridge

    async def execute(self, name: str, args: dict, request: dict, checkpoint) -> dict:
        phase = "before_write"
        try:
            validate(name, args)
            target = request["binding"].get("target")
            if not target or not target.get("id"):
                raise AdapterFailure("installation_not_selected")
            connection = await self.store.get("connection:" + target["id"], {})
            pinned = request["binding"].get("connection_base")
            if pinned is not None and connection.get("base") != pinned:
                raise AdapterFailure("connection_changed")
            api = API(self.connections, target, connection)
            if name == INSPECT:
                data = await self.inspect(api, args)
                if len(json.dumps(data, ensure_ascii=False).encode()) > self.config.output_bytes:
                    raise AdapterFailure("inspection_exceeds_output_limit:use_addressed_pages_or_configure_output_bytes")
                return outcome({"status": "ok", "observed_at": datetime.now(timezone.utc).isoformat(), **data})
            # Only local typed mutations share this short critical section.
            # It does not queue user admission or lock universal tools.
            async with self.locks.setdefault(target["id"], asyncio.Lock()):
                plan = await self.plan(api, args)
                phase = "write"
                return await self.apply(api, args, plan, request, checkpoint)
        except ArgumentFailure as exc:
            return outcome(error("invalid_arguments", detail=str(exc), phase=phase))
        except ValueError:
            return outcome(error("invalid_arguments", phase=phase,
                                 detail="A value could not be interpreted, but no specific argument rule was established. Inspect the addressed operation, current state and service diagnostics before a new change."))
        except AdapterFailure as exc:
            return outcome(error(exc.code, status="unsupported" if exc.code.startswith("unsupported") else "error",
                                 detail=exc.guidance, phase="write" if exc.uncertain else phase))

    async def settings(self, api: API) -> list[dict]:
        data = await api.json("/settings")
        if not isinstance(data, list) or any(not isinstance(i, dict) or
            not {"key", "type", "current", "read_only"}.issubset(i) for i in data):
            raise AdapterFailure("incompatible_settings_catalog")
        if len({i["key"] for i in data}) != len(data):
            raise AdapterFailure("incompatible_settings_catalog")
        return data

    @staticmethod
    def setting_public(item):
        result = {k: item[k] for k in ("key", "name", "type", "is_optional", "category", "read_only", "choices", "has_override") if k in item}
        if secret_key(item["key"], item):
            result.update(is_secret=True, configured=bool(item["current"]), value_access="secret_ref_only",
                          recovery="previous_value_unavailable_if_masked", verification="presence_only_if_masked")
        else:
            result.update(current=item["current"], original=item.get("original"))
        return result

    def page(self, items: list, args: dict, *, overhead_bytes: int = 256) -> dict:
        query = args.get("query", "").casefold()
        selected = [i for i in items if query in json.dumps(i, ensure_ascii=False).casefold()]
        start, limit = args.get("cursor", 0), args.get("limit", 20)
        page, used = [], overhead_bytes
        for item in selected[start:start + limit]:
            size = len(json.dumps(item, ensure_ascii=False).encode())
            if used + size > self.config.output_bytes:
                if not page:
                    raise AdapterFailure("item_exceeds_output_limit:use_exact_address_or_configure_output_bytes")
                break
            page.append(item)
            used += size
        end = start + len(page)
        data = {"items": page, "total": len(selected), "cursor": start, "next_cursor": end if end < len(selected) else None}
        if query and not selected:
            data["warnings"] = ["query matches the entire string as a case-insensitive literal substring. "
                "Try a shorter query or an addressed section from the catalog."]
        return data

    async def inspect(self, api, args):
        scope, section = args["scope"], args.get("section")
        if scope == "overview":
            return {"selected_installation": {k: api.target.get(k) for k in ("id", "root", "source_commit", "compose_project")},
                "sources": {"web_key_configured": bool(api.connection.get("web_key_ref")), "cabinet_login_configured": bool(api.connection.get("jwt_ref"))},
                "catalog": "Use catalog with cursor/limit; availability is observed per addressed read.",
                "source_research": "Universal tools remain available in both modes; prefer native settings; source edits require a warning and explicit user consent in dialogue.",
                "verification": "API state is distinct from service activation and behavior."}
        if scope == "settings":
            definitions = await self.settings(api)
            selected = [i for i in definitions if not section or section == "settings" or
                        i.get("category", {}).get("key") == section.removeprefix("settings:")]
            if "key" in args:
                item = next((i for i in selected if i["key"] == args["key"]), None)
                if item is None:
                    raise AdapterFailure("setting_not_found")
                return {"setting": self.setting_public(item), "source": "web:/settings"}
            return {**self.page([self.setting_public(i) for i in selected], args), "source": "web:/settings"}
        if scope == "operation":
            if section in readonly.RESOURCES:
                raise AdapterFailure("unsupported_operation")
            if args["key"] not in TARGETS:
                raise AdapterFailure("unsupported_operation")
            data = {"operation": args["key"], "target_fields": sorted(TARGETS[args["key"]]),
                "dry_run": "Read and validate only; no snapshots, mutation, JWT rotation or activation.",
                "verification": "Read-back of addressed state; behavior must be tested separately.",
                "retry": "Never replay an ambiguous mutation; use inspection and the saved outcome.",
                "secret_warning": "Before secret replacement the operator is notified when the previous value cannot be restored."}
            if args["key"].startswith("settings."):
                data["params"] = {"values": {"CATALOG_KEY": "typed value or {secret_ref: local_name}"}} if args["key"].endswith("patch") else {"keys": ["CATALOG_KEY"]}
            elif args["key"].startswith("resource.") and (section in PROFILES or section and section.partition(":")[0] in LANGUAGE_SECTIONS):
                name, _, p = resources.profile(section)
                if args["key"] not in p.operations:
                    raise AdapterFailure("unsupported_operation")
                schema = p.create if args["key"] == "resource.create" else p.update
                data.update(section=section, params={"values": SCHEMAS.get(schema)} if args["key"] in {"resource.create", "resource.patch"}
                    else {"enabled": "boolean"} if args["key"] == "resource.set_enabled" else {}, warnings=list(p.notes), auth=p.auth)
            else:
                from bedolaga_agent.adapter_special import operation_metadata
                data.update(operation_metadata(args["key"], section))
            return data
        if scope == "catalog":
            entries = [{"section": name + (":ru" if name in LANGUAGE_SECTIONS else ""), "kind": "resource", "auth": p.auth,
                        "operations": p.operations,
                        "availability": "inspect_addressed_resource", "warnings": list(p.notes)} for name, p in PROFILES.items()]
            from bedolaga_agent.adapter_special import catalog
            entries.extend(catalog())
            entries.extend(readonly.catalog())
            try:
                definitions = await self.settings(api)
                categories = sorted({i.get("category", {}).get("key", "unknown") for i in definitions})
                entries.extend({"section": "settings:" + category, "kind": "settings", "availability": "observed", "auth": "web"} for category in categories)
            except AdapterFailure as exc:
                entries.append({"section": "settings", "availability": exc.code})
            if section:
                entries = [i for i in entries if i["section"] == section]
            return self.page(entries, args)
        if scope == "diagnostics":
            from bedolaga_agent.adapter_special import diagnostics
            return self.page(await diagnostics(api, section), args)
        if scope == "resources":
            if section in readonly.RESOURCES:
                return await readonly.inspect(self, api, args)
            if section.partition(":")[0] in PROFILES:
                if "object_id" in args:
                    return {"resource": redacted(await resources.read(api, section, args["object_id"]))}
                return self.page(redacted(await resources.listing(api, section)), args)
            from bedolaga_agent.adapter_special import inspect
            return await inspect(self, api, args)
        raise AdapterFailure("unsupported_scope")

    async def plan(self, api, args) -> Plan:
        operation, target, params = args["operation"], args["target"], args["params"]
        if target["section"] in readonly.RESOURCES:
            raise AdapterFailure("unsupported_operation")
        if operation.startswith("settings."):
            return await self.settings_plan(api, operation, target["section"], params)
        if operation.startswith("resource.") and target["section"].partition(":")[0] in PROFILES:
            return await resources.plan(api, operation, target, params)
        from bedolaga_agent.adapter_special import plan
        return await plan(self, api, args)

    async def settings_plan(self, api, operation, section, params):
        resetting = operation == "settings.reset"
        key = "keys" if resetting else "values"
        if set(params) != {key} or not isinstance(params[key], list if resetting else dict):
            hint = ("settings.reset requires only params.keys, a list of distinct setting names."
                    if resetting else values_shape(params).replace("This operation", "settings.patch"))
            raise AdapterFailure("invalid_arguments", guidance=hint)
        requested = params[key]
        if resetting and (any(not isinstance(k, str) for k in requested) or len(set(requested)) != len(requested)):
            raise AdapterFailure("invalid_arguments", guidance="params.keys must contain distinct strings. Use exact setting keys from scope=settings.")
        definitions = {i["key"]: i for i in await self.settings(api)}
        plan = Plan(source="web:/settings", warnings=[
                    "Database overrides may be shadowed by process/.env/Compose values; read-back observes only the responding process.",
                    "check_source_precedence and verify_behavior are checks, not restart requirements. "
                    "Establish the actual consumer's activation needs; read-back alone does not verify behavior."],
                    activation=[{"kind": "check_source_precedence"}, {"kind": "verify_behavior", "state": "not_tested"}])
        for name in requested:
            item = definitions.get(name)
            if not item:
                raise AdapterFailure("setting_not_found")
            if section != "settings" and item.get("category", {}).get("key") != section.removeprefix("settings:"):
                raise AdapterFailure("setting_section_mismatch")
            if item["read_only"]:
                raise AdapterFailure("setting_read_only")
            private = secret_key(name, item)
            value = item.get("original") if resetting else requested[name]
            if private and not resetting:
                if not isinstance(value, dict) or set(value) != {"secret_ref"} or not isinstance(value["secret_ref"], str):
                    raise AdapterFailure("secret_ref_required")
                try:
                    value = self.secrets.get(value["secret_ref"])
                except (ValueError, KeyError):
                    raise AdapterFailure("secret_ref_unavailable") from None
                plan.notices.append(tr('customization.settings_plan.1') + name + tr('customization.settings_plan.2'))
            if not resetting:
                setting_value(item, value)
            path = "/settings/" + segment(name)

            async def read(path=path, private=private):
                observed = await api.json(path)
                if not isinstance(observed, dict) or "current" not in observed:
                    raise AdapterFailure("incompatible_setting_response")
                return {"configured": bool(observed["current"])} if private else {"value": observed["current"], "has_override": observed.get("has_override")}

            async def write(path=path, value=value):
                await api.request("DELETE" if resetting else "PUT", path,
                    body=None if resetting else {"value": value}, readonly=False)
                return {"acknowledged": True}

            before = {"configured": bool(item["current"])} if private else {"value": item["current"], "has_override": item.get("has_override")}
            after = {"configured": bool(value)} if private else {"value": value, **({"has_override": False} if resetting else {})}
            changed = item.get("has_override") is not False if resetting else private or item["current"] != value
            plan.steps.append(Step(name, before, after, write, read, recoverable=not private,
                verification="presence_only" if private else "responding_process", private=private, changed=changed))
        return plan

    async def apply(self, api, args, plan, request, checkpoint):
        steps = [step for step in plan.steps if step.changed]
        data = {"status": "ok", "operation": args["operation"], "target": args["target"], "changed": False, "persisted": False,
                "dry_run": args.get("dry_run", False), "source": plan.source, "warnings": plan.warnings + plan.notices,
                "activation_required": plan.activation, "verification": {"state": "not_run", "level": "stored"},
                "steps": [{"key": s.key, "changed": s.changed, "recoverable": s.recoverable} for s in plan.steps]}
        if not steps or args.get("dry_run", False):
            data["no_op"] = not steps
            data["planned_changes"] = [s.key for s in steps]
            return outcome(data)
        if plan.notices:
            if self.notify is None:
                return outcome(error("prechange_notice_unavailable", warnings=plan.notices, phase="before_write"))
            try:
                await self.notify(request, "\n".join(plan.notices))
            except Exception:
                return outcome(error("prechange_notice_delivery_failed", warnings=plan.notices, phase="before_write"))
        snapshot_id = uuid.uuid4().hex
        snapshot = {"id": snapshot_id, "created": time.time(), "request_id": request["id"], "target_id": api.target["id"],
                    "endpoint_hash": hashlib.sha256(api.connection.get("base", "").encode()).hexdigest(),
                    "operation": args["operation"], "target": args["target"], "source": plan.source, "unresolved": True,
                    "entries": [{"key": s.key, "before": s.before, "after": s.after, "recoverable": s.recoverable} for s in steps]}
        await self.store.set("snapshot:" + snapshot_id, snapshot)
        data.update(backup_id=snapshot_id, completed=[], remaining=[s.key for s in steps])
        for step in steps:
            # Preserve known consequences in the existing tool row before a possible effect.
            pending = {**data, "status": "unknown_outcome", "changed": None, "persisted": None,
                       "uncertain_step": step.key, "error": {"code": "interrupted_operation"},
                       "warnings": list(data["warnings"])}
            explain(pending, "interrupted_operation", phase="write")
            await checkpoint(outcome(pending, runtime=True))
            try:
                actual = await step.read()
                if actual != step.before:
                    raise AdapterFailure("source_conflict")
            except AdapterFailure as exc:
                data.update(status="partial" if data["completed"] else "error", error={"code": exc.code})
                explain(data, exc.code, exc.guidance, phase="write" if data["completed"] else "before_write")
                break
            try:
                receipt = await step.write()
            except AdapterFailure as exc:
                data.update(status="unknown_outcome" if exc.uncertain else "partial" if data["completed"] else "error",
                            changed=None if exc.uncertain else bool(data["completed"]), persisted=None if exc.uncertain else bool(data["completed"]),
                            error={"code": exc.code}, uncertain_step=step.key if exc.uncertain else None)
                explain(data, exc.code, exc.guidance, phase="write")
                break
            data["changed"], data["persisted"] = True, True
            data["completed"].append({"key": step.key, "receipt": receipt, "persisted": True, "verification": "pending"})
            data["remaining"].remove(step.key)
            pending = {**data, "status": "unknown_outcome", "error": {"code": "verification_interrupted"},
                       "warnings": list(data["warnings"])}
            explain(pending, "verification_interrupted", phase="verify")
            await checkpoint(outcome(pending, runtime=True))
            try:
                actual = await step.read()
                confirmed = subset(actual, step.after)
                data["completed"][-1].update(verification="confirmed" if confirmed else "mismatch", level=step.verification,
                                            read_back={"redacted": True} if step.private else redacted(actual))
                encoded = json.dumps(data["completed"][-1]["read_back"], ensure_ascii=False).encode()
                if len(encoded) > self.config.output_bytes // 4:
                    data["completed"][-1]["read_back"] = {"omitted_bytes": len(encoded), "sha256": hashlib.sha256(encoded).hexdigest()}
                if not confirmed:
                    data.update(status="partial", error={"code": "verification_mismatch"})
                    explain(data, "verification_mismatch", phase="verify")
                    break
            except AdapterFailure as exc:
                data.update(status="partial", error={"code": "verification_unavailable:" + exc.code})
                explain(data, "verification_unavailable:" + exc.code, exc.guidance, phase="verify")
                break
        data["verification"] = {"state": "confirmed" if data["status"] == "ok" else "incomplete", "level": "stored_or_reported_process_only", "behavior": "not_tested"}
        snapshot["unresolved"] = data["status"] not in {"ok", "error"}
        snapshot["outcome"] = data["status"]
        await self.store.set("snapshot:" + snapshot_id, snapshot)
        return outcome(data)

    async def prune_snapshots(self):
        cutoff = time.time() - self.config.snapshot_retention_days * 86400
        for key, value in (await self.store.prefix("snapshot:")).items():
            request = await self.store.request(value["request_id"])
            if value["created"] < cutoff and not value.get("unresolved") and request and request["state"] == "terminal":
                await self.store.delete(key)
