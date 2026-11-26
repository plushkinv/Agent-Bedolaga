"""Bounded Bedolaga HTTP access; credentials never cross the Hub boundary."""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from urllib.parse import quote

import aiohttp

from bedolaga_agent.connections import ConnectionFailure, Connections, validate_endpoint
from bedolaga_agent.adapter_errors import api_guidance


class AdapterFailure(Exception):
    def __init__(self, code: str, *, uncertain: bool = False, guidance: str | None = None):
        self.code, self.uncertain = code, uncertain
        self.guidance = guidance
        super().__init__(code)


def segment(value: str) -> str:
    if not value or value in {".", ".."} or any(ord(c) < 32 for c in value):
        raise AdapterFailure("invalid_object_id")
    return quote(value, safe="")


@dataclass
class API:
    connections: Connections
    target: dict
    connection: dict

    async def headers(self, auth: str, *, readonly: bool) -> dict:
        try:
            if auth == "web":
                ref = self.connection.get("web_key_ref")
                if not ref:
                    raise AdapterFailure("auth_required")
                return {"X-API-Key": self.connections.secrets.get(ref)}
            if auth == "public":
                return {}
            # Inspection/dry-run cannot rotate a JWT or write local credentials.
            if readonly:
                if self.connection.get("refresh_uncertain"):
                    raise AdapterFailure("auth_refresh_unknown")
                if not self.connection.get("jwt_ref") or self.connection.get("expires_at", 0) <= time.time() + 30:
                    raise AdapterFailure("auth_required")
                token = json.loads(self.connections.secrets.get(self.connection["jwt_ref"]))["access_token"]
            else:
                token = await self.connections.jwt(self.target["id"])
            return {"Authorization": "Bearer " + token}
        except (KeyError, ValueError, ConnectionFailure):
            raise AdapterFailure("auth_required") from None

    async def request(self, method: str, path: str, *, auth: str = "web", body=None,
                      query: dict | None = None, form=None, readonly: bool = True):
        # Fixed paths are owned by local profiles. No model supplied URL/method.
        current = await self.connections.store.get("connection:" + self.target["id"], {})
        if current.get("base") != self.connection.get("base"):
            raise AdapterFailure("connection_changed")
        headers = await self.headers(auth, readonly=readonly)
        mutation = method != "GET"
        try:
            async with self.connections.session.request(method, validate_endpoint(self.connection["base"]) + path,
                    headers=headers, json=body, params=query, data=form, allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=self.connections.timeout)) as response:
                if not 200 <= response.status < 300:
                    code = {401: "auth_required", 403: "forbidden", 404: "not_found", 405: "unsupported",
                            409: "conflict", 422: "invalid_arguments", 400: "upstream_rejected"}.get(response.status, "upstream_unavailable")
                    # A server error can occur after its database commit.
                    raise AdapterFailure(code, uncertain=mutation and response.status >= 500,
                                         guidance=api_guidance(code, response.status))
                if response.status == 204:
                    return None
                raw = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    raw.extend(chunk)
                    if len(raw) > 2 * 1024 * 1024:
                        raise AdapterFailure("response_too_large", uncertain=mutation)
                try:
                    data = json.loads(raw)
                except (ValueError, UnicodeError):
                    raise AdapterFailure("incompatible_response", uncertain=mutation) from None
                if not isinstance(data, (dict, list)):
                    raise AdapterFailure("incompatible_response", uncertain=mutation)
                return data
        except (aiohttp.ClientError, asyncio.TimeoutError):
            raise AdapterFailure("transport_unavailable", uncertain=mutation) from None

    async def json(self, path: str, **kwargs):
        return await self.request("GET", path, **kwargs)

    async def file_digest(self, path: str, *, auth="web", limit: int):
        import hashlib
        current = await self.connections.store.get("connection:" + self.target["id"], {})
        if current.get("base") != self.connection.get("base"):
            raise AdapterFailure("connection_changed")
        headers = await self.headers(auth, readonly=True)
        digest, size = hashlib.sha256(), 0
        try:
            async with self.connections.session.get(validate_endpoint(self.connection["base"]) + path, headers=headers,
                    allow_redirects=False, timeout=aiohttp.ClientTimeout(total=self.connections.timeout)) as response:
                if response.status != 200:
                    raise AdapterFailure("media_verification_unavailable")
                async for chunk in response.content.iter_chunked(65536):
                    size += len(chunk)
                    if size > limit:
                        raise AdapterFailure("media_verification_size_mismatch")
                    digest.update(chunk)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            raise AdapterFailure("media_verification_unavailable") from None
        return {"sha256": digest.hexdigest(), "bytes": size, "available": size > 0}
