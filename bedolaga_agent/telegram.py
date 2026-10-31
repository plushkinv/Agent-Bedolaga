"""Private-administrator Telegram entrypoints and local credential input."""
from __future__ import annotations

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
MENU = buttons([[ (label, "mode:" + mode) for mode, label in MODES.items()],
    [("🔎 Ну чё там?", "status"), ("✋ Отмена", "cancel")],
    [("💬 Новый диалог", "new"), ("⚙️ Настройки", "settings")]])
HELP = ("🤖 <b>Агент Бедолага</b>\n\nВыберите «Администрирование» или «Настройка Бедолаги». "
        "Отправьте текст, изображение, документ, голосовое сообщение или альбом.\n"
        "/new — новый диалог текущего режима\n/status — проверить состояние\n/cancel — отменить обращение или локальный ввод\n"
        "/settings — локальные настройки\n/help — эта справка\n"
        "Секреты вводите только после запроса в разделе настроек. История и LLM находятся на Hub.")

PROMPTS = {"paths": "Отправьте пути поиска, каждый с новой строки.", "endpoint": "Отправьте адрес API выбранной установки (http/https).",
    "adapter_secret": "Отправьте секрет для настройки Bedolaga. Он останется локально; вместо значения вы получите ссылку для обращения агенту.",
    "web_key": "Отправьте Web API key. Он будет сохранён локально.", "login_email": "Отправьте email администратора Cabinet.",
    "login_password": "Отправьте пароль Cabinet. Он не будет передан на Hub.",
    "hub_key": "Отправьте только API-ключ Hub. Он будет сохранён локально."}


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
                await event.answer("Нет доступа.", show_alert=True)
            return None
        return await handler(event, data)


