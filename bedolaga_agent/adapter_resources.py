"""Typed resource operations over the installation's own Web/Cabinet APIs."""
from __future__ import annotations

import re
from copy import deepcopy

from bedolaga_agent.adapter_api import API, AdapterFailure, segment
from bedolaga_agent.adapter_model import Plan, Step, subset
from bedolaga_agent.adapter_profiles import LANGUAGE_SECTIONS, PROFILES, Profile
from bedolaga_agent.adapter_validation import SCHEMAS, fields
from bedolaga_agent.tool_diagnostics import values_shape


def profile(section: str) -> tuple[str, str | None, Profile]:
    name, separator, language = section.partition(":")
    if name not in PROFILES:
        raise AdapterFailure("unsupported_section")
    if name in LANGUAGE_SECTIONS:
        language = language if separator else "ru"
        if not re.fullmatch(r"[a-z]{2,10}", language):
            raise AdapterFailure("invalid_language")
    elif separator:
        raise AdapterFailure("invalid_section")
    return name, language or None, PROFILES[name]


def language_query(language):
    return {"language": language, "fallback": "false", "include_disabled": "true", "include_inactive": "true"} if language else {}


async def listing(api: API, section: str) -> list[dict]:
    name, language, p = profile(section)
    if p.singleton:
        return [{**await api.json(p.path, auth=p.auth, query=language_query(language)), "object_id": "current"}]
    result = []
    for offset in range(0, 25600, 100):
        query = language_query(language)
        if p.paginated:
            query.update(limit=100, offset=offset, include_inactive="true")
        data = await api.json(p.path, auth=p.auth, query=query)
        items = data.get(p.items) if p.items and isinstance(data, dict) else data
        if not isinstance(items, list) or any(not isinstance(i, dict) or p.identity not in i for i in items):
            raise AdapterFailure("incompatible_response")
        result.extend({**i, "object_id": str(i[p.identity])} for i in items)
        if not p.paginated or not items or len(result) >= data.get("total", offset + len(items)):
            return result
    raise AdapterFailure("inspection_incomplete")


async def read(api: API, section: str, object_id: str) -> dict:
    name, language, p = profile(section)
    if p.singleton:
        if object_id != "current":
            raise AdapterFailure("invalid_object_id")
        data = await api.json(p.path, auth=p.auth, query=language_query(language))
    elif p.exact:
        data = await api.json(p.path + "/" + segment(object_id), auth=p.auth, query=language_query(language))
    else:
        data = next((i for i in await listing(api, section) if i["object_id"] == object_id), None)
        if data is None:
            raise AdapterFailure("not_found")
    if not isinstance(data, dict):
        raise AdapterFailure("incompatible_response")
    if language and data.get("language", language) != language:
        raise AdapterFailure("language_fallback_conflict")
    if name == "tariffs":
        data = deepcopy(data)
        if "promo_groups" in data:
            data["promo_group_ids"] = sorted(g["id"] for g in data["promo_groups"] if g.get("is_selected"))
        if "period_prices" in data:
            data["period_prices"] = sorted(({k: p[k] for k in ("days", "price_kopeks")} for p in data["period_prices"]), key=lambda p: p["days"])
    return data


