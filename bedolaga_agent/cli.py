"""Local operator CLI; credentials are prompted without shell argument exposure."""
from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
import os
from pathlib import Path

import aiohttp

from bedolaga_agent.configuration import Config, DEFAULT_CONFIG, config_source, load_configuration, check_time
from bedolaga_agent.connections import Connections, ConnectionFailure
from bedolaga_agent.discovery import Discovery
from bedolaga_agent.diagnostics import console_logging, event
from bedolaga_agent.secrets import SecretStore, validate_hub_key
from bedolaga_agent.storage import Store
from bedolaga_agent.updates import Updates


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(description="Локальное управление Агентом Бедолагой")
    cli.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    commands = cli.add_subparsers(dest="command", required=True)
    commands.add_parser("configure", help="Первичная настройка или изменение сохранённых значений")
    commands.add_parser("serve", help="Запуск Telegram-клиента")
    commands.add_parser("status", help="Локальное состояние без вывода секретов")
    secret = commands.add_parser("secret", help="Задать локальный секрет скрытым вводом")
    secret.add_argument("name", choices=["telegram", "hub", "web"])
    commands.add_parser("adapter-secret", help="Локально сохранить секрет для настройки Bedolaga и получить ссылку")
    commands.add_parser("discover", help="Обнаружить установки, не изменяя их")
    select = commands.add_parser("select", help="Явно выбрать обнаруженную установку")
    select.add_argument("id")
    connection = commands.add_parser("connection", help="Адрес API выбранной установки")
    connection.add_argument("url")
    commands.add_parser("login", help="Вход администратора Cabinet")
    commands.add_parser("inspect", help="Проверить фактические подключения")
    sql = commands.add_parser("sql-connection", help="Локальные реквизиты универсального SQL-исполнителя")
    sql.add_argument("db_type", choices=["postgres", "mysql"])
    setting = commands.add_parser("setting", help="Изменить параметр без перезаписи defaults")
    setting.add_argument("name", choices=["update_time", "notifications", "paths", "update_backups"])
    setting.add_argument("value")
    commands.add_parser("update-check", help="Проверить публичную main")
    update = commands.add_parser("update-install", help="Установить проверенный точный SHA")
    update.add_argument("sha")
    update.add_argument("--beta", action="store_true", help="Явно разрешить выбранный бета-коммит")
    migrate = commands.add_parser("migrate", help="Внутренняя миграция собственного хранилища агента")
    migrate.add_argument("--database", required=True, type=Path)
    return cli


def configure(path: Path) -> None:
    if config_source(path).exists():
        # Let configure repair a missing legacy token before exporting config.py.
        path = config_source(path)
        config = Config.load(path)
    else:
        config = Config(secrets_file=path.parent / "secrets.json")
    if path.suffix != ".py":
        path = path.with_name("config.py")
    existing = ",".join(map(str, config.admin_ids))
    while True:
        entered = input(f"Telegram ID администраторов через запятую [{existing}]: ").strip()
        try:
            ids = [int(value.strip()) for value in entered.split(",")] if entered else config.admin_ids
            ids = Config(admin_ids=ids).admin_ids
            if not ids:
                raise ValueError()
            config.admin_ids = ids
            break
        except ValueError:
            print("Укажите один или несколько положительных ID без повторов, через запятую.")
    secrets = SecretStore(config.secrets_file)
    from aiogram.utils.token import TokenValidationError
    while True:
        token = hidden_input("Токен отдельного служебного бота (Enter — сохранить): ").strip()
        try:
            from aiogram.utils.token import validate_token
            from pydantic import SecretStr
            token = token or config.telegram_token()
            validate_token(token)
            config.bot_token = SecretStr(token)
            break
        except (ValueError, TypeError, TokenValidationError):
            print("Проверьте токен отдельного бота, полученный у BotFather.")
    while True:
        key = hidden_input("API-ключ Hub (Enter — сохранить/настроить позже): ").strip()
        try:
            if key:
                secrets.put(config.hub_key_ref, validate_hub_key(key))
            break
        except ValueError:
            print("API-ключ должен быть одним Bearer-токеном без пробелов и пояснений.")
    config.save(path)
    print("Настройки сохранены. После изменения списка администраторов или токена перезапустите сервис.")


def hidden_input(prompt: str) -> str:
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(prompt)
        except getpass.GetPassWarning:
            raise ValueError("Для скрытого ввода нужен интерактивный терминал.") from None


