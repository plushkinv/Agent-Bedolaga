"""The only owner of agent SQL and migrations; no managed Bedolaga SQL."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any

import aiosqlite

from bedolaga_agent.configuration import private_dir
from bedolaga_agent.protocol import application_identity
from bedolaga_agent.localization import normalize_language, text as tr

MIGRATIONS = [(1, (
    "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE requests (id TEXT PRIMARY KEY, topic INTEGER NOT NULL, chat INTEGER NOT NULL, card INTEGER, binding TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'active', final TEXT, delivered INTEGER NOT NULL DEFAULT 0, delivery_unknown INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE tools (request_id TEXT NOT NULL REFERENCES requests(id), call_id TEXT NOT NULL, argument_hash TEXT NOT NULL, name TEXT NOT NULL, state TEXT NOT NULL, outcome TEXT, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(request_id, call_id))",
    "CREATE INDEX requests_state ON requests(state)",
))]


class JournalConflict(RuntimeError):
    pass


def read_installation_language(path: Path) -> str | None:
    """Inspect without creating/migrating a DB; legacy initialized stores are RU."""
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone():
            return None
        row = connection.execute("SELECT value FROM settings WHERE key='installation_language'").fetchone()
        return normalize_language(json.loads(row[0]) if row else "ru")


def read_update_pending(path: Path):
    """Read-only maintenance check while holding the admission lock.

    The collector runs in a worker thread; it must not create a missing DB or
    use an asynchronous connection belonging to the service loop.
    """
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.1)
    try:
        row = connection.execute("SELECT value FROM settings WHERE key='update_pending'").fetchone()
        return json.loads(row[0]) if row else None
    finally:
        connection.close()


class Store:
    def __init__(self, path: Path, *, initial_language: str = "ru"):
        self.path = path
        self.initial_language = initial_language
        self.installation_language = "ru"
        self.lock = asyncio.Lock()
        self.db: aiosqlite.Connection | None = None

    async def open(self) -> Store:
        private_dir(self.path.parent)
        self.db = await aiosqlite.connect(self.path, isolation_level=None)
        try:
            return await self._initialize()
        except BaseException:
            await self.close()
            raise

    async def _initialize(self) -> Store:
        self.db.row_factory = aiosqlite.Row
        os.chmod(self.path, 0o600)
        await self.db.execute("PRAGMA foreign_keys=ON")
        await self.db.execute("PRAGMA busy_timeout=5000")
        # SQLite does not consistently honor busy_timeout while switching a
        # fresh database to WAL. Retry only this idempotent startup pragma.
        deadline = asyncio.get_running_loop().time() + 5
        while True:
            try:
                async with self.db.execute("PRAGMA journal_mode=WAL") as cursor:
                    await cursor.fetchall()
                break
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or asyncio.get_running_loop().time() >= deadline:
                    raise
                await asyncio.sleep(0.02)
        await self.db.execute("PRAGMA synchronous=FULL")
        async with self.lock:
            await self.db.execute("BEGIN IMMEDIATE")
            try:
                cursor = await self.db.execute("PRAGMA user_version")
                version = (await cursor.fetchone())[0]
                if version > MIGRATIONS[-1][0]:
                    raise ValueError(tr("storage.version_newer"))
                for number, statements in MIGRATIONS:
                    if number > version:
                        for statement in statements:
                            await self.db.execute(statement)
                        await self.db.execute(f"PRAGMA user_version={number}")
                await self.db.execute("INSERT OR IGNORE INTO settings VALUES ('installation_id', ?)", (json.dumps(str(uuid.uuid4())),))
                cursor = await self.db.execute("SELECT value FROM settings WHERE key='installation_id'")
                application_identity(json.loads((await cursor.fetchone())[0]))
                cursor = await self.db.execute("SELECT value FROM settings WHERE key='installation_language'")
                saved = await cursor.fetchone()
                chosen = normalize_language(json.loads(saved[0]) if saved else self.initial_language if version == 0 else "ru")
                await self.db.execute("INSERT OR IGNORE INTO settings VALUES ('installation_language', ?)", (json.dumps(chosen),))
                self.installation_language = chosen
                await self.db.commit()
            except BaseException:
                await self.db.rollback()
                raise
        return self

    async def close(self) -> None:
        if self.db:
            await self.db.close()
            self.db = None

    async def application_id(self) -> str:
        return application_identity(await self.get("installation_id"))

    async def get(self, key: str, default: Any = None) -> Any:
        async with self.lock:
            cursor = await self.db.execute("SELECT value FROM settings WHERE key=?", (key,))
            row = await cursor.fetchone()
        return json.loads(row[0]) if row else default

    async def set(self, key: str, value: Any) -> None:
        async with self.lock:
            await self.db.execute("INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, json.dumps(value, ensure_ascii=False)))

    async def initialize_update_settings(self, time: str = "12:00", notifications: bool = True) -> None:
        """Import legacy/default values only where the authoritative DB has no row."""
        async with self.lock:
            await self.db.executemany("INSERT OR IGNORE INTO settings VALUES (?,?)",
                                     [("update_check_time", json.dumps(time)), ("update_notifications", json.dumps(notifications))])

    async def delete(self, key: str) -> None:
        async with self.lock:
            await self.db.execute("DELETE FROM settings WHERE key=?", (key,))

    async def prefix(self, prefix: str) -> dict[str, Any]:
        async with self.lock:
            cursor = await self.db.execute("SELECT key,value FROM settings WHERE substr(key,1,?)=?", (len(prefix), prefix))
            return {row[0]: json.loads(row[1]) for row in await cursor.fetchall()}

    async def interrupted_tools(self, request_id: str) -> bool:
        async with self.lock:
            cursor = await self.db.execute("SELECT 1 FROM tools WHERE request_id=? AND state='started' LIMIT 1", (request_id,))
            return bool(await cursor.fetchone())

    async def request(self, request_id: int | str) -> dict[str, Any] | None:
        async with self.lock:
            cursor = await self.db.execute("SELECT * FROM requests WHERE id=?", (str(request_id),))
            row = await cursor.fetchone()
        return self._request(row) if row else None

    @staticmethod
    def _request(row: aiosqlite.Row) -> dict[str, Any]:
        result = dict(row)
        result["binding"] = json.loads(result["binding"])
        result["final"] = json.loads(result["final"]) if result["final"] else None
        return result

    async def unfinished(self) -> list[dict[str, Any]]:
        async with self.lock:
            cursor = await self.db.execute("SELECT * FROM requests WHERE state='active' OR delivered=0")
            rows = await cursor.fetchall()
        return [self._request(row) for row in rows]

    async def active(self) -> list[dict[str, Any]]:
        return [r for r in await self.unfinished() if r["state"] == "active"]

    async def admit(self, request_id: int, topic: int, chat: int, card: int | None, binding: dict[str, Any]) -> None:
        async with self.lock:
            await self.db.execute("INSERT INTO requests(id,topic,chat,card,binding) VALUES (?,?,?,?,?)", (str(request_id), topic, chat, card, json.dumps(binding)))

    async def update_request(self, request_id: int | str, **fields: Any) -> None:
        if not fields or fields.keys() - {"card", "state", "final", "delivered", "delivery_unknown"}:
            raise ValueError("Invalid request update")
        if "final" in fields:
            fields["final"] = json.dumps(fields["final"])
        async with self.lock:
            await self.db.execute("UPDATE requests SET " + ",".join(f"{key}=?" for key in fields) + " WHERE id=?", (*fields.values(), str(request_id)))

    async def begin_tool(self, request_id: int | str, call_id: str, name: str, arguments: dict) -> tuple[str, dict | None]:
        digest = hashlib.sha256(json.dumps([name, arguments], sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
        async with self.lock:
            await self.db.execute("BEGIN IMMEDIATE")
            try:
                cursor = await self.db.execute("SELECT state FROM requests WHERE id=?", (str(request_id),))
                request = await cursor.fetchone()
                if not request or request[0] != "active":
                    raise JournalConflict("Terminal or unknown request")
                cursor = await self.db.execute("SELECT * FROM tools WHERE request_id=? AND call_id=?", (str(request_id), call_id))
                row = await cursor.fetchone()
                if row:
                    if row["argument_hash"] != digest:
                        raise JournalConflict("Tool identity reused with different arguments")
                    answer = (row["state"], json.loads(row["outcome"]) if row["outcome"] else None)
                else:
                    await self.db.execute("INSERT INTO tools(request_id,call_id,argument_hash,name,state) VALUES (?,?,?,?,'started')", (str(request_id), call_id, digest, name))
                    answer = ("new", None)
                await self.db.commit()
                return answer
            except BaseException:
                await self.db.rollback()
                raise

    async def finish_tool(self, request_id: int | str, call_id: str, outcome: dict) -> None:
        async with self.lock:
            await self.db.execute("UPDATE tools SET state='complete', outcome=? WHERE request_id=? AND call_id=?", (json.dumps(outcome), str(request_id), call_id))

    async def checkpoint_tool(self, request_id: int | str, call_id: str, outcome: dict) -> None:
        """Persist partial/unknown effects before the next mutation in the same tool."""
        async with self.lock:
            await self.db.execute("UPDATE tools SET outcome=? WHERE request_id=? AND call_id=? AND state='started'",
                                  (json.dumps(outcome), str(request_id), call_id))

    async def tool_outcome(self, request_id: int | str, call_id: str) -> dict | None:
        async with self.lock:
            cursor = await self.db.execute("SELECT outcome FROM tools WHERE request_id=? AND call_id=?", (str(request_id), call_id))
            row = await cursor.fetchone()
        return json.loads(row[0]) if row and row[0] else None

    async def acknowledge_tool(self, request_id: int | str, call_id: str) -> None:
        async with self.lock:
            await self.db.execute("UPDATE tools SET state='acknowledged' WHERE request_id=? AND call_id=?", (str(request_id), call_id))
