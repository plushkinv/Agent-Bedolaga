"""Hub-owned admission, durable accepted bindings and one poll owner per request."""
from __future__ import annotations

import asyncio
import logging
import uuid
from pathlib import Path
from typing import Awaitable, Callable

import aiohttp

from bedolaga_agent.configuration import Config
from bedolaga_agent.executors import Executors
from bedolaga_agent.diagnostics import event as audit
from bedolaga_agent.hub import HubClient, Upload, request_body
from bedolaga_agent.locking import FileLock
from bedolaga_agent.protocol import HubBinding, HubError
from bedolaga_agent.runtime import Runtime
from bedolaga_agent.secrets import SecretStore
from bedolaga_agent.storage import Store

logger = logging.getLogger(__name__)
Renderer = Callable[[dict, dict], Awaitable[None]]


class Requests:
    def __init__(self, config: Config, store: Store, secrets: SecretStore, session: aiohttp.ClientSession,
                 runtime: Runtime, executors: Executors, binding: HubBinding | None,
                 render: Renderer, *, client_factory=None):
        self.config, self.store, self.secrets, self.session = config, store, secrets, session
        self.runtime, self.executors, self.binding, self.render = runtime, executors, binding, render
        self.client_factory = client_factory or (lambda key: HubClient(key, session=session,
                                                                     local_capabilities=executors.capabilities))
        self.clients: dict[str, HubClient] = {}
        self.pollers: dict[str, asyncio.Task] = {}
        self.submitting = 0
        self.updating = False

    def client(self, reference: str) -> HubClient:
        key = self.secrets.get(reference)
        if reference not in self.clients or self.clients[reference].key != key:
            self.clients[reference] = self.client_factory(key)
        return self.clients[reference]

    async def submit(self, chat: int, card: int, mode: str, message: str, uploads: list[Upload] | None = None) -> dict:
        try:
            guard = FileLock(self.config.state_dir / "admission.lock", shared=True, blocking=False)
            guard.__enter__()
        except OSError:
            raise HubError("updating", "Идёт подготовка обновления агента.") from None
        try:
            return await self._submit(chat, card, mode, message, uploads)
        finally:
            guard.__exit__()

    async def _submit(self, chat: int, card: int, mode: str, message: str, uploads: list[Upload] | None = None) -> dict:
        if self.updating or await self.store.get("update_pending"):
            raise HubError("updating", "Идёт обновление агента. Отправьте обращение после запуска.")
        self.submitting += 1
        reference = "request_key_" + uuid.uuid4().hex
        keep_key = False
        audit(logger, "request_submitting", mode=mode, files=len(uploads or []))
        try:
            # Each accepted request keeps the original credential even after key replacement.
            self.secrets.put(reference, self.secrets.get(self.config.hub_key_ref))
            client = self.client(reference)
            _, capabilities = await client.negotiate(self.binding, mode)
            lane = self.binding.modes[mode]
            target = await self.store.get("selected_installation")
            runtime = await self.runtime.collect(mode, target, html=lane.html)
            body = request_body(message=message, mode=mode, binding=self.binding, capabilities=capabilities,
                                runtime=runtime, server_ip=self.config.server_ip, application_id=await self.store.application_id())
            pinned = {"mode": mode, "topic": lane.topic, "skill": lane.skill,
                "satellite_type": self.binding.satellite_type, "capabilities": capabilities,
                "target": target, "key_ref": reference, "html": lane.html,
                "uploads": [str(item.path) for item in (uploads or [])],
                "knowledge_version": body["knowledge_version"], "application_id": body["application_id"]}
            if target and target.get("id"):
                pinned["connection_base"] = (await self.store.get("connection:" + target["id"], {})).get("base")
            # Admission intent stores identity only, never a queued user prompt.
            await self.store.set("uncertain:" + reference, {"chat": chat, "card": card, "binding": pinned})
            keep_key = True
            try:
                response = await client.submit(body, uploads)
            except HubError as exc:
                audit(logger, "request_admission_failed", level=logging.WARNING, reason=exc.kind, ambiguous=exc.ambiguous, mode=mode)
                if not exc.ambiguous:
                    await self.store.delete("uncertain:" + reference)
                    keep_key = False
                raise
            client.check_identity(response, self.binding, mode)
            if response.get("status") != "accepted":
                client.business_text(response)
                await self.store.delete("uncertain:" + reference)
                keep_key = False
                audit(logger, "request_not_accepted", status=response.get("status"), mode=mode)
                return response
            request_id = response.get("request_id")
            if type(request_id) is not int or request_id <= 0:
                raise HubError("malformed", "Hub не вернул корректный идентификатор принятого обращения.", ambiguous=True)
            await self.store.admit(request_id, lane.topic, chat, card, pinned)
            await self.store.delete("uncertain:" + reference)
            keep_key = True
            audit(logger, "request_accepted", request_id=request_id, mode=mode, topic=lane.topic)
            self.start_poll(str(request_id))
            return response
        finally:
            self.submitting -= 1
            if not keep_key:
                self.secrets.remove(reference)
                self.clients.pop(reference, None)

    def start_poll(self, request_id: str) -> bool:
        current = self.pollers.get(request_id)
        if current and not current.done():
            return False
        task = asyncio.create_task(self._poll(request_id))
        self.pollers[request_id] = task
        audit(logger, "poll_started", request_id=request_id)
        return True

    async def _poll(self, request_id: str) -> None:
        try:
            request = await self.store.request(request_id)
            if not request or request["state"] != "active":
                return
            pinned = request["binding"]
            client = self.client(pinned["key_ref"])
            while True:
                event = await client.request("GET", "poll", params={"request_id": request_id, "timeout": 30})
                if event is None:
                    continue
                if str(event.get("request_id")) != request_id or event.get("satellite_type") != pinned["satellite_type"]:
                    raise HubError("incompatible", "Событие Hub не соответствует принятому обращению.")
                kind = event.get("event")
                if kind == "final":
                    await self._final(request, event)
                    return
                if kind in {"status", "task_update"}:
                    await self.render(request, event)
                    continue
                if kind != "tool_call":
                    raise HubError("malformed", "Hub вернул неизвестный тип события.")
                latest = await client.request("GET", "latest", params={"request_id": request_id})
                if latest and latest.get("event") == "final":
                    await self._final(request, latest)
                    return
                call_id, name, args = event.get("tool_call_id"), event.get("tool"), event.get("args")
                if not isinstance(call_id, str) or not call_id or not isinstance(name, str) or not isinstance(args, dict):
                    raise HubError("malformed", "Некорректный вызов инструмента от Hub.")
                target = pinned.get("target")
                root = Path(target["root"]) if target and target.get("root") and Path(target["root"]).is_dir() else self.config.code_dir
                outcome = await self.executors.execute(request_id, call_id, name, args,
                    capabilities=pinned["capabilities"], cwd=root)
                if (await self.store.request(request_id))["state"] != "active":
                    return
                payload = {"request_id": int(request_id), "tool_call_id": call_id, **outcome}
                try:
                    payload["runtime_context"] = await self.runtime.collect(pinned["mode"], target, html=pinned["html"])
                except Exception as exc:
                    audit(logger, "runtime_refresh_omitted", level=logging.WARNING, exc=exc, request_id=request_id)
                # Never retry an uncertain tool_result POST. A later status/latest
                # check does not itself prove that Hub is awaiting this exact result.
                try:
                    await self.store.update_request(request_id, delivery_unknown=1)
                    await client.request("POST", "tool_result", payload=payload)
                except HubError as exc:
                    if exc.ambiguous:
                        await self.store.update_request(request_id, delivery_unknown=1)
                    raise
                await self.store.acknowledge_tool(request_id, call_id)
                await self.store.update_request(request_id, delivery_unknown=0)
                audit(logger, "tool_result_delivered", request_id=request_id, call_id=call_id)
        except HubError as exc:
            audit(logger, "poll_paused", level=logging.WARNING, request_id=request_id, reason=exc.kind, ambiguous=exc.ambiguous)
            request = await self.store.request(request_id)
            if request:
                await self.render(request, {"event": "local_error", "content": str(exc), "ambiguous": exc.ambiguous})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            audit(logger, "poll_failed", level=logging.ERROR, exc=exc, request_id=request_id)
            request = await self.store.request(request_id)
            if request:
                await self.render(request, {"event": "local_error", "content": "Ожидание остановлено из-за локальной ошибки. Состояние сохранено; используйте /status."})

    async def _final(self, request: dict, event: dict) -> None:
        self.validate_event(request, event)
        if not isinstance(event.get("content"), str):
            raise HubError("malformed", "В финале Hub отсутствует HTML-ответ.")
        await self.store.update_request(request["id"], state="terminal", final=event)
        await self.render(request, event)
        await self.store.update_request(request["id"], delivered=1, final=None)
        audit(logger, "request_finished", request_id=request["id"], topic=request["topic"])
        self.secrets.remove(request["binding"]["key_ref"])
        self.clients.pop(request["binding"]["key_ref"], None)

    async def recover(self, request: dict) -> dict:
        if request["state"] == "terminal":
            if not request["delivered"] and request["final"]:
                await self._final(request, request["final"])
            return {"status": "terminal"}
        client = self.client(request["binding"]["key_ref"])
        status = await client.request("GET", "status", params={"request_id": request["id"], "topic_id": request["topic"]})
        self.validate_status(request["binding"], status)
        audit(logger, "request_recovered", request_id=request["id"], status=(status or {}).get("status"))
        latest = await client.request("GET", "latest", params={"request_id": request["id"]})
        if latest:
            self.validate_event(request, latest)
        if latest and latest.get("event") == "final":
            await self._final(request, latest)
        elif status and status.get("status") == "idle":
            await self.store.update_request(request["id"], state="terminal", delivered=1)
            self.secrets.remove(request["binding"]["key_ref"])
            self.clients.pop(request["binding"]["key_ref"], None)
        elif status and status.get("status") in {"running", "cancel_requested", "accepted_running"} and status.get("resume_allowed") is True and str(status.get("request_id")) == request["id"] and not request["delivery_unknown"]:
            self.start_poll(request["id"])
        if latest and latest.get("event") in {"status", "task_update"}:
            await self.render(request, latest)
        return status or {"status": "unsafe_unknown"}

    @staticmethod
    def validate_event(request: dict, event: dict) -> None:
        if str(event.get("request_id")) != request["id"] or event.get("satellite_type") != request["binding"]["satellite_type"]:
            raise HubError("incompatible", "Событие Hub не соответствует сохранённому обращению.")

    @staticmethod
    def validate_status(pinned: dict, status: dict | None) -> None:
        if status and status.get("satellite_type") != pinned["satellite_type"]:
            raise HubError("incompatible", "Статус Hub не соответствует сохранённому типу сателлита.")

    async def reconcile_uncertain(self, chat: int, *, cancel: bool = False) -> list[dict]:
        results = []
        for key, intent in (await self.store.prefix("uncertain:")).items():
            if intent["chat"] != chat:
                continue
            pinned = intent["binding"]
            client = self.client(pinned["key_ref"])
            status = await client.request("GET", "status", params={"topic_id": pinned["topic"]})
            self.validate_status(pinned, status)
            if status and status.get("status") == "idle":
                await self.store.delete(key)
                self.secrets.remove(pinned["key_ref"])
                self.clients.pop(pinned["key_ref"], None)
            elif cancel and status and type(status.get("request_id")) is int:
                # No tool was locally dispatched for this unacknowledged submission.
                status = await client.request("POST", "cancel", payload={"topic_id": pinned["topic"],
                    "request_id": status["request_id"], "local_checked": True, "local_tool_running": False,
                    "local_tool_call_id": None})
                self.validate_status(pinned, status)
            results.append(status or {"status": "unsafe_unknown"})
        return results

    async def startup(self) -> None:
        for request in await self.store.unfinished():
            try:
                await self.recover(request)
            except (HubError, ValueError, OSError) as exc:
                audit(logger, "recovery_deferred", level=logging.WARNING, exc=exc, request_id=request["id"])

    async def cancel(self, request: dict) -> dict:
        audit(logger, "cancel_requested", request_id=request["id"], topic=request["topic"])
        runtime = self.executors.running.get(request["id"])
        checked = bool(runtime) or not await self.store.interrupted_tools(request["id"])
        response = await self.client(request["binding"]["key_ref"]).request("POST", "cancel", payload={
            "request_id": int(request["id"]), "topic_id": request["topic"], "local_checked": checked,
            "local_tool_running": bool(runtime), "local_tool_call_id": runtime["call_id"] if runtime else None})
        self.validate_status(request["binding"], response)
        if response and response.get("status") in {"idle", "orphan_cleared"}:
            await self.recover(request)
        return response

    async def new_chat(self, mode: str) -> dict:
        client = self.client(self.config.hub_key_ref)
        _, caps = await client.negotiate(self.binding, mode)
        lane = self.binding.modes[mode]
        response = await client.request("POST", "new_chat", payload={"topic_id": lane.topic, "skill_id": lane.skill, "capabilities": caps})
        client.check_identity(response, self.binding, mode)
        return response

    async def close(self) -> None:
        tasks = list(self.pollers.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