def normalize(name: str, values: dict, current: dict) -> dict:
    values = deepcopy(values)
    # Addressed map edits preserve other languages, discounts and sub-options.
    for key in ("text", "labels", "title", "content", "period_discounts", "sub_options", "server_traffic_limits"):
        if isinstance(values.get(key), dict) and isinstance(current.get(key), dict):
            values[key] = {**current[key], **values[key]}
    if name in {"welcome_texts", "main_menu_messages", "legacy_buttons", "campaigns", "branding"}:
        for key in ("text", "message_text", "name", "start_parameter", "action_value"):
            if isinstance(values.get(key), str):
                values[key] = values[key].strip()
                if not values[key] and name != "branding":
                    raise AdapterFailure("empty_text")
    branding_limit = 50
    if name == "branding" and len(values.get("name", "")) > branding_limit:
        raise AdapterFailure("invalid_branding_name", guidance=f"values.name must contain at most {branding_limit} characters after trimming.")
    if name == "campaigns":
        required_positive = {"balance": ("balance_bonus_kopeks",), "subscription": ("subscription_duration_days",),
                             "tariff": ("tariff_id", "tariff_duration_days")}.get(values.get("bonus_type"), ())
        for key in required_positive:
            if key in values and values[key] is not None and values[key] <= 0:
                raise AdapterFailure("invalid_campaign_bonus", guidance=f"values.{key} must be positive for the selected bonus_type. Correct this field without changing the requested bonus type.")
    if name == "theme_colors" and any(v is not None and not re.fullmatch(r"#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?", v) for v in values.values()):
        raise AdapterFailure("invalid_color")
    if name == "themes" and not any({**current, **values}.get(k) for k in ("dark", "light")):
        raise AdapterFailure("one_theme_required")
    if name == "animation_config" and values.get("settings") is not None:
        obj = values["settings"]
        max_items, max_key, max_text = 20, 50, 200
        if len(obj) > max_items or any(len(k) > max_key or isinstance(v, (dict, list)) or isinstance(v, str) and len(v) > max_text for k, v in obj.items()):
            raise AdapterFailure("invalid_animation_settings", guidance=f"values.settings allows at most {max_items} scalar entries, keys of at most {max_key} characters and text values of at most {max_text} characters. Nested objects/lists are not allowed.")
    if name == "legacy_buttons" and "action_value" in values and not values["action_value"].startswith(("https://", "http://")):
        raise AdapterFailure("invalid_button_url")
    if name == "channels":
        if "channel_link" in values and values["channel_link"] is not None:
            link = values["channel_link"].strip()
            link = "https://t.me/" + link[1:] if link.startswith("@") else link.replace("http://t.me/", "https://t.me/", 1)
            if not link.startswith("https://t.me/"):
                raise AdapterFailure("invalid_channel_link")
            values["channel_link"] = link
        if "channel_id" in values and values["channel_id"] is not None:
            value = values["channel_id"].strip()
            if re.fullmatch(r"\d{10,13}", value):
                value = "-100" + value
            if not re.fullmatch(r"-100\d{10,13}", value):
                raise AdapterFailure("invalid_channel_id")
            values["channel_id"] = value
    if name == "tariffs":
        if values.get("period_prices") is not None:
            prices = values["period_prices"]
            if len({p["days"] for p in prices}) != len(prices):
                raise AdapterFailure("duplicate_tariff_period")
            values["period_prices"] = sorted(({k: p[k] for k in ("days", "price_kopeks")} for p in prices), key=lambda p: p["days"])
        if values.get("promo_group_ids") is not None:
            values["promo_group_ids"] = sorted(set(values["promo_group_ids"]))
        modes = {None, "DAY", "WEEK", "MONTH", "MONTH_ROLLING", "NO_RESET"}
        if values.get("traffic_reset_mode") not in modes:
            raise AdapterFailure("invalid_traffic_reset_mode", guidance="values.traffic_reset_mode must use a supported enum value: " + ", ".join(sorted(m for m in modes if m is not None)) + ", or null.")
        if "panel_tag" in values and values["panel_tag"]:
            values["panel_tag"] = values["panel_tag"].strip().upper()
            pattern = r"[A-Z0-9_]{1,16}"
            if not re.fullmatch(pattern, values["panel_tag"]):
                raise AdapterFailure("invalid_panel_tag", guidance=f"values.panel_tag must match {pattern} after trimming and uppercasing. Use a supported tag.")
        if "lava_product_id" in values and values["lava_product_id"] is not None:
            values["lava_product_id"] = values["lava_product_id"].strip() or None
        if values.get("highlight_period_days") == 0:
            values["highlight_period_days"] = None
    if name == "payment_methods":
        for key in ("display_name", "description"):
            if isinstance(values.get(key), str):
                # Empty string resets upstream; null alone means unchanged.
                values[key] = values[key].strip()
        max_options, max_option_key = 20, 50
        if values.get("sub_options") is not None and (len(values["sub_options"]) > max_options or any(len(k) > max_option_key for k in values["sub_options"])):
            raise AdapterFailure("invalid_sub_options", guidance=f"values.sub_options allows at most {max_options} entries with keys of at most {max_option_key} characters.")
        if values.get("quick_amounts") is not None:
            amounts = values["quick_amounts"]
            max_amounts, max_kopeks = 10, 100_000_000
            if len(set(amounts)) > max_amounts or any(type(v) is not int or not 0 < v <= max_kopeks for v in amounts):
                raise AdapterFailure("invalid_quick_amounts", guidance=f"values.quick_amounts allows at most {max_amounts} distinct integer amounts in kopeks, each > 0 and <= {max_kopeks}. Booleans are not amounts.")
            values["quick_amounts"] = sorted(set(amounts))
    return values


