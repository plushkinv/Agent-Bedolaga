"""Telegram diagnostic controls over the existing view and request coordinator."""
from __future__ import annotations

import asyncio
import html
import logging

from bedolaga_agent.diagnostics import event
from bedolaga_agent.presentation import buttons

logger = logging.getLogger(__name__)
LOG_MENU = buttons([
    [("📄 Полный лог", "logs:full"), ("⚠️ Ошибки", "logs:errors")],
    [("📤 Отправить в Ядрено Админ", "logs:send")],
    [("🧹 Очистить логи", "logs:clear")],
    [("⬅️ Назад", "settings"), ("🈴 На главную", "home")],
])
ANALYZE = ("Проанализируй приложенную текущую часть лога служебного Агента Бедолаги. "
           "Это лог самого агента, а не управляемой установки Bedolaga. "
           "Найди ошибки, предупреждения, вероятные причины и предложи конкретные действия. "
           "Предыдущие части ротированного лога в этом файле отсутствуют.")


class LogUI:
    def __init__(self, telegram, files):
        self.ui, self.files = telegram, files

    async def menu(self, chat, card, notice=""):
        return await self.ui.view.card(chat, card,
            "📥 <b>Логи агента</b>\n\nВыберите действие с текущей частью лога. "
            "Предыдущие части в скачивание и анализ не включаются." + ("\n\n" + html.escape(notice) if notice else ""),
            markup=LOG_MENU)

    async def handle(self, query):
        from bedolaga_agent.telegram import authorized
        if not authorized(query, self.ui.config):
            return
        chat, card, action = query.from_user.id, query.message.message_id, query.data
        if await self.ui.store.get(f"input:{chat}"):
            raise ValueError("Сначала завершите локальный ввод или используйте /cancel.")
        if action == "logs":
            await self.menu(chat, card)
        elif action == "logs:clear":
            await self.ui.view.card(chat, card,
                "🧹 <b>Очистка логов</b>\n\nУдалить локальные файлы логов агента, предыдущие части и временные выгрузки логов? "
                "Это действие нельзя отменить. Учёт незавершённых обращений и выполненных инструментов сохраняется.",
                markup=buttons([[("✅ Да, очистить", "logs:clear_confirm")], [("⬅️ Назад", "logs"), ("🈴 На главную", "home")]]))
        elif action == "logs:clear_confirm":
            result = await asyncio.to_thread(self.files.clear)
            notice = (f"Логи очищены частично: не удалось удалить объектов — {result['failed']}. Проверьте права и доступность файлов."
                      if result["failed"] else "Локальные логи очищены. Запись новых событий продолжается.")
            await self.menu(chat, card, notice)
        elif action in {"logs:full", "logs:errors", "logs:send"}:
            if action == "logs:send" and not self.ui.secrets.has(self.ui.config.hub_key_ref):
                raise ValueError("Сначала задайте ключ Hub в настройках агента.")
            upload = await asyncio.to_thread(self.files.snapshot, errors=action == "logs:errors")
            if upload is None:
                await self.menu(chat, card, "В текущей части нет предупреждений и ошибок." if action == "logs:errors" else "Текущий лог пока пуст.")
                return
            if action == "logs:send":
                await self.ui.store.set(f"mode:{chat}", "administration")
                status = await self.ui.view.send(chat, "🖥 Администрирование\nПроверяю возможность отправить текущую часть лога на анализ…")
                event(logger, "log_analysis_submitted", mode="administration")
                response = await self.ui.requests.submit(chat, status.message_id, "administration", ANALYZE, [upload])
                if response.get("status") != "accepted":
                    await self.ui.view.card(chat, status.message_id, html.escape(response["response_text"]))
            else:
                await self.ui.view.document(chat, upload.path, upload.filename,
                    "⚠️ Предупреждения и ошибки из текущей части лога агента." if action == "logs:errors" else "📄 Полный лог агента: только текущая часть.")
                event(logger, "log_downloaded", outcome="errors" if action == "logs:errors" else "full")
