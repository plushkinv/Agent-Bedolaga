"""Native Cabinet logo upload with an addressed, private previous-image snapshot."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import mimetypes
import stat
from pathlib import Path

import aiohttp

from bedolaga_agent.adapter_api import AdapterFailure
from bedolaga_agent.adapter_model import Plan, Step

PATH = "/cabinet/branding/logo"
LIMIT = 5 * 1024 * 1024
TYPES = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/svg+xml": ".svg"}


def state(content=None, mime=None):
    if content is None:
        return {"has_custom_logo": False}
    return {"has_custom_logo": True, "sha256": hashlib.sha256(content).hexdigest(),
            "content_type": mime, "content_base64": base64.b64encode(content).decode("ascii")}


async def read(api):
    metadata = await api.json("/cabinet/branding", auth="cabinet")
    if type(metadata.get("has_custom_logo")) is not bool:
        raise AdapterFailure("incompatible_logo_response")
    if not metadata["has_custom_logo"]:
        return state()
    current = await api.connections.store.get("connection:" + api.target["id"], {})
    if current.get("base") != api.connection.get("base"):
        raise AdapterFailure("connection_changed")
    headers = await api.headers("cabinet", readonly=True)
    try:
        async with api.connections.session.get(api.connection["base"] + PATH, headers=headers, allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=api.connections.timeout)) as response:
            if response.status != 200 or response.content_type not in TYPES:
                raise AdapterFailure("logo_backup_unavailable")
            data = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                data.extend(chunk)
                if len(data) > LIMIT:
                    raise AdapterFailure("logo_exceeds_native_size_limit")
            return state(data, response.content_type)
    except (aiohttp.ClientError, asyncio.TimeoutError):
        raise AdapterFailure("logo_backup_unavailable") from None


def prepared(api, before, after):
    async def inspect():
        return await read(api)
    async def write():
        if after["has_custom_logo"]:
            form = aiohttp.FormData()
            form.add_field("file", base64.b64decode(after["content_base64"]),
                filename="logo" + TYPES[after["content_type"]], content_type=after["content_type"])
            await api.request("POST", PATH, auth="cabinet", form=form, readonly=False)
        else:
            await api.request("DELETE", PATH, auth="cabinet", readonly=False)
        return {"has_custom_logo": after["has_custom_logo"], "sha256": after.get("sha256")}
    return Plan([Step("cabinet_logo/current", before, after, write, inspect, private=True,
                      verification="downloaded_bytes", changed=before != after)], source="cabinet:" + PATH,
        warnings=["Native logo replacement deletes the previous file. The private snapshot preserves the previous bytes for explicit restoration.",
                  "Frontend display and browser cache are separate from downloaded-byte verification."],
        activation=[{"kind": "refresh_frontend_and_verify_logo", "automatic": False}])


async def plan(api, args):
    if args["target"].get("object_id") != "current":
        raise AdapterFailure("invalid_object_id")
    params = args["params"]
    if args["operation"] == "resource.delete":
        if params:
            raise AdapterFailure("invalid_arguments", guidance="Logo deletion requires an empty params object and target.object_id=current.")
        after = state()
    else:
        if set(params) != {"path"} or not isinstance(params["path"], str):
            raise AdapterFailure("invalid_logo_params")
        path = Path(params["path"])
        if not path.is_absolute():
            if not api.target.get("root"):
                raise AdapterFailure("installation_root_unknown")
            path = Path(api.target["root"]) / path
        mime = mimetypes.guess_type(path.name)[0]
        try:
            info = path.stat()
        except FileNotFoundError:
            raise AdapterFailure("local_file_missing_upload_again") from None
        if mime not in TYPES or not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= LIMIT:
            raise AdapterFailure("invalid_logo_file_or_size", guidance=f"Logo source must be a nonempty regular file of type {', '.join(TYPES)} and at most {LIMIT} bytes.")
        def contents():
            with path.open("rb") as stream:
                return stream.read(LIMIT + 1)
        try:
            content = await asyncio.to_thread(contents)
        except FileNotFoundError:
            raise AdapterFailure("local_file_missing_upload_again") from None
        if not 0 < len(content) <= LIMIT:
            raise AdapterFailure("invalid_logo_file_or_size", guidance=f"Logo content must be nonempty and at most {LIMIT} bytes. Inspect the current local file size.")
        after = state(content, mime)
    return prepared(api, await read(api), after)
