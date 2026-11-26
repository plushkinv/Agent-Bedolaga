"""Telegram diagnostic controls over the existing view and request coordinator."""
from __future__ import annotations

from bedolaga_agent.localization import text as tr

import asyncio
import html
import logging

from bedolaga_agent.diagnostics import event
from bedolaga_agent.presentation import buttons

logger = logging.getLogger(__name__)


def log_menu():
    return buttons([
        [(tr('log_ui.labels.1'), "logs:full"), (tr('log_ui.labels.2'), "logs:errors")],
        [(tr('log_ui.labels.3'), "logs:send")], [(tr('log_ui.labels.4'), "logs:clear")],
        [(tr('log_ui.labels.5'), "settings"), (tr('log_ui.labels.6'), "home")]])


class LogUI:
    def __init__(self, telegram, files):
        self.ui, self.files = telegram, files

    async def menu(self, chat, card, notice=""):
        return await self.ui.view.card(chat, card,
            tr('log_ui.menu.1') + ("\n\n" + html.escape(notice) if notice else ""),
            markup=log_menu())

    async def handle(self, query):
        from bedolaga_agent.telegram import authorized
        if not authorized(query, self.ui.config):
            return
        chat, card, action = query.from_user.id, query.message.message_id, query.data
        if await self.ui.store.get(f"input:{chat}"):
            raise ValueError(tr('log_ui.handle.1'))
        if action == "logs":
            await self.menu(chat, card)
        elif action == "logs:clear":
            await self.ui.view.card(chat, card,
                tr('log_ui.handle.2'),
                markup=buttons([[(tr('log_ui.handle.3'), "logs:clear_confirm")], [(tr('log_ui.labels.5'), "logs"), (tr('log_ui.labels.6'), "home")]]))
        elif action == "logs:clear_confirm":
            result = await asyncio.to_thread(self.files.clear)
            notice = (tr('log_ui.handle.6', value_0=result['failed'])
                      if result["failed"] else tr('log_ui.handle.7'))
            await self.menu(chat, card, notice)
        elif action in {"logs:full", "logs:errors", "logs:send"}:
            if action == "logs:send" and not self.ui.secrets.has(self.ui.config.hub_key_ref):
                raise ValueError(tr('log_ui.handle.8'))
            upload = await asyncio.to_thread(self.files.snapshot, errors=action == "logs:errors")
            if upload is None:
                await self.menu(chat, card, tr('log_ui.handle.9') if action == "logs:errors" else tr('log_ui.handle.10'))
                return
            if action == "logs:send":
                await self.ui.store.set(f"mode:{chat}", "administration")
                status = await self.ui.view.send(chat, tr('log_ui.handle.11'))
                event(logger, "log_analysis_submitted", mode="administration")
                response = await self.ui.requests.submit(chat, status.message_id, "administration", tr('log_ui.labels.7'), [upload])
                if response.get("status") != "accepted":
                    await self.ui.view.card(chat, status.message_id, html.escape(response["response_text"]))
            else:
                await self.ui.view.document(chat, upload.path, upload.filename,
                    tr('log_ui.handle.12') if action == "logs:errors" else tr('log_ui.handle.13'))
                event(logger, "log_downloaded", outcome="errors" if action == "logs:errors" else "full")
