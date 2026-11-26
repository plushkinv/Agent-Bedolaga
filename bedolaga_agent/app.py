"""Single-process lifecycle; readiness depends only on the agent's own state."""
from __future__ import annotations

from bedolaga_agent.localization import text as tr, set_language

import asyncio
import html
import json
import logging
import os
import time
from pathlib import Path

import aiohttp
from aiogram import Bot, Dispatcher

from bedolaga_agent.configuration import Config, atomic_write, private_dir, load_configuration
from bedolaga_agent.connections import Connections
from bedolaga_agent.customization import Customization
from bedolaga_agent.discovery import Discovery
from bedolaga_agent.diagnostics import LogFiles, event
from bedolaga_agent.executors import Executors
from bedolaga_agent.locking import FileLock
from bedolaga_agent.presentation import View
from bedolaga_agent.protocol import PRODUCTION_BINDING
from bedolaga_agent.requests import Requests
from bedolaga_agent.runtime import Runtime
from bedolaga_agent.secrets import SecretStore
from bedolaga_agent.storage import Store
from bedolaga_agent.telegram import Telegram
from bedolaga_agent.telegram_session import TelegramSession
from bedolaga_agent.updates import Updates

logger = logging.getLogger(__name__)


async def acknowledge_startup(config: Config) -> None:
    health = config.state_dir / "update-health.json"
    if health.exists():
        payload = json.loads(health.read_text("utf-8"))
        atomic_write(config.state_dir / "startup-ready.json", json.dumps({"nonce": payload["nonce"], "pid": os.getpid()}).encode())
        # Do not accept Telegram updates or run external recovery during promotion.
        while health.exists():
            await asyncio.sleep(0.5)
    else:
        atomic_write(config.state_dir / "startup-ready.json", json.dumps({"nonce": None, "pid": os.getpid()}).encode())


async def housekeeping(config: Config, store: Store, customization=None, logs=None, updates=None) -> None:
    # Startup GC precedes log opening. Snapshot maintenance retains its own
    # existing hourly cadence and active/unknown evidence policy.
    next_cleanup = time.monotonic() + 86400
    next_update_cleanup = 0
    while True:
        if time.monotonic() >= next_cleanup:
            if logs:
                counts = await asyncio.to_thread(logs.cleanup)
                event(logger, "files_cleaned", level=logging.WARNING if counts["failed"] else logging.INFO, **counts)
            next_cleanup = time.monotonic() + 86400
        if updates and time.monotonic() >= next_update_cleanup:
            result = await updates.prune()
            # A daily fetch/startup may own update.lock. Retry a deferred sweep
            # at the next hourly pass instead of colliding at the same time daily.
            next_update_cleanup = time.monotonic() + (3600 if result.get("reason") else 86400)
        if customization:
            await customization.prune_snapshots()
        await asyncio.sleep(3600)


async def serve(config_path: Path) -> None:
    os.umask(0o077)
    config, config_path = load_configuration(config_path)
    if not config.admin_ids:
        raise ValueError(tr('app.serve.1'))
    private_dir(config.state_dir)
    with FileLock(config.state_dir / "service.lock", blocking=False):
        logs = LogFiles(config)
        counts = await asyncio.to_thread(logs.cleanup)
        logs.start()
        event(logger, "service_starting")
        event(logger, "files_cleaned", level=logging.WARNING if counts["failed"] else logging.INFO, **counts)
        try:
            await run_service(config_path, config, logs)
        except Exception as exc:
            event(logger, "service_failed", level=logging.ERROR, exc=exc)
            raise
        finally:
            event(logger, "service_stopped")
            logs.close()


async def run_service(config_path: Path, config: Config, logs: LogFiles) -> None:
    secrets = SecretStore(config.secrets_file)
    bot = Bot(config.telegram_token(), session=TelegramSession(config.telegram_api_url))
    store = Store(config.database, initial_language=config.installation_language)
    tasks = []
    ui = requests = None
    try:
        await store.open()
        set_language(store.installation_language)
        await store.initialize_update_settings(config.update_check_time, config.update_notifications)
        async with aiohttp.ClientSession() as session:
            discovery = Discovery(config)
            paths = await store.get("discovery_paths")
            if paths is not None:
                discovery.config.discovery_paths = [Path(path) for path in paths]
            connections = Connections(store, secrets, session, config.probe_timeout)
            runtime = Runtime(config, store, discovery, connections)
            view = View(bot, store)
            async def notify_change(request, text):
                await view.send(request["chat"], html.escape(text))
            customization = Customization(config, store, secrets, connections, notify=notify_change)
            executors = Executors(config, store, secrets, customization)
            requests = Requests(config, store, secrets, session, runtime, executors, PRODUCTION_BINDING, view.render)
            updates = Updates(config, config_path, store, requests)
            ui = Telegram(bot, config, store, secrets, requests, discovery, connections, updates, logs=logs)
            dispatcher = Dispatcher()
            dispatcher.include_router(ui.router)
            await acknowledge_startup(config)
            if config_path.name == "agent.json":
                try:
                    _, active_config = load_configuration(config_path)
                    updates.config_path = active_config.resolve()
                except (OSError, ValueError) as exc:
                    # The healthy service can keep using its validated legacy
                    # config if export is temporarily unavailable after promotion.
                    event(logger, "configuration_import_deferred", level=logging.WARNING, exc=exc)
            tasks = [asyncio.create_task(requests.startup()), asyncio.create_task(updates.schedule(ui.notify_update)),
                     asyncio.create_task(housekeeping(config, store, customization, logs, updates)), asyncio.create_task(updates.receipts(ui.view.send))]
            event(logger, "service_ready")
            await dispatcher.start_polling(bot, allowed_updates=["message", "callback_query"], close_bot_session=False)
    finally:
        if ui:
            await ui.close()
        if requests:
            await requests.close()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await bot.session.close()
        await store.close()
