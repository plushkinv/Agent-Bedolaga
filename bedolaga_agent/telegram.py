"""Private-administrator Telegram entrypoints and local credential input."""
from __future__ import annotations

from bedolaga_agent.localization import text as tr, matches, language, LANGUAGES, status_text

import asyncio
import html
import logging
import re
import uuid
from pathlib import Path

from aiogram import BaseMiddleware, Bot, Router
from aiogram.exceptions import TelegramBadRequest, TelegramAPIError
from aiogram.types import CallbackQuery, Message

from bedolaga_agent.configuration import Config, private_dir
from bedolaga_agent.connections import ConnectionFailure
from bedolaga_agent.hub import Upload
from bedolaga_agent.diagnostics import LogFiles, event
from bedolaga_agent.log_ui import LogUI
from bedolaga_agent.temporary_files import expires_at
from bedolaga_agent.presentation import View, buttons
from bedolaga_agent.protocol import MODES, HubError, mode_binding
from bedolaga_agent.secrets import validate_hub_key

logger = logging.getLogger(__name__)
PROMPTS = {"paths": "telegram.labels.6", "endpoint": "telegram.labels.7",
    "adapter_secret": "telegram.labels.8", "web_key": "telegram.labels.9",
    "login_email": "telegram.labels.10", "login_password": "telegram.labels.11",
    "hub_key": "telegram.labels.12"}


def menu():
    return buttons([[(tr(key), "mode:" + mode) for mode, key in MODES.items()],
        [(tr('telegram.labels.1'), "status"), (tr('telegram.labels.2'), "cancel")],
        [(tr('telegram.labels.3'), "new"), (tr('telegram.labels.4'), "settings")]])


def input_text(message: Message, *, formatted: bool = False) -> str:
    if formatted:
        return message.html_text or message.html_caption or ""
    return message.text or message.caption or ""


def authorized(event: Message | CallbackQuery, config: Config) -> bool:
    message = event.message if isinstance(event, CallbackQuery) else event
    sender = event.from_user
    return bool(sender and not sender.is_bot and sender.id in config.admin_ids and message
                and message.chat.type == "private" and message.chat.id == sender.id
                and not getattr(message, "sender_chat", None))


class Access(BaseMiddleware):
    def __init__(self, config: Config):
        self.config = config

    async def __call__(self, handler, event, data):
        if not authorized(event, self.config):
            if isinstance(event, CallbackQuery):
                await event.answer(tr('telegram.__call__.1'), show_alert=True)
            return None
        return await handler(event, data)


class LimitedFile:
    def __init__(self, path: Path, limit: int = 10 * 1024 * 1024):
        self.stream, self.size, self.limit = path.open("wb"), 0, limit

    def write(self, data):
        self.size += len(data)
        if self.size > self.limit:
            raise ValueError(tr('telegram.write.1'))
        return self.stream.write(data)

    def seek(self, offset):
        return self.stream.seek(offset)

    def flush(self):
        return self.stream.flush()

    def close(self):
        self.stream.close()