async def execute(args) -> None:
    if args.command == "migrate":
        store = await Store(args.database).open()
        await store.close()
        print("Миграция собственного хранилища выполнена.")
        return
    if args.command == "serve":
        from bedolaga_agent.app import serve
        await serve(args.config)
        return
    config, args.config = load_configuration(args.config)
    secrets = SecretStore(config.secrets_file)
    guard = None
    if args.command not in {"update-install", "select"}:
        from bedolaga_agent.locking import FileLock
        guard = FileLock(config.state_dir / "admission.lock", shared=True, blocking=False)
        guard.__enter__()
    store = Store(config.database)
    try:
        await store.open()
        await store.initialize_update_settings(config.update_check_time, config.update_notifications)
        if args.command != "update-install" and await store.get("update_pending"):
            raise ValueError("Идёт обновление агента. Дождитесь его завершения; состояние сервиса доступно через systemctl.")
        async with aiohttp.ClientSession() as session:
            connections = Connections(store, secrets, session, config.probe_timeout)
            target = await store.get("selected_installation")
            if args.command in {"connection", "login", "inspect"} or (args.command == "secret" and args.name == "web"):
                if not target:
                    raise ValueError("Сначала выберите установку: discover, select <id>.")
            if args.command == "status":
                from bedolaga_agent.release import release_info
                result = {"agent": await release_info(config), "installation_id": await store.get("installation_id"),
                          "selected": target, "active_requests": len(await store.active()),
                          "uncertain_submissions": len(await store.prefix("uncertain:")),
                          "hub_contract": "bedolaga_v1", "application_id": await store.application_id(), "update_pending": await store.get("update_pending")}
            elif args.command == "adapter-secret":
                reference = secrets.adapter_secret(getpass.getpass("Секрет для настройки Bedolaga (не выводится): "))
                result = "Ссылка на сохранённый секрет: " + reference
            elif args.command == "secret":
                value = getpass.getpass("Секрет (не выводится): ").strip()
                if args.name == "hub":
                    secrets.put(config.hub_key_ref, validate_hub_key(value))
                elif args.name == "telegram":
                    from aiogram.utils.token import validate_token
                    validate_token(value)
                    from pydantic import SecretStr
                    config.bot_token = SecretStr(value)
                    config.save(args.config)
                else:
                    current = await store.get("connection:" + target["id"])
                    if not current:
                        raise ValueError("Сначала задайте адрес API.")
                    reference = "web_" + target["id"]
                    secrets.put(reference, value)
                    await connections.configure(target["id"], current["base"], reference)
                result = "Секрет сохранён локально. Для Telegram-токена перезапустите сервис."
            elif args.command == "discover":
                paths = await store.get("discovery_paths")
                if paths is not None:
                    config.discovery_paths = [Path(path) for path in paths]
                result = await Discovery(config).candidates()
                await store.set("cli_candidates", result)
            elif args.command == "select":
                from bedolaga_agent.locking import FileLock
                with FileLock(config.state_dir / "admission.lock", blocking=False):
                    if await store.active() or await store.prefix("uncertain:"):
                        raise ValueError("Сначала завершите все обращения.")
                    found = next((c for c in await store.get("cli_candidates", []) if c["id"] == args.id), None)
                    if not found:
                        raise ValueError("Установка отсутствует в последнем discover.")
                    bot_id = int(config.telegram_token().split(":", 1)[0])
                    ids = [found.get("configured", {}).get("managed_bot_id")] + [c.get("configured", {}).get("managed_bot_id") for c in found.get("components", [])]
                    if bot_id in ids:
                        raise ValueError("Агенту нужен отдельный служебный Telegram-бот.")
                    await store.set("selected_installation", found)
                result = "Установка выбрана."
            elif args.command == "connection":
                await connections.configure(target["id"], args.url)
                result = "Адрес API сохранён."
            elif args.command == "login":
                await connections.login(target["id"], input("Email Cabinet: ").strip(), getpass.getpass("Пароль Cabinet: "))
                result = "Вход выполнен. JWT сохранён локально."
            elif args.command == "inspect":
                result = await connections.inspect(target["id"])
            elif args.command == "sql-connection":
                values = {"host": input("Хост: ").strip(), "port": input("Порт: ").strip(),
                          "user": input("Пользователь: ").strip(), "database": input("База: ").strip()}
                if not values["port"].isdigit() or not 0 < int(values["port"]) < 65536:
                    raise ValueError("Некорректный порт.")
                reference = "sql_" + args.db_type
                secrets.put(reference, getpass.getpass("Пароль: "))
                values["password_ref"] = reference
                await store.set("sql:" + args.db_type, values)
                result = "Подключение исполнителя сохранено. Данные Bedolaga не изменялись."
            elif args.command == "setting":
                if args.name == "update_backups":
                    from bedolaga_agent.update_retention import backup_count
                    await store.set("update_backup_count", backup_count(args.value))
                elif args.name == "update_time":
                    await store.set("update_check_time", check_time(args.value))
                elif args.name == "notifications":
                    if args.value not in {"on", "off"}:
                        raise ValueError("Допустимо on или off.")
                    await store.set("update_notifications", args.value == "on")
                else:
                    await store.set("discovery_paths", [str(Path(p).expanduser().resolve()) for p in args.value.splitlines() if p.strip()])
                result = "Настройка сохранена."
            elif args.command == "update-check":
                result = await Updates(config, args.config, store).check()
            elif args.command == "update-install":
                result = str(await Updates(config, args.config, store).prepare(args.sha, beta_confirmed=args.beta))
            else:
                raise ValueError("Неизвестная команда.")
            print(json.dumps(result, ensure_ascii=False, indent=2))
    finally:
        await store.close()
        if guard:
            guard.__exit__()


def main() -> None:
    os.umask(0o077)
    console_logging()
    args = parser().parse_args()
    try:
        if args.command == "configure":
            configure(args.config)
        else:
            asyncio.run(execute(args))
    except (ValueError, OSError, ConnectionFailure) as exc:
        # Validation can contain user data; external exception bodies are never printed.
        print(str(exc) if isinstance(exc, (ValueError, ConnectionFailure)) else "Локальная ошибка: " + type(exc).__name__)
        raise SystemExit(1) from None
    except (EOFError, KeyboardInterrupt):
        print("Настройка отменена.")
        raise SystemExit(130) from None
    except Exception as exc:
        event(logging.getLogger(__name__), "cli_failed", level=logging.ERROR, exc=exc)
        print("Локальная операция не завершена. Проверьте логи агента.")
        raise SystemExit(1) from None
