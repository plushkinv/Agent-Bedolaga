"""Outbound-only Satellite v1 transport with conservative POST recovery."""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit

import aiohttp

from bedolaga_agent.configuration import HUB_ORIGINS
from bedolaga_agent.knowledge_version import KNOWLEDGE_VERSION
from bedolaga_agent.protocol import BASE_CAPABILITIES, HubBinding, HubError, application_identity, mode_binding
from bedolaga_agent.secrets import validate_hub_key
from bedolaga_agent.diagnostics import event

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Upload:
    path: Path
    filename: str
    audio_kind: str | None = None
    expires_at: str | None = None


class HubClient:
    """One client per immutable credential reference and endpoint selector."""
    def __init__(self, key: str, *, session: aiohttp.ClientSession,
                 origins: tuple[str, ...] = HUB_ORIGINS, attempts: int = 3,
                 local_capabilities: set[str] | None = None):
        self.key = validate_hub_key(key)
        self.session = session
        self.origins = origins
        self.preferred = 0
        self.attempts = attempts
        self.local_capabilities = set(BASE_CAPABILITIES if local_capabilities is None else local_capabilities)

    def headers(self) -> dict[str, str]:
        return {"Authorization": "Bearer " + validate_hub_key(self.key), "X-Yadreno-Satellite-Protocol-Version": "v1"}

    async def request(self, method: str, endpoint: str, *, payload: dict | None = None,
                      params: dict | None = None, multipart: Callable | None = None) -> dict | None:
        """Only definite pre-send failures permit automatic POST failover."""
        start = self.preferred
        readonly = method == "GET"
        for attempt in range(self.attempts):
            index = (start + attempt) % len(self.origins)
            url = self.origins[index] + "/api/v1/satellite/" + endpoint
            handles: list = []
            try:
                form = None
                if multipart:
                    form, handles = multipart()
                async with self.session.request(method, url, json=payload, params=params,
                                                data=form, headers=self.headers(), allow_redirects=False,
                                                timeout=aiohttp.ClientTimeout(total=65, connect=10, sock_read=40)) as response:
                    status = response.status
                    if status >= 400:
                        event(logger, "hub_http_error", level=logging.WARNING, endpoint=endpoint, method=method, status=status)
                    if status == 401:
                        raise HubError("authentication", "Hub отклонил API-ключ. Замените ключ в настройках.")
                    if status == 426:
                        raise HubError("incompatible", "Hub не поддерживает версию протокола агента.")
                    if status in {408, 429} or status >= 500:
                        raise HubError("unavailable", "Hub временно недоступен. Возможно обслуживание или обновление.", ambiguous=not readonly)
                    if 300 <= status < 400:
                        raise HubError("redirect", "Hub вернул перенаправление; ключ на другой адрес не отправлен.", ambiguous=not readonly)
                    if status >= 400:
                        raise HubError("rejected_http", f"Hub отклонил запрос (HTTP {status}).")
                    if status == 204:
                        self.preferred = index
                        return None
                    raw = bytearray()
                    async for chunk in response.content.iter_chunked(65536):
                        raw.extend(chunk)
                        if len(raw) > 2 * 1024 * 1024:
                            raise ValueError("Oversized Hub response")
                    data = json.loads(raw)
                    if not isinstance(data, dict):
                        raise ValueError("Hub response is not an object")
                    self.preferred = index
                    if isinstance(data.get("viewer_url"), str) and self.origins[index] == HUB_ORIGINS[1]:
                        viewer = urlsplit(data["viewer_url"])
                        if viewer.scheme == "https" and viewer.netloc == "admin.yadreno.ru":
                            replacement = urlsplit(HUB_ORIGINS[1])
                            data["viewer_url"] = urlunsplit((replacement.scheme, replacement.netloc, viewer.path, viewer.query, viewer.fragment))
                    return data
            except aiohttp.ClientConnectorError:
                error = HubError("unavailable", "Не удалось подключиться к Hub.")
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, UnicodeDecodeError):
                error = HubError("unavailable", "Ответ Hub не получен или повреждён.", ambiguous=not readonly)
            except HubError as exc:
                if exc.kind != "unavailable":
                    raise
                error = exc
            except FileNotFoundError:
                raise HubError("file", "Локальный файл больше недоступен. Отправьте его повторно; временные файлы удаляются по сроку хранения.") from None
            finally:
                for handle in handles:
                    handle.close()
            if error.ambiguous or attempt + 1 == self.attempts:
                event(logger, "hub_transport_failed", level=logging.WARNING, endpoint=endpoint, method=method, reason=error.kind, ambiguous=error.ambiguous, attempt=attempt + 1)
                raise error
            event(logger, "hub_transport_retry", level=logging.WARNING, endpoint=endpoint, method=method, reason=error.kind, attempt=attempt + 1)
            await asyncio.sleep(min(0.25 * (2 ** attempt), 1))
        raise AssertionError("Unreachable")

    async def discover(self) -> dict:
        data = await self.request("GET", "capabilities")
        if not data:
            raise HubError("incompatible", "Hub не вернул описание возможностей.")
        return data

    async def negotiate(self, binding: HubBinding | None, mode: str) -> tuple[dict, list[str]]:
        selected = mode_binding(binding, mode)
        data = await self.discover()
        if data.get("status", "available") == "maintenance":
            raise HubError("maintenance", self.business_text(data))
        if data.get("satellite_type") != binding.satellite_type or selected.skill not in data.get("allowed_skill_ids", []):
            raise HubError("incompatible", "Тип сателлита или режим не разрешён этим Hub.")
        capabilities = data.get("capabilities", [])
        if not isinstance(capabilities, list) or not {"knowledge_version_v1", "runtime_context_v1"}.issubset(capabilities):
            raise HubError("incompatible", "Hub не поддерживает необходимые контракты БЗ и runtime-контекста.")
        return data, sorted(self.local_capabilities.intersection(capabilities))

    @staticmethod
    def business_text(data: dict) -> str:
        value = data.get("response_text")
        if not isinstance(value, str) or not value.strip():
            raise HubError("malformed", "Hub вернул некорректный ответ.")
        return value

    @staticmethod
    def check_identity(data: dict, binding: HubBinding, mode: str) -> None:
        if not isinstance(data, dict) or data.get("satellite_type") != binding.satellite_type or data.get("skill_id") != binding.modes[mode].skill:
            raise HubError("incompatible", "Ответ Hub не соответствует выбранному режиму.")

    async def submit(self, body: dict, uploads: list[Upload] | None = None) -> dict:
        if not uploads:
            return await self.request("POST", "process", payload=body)
        try:
            oversized = len(uploads) > 10 or any(f.path.stat().st_size > 10 * 1024 * 1024 for f in uploads)
        except FileNotFoundError:
            raise HubError("file", "Локальный файл больше недоступен. Отправьте его повторно; временные файлы удаляются по сроку хранения.") from None
        if oversized:
            raise HubError("file", "Допускается до 10 файлов, каждый до 10 МиБ.")
        if len(uploads) > 1 and any(f.audio_kind == "voice" for f in uploads):
            raise HubError("incompatible", "Совмещённая отправка голоса и альбома требует отдельного согласования Hub.")

        def form_factory() -> tuple[aiohttp.FormData, list]:
            form = aiohttp.FormData()
            for key, value in body.items():
                if value is None:
                    continue
                encoded = ",".join(value) if key == "capabilities" else json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else str(value)
                form.add_field(key, encoded)
            sources, handles = [], []
            try:
                for item in uploads:
                    handle = item.path.open("rb")
                    handles.append(handle)
                    form.add_field("file" if len(uploads) == 1 else "files", handle, filename=item.filename)
                    sources.append({"filename": item.filename, "source_path": str(item.path.resolve()),
                                    "expires_at": item.expires_at or (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()})
                form.add_field("attachment_sources", json.dumps(sources))
                if len(uploads) == 1 and uploads[0].audio_kind:
                    form.add_field("audio_kind", uploads[0].audio_kind)
                return form, handles
            except BaseException:
                for handle in handles:
                    handle.close()
                raise

        return await self.request("POST", "upload" if len(uploads) == 1 else "upload_batch", multipart=form_factory)


def request_body(*, message: str, mode: str, binding: HubBinding, capabilities: list[str],
                 runtime: dict, server_ip: str | None, application_id: str, version: int | None = None) -> dict:
    lane = mode_binding(binding, mode)
    return {"message": message, "topic_id": lane.topic, "skill_id": lane.skill,
            "application_id": application_identity(application_id),
            "capabilities": capabilities, "knowledge_version": KNOWLEDGE_VERSION if version is None else version,
            "runtime_context": runtime, "server_ip": server_ip}