async def plan(api: API, operation: str, target: dict, params: dict) -> Plan:
    section = target["section"]
    name, language, p = profile(section)
    object_id = target.get("object_id", "current")
    create, delete = operation == "resource.create", operation == "resource.delete"
    schema = p.create if create else p.update
    if create and not p.create or delete and not p.delete or not create and not delete and not schema:
        raise AdapterFailure("unsupported_operation")
    current = {} if create else await read(api, section, object_id)
    if delete:
        if params:
            raise AdapterFailure("invalid_arguments", guidance="resource.delete requires an empty params object. Keep section/object_id in target.")
        values = {}
    elif operation == "resource.set_enabled":
        if set(params) != {"enabled"} or type(params["enabled"]) is not bool or not p.enabled:
            raise AdapterFailure("invalid_enablement")
        values = {p.enabled: params["enabled"]}
    else:
        if set(params) != {"values"} or not isinstance(params["values"], dict):
            raise AdapterFailure("invalid_arguments", guidance=values_shape(params))
        values = fields(schema, params["values"], partial=not create)
    values = normalize(name, values, current)
    if not create and not delete:
        derived = {k for k in values if k.startswith("reset_")} if name == "payment_methods" else set()
        if values.keys() - current.keys() - derived:
            raise AdapterFailure("unsupported_field_in_observed_resource")
    wanted = deepcopy(values)
    body = deepcopy(values)
    # Whole-record endpoints require unchanged required fields to be carried through.
    if not delete and schema:
        for key in SCHEMAS[schema].get("required", []):
            if key not in body and key in current:
                body[key] = current[key]
        if name == "service_rules" and "title" not in body:
            # The native PUT supplies a default title even when only content changed.
            body["title"] = current.get("title")
        if language and "language" in SCHEMAS[schema]["properties"]:
            if "language" in body and body["language"] != language:
                raise AdapterFailure("language_target_conflict")
            body["language"] = language
        fields(schema, body)
    if name == "tariffs" and not create:
        # A null outside the route's explicit-presence fields means "unchanged".
        clears = {"panel_tag", "external_squad_uuid", "traffic_reset_mode", "trial_duration_days", "highlight_period_days", "lava_product_id"}
        wanted = {k: v for k, v in wanted.items() if v is not None or k in clears}
    if name == "payment_methods":
        wanted = {k: v for k, v in wanted.items() if v is not None and not (k == "sub_options" and not v)}
        for key in ("display_name", "description"):
            if key in wanted and wanted[key] == "":
                wanted[key] = None
        for key in ("display_name", "description", "min_amount_kopeks", "max_amount_kopeks", "quick_amounts"):
            flag = "reset_" + key.removesuffix("_kopeks")
            if body.get(flag):
                wanted.pop(flag, None)
                wanted[key] = None
        for key in list(wanted):
            if key.startswith("reset_"):
                wanted.pop(key)
    if name == "service_rules" and "title" in wanted and not wanted["title"]:
        wanted["title"] = "Правила сервиса"
    address = p.path if p.singleton or create else p.path + "/" + segment(object_id)
    if name == "branding":
        address += "/name"
    state = {"id": None if create else object_id}

    async def get():
        if state["id"] is None:
            return None
        try:
            actual = await read(api, section, state["id"])
            return {k: actual.get(k) for k in wanted} if not delete else actual
        except AdapterFailure as exc:
            if exc.code == "not_found":
                return None
            raise

    async def write():
        response = await api.request("POST" if create else "DELETE" if delete else p.method,
            address, auth=p.auth, body=None if delete else body, query=language_query(language), readonly=False)
        if create:
            if not isinstance(response, dict) or p.identity not in response:
                raise AdapterFailure("created_identity_unknown", uncertain=True)
            state["id"] = str(response[p.identity])
        return {"object_id": state["id"]}

    before = None if create else current if delete else {k: current.get(k) for k in wanted}
    after = None if delete else wanted
    notes = list(p.notes)
    if name == "info_pages" and values.get("replaces_tab"):
        notes.append("Assigning replaces_tab clears that tab from other info pages; those changes are not restored by this object snapshot.")
    return Plan([Step(section + "/" + object_id, before, after, write, get,
        recoverable=not create and not delete and name != "info_pages", changed=create or delete or not subset(before, after))],
        warnings=notes, source=p.auth + ":" + p.path)