class LimitedFile:
    def __init__(self, path: Path, limit: int = 10 * 1024 * 1024):
        self.stream, self.size, self.limit = path.open("wb"), 0, limit

    def write(self, data):
        self.size += len(data)
        if self.size > self.limit:
            raise ValueError("Размер файла превышает 10 МиБ.")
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
        try:
            pending = await self.store.get(f"input:{chat}")
            if pending and pending.get("action") == "update_time":
                await self.store.delete(f"input:{chat}")
                await self.view.send(chat, "Редактирование расписания через Telegram больше недоступно. Значение сохранено.")
                await self.settings(chat)
                return
            if pending:
                if command in {"/cancel", "Отмена"}:
                    await self.store.delete(f"input:{chat}")
                    await self.view.send(chat, "Локальный ввод отменён.", markup=MENU)
                elif command in {"/status", "Ну чё там?"}:
                    await self.status(chat)
                elif text.startswith("/") or text in set(MODES.values()) | {"Настройки", "Новый диалог"}:
                    await self.view.send(chat, "Ожидается локальный ввод. Чтобы перейти к другим действиям, используйте /cancel.")
                else:
                    await self.local_input(message, pending)
                return
            if command in {"/start", "/help"}:
                await self.view.send(chat, HELP, markup=MENU)
            elif text in MODES.values():
                mode = next(key for key, label in MODES.items() if label == text)
                await self.store.set(f"mode:{chat}", mode)
                await self.view.send(chat, "Режим: " + html.escape(MODES[mode]) + ". Уже принятые обращения сохраняют свой режим.", markup=MENU)
            elif command in {"/settings", "Настройки"}:
                await self.settings(chat)
            elif command in {"/status", "Ну чё там?"}:
                await self.status(chat)
            elif command in {"/cancel", "Отмена"}:
                await self.status(chat, cancel=True)
            elif command in {"/new", "Новый диалог"}:
                response = await self.requests.new_chat(await self.mode(chat))
                await self.view.send(chat, html.escape(response.get("response_text") or response.get("status", "Ответ Hub получен.")))
            elif text.startswith("/"):
                await self.view.send(chat, "Неизвестная команда. Используйте /help.")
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
            pending = await self.store.get(f"input:{chat}")
            if pending:
                await self.prompt(chat, pending, str(exc))
            else:
                await self.view.send(chat, html.escape(str(exc)))
        except Exception as exc:
            event(logger, "telegram_operation_failed", level=logging.ERROR, exc=exc)
            await self.view.send(chat, "Локальная операция не завершена. Состояние сохранено; проверьте /status.")

    async def flush_album(self, key):
        await asyncio.sleep(self.config.album_delay)
        album = self.albums.pop(key)
        try:
            await self.submit(sorted(album["messages"], key=lambda m: m.message_id), album["mode"])
        except (HubError, ValueError, OSError, TelegramAPIError) as exc:
            await self.view.send(key[0], html.escape(str(exc)) if isinstance(exc, (ValueError, HubError)) else "Не удалось отправить альбом. Автоматического повтора нет.")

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
                raise ValueError("Поддерживаются текст, изображения, документы, голос и альбомы.")
            return None
        if media.file_size and media.file_size > 10 * 1024 * 1024:
            raise ValueError("Размер файла превышает 10 МиБ.")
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
            raise ValueError("Слишком много файлов в альбоме.")
        lane = mode_binding(self.requests.binding, mode)
        uploads = []
        for message in messages:
            item = await self.download(message)
            if item:
                uploads.append(item)
        text = "\n".join(input_text(m, formatted=lane.html) for m in messages)
        card = await self.view.send(messages[0].chat.id, "Проверяю возможность принять обращение…")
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
            await self.view.send(chat, html.escape(result.get("response_text") or str(result.get("status", "unknown"))))
        for result in await self.requests.reconcile_uncertain(chat, cancel=cancel):
            found = True
            await self.view.send(chat, "Отправка с неизвестным результатом: " + html.escape(result.get("response_text") or result.get("status", "unknown")))
        if not found:
            await self.view.send(chat, "Сохранённых незавершённых обращений нет. Режим: " + html.escape(MODES[await self.mode(chat)]))

    async def settings(self, chat: int, card: int | None = None):
        target = await self.store.get("selected_installation")
        text = "⚙️ <b>Настройки агента</b>\n\nУстановка: " + html.escape(str(target.get("root") or target["id"]) if target else "не выбрана")
        text += "\nHub: " + ("ключ задан" if self.secrets.has(self.config.hub_key_ref) else "ключ не задан")
        text += "\nПодключение Hub: Bedolaga."
        text += "\nВремя проверки: " + html.escape(await self.store.get("update_check_time", "12:00")) + " (время сервера)"
        text += "\nУведомления: " + ("🟢 включены" if await self.store.get("update_notifications", True) else "⚪ отключены")
        return await self.view.card(chat, card, text, markup=buttons([
            [("🔎 Обнаружить установки", "discover"), ("📁 Пути поиска", "input:paths")],
            [("🌐 Адрес API", "input:endpoint"), ("🔑 Web API key", "input:web_key")],
            [("🔐 Вход в Cabinet", "input:login_email"), ("🔎 Проверить подключение", "inspect")],
            [("🔑 Заменить ключ Hub", "input:hub_key")],
            [("🔐 Секрет для настройки", "input:adapter_secret")],
            [("📋 Логи агента", "logs")],
            [("⬆️ Обновление агента", "updates")], [("🈴 На главную", "home")]]))

    async def prompt(self, chat: int, pending: dict, error: str | None = None):
        content = "⚙️ <b>Локальная настройка</b>\n\n" + html.escape(PROMPTS[pending["action"]])
        if error:
            content += "\n\n" + html.escape(error)
        back = "input:login_email" if pending["action"] == "login_password" else "settings"
        pending["card"] = await self.view.card(chat, pending.get("card"), content,
            markup=buttons([[("⬅️ Назад", back), ("🈴 На главную", "home")]]))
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
                    await self.view.card(chat, query.message.message_id, HELP, markup=MENU)
                else:
                    await self.settings(chat, query.message.message_id)
            elif data.startswith("mode:") and data[5:] in MODES:
                if await self.store.get(f"input:{chat}"):
                    raise ValueError("Сначала завершите локальный ввод или используйте /cancel.")
                await self.store.set(f"mode:{chat}", data[5:])
                await self.view.card(chat, query.message.message_id, HELP + "\n\nРежим: " + MODES[data[5:]], markup=MENU)
            elif data == "new":
                response = await self.requests.new_chat(await self.mode(chat))
                await self.view.send(chat, html.escape(response.get("response_text") or response.get("status", "Ответ Hub получен.")))
            elif data in {"status", "cancel"}:
                if data == "cancel" and await self.store.get(f"input:{chat}"):
                    await self.store.delete(f"input:{chat}")
                    await self.view.send(chat, "Локальный ввод отменён.")
                else:
                    await self.status(chat, cancel=data == "cancel")
            elif data.startswith("input:"):
                action = data.split(":", 1)[1]
                if action not in PROMPTS or action == "login_password":
                    return
                target = await self.store.get("selected_installation")
                if action in {"endpoint", "web_key", "login_email", "adapter_secret"} and not target:
                    raise ValueError("Сначала выберите установку.")
                await self.prompt(chat, {"action": action, "target": target["id"] if target else None, "card": query.message.message_id})
            elif data == "discover":
                paths = await self.store.get("discovery_paths")
                if paths is not None:
                    self.discovery.config.discovery_paths = [Path(p) for p in paths]
                candidates = await self.discovery.candidates()
                await self.store.set(f"candidates:{chat}", candidates)
                await self.view.send(chat, "Выберите установку:" if candidates else "Установки не найдены. Укажите пути поиска и повторите проверку.",
                    markup=buttons([[(str(c.get("root") or c["id"])[:80], "select:" + c["id"])] for c in candidates]))
            elif data.startswith("select:"):
                candidate = next((c for c in await self.store.get(f"candidates:{chat}", []) if c["id"] == data.split(":", 1)[1]), None)
                if not candidate:
                    raise ValueError("Список устарел. Повторите обнаружение.")
                if await self.store.active() or self.requests.submitting or await self.store.prefix("uncertain:"):
                    raise ValueError("Выбор установки доступен после завершения всех обращений.")
                managed_ids = [candidate.get("configured", {}).get("managed_bot_id")] + [c.get("configured", {}).get("managed_bot_id") for c in candidate.get("components", [])]
                if self.bot.id in managed_ids:
                    raise ValueError("Служебному агенту нужен отдельный Telegram-бот.")
                await self.store.set("selected_installation", candidate)
                await self.settings(chat)
            elif data == "inspect":
                target = await self.store.get("selected_installation")
                if not target:
                    raise ValueError("Сначала выберите установку.")
                facts = await self.connections.inspect(target["id"])
                await self.view.send(chat, "Подключение: <code>" + html.escape(str(facts)) + "</code>")
            elif data == "updates":
                targets = await self.updates.check()
                from bedolaga_agent.release import release_info
                info = await release_info(self.config)
                await self.view.send(chat, "Установлено: " + html.escape(info["release"] + " / " + info["commit"]) + "\n" + ("Доступные коммиты:" if targets else "Обновлений нет."),
                    markup=buttons([[(t["subject"][:50] + " · " + t["sha"][:8], ("beta:" if t["beta"] else "update:") + t["sha"])] for t in targets[:15]]))
            elif data.startswith("beta:"):
                await self.view.send(chat, "Это бета-версия (коммит с «?»). Установить выбранный коммит " + html.escape(data[5:]) + "?",
                    markup=buttons([[("Установить бета-версию", "update_beta:" + data[5:])]]))
            elif data.startswith(("update:", "update_beta:")):
                await self.updates.prepare(data.split(":", 1)[1], beta_confirmed=data.startswith("update_beta:"))
                await self.view.send(chat, "Обновление агента запущено отдельным процессом. При неудаче будет восстановлена предыдущая версия агента.")
        except (HubError, ValueError, ConnectionFailure) as exc:
            await self.view.send(chat, html.escape(str(exc)))
        except Exception as exc:
            event(logger, "telegram_callback_failed", level=logging.ERROR, exc=exc)
            await self.view.send(chat, "Локальная операция не завершена. Проверьте /status.")

    async def local_input(self, message: Message, pending: dict):
        chat, action, value = message.chat.id, pending["action"], input_text(message) if message.text else ""
        if not value:
            raise ValueError("Ожидается текст. Вложение не отправлено на Hub; отмена — /cancel.")
        sensitive = action in {"web_key", "hub_key", "login_email", "login_password", "adapter_secret"}
        try:
            await self.bot.delete_message(chat, message.message_id)
        except TelegramAPIError:
            if sensitive:
                await self.view.send(chat, "Не удалось удалить сообщение с данными входа. Удалите его вручную.")
        if action == "hub_key":
            self.secrets.put(self.config.hub_key_ref, validate_hub_key(value))
            self.requests.clients.pop(self.config.hub_key_ref, None)
        elif action == "paths":
            paths = [str(Path(p.strip()).expanduser().resolve()) for p in value.splitlines() if p.strip()]
            if not paths:
                raise ValueError("Нужен хотя бы один путь.")
            await self.store.set("discovery_paths", paths)
            self.discovery.config.discovery_paths = [Path(p) for p in paths]
        else:
            target = await self.store.get("selected_installation")
            if not target or target["id"] != pending["target"]:
                raise ValueError("Выбранная установка изменилась. Отмените ввод и откройте настройки снова.")
            if action == "endpoint":
                await self.connections.configure(target["id"], value.strip())
            elif action == "web_key":
                connection = await self.store.get("connection:" + target["id"])
                if not connection:
                    raise ValueError("Сначала задайте адрес API.")
                reference = "web_" + uuid.uuid4().hex
                self.secrets.put(reference, value.strip())
                await self.connections.configure(target["id"], connection["base"], reference)
                if connection.get("web_key_ref"):
                    self.secrets.remove(connection["web_key_ref"])
            elif action == "login_email":
                if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value.strip()):
                    raise ValueError("Проверьте email.")
                pending.update(action="login_password", email=value.strip())
                await self.prompt(chat, pending)
                return
            elif action == "login_password":
                await self.connections.login(target["id"], pending["email"], value)
            elif action == "adapter_secret":
                reference = self.secrets.adapter_secret(value)
                await self.view.card(chat, pending.get("card"), "🔐 <b>Секрет сохранён локально</b>\n\nСсылка: <code>" + reference + "</code>\nПередайте агенту эту ссылку и укажите, какую настройку нужно изменить.",
                    markup=buttons([[("⬅️ Назад", "settings"), ("🈴 На главную", "home")]]))
                await self.store.delete(f"input:{chat}")
                return
        await self.view.card(chat, pending.get("card"), "⚙️ <b>Настройка сохранена</b>\n\nДанные сохранены локально. Проверка подключения доступна в настройках.",
            markup=buttons([[("⬅️ Назад", "settings"), ("🈴 На главную", "home")]]))
        await self.store.delete(f"input:{chat}")

    async def notify_update(self, target: dict):
        for admin in self.config.admin_ids:
            await self.view.send(admin, "Доступно обновление агента: " + html.escape(target["subject"]) + "\nКоммит: <code>" + target["sha"] + "</code>",
                markup=buttons([[("Установить", "update:" + target["sha"])]]))

    async def close(self):
        for task in self.album_tasks:
            task.cancel()
        await asyncio.gather(*self.album_tasks, return_exceptions=True)
