"""One Bot API selector for polling, methods and file downloads; no replay."""
from __future__ import annotations

import asyncio
import logging

import aiohttp
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import ClientDecodeError, TelegramNetworkError, TelegramServerError

from bedolaga_agent.diagnostics import event

logger = logging.getLogger(__name__)


class TelegramSession(AiohttpSession):
    def __init__(self, urls: str | list[str], **kwargs):
        self.urls = [urls] if isinstance(urls, str) else list(urls)
        self.servers = [TelegramAPIServer.from_base(url) for url in self.urls]
        self.index = 0
        self.switch_lock = asyncio.Lock()
        super().__init__(api=self.servers[0], **kwargs)

    async def failed(self, index: int, exc: Exception) -> None:
        async with self.switch_lock:
            if self.index == index and len(self.servers) > 1:
                self.index = (index + 1) % len(self.servers)
                self.api = self.servers[self.index]
                event(logger, "telegram_api_switched", level=logging.WARNING, attempt=self.index + 1, exc=exc)
            else:
                event(logger, "telegram_connection_failed", level=logging.WARNING, exc=exc)

    async def make_request(self, bot, method, timeout=None):
        index = self.index
        try:
            return await super().make_request(bot, method, timeout=timeout)
        except (TelegramNetworkError, TelegramServerError, ClientDecodeError) as exc:
            await self.failed(index, exc)
            raise

    async def stream_content(self, url, **kwargs):
        # The file URL was built by Bot.download_file using this same selector.
        index = next((i for i, base in enumerate(self.urls) if url.startswith(base + "/file/bot")), self.index)
        try:
            async for chunk in super().stream_content(url, **kwargs):
                yield chunk
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            if not isinstance(exc, aiohttp.ClientResponseError) or exc.status >= 500 or exc.status == 408:
                await self.failed(index, exc)
            raise
