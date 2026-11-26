"""Addressed native facts for choosing settings sources and tariff squads."""
from __future__ import annotations

import json

from bedolaga_agent.adapter_api import AdapterFailure, segment


RESOURCES = {
    "server_squads": {
        "path": "/servers", "auth": "web",
        "warnings": ["Use squad_uuid, not object_id, in tariff allowed_squads. "
                     "Availability flags, capacity and groups are reported configuration, not a connection or purchase test."],
    },
    "settings_sources": {
        "path": "/cabinet/admin/settings", "auth": "cabinet",
        "warnings": ["env_locked and has_override are observations of the responding process; null means not reported. "
                     "env_locked does not identify a file or Compose variable. "
                     "has_override=false does not prove that no override is stored in the database."],
    },
}


def catalog():
    return [{"section": name, "kind": "native_resource", "auth": item["auth"],
             "operations": [], "availability": "inspect_addressed_resource", "warnings": item["warnings"]}
            for name, item in RESOURCES.items()]


def server_record(raw):
    if (not isinstance(raw, dict) or type(raw.get("id")) is not int or
            not isinstance(raw.get("squadUuid"), str) or not raw["squadUuid"] or
            not isinstance(raw.get("displayName"), str) or type(raw.get("isAvailable")) is not bool):
        raise AdapterFailure("incompatible_response")
    item = {"object_id": str(raw["id"]), "id": raw["id"], "squad_uuid": raw["squadUuid"],
            "display_name": raw["displayName"], "is_available": raw["isAvailable"]}
    for native, public, kind, nullable in (
        ("countryCode", "country_code", str, True), ("isTrialEligible", "is_trial_eligible", bool, False),
        ("maxUsers", "max_users", int, True), ("currentUsers", "current_users", int, False),
    ):
        if native in raw:
            value = raw[native]
            if not (nullable and value is None) and type(value) is not kind:
                raise AdapterFailure("incompatible_response")
            item[public] = value
    if "promoGroups" in raw:
        groups = raw["promoGroups"]
        if not isinstance(groups, list) or any(not isinstance(g, dict) or type(g.get("id")) is not int or
                                             not isinstance(g.get("name"), str) for g in groups):
            raise AdapterFailure("incompatible_response")
        item["promo_groups"] = [{"id": g["id"], "name": g["name"]} for g in groups]
    return item


def source_record(raw):
    if not isinstance(raw, dict) or not isinstance(raw.get("key"), str) or not raw["key"]:
        raise AdapterFailure("incompatible_response")
    item = {"object_id": raw["key"], "key": raw["key"]}
    for field in ("env_locked", "has_override"):
        value = raw.get(field)
        if value is not None and type(value) is not bool:
            raise AdapterFailure("incompatible_response")
        item[field] = value
    # Never forward current/original, hints, choices or other native fields.
    return item


async def servers(api):
    items, seen, total = [], set(), None
    # Match the existing resource-list bound; this endpoint uses page, not offset.
    for page in range(1, 257):
        data = await api.json("/servers", query={"page": page, "limit": 100, "available": "false"})
        if (not isinstance(data, dict) or not isinstance(data.get("items"), list) or
                type(data.get("total")) is not int or data["total"] < 0 or
                type(data.get("page")) is not int or data["page"] != page or
                type(data.get("limit")) is not int or data["limit"] != 100):
            raise AdapterFailure("incompatible_response")
        if total is not None and data["total"] != total:
            raise AdapterFailure("inspection_incomplete")
        total = data["total"]
        batch = [server_record(raw) for raw in data["items"]]
        if len(batch) > 100 or any(item["object_id"] in seen for item in batch):
            raise AdapterFailure("inspection_incomplete")
        seen.update(item["object_id"] for item in batch)
        items.extend(batch)
        if len(seen) != len(items) or len(items) > total:
            raise AdapterFailure("inspection_incomplete")
        if len(items) == total:
            return items
        if len(batch) < 100:
            raise AdapterFailure("inspection_incomplete")
    raise AdapterFailure("inspection_incomplete")


async def inspect(owner, api, args):
    section, identity = args["section"], args.get("object_id")
    spec = RESOURCES[section]
    metadata = {"source": spec["auth"] + ":" + spec["path"], "warnings": spec["warnings"]}
    normalize = server_record if section == "server_squads" else source_record
    if identity is not None:
        item = normalize(await api.json(spec["path"] + "/" + segment(identity), auth=spec["auth"]))
        if item["object_id"] != identity:
            raise AdapterFailure("incompatible_response")
        data = {"resource": item}
    else:
        if section == "server_squads":
            items = await servers(api)
        else:
            raw = await api.json(spec["path"], auth=spec["auth"])
            if not isinstance(raw, list):
                raise AdapterFailure("incompatible_response")
            items = [normalize(item) for item in raw]
            if len({item["object_id"] for item in items}) != len(items):
                raise AdapterFailure("incompatible_response")
        data = owner.page(items, args, overhead_bytes=256 + len(json.dumps(metadata, ensure_ascii=False).encode()))
    return {**data, **metadata,
            "warnings": [*data.get("warnings", []), *spec["warnings"]]}
