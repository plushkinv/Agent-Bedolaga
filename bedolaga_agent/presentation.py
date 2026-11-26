"""One HTML/rich delivery adapter for controls, progress and final responses."""
from __future__ import annotations

from bedolaga_agent.localization import text as tr

import html
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, InputRichMessage

from bedolaga_agent.storage import Store


def buttons(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=data) for label, data in row] for row in rows])


class PlainText(HTMLParser):
    def __init__(self, value: str):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.feed(value)

    def handle_data(self, data):
        self.parts.append(data)


def html_chunks(value: str, limit: int = 3500) -> list[str]:
    """Split text/entities without splitting tags; reopen nested formatting."""
    chunks, stack, parts, size = [], [], [], 0
    for token in re.findall(r"<[^>]*>|&(?:#[0-9]+|#x[0-9a-fA-F]+|[A-Za-z]+);|[^<&]+|[<&]", value):
        if token.startswith("<") and token.endswith(">"):
            match = re.match(r"<(/?)([A-Za-z0-9_-]+)", token)
            if match:
                closing, name = match.groups()
                if closing and stack and stack[-1][0] == name:
                    stack.pop()
                elif not closing and not token.endswith("/>"):
                    stack.append((name, token))
            parts.append(token)
            continue
        atoms = [token] if token.startswith("&") and token.endswith(";") else token
        for atom in atoms:
            width = len(html.unescape(atom).encode("utf-16-le")) // 2
            if size + width > limit:
                chunks.append("".join(parts) + "".join(f"</{name}>" for name, _ in reversed(stack)))
                parts, size = [tag for _, tag in stack], 0
            parts.append(atom)
            size += width
    if parts:
        chunks.append("".join(parts))
    return chunks or [tr('presentation.html_chunks.1')]


class View:
    def __init__(self, bot: Bot, store: Store):
        self.bot, self.store = bot, store

    async def document(self, chat: int, path, filename: str, caption: str):
        return await self.bot.send_document(chat, document=FSInputFile(path, filename=filename), caption=caption, parse_mode="HTML")

    async def send(self, chat: int, content: str, *, markup=None):
        sent = None
        for chunk in html_chunks(content):
            try:
                sent = await self.bot.send_message(chat, chunk, parse_mode="HTML", reply_markup=markup)
            except TelegramBadRequest as exc:
                if "parse" not in str(exc).lower() and "entity" not in str(exc).lower():
                    raise
                plain = "".join(PlainText(chunk).parts)
                sent = await self.bot.send_message(chat, plain or tr('presentation.html_chunks.1'), parse_mode=None, reply_markup=markup)
        return sent

    async def card(self, chat: int, card: int | None, content: str, *, markup=None) -> int:
        if card and len(html_chunks(content)) == 1:
            try:
                await self.bot.edit_message_text(chat_id=chat, message_id=card, text=content, parse_mode="HTML", reply_markup=markup)
                return card
            except TelegramBadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    return card
                if not any(value in str(exc).lower() for value in ("not found", "can't be edited", "parse", "entity")):
                    raise
        return (await self.send(chat, content, markup=markup)).message_id

    async def render(self, request: dict, event: dict) -> None:
        final = event["event"] == "final"
        rows = [] if final else [[(tr('presentation.render.1'), "status"), (tr('presentation.render.2'), "cancel")]]
        markup = buttons(rows)
        viewer = event.get("viewer_url")
        if isinstance(viewer, str) and urlsplit(viewer).scheme in {"http", "https"}:
            markup.inline_keyboard.append([InlineKeyboardButton(text=tr('presentation.render.3'), url=viewer)])
        current = await self.store.request(request["id"])
        card = current["card"] if current else request.get("card")
        if final and "rich_messages_v1" in request["binding"]["capabilities"] and event.get("rich_markdown"):
            try:
                rich = InputRichMessage(markdown=event["rich_markdown"])
                if card:
                    await self.bot.edit_message_text(chat_id=request["chat"], message_id=card, rich_message=rich, parse_mode=None, reply_markup=markup)
                else:
                    message = await self.bot.send_rich_message(request["chat"], rich, reply_markup=markup)
                    await self.store.update_request(request["id"], card=message.message_id)
                return
            except (TelegramBadRequest, TypeError, AttributeError) as exc:
                if isinstance(exc, TelegramBadRequest) and "message is not modified" in str(exc).lower():
                    return
        content = event.get("content") or tr('presentation.render.4')
        if event["event"] == "local_error":
            content = html.escape(content)
            if event.get("ambiguous"):
                content += tr('presentation.render.5')
        chunks = html_chunks(content)
        # Chunk card identities survive a restart; editing an existing final is idempotent.
        cards_key = "cards:" + request["id"]
        cards = await self.store.get(cards_key, [card] if card else [])
        for index, chunk in enumerate(chunks):
            message_id = cards[index] if index < len(cards) else None
            if message_id:
                try:
                    await self.bot.edit_message_text(chat_id=request["chat"], message_id=message_id, text=chunk,
                                                     parse_mode="HTML", reply_markup=markup if index == len(chunks) - 1 else None)
                    continue
                except TelegramBadRequest as exc:
                    if "message is not modified" in str(exc).lower():
                        continue
                    if not any(text in str(exc).lower() for text in ("not found", "can't be edited", "parse", "entity")):
                        raise
            message = await self.send(request["chat"], chunk, markup=markup if index == len(chunks) - 1 else None)
            if index < len(cards):
                cards[index] = message.message_id
            else:
                cards.append(message.message_id)
            await self.store.set(cards_key, cards)
            if index == 0:
                await self.store.update_request(request["id"], card=message.message_id)
