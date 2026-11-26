"""Observed Bedolaga v5.1.1 auth contracts, with installation-specific diagnosis."""
from __future__ import annotations

from bedolaga_agent.localization import text as tr

import asyncio
import json
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import urlsplit

import aiohttp

from bedolaga_agent.secrets import SecretStore
from bedolaga_agent.storage import Store


class ConnectionFailure(RuntimeError):
    def __init__(self, state: str):
        self.state = state
        super().__init__(state)

    def user_message(self) -> str:
        return tr("connection." + self.state)


def validate_endpoint(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError(tr("connection.endpoint"))
    return url.rstrip("/")


class Connections:
    def __init__(self, store: Store, secrets: SecretStore, session: aiohttp.ClientSession, timeout: float = 3):
        self.store, self.secrets, self.session, self.timeout = store, secrets, session, timeout
        self.refresh_lock = asyncio.Lock()

    async def _request(self, base: str, path: str, *, headers: dict | None = None, body: dict | None = None) -> dict:
        try:
            async with self.session.request("POST" if body is not None else "GET", validate_endpoint(base) + path,
                headers=headers, json=body, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=self.timeout)) as response:
                if response.status == 401:
                    raise ConnectionFailure("auth_required")
                if response.status == 403:
                    raise ConnectionFailure("forbidden")
                if response.status in {404, 405}:
                    raise ConnectionFailure("unsupported_by_adapter")
                if not 200 <= response.status < 300:
                    raise ConnectionFailure("unreachable" if response.status >= 500 else "unknown")
                raw = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    raw.extend(chunk)
                    if len(raw) > 1024 * 1024:
                        raise ConnectionFailure("unknown")
                result = json.loads(raw)
                if not isinstance(result, dict):
                    raise ConnectionFailure("unknown")
                return result
        except (aiohttp.ClientError, asyncio.TimeoutError):
            raise ConnectionFailure("unreachable") from None
        except (ValueError, UnicodeError):
            raise ConnectionFailure("unknown") from None

    async def configure(self, target_id: str, base: str, web_key_ref: str | None = None) -> None:
        if web_key_ref:
            self.secrets.get(web_key_ref)
        current = await self.store.get("connection:" + target_id, {})
        base = validate_endpoint(base)
        if current.get("base") != base:
            if current.get("jwt_ref"):
                self.secrets.remove(current["jwt_ref"])
            current = {}
        current.update(base=base, web_key_ref=web_key_ref)
        await self.store.set("connection:" + target_id, current)

    async def login(self, target_id: str, email: str, password: str) -> None:
        connection = await self.store.get("connection:" + target_id)
        if not connection:
            raise ValueError(tr('connections.login.1'))
        data = await self._request(connection["base"], "/cabinet/auth/email/login", body={"email": email, "password": password})
        await self._save_tokens(target_id, connection, data)

    async def _save_tokens(self, target_id: str, connection: dict, data: dict) -> None:
        if any(not isinstance(data.get(k), str) or not data[k] for k in ("access_token", "refresh_token")) or type(data.get("expires_in")) is not int or data["expires_in"] <= 0:
            raise ConnectionFailure("unsupported_by_adapter")
        reference = "cabinet_" + uuid.uuid4().hex
        self.secrets.put(reference, json.dumps({"access_token": data["access_token"], "refresh_token": data["refresh_token"]}))
        old = connection.get("jwt_ref")
        connection.update(jwt_ref=reference, expires_at=time.time() + data["expires_in"], refresh_uncertain=False)
        await self.store.set("connection:" + target_id, connection)
        if old:
            self.secrets.remove(old)

    async def jwt(self, target_id: str) -> str:
        async with self.refresh_lock:
            connection = await self.store.get("connection:" + target_id, {})
            if not connection.get("jwt_ref"):
                raise ConnectionFailure("auth_required")
            if connection.get("refresh_uncertain"):
                raise ConnectionFailure("unknown_outcome")
            tokens = json.loads(self.secrets.get(connection["jwt_ref"]))
            if connection.get("expires_at", 0) <= time.time() + 30:
                # Refresh is not blindly replayed after an ambiguous transport failure.
                # Persist intent BEFORE the rotating-token mutation, including crash recovery.
                connection["refresh_uncertain"] = True
                await self.store.set("connection:" + target_id, connection)
                data = await self._request(connection["base"], "/cabinet/auth/refresh", body={"refresh_token": tokens["refresh_token"]})
                await self._save_tokens(target_id, connection, data)
                tokens = data
            return tokens["access_token"]

    async def inspect(self, target_id: str) -> dict:
        connection = await self.store.get("connection:" + target_id)
        if not connection:
            return {"web": "unknown", "cabinet_admin": "auth_required", "reason": "endpoint_not_configured"}
        result = {"web": "unknown", "cabinet_admin": "auth_required", "openapi": "unknown",
                  "source": "http_probes", "observed_at": datetime.now(timezone.utc).isoformat()}
        try:
            health = await self._request(connection["base"], "/health")
            result["web"] = "available"
            for key in ("api_version", "bot_version"):
                if isinstance(health.get(key), str) and len(health[key]) < 100:
                    result[key] = health[key]
        except ConnectionFailure as exc:
            result["web"] = exc.state
        if connection.get("web_key_ref"):
            try:
                await self._request(connection["base"], "/health/database", headers={"X-API-Key": self.secrets.get(connection["web_key_ref"])})
                result["web_auth"] = "available"
            except ConnectionFailure as exc:
                result["web_auth"] = exc.state
        else:
            result["web_auth"] = "auth_required"
        if connection.get("jwt_ref"):
            try:
                token = await self.jwt(target_id)
                admin = await self._request(connection["base"], "/cabinet/auth/me/is-admin", headers={"Authorization": "Bearer " + token})
                # A readable permission document does not grant every admin operation.
                result["cabinet_admin"] = "available" if admin.get("is_admin") is True else "forbidden" if admin.get("is_admin") is False else "unknown"
                result["permission_check"] = "observed; operation-specific authorization required"
            except ConnectionFailure as exc:
                result["cabinet_admin"] = exc.state
        try:
            schema = await self._request(connection["base"], "/openapi.json")
            result["openapi"] = "available" if isinstance(schema.get("paths"), dict) else "unknown"
        except ConnectionFailure as exc:
            result["openapi"] = exc.state
        return result
