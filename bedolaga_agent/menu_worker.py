"""Fixed, narrow worker executed in the selected Bedolaga Python environment.

Only two verified SystemSetting rows are read/written. No supplied code, SQL,
paths, table names or URLs. No migration, cache mutation or service restart.
Bot 5.1.1 cache reload happens at bot startup, not in this separate process.
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import sys

KEYS = ("CABINET_MENU_LAYOUT", "CABINET_BUTTON_STYLES")
MARKER = "BEDOLAGA_AGENT_MENU_RESULT="


async def operation(payload):
    # Import installed configuration only; importing the database service would
    # register extra connection hooks and is unnecessary for two addressed rows.
    from app.config import settings
    from sqlalchemy import inspect, text
    from sqlalchemy.ext.asyncio import create_async_engine
    url = settings.get_database_url()
    engine = create_async_engine(url, echo=False)
    try:
        async with engine.connect() as connection:
            dialect = connection.dialect.name
            if dialect not in {"postgresql", "sqlite"}:
                return {"error": "unsupported_database_dialect"}
            columns, unique = await connection.run_sync(lambda c: (
                inspect(c).get_columns("system_settings"), inspect(c).get_unique_constraints("system_settings")))
            names = {c["name"] for c in columns}
            indexes = await connection.run_sync(lambda c: inspect(c).get_indexes("system_settings"))
            if not {"id", "key", "value", "created_at", "updated_at"}.issubset(names) or not any(
                item.get("column_names") == ["key"] and item.get("unique", True) for item in unique + indexes):
                return {"error": "incompatible_system_settings_schema"}
            await connection.rollback()
            if payload["action"] == "apply" and dialect == "sqlite":
                await connection.execute(text("BEGIN IMMEDIATE"))
            else:
                await connection.begin()
            query = "SELECT key,value FROM system_settings WHERE key IN (:a,:b)"
            if payload["action"] == "apply" and dialect == "postgresql":
                # Serialize absent-row creation too; only this tiny configuration table.
                await connection.execute(text("LOCK TABLE system_settings IN SHARE ROW EXCLUSIVE MODE"))
                query += " FOR UPDATE"
            rows = (await connection.execute(text(query), {"a": KEYS[0], "b": KEYS[1]})).all()
            current = {k: {"present": False, "raw": None} for k in KEYS}
            for key, value in rows:
                current[key] = {"present": True, "raw": value}
            if payload["action"] == "read":
                return {"values": current}
            if payload.get("before") != current or set(payload.get("after", {})) != set(KEYS):
                return {"error": "source_conflict"}
            for key, entry in payload["after"].items():
                if entry == current[key]:
                    continue
                if not isinstance(entry, dict) or set(entry) != {"present", "raw"} or type(entry["present"]) is not bool or (entry["raw"] is not None and not isinstance(entry["raw"], str)):
                    return {"error": "invalid_worker_arguments"}
                if not entry["present"]:
                    await connection.execute(text("DELETE FROM system_settings WHERE key=:key"), {"key": key})
                else:
                    await connection.execute(text("INSERT INTO system_settings (key,value,created_at,updated_at) VALUES (:key,:value,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=CURRENT_TIMESTAMP"),
                                             {"key": key, "value": entry["raw"]})
            await connection.commit()
            return {"persisted": True, "cache": "requires_bot_restart", "values": payload["after"]}
    finally:
        await engine.dispose()


def main():
    try:
        payload = json.loads(sys.stdin.buffer.read(2 * 1024 * 1024 + 1))
        if not isinstance(payload, dict) or payload.get("action") not in {"read", "apply"} or payload.keys() - {"action", "before", "after"}:
            raise ValueError()
        # Never expose installed config/library logs, especially DB URLs.
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            result = asyncio.run(operation(payload))
    except Exception:
        result = {"error": "menu_worker_failed", "uncertain": payload.get("action") == "apply" if isinstance(locals().get("payload"), dict) else False}
    print(MARKER + json.dumps(result, separators=(",", ":")))


if __name__ == "__main__":
    main()