class Telegram:
    def __init__(self, bot: Bot, config: Config, store, secrets, requests, discovery, connections, updates, *, logs=None):
        self.bot, self.config, self.store, self.secrets = bot, config, store, secrets
        self.requests, self.discovery, self.connections, self.updates = requests, discovery, connections, updates
        self.view = View(bot, store)
        self.logs = LogUI(self, logs or LogFiles(config))
        self.router = Router()
        self.router.message.outer_middleware(Access(config))
        self.router.callback_query.outer_middleware(Access(config))
        self.router.message.register(self.message)
        self.router.callback_query.register(self.callback)
        self.albums: dict[tuple[int, str], dict] = {}
        self.album_tasks: set[asyncio.Task] = set()

    async def mode(self, chat: int) -> str:
        return await self.store.get(f"mode:{chat}", "administration")

    async def message(self, message: Message):
        if not authorized(message, self.config):
            return
        chat, text = message.chat.id, input_text(message) if message.text else ""
        command = text.split(maxsplit=1)[0].split("@", 1)[0] if text.startswith("/") else text
        selected_mode = next((mode for mode, key in MODES.items() if matches(text, key)), None)
        try:
            pending = await self.store.get(f"input:{chat}")
            if pending and pending.get("action") == "update_time":
                await self.store.delete(f"input:{chat}")
                await self.view.send(chat, tr('telegram.message.1'))
                await self.settings(chat)
                return
            if pending:
                if command == "/cancel" or matches(command, "presentation.render.2"):
                    await self.store.delete(f"input:{chat}")
                    await self.view.send(chat, tr('telegram.message.3'), markup=menu())
                elif command == "/status" or matches(command, "presentation.render.1"):
                    await self.status(chat)
                elif text.startswith("/") or selected_mode is not None or matches(text, "telegram.message.5") or matches(text, "telegram.message.6"):
                    await self.view.send(chat, tr('telegram.message.7'))
                else:
                    await self.local_input(message, pending)
                return
            if command in {"/start", "/help"}:
                await self.view.send(chat, tr('telegram.labels.5'), markup=menu())
            elif selected_mode is not None:
                mode = selected_mode
                await self.store.set(f"mode:{chat}", mode)
                await self.view.send(chat, tr('telegram.message.8') + html.escape(tr(MODES[mode])) + tr('telegram.message.9'), markup=menu())
            elif command == "/settings" or matches(command, "telegram.message.5"):
                await self.settings(chat)
            elif command == "/status" or matches(command, "presentation.render.1"):
                await self.status(chat)
            elif command == "/cancel" or matches(command, "presentation.render.2"):
                await self.status(chat, cancel=True)
            elif command == "/new" or matches(command, "telegram.message.6"):
                response = await self.requests.new_chat(await self.mode(chat))
                await self.view.send(chat, html.escape(status_text(response)))
            elif text.startswith("/"):
                await self.view.send(chat, tr('telegram.message.15'))
            elif message.media_group_id:
                key = (chat, message.media_group_id)
                if key not in self.albums:
                    self.albums[key] = {"messages": [], "mode": await self.mode(chat)}
                album = self.albums[key]
                if album.get("task"):
                    album["task"].cancel()
                if len(album["messages"]) <= self.config.max_album_files:
                    album["messages"].append(message)
                task = asyncio.create_task(self.flush_album(key))
                album["task"] = task
                self.album_tasks.add(task)
                task.add_done_callback(self.album_tasks.discard)
            else:
                await self.submit([message], await self.mode(chat))
        except (HubError, ValueError, ConnectionFailure) as exc:
            explanation = exc.user_message() if isinstance(exc, ConnectionFailure) else str(exc)
            pending = await self.store.get(f"input:{chat}")
            if pending:
                await self.prompt(chat, pending, explanation)
            else:
                await self.view.send(chat, html.escape(explanation))
        except Exception as exc:
            event(logger, "telegram_operation_failed", level=logging.ERROR, exc=exc)
            await self.view.send(chat, tr('telegram.message.16'))

    async def flush_album(self, key):
        await asyncio.sleep(self.config.album_delay)
        album = self.albums.pop(key)
        try:
            await self.submit(sorted(album["messages"], key=lambda m: m.message_id), album["mode"])
        except (HubError, ValueError, OSError, TelegramAPIError) as exc:
            await self.view.send(key[0], html.escape(str(exc)) if isinstance(exc, (ValueError, HubError)) else tr('telegram.flush_album.1'))

    async def download(self, message: Message) -> Upload | None:
        media, filename, kind = None, "", None
        if message.photo:
            media, filename = message.photo[-1], "image.jpg"
        elif message.document:
            media, filename = message.document, message.document.file_name or "document.bin"
        elif message.voice:
            media, filename, kind = message.voice, "voice.ogg", "voice"
        elif message.audio:
            media, filename, kind = message.audio, message.audio.file_name or "recording.ogg", "recording"
        if media is None:
            if not message.text and not message.caption:
                raise ValueError(tr('telegram.download.1'))
            return None
        if media.file_size and media.file_size > 10 * 1024 * 1024:
            raise ValueError(tr('telegram.write.1'))
        filename = re.sub(r"[\\/\x00-\x1f]", "_", filename)[-180:]
        directory = self.config.temporary_dir.absolute() / "uploads"
        private_dir(directory)
        path = directory / (uuid.uuid4().hex + Path(filename).suffix[:15])
        destination = LimitedFile(path)
        try:
            await self.bot.download(media, destination=destination)
        except BaseException:
            destination.close()
            path.unlink(missing_ok=True)
            raise
        finally:
            destination.close()
        event(logger, "attachment_downloaded", bytes=destination.size)
        return Upload(path, filename, kind, expires_at(path, self.config.upload_retention_days))

    async def submit(self, messages: list[Message], mode: str):
        if any(not authorized(message, self.config) for message in messages):
            return
        if len(messages) > self.config.max_album_files:
            raise ValueError(tr('telegram.submit.1'))
        lane = mode_binding(self.requests.binding, mode)
        uploads = []
        for message in messages:
            item = await self.download(message)
            if item:
                uploads.append(item)
        text = "\n".join(input_text(m, formatted=lane.html) for m in messages)
        card = await self.view.send(messages[0].chat.id, tr('telegram.submit.2'))
        response = await self.requests.submit(messages[0].chat.id, card.message_id, mode, text, uploads)
        if response.get("status") != "accepted":
            await self.view.card(messages[0].chat.id, card.message_id, html.escape(response["response_text"]))

    async def status(self, chat: int, *, cancel: bool = False):
        found = False
        for request in await self.store.unfinished():
            if request["chat"] != chat:
                continue
            found = True
            result = await (self.requests.cancel(request) if cancel and request["state"] == "active" else self.requests.recover(request))
            await self.view.send(chat, html.escape(status_text(result)))
        for result in await self.requests.reconcile_uncertain(chat, cancel=cancel):
            found = True
            await self.view.send(chat, tr('telegram.status.1') + html.escape(status_text(result)))
        if not found:
            await self.view.send(chat, tr('telegram.status.2') + html.escape(tr(MODES[await self.mode(chat)])))

    async def settings(self, chat: int, card: int | None = None):
        target = await self.store.get("selected_installation")
        text = tr('telegram.settings.1') + html.escape(str(target.get("root") or target["id"]) if target else tr('telegram.settings.2'))
        text += "\nHub: " + (tr('telegram.settings.3') if self.secrets.has(self.config.hub_key_ref) else tr('telegram.settings.4'))
        text += tr('telegram.settings.5')
        text += tr('installation.language_label', name=LANGUAGES[language()])
        text += tr('telegram.settings.6') + html.escape(await self.store.get("update_check_time", "12:00")) + tr('telegram.settings.7')
        text += tr('telegram.settings.8') + (tr('telegram.settings.9') if await self.store.get("update_notifications", True) else tr('telegram.settings.10'))
        return await self.view.card(chat, card, text, markup=buttons([
            [(tr('telegram.settings.11'), "discover"), (tr('telegram.settings.12'), "input:paths")],
            [(tr('telegram.settings.13'), "input:endpoint"), ("🔑 Web API key", "input:web_key")],
            [(tr('telegram.settings.14'), "input:login_email"), (tr('telegram.settings.15'), "inspect")],
            [(tr('telegram.settings.16'), "input:hub_key")],
            [(tr('telegram.settings.17'), "input:adapter_secret")],
            [(tr('telegram.settings.18'), "logs")],
            [(tr('telegram.settings.19'), "updates")], [(tr('log_ui.labels.6'), "home")]]))

    async def prompt(self, chat: int, pending: dict, error: str | None = None):
        content = tr('telegram.prompt.1') + html.escape(tr(PROMPTS[pending["action"]]))
        if error:
            content += "\n\n" + html.escape(error)
        back = "input:login_email" if pending["action"] == "login_password" else "settings"
        pending["card"] = await self.view.card(chat, pending.get("card"), content,
            markup=buttons([[(tr('log_ui.labels.5'), back), (tr('log_ui.labels.6'), "home")]]))
        await self.store.set(f"input:{chat}", pending)

    async def callback(self, query: CallbackQuery):
        if not authorized(query, self.config):
            return
        await query.answer()
        chat, data = query.from_user.id, query.data or ""
        try:
            if data in {"input:update_time", "notifications"}:
                pending = await self.store.get(f"input:{chat}")
                if pending and pending.get("action") == "update_time":
                    await self.store.delete(f"input:{chat}")
                await self.settings(chat, query.message.message_id)
            elif data == "logs" or data.startswith("logs:"):
                await self.logs.handle(query)
            elif data in {"home", "settings"}:
                await self.store.delete(f"input:{chat}")
                if data == "home":
                    await self.view.card(chat, query.message.message_id, tr('telegram.labels.5'), markup=menu())
                else:
                    await self.settings(chat, query.message.message_id)
            elif data.startswith("mode:") and data[5:] in MODES:
                if await self.store.get(f"input:{chat}"):
                    raise ValueError(tr('log_ui.handle.1'))
                await self.store.set(f"mode:{chat}", data[5:])
                await self.view.card(chat, query.message.message_id, tr('telegram.labels.5') + tr('telegram.callback.2') + tr(MODES[data[5:]]), markup=menu())
            elif data == "new":
                response = await self.requests.new_chat(await self.mode(chat))
                await self.view.send(chat, html.escape(status_text(response)))
            elif data in {"status", "cancel"}:
                if data == "cancel" and await self.store.get(f"input:{chat}"):
                    await self.store.delete(f"input:{chat}")
                    await self.view.send(chat, tr('telegram.message.3'))
                else:
                    await self.status(chat, cancel=data == "cancel")
            elif data.startswith("input:"):
                action = data.split(":", 1)[1]
                if action not in PROMPTS or action == "login_password":
                    return
                target = await self.store.get("selected_installation")
                if action in {"endpoint", "web_key", "login_email", "adapter_secret"} and not target:
                    raise ValueError(tr('telegram.callback.5'))
                await self.prompt(chat, {"action": action, "target": target["id"] if target else None, "card": query.message.message_id})
            elif data == "discover":
                paths = await self.store.get("discovery_paths")
                if paths is not None:
                    self.discovery.config.discovery_paths = [Path(p) for p in paths]
                candidates = await self.discovery.candidates()
                await self.store.set(f"candidates:{chat}", candidates)
                await self.view.send(chat, tr('telegram.callback.6') if candidates else tr('telegram.callback.7'),
                    markup=buttons([[(str(c.get("root") or c["id"])[:80], "select:" + c["id"])] for c in candidates]))
            elif data.startswith("select:"):
                candidate = next((c for c in await self.store.get(f"candidates:{chat}", []) if c["id"] == data.split(":", 1)[1]), None)
                if not candidate:
                    raise ValueError(tr('telegram.callback.8'))
                if await self.store.active() or self.requests.submitting or await self.store.prefix("uncertain:"):
                    raise ValueError(tr('telegram.callback.9'))
                managed_ids = [candidate.get("configured", {}).get("managed_bot_id")] + [c.get("configured", {}).get("managed_bot_id") for c in candidate.get("components", [])]
                if self.bot.id in managed_ids:
                    raise ValueError(tr('telegram.callback.10'))
                await self.store.set("selected_installation", candidate)
                await self.settings(chat)
            elif data == "inspect":
                target = await self.store.get("selected_installation")
                if not target:
                    raise ValueError(tr('telegram.callback.5'))
                facts = await self.connections.inspect(target["id"])
                await self.view.send(chat, tr('telegram.callback.12') + html.escape(str(facts)) + "</code>")
            elif data == "updates":
                targets = await self.updates.check()
                from bedolaga_agent.release import release_info
                info = await release_info(self.config)
                await self.view.send(chat, tr('telegram.callback.13') + html.escape(info["release"] + " / " + info["commit"]) + "\n" + (tr('telegram.callback.14') if targets else tr('telegram.callback.15')),
                    markup=buttons([[(t["subject"][:50] + " · " + t["sha"][:8], ("beta:" if t["beta"] else "update:") + t["sha"])] for t in targets[:15]]))
            elif data.startswith("beta:"):
                await self.view.send(chat, tr('telegram.callback.16') + html.escape(data[5:]) + "?",
                    markup=buttons([[(tr('telegram.callback.17'), "update_beta:" + data[5:])]]))
            elif data.startswith(("update:", "update_beta:")):
                await self.updates.prepare(data.split(":", 1)[1], beta_confirmed=data.startswith("update_beta:"))
                await self.view.send(chat, tr('telegram.callback.18'))
        except (HubError, ValueError, ConnectionFailure) as exc:
            await self.view.send(chat, html.escape(exc.user_message() if isinstance(exc, ConnectionFailure) else str(exc)))
        except Exception as exc:
            event(logger, "telegram_callback_failed", level=logging.ERROR, exc=exc)
            await self.view.send(chat, tr('telegram.callback.19'))

    async def local_input(self, message: Message, pending: dict):
        chat, action, value = message.chat.id, pending["action"], input_text(message) if message.text else ""
        if not value:
            raise ValueError(tr('telegram.local_input.1'))
        sensitive = action in {"web_key", "hub_key", "login_email", "login_password", "adapter_secret"}
        try:
            await self.bot.delete_message(chat, message.message_id)
        except TelegramAPIError:
            if sensitive:
                await self.view.send(chat, tr('telegram.local_input.2'))
        if action == "hub_key":
            self.secrets.put(self.config.hub_key_ref, validate_hub_key(value))
            self.requests.clients.pop(self.config.hub_key_ref, None)
        elif action == "paths":
            paths = [str(Path(p.strip()).expanduser().resolve()) for p in value.splitlines() if p.strip()]
            if not paths:
                raise ValueError(tr('telegram.local_input.3'))
            await self.store.set("discovery_paths", paths)
            self.discovery.config.discovery_paths = [Path(p) for p in paths]
        else:
            target = await self.store.get("selected_installation")
            if not target or target["id"] != pending["target"]:
                raise ValueError(tr('telegram.local_input.4'))
            if action == "endpoint":
                await self.connections.configure(target["id"], value.strip())
            elif action == "web_key":
                connection = await self.store.get("connection:" + target["id"])
                if not connection:
                    raise ValueError(tr('cli.execute.7'))
                reference = "web_" + uuid.uuid4().hex
                self.secrets.put(reference, value.strip())
                await self.connections.configure(target["id"], connection["base"], reference)
                if connection.get("web_key_ref"):
                    self.secrets.remove(connection["web_key_ref"])
            elif action == "login_email":
                if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value.strip()):
                    raise ValueError(tr('telegram.local_input.6'))
                pending.update(action="login_password", email=value.strip())
                await self.prompt(chat, pending)
                return
            elif action == "login_password":
                await self.connections.login(target["id"], pending["email"], value)
            elif action == "adapter_secret":
                reference = self.secrets.adapter_secret(value)
                await self.view.card(chat, pending.get("card"), tr('telegram.local_input.7') + reference + tr('telegram.local_input.8'),
                    markup=buttons([[(tr('log_ui.labels.5'), "settings"), (tr('log_ui.labels.6'), "home")]]))
                await self.store.delete(f"input:{chat}")
                return
        await self.view.card(chat, pending.get("card"), tr('telegram.local_input.11'),
            markup=buttons([[(tr('log_ui.labels.5'), "settings"), (tr('log_ui.labels.6'), "home")]]))
        await self.store.delete(f"input:{chat}")

    async def notify_update(self, target: dict):
        for admin in self.config.admin_ids:
            await self.view.send(admin, tr('telegram.notify_update.1') + html.escape(target["subject"]) + tr('telegram.notify_update.2') + target["sha"] + "</code>",
                markup=buttons([[(tr('telegram.notify_update.3'), "update:" + target["sha"])]]))

    async def close(self):
        for task in self.album_tasks:
            task.cancel()
        await asyncio.gather(*self.album_tasks, return_exceptions=True)
