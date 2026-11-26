"""Local operator CLI; credentials are prompted without shell argument exposure."""
from __future__ import annotations

from bedolaga_agent.localization import text as tr, set_language, normalize_language

import argparse
import asyncio
import getpass
import json
import logging
import os
import sys
from pathlib import Path

import aiohttp

from bedolaga_agent.configuration import Config, DEFAULT_CONFIG, config_source, load_configuration, check_time
from bedolaga_agent.connections import Connections, ConnectionFailure
from bedolaga_agent.discovery import Discovery
from bedolaga_agent.diagnostics import console_logging, event
from bedolaga_agent.secrets import SecretStore, validate_hub_key
from bedolaga_agent.storage import Store, read_installation_language
from bedolaga_agent.updates import Updates


class LocalParser(argparse.ArgumentParser):
    """Localized help and argument errors that never repeat submitted secrets."""
    def __init__(self, *args, **kwargs):
        add_help = kwargs.pop("add_help", True)
        super().__init__(*args, add_help=False, allow_abbrev=False, **kwargs)
        self._positionals.title = tr("cli.arguments")
        self._optionals.title = tr("cli.options")
        if add_help:
            self.add_argument("-h", "--help", action="help", help=tr("cli.help"))

    def format_help(self):
        return super().format_help().replace("usage:", tr("cli.usage"), 1)

    def error(self, message):
        self.exit(2, tr("cli.invalid_arguments") + "\n")


def parser() -> argparse.ArgumentParser:
    cli = LocalParser(description=tr('cli.parser.1'))
    cli.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    commands = cli.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("configure", help=tr('cli.parser.2'))
    setup.add_argument("--language", choices=["ru", "en"], help=tr("cli.language"))
    setup.add_argument("--non-interactive", action="store_true", help=tr("cli.non_interactive"))
    setup.add_argument("--admin-ids", help=tr("cli.admin_ids"))
    setup.add_argument("--token-stdin", action="store_true", help=tr("cli.token_stdin"))
    commands.add_parser("serve", help=tr('cli.parser.3'))
    commands.add_parser("status", help=tr('cli.parser.4'))
    secret = commands.add_parser("secret", help=tr('cli.parser.5'))
    secret.add_argument("name", choices=["telegram", "hub", "web"])
    commands.add_parser("adapter-secret", help=tr('cli.parser.6'))
    commands.add_parser("discover", help=tr('cli.parser.7'))
    select = commands.add_parser("select", help=tr('cli.parser.8'))
    select.add_argument("id")
    connection = commands.add_parser("connection", help=tr('cli.parser.9'))
    connection.add_argument("url")
    commands.add_parser("login", help=tr('cli.parser.10'))
    commands.add_parser("inspect", help=tr('cli.parser.11'))
    sql = commands.add_parser("sql-connection", help=tr('cli.parser.12'))
    sql.add_argument("db_type", choices=["postgres", "mysql"])
    setting = commands.add_parser("setting", help=tr('cli.parser.13'))
    setting.add_argument("name", choices=["update_time", "notifications", "paths", "update_backups"])
    setting.add_argument("value")
    commands.add_parser("update-check", help=tr('cli.parser.14'))
    update = commands.add_parser("update-install", help=tr('cli.parser.15'))
    update.add_argument("sha")
    update.add_argument("--beta", action="store_true", help=tr('cli.parser.16'))
    migrate = commands.add_parser("migrate", help=tr('cli.parser.17'))
    migrate.add_argument("--database", required=True, type=Path)
    return cli


def parse_admin_ids(value: str) -> list[int]:
    try:
        ids = Config(admin_ids=[int(item.strip()) for item in value.split(",")]).admin_ids
        if not ids:
            raise ValueError()
        return ids
    except ValueError:
        raise ValueError(tr('cli.configure.2')) from None


def checked_token(value: str):
    from aiogram.utils.token import validate_token, TokenValidationError
    from pydantic import SecretStr
    try:
        validate_token(value)
    except (ValueError, TypeError, TokenValidationError):
        raise ValueError(tr('cli.configure.4')) from None
    return SecretStr(value)


def configure(path: Path, *, language: str | None = None, non_interactive: bool = False,
              admin_ids: str | None = None, bot_token: str | None = None) -> None:
    if language is not None:
        set_language(language)
    exists = config_source(path).exists()
    if exists:
        # Let configure repair a missing legacy token before exporting config.py.
        path = config_source(path)
        config = Config.load(path)
    else:
        config = Config(secrets_file=path.parent / "secrets.json", installation_language=language or "ru")
    saved = read_installation_language(config.database)
    chosen = saved if saved is not None else config.installation_language
    if language is not None and chosen != normalize_language(language):
        raise ValueError(tr("installation.language_conflict", language=chosen))
    config.installation_language = chosen
    set_language(chosen)
    if path.suffix != ".py":
        path = path.with_name("config.py")
    if non_interactive:
        # Validate both values before persisting either one. Hub key stays optional.
        if admin_ids is None or bot_token is None:
            raise ValueError(tr("cli.non_interactive_required"))
        ids, token = parse_admin_ids(admin_ids), checked_token(bot_token.strip())
        config.admin_ids, config.bot_token = ids, token
        config.save(path)
        print(tr('cli.configure.7'))
        return
    if admin_ids is not None or bot_token is not None:
        raise ValueError(tr("cli.non_interactive_required"))
    existing = ",".join(map(str, config.admin_ids))
    while True:
        entered = input(tr('cli.configure.1', existing=existing)).strip()
        try:
            config.admin_ids = parse_admin_ids(entered or existing)
            break
        except ValueError:
            print(tr('cli.configure.2'))
    secrets = SecretStore(config.secrets_file)
    while True:
        token = hidden_input(tr('cli.configure.3')).strip()
        try:
            token = token or config.telegram_token()
            config.bot_token = checked_token(token)
            break
        except ValueError:
            print(tr('cli.configure.4'))
    while True:
        key = hidden_input(tr('cli.configure.5')).strip()
        try:
            if key:
                secrets.put(config.hub_key_ref, validate_hub_key(key))
            break
        except ValueError:
            print(tr('cli.configure.6'))
    config.save(path)
    print(tr('cli.configure.7'))


def hidden_input(prompt: str) -> str:
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass(prompt)
        except getpass.GetPassWarning:
            raise ValueError(tr('cli.hidden_input.1')) from None


async def execute(args) -> None:
    if args.command == "migrate":
        store = await Store(args.database).open()
        set_language(store.installation_language)
        await store.close()
        print(tr('cli.execute.1'))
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
    store = Store(config.database, initial_language=config.installation_language)
    try:
        await store.open()
        set_language(store.installation_language)
        await store.initialize_update_settings(config.update_check_time, config.update_notifications)
        if args.command != "update-install" and await store.get("update_pending"):
            raise ValueError(tr('cli.execute.2'))
        async with aiohttp.ClientSession() as session:
            connections = Connections(store, secrets, session, config.probe_timeout)
            target = await store.get("selected_installation")
            if args.command in {"connection", "login", "inspect"} or (args.command == "secret" and args.name == "web"):
                if not target:
                    raise ValueError(tr('cli.execute.3'))
            if args.command == "status":
                from bedolaga_agent.release import release_info
                result = {"agent": await release_info(config), "installation_language": store.installation_language,
                          "installation_id": await store.get("installation_id"),
                          "selected": target, "active_requests": len(await store.active()),
                          "uncertain_submissions": len(await store.prefix("uncertain:")),
                          "hub_contract": "bedolaga_v1", "application_id": await store.application_id(), "update_pending": await store.get("update_pending")}
            elif args.command == "adapter-secret":
                reference = secrets.adapter_secret(getpass.getpass(tr('cli.execute.4')))
                result = tr('cli.execute.5') + reference
            elif args.command == "secret":
                value = getpass.getpass(tr('cli.execute.6')).strip()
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
                        raise ValueError(tr('cli.execute.7'))
                    reference = "web_" + target["id"]
                    secrets.put(reference, value)
                    await connections.configure(target["id"], current["base"], reference)
                result = tr('cli.execute.8')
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
                        raise ValueError(tr('cli.execute.9'))
                    found = next((c for c in await store.get("cli_candidates", []) if c["id"] == args.id), None)
                    if not found:
                        raise ValueError(tr('cli.execute.10'))
                    bot_id = int(config.telegram_token().split(":", 1)[0])
                    ids = [found.get("configured", {}).get("managed_bot_id")] + [c.get("configured", {}).get("managed_bot_id") for c in found.get("components", [])]
                    if bot_id in ids:
                        raise ValueError(tr('cli.execute.11'))
                    await store.set("selected_installation", found)
                result = tr('cli.execute.12')
            elif args.command == "connection":
                await connections.configure(target["id"], args.url)
                result = tr('cli.execute.13')
            elif args.command == "login":
                await connections.login(target["id"], input("Email Cabinet: ").strip(), getpass.getpass(tr('cli.execute.14')))
                result = tr('cli.execute.15')
            elif args.command == "inspect":
                result = await connections.inspect(target["id"])
            elif args.command == "sql-connection":
                values = {"host": input(tr('cli.execute.16')).strip(), "port": input(tr('cli.execute.17')).strip(),
                          "user": input(tr('cli.execute.18')).strip(), "database": input(tr('cli.execute.19')).strip()}
                if not values["port"].isdigit() or not 0 < int(values["port"]) < 65536:
                    raise ValueError(tr('cli.execute.20'))
                reference = "sql_" + args.db_type
                secrets.put(reference, getpass.getpass(tr('cli.execute.21')))
                values["password_ref"] = reference
                await store.set("sql:" + args.db_type, values)
                result = tr('cli.execute.22')
            elif args.command == "setting":
                if args.name == "update_backups":
                    from bedolaga_agent.update_retention import backup_count
                    await store.set("update_backup_count", backup_count(args.value))
                elif args.name == "update_time":
                    await store.set("update_check_time", check_time(args.value))
                elif args.name == "notifications":
                    if args.value not in {"on", "off"}:
                        raise ValueError(tr('cli.execute.23'))
                    await store.set("update_notifications", args.value == "on")
                else:
                    await store.set("discovery_paths", [str(Path(p).expanduser().resolve()) for p in args.value.splitlines() if p.strip()])
                result = tr('cli.execute.24')
            elif args.command == "update-check":
                result = await Updates(config, args.config, store).check()
            elif args.command == "update-install":
                result = str(await Updates(config, args.config, store).prepare(args.sha, beta_confirmed=args.beta))
            else:
                raise ValueError(tr('cli.execute.25'))
            print(json.dumps(result, ensure_ascii=False, indent=2))
    finally:
        await store.close()
        if guard:
            guard.__exit__()


def main() -> None:
    os.umask(0o077)
    console_logging()
    try:
        # Resolve saved language before building help, without initializing storage.
        preliminary = LocalParser(add_help=False)
        preliminary.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
        preliminary.add_argument("--language")
        early, _ = preliminary.parse_known_args()
        if early.language is not None:
            set_language(early.language)
        if config_source(early.config).exists():
            try:
                Config.load(early.config)
            except (ValueError, OSError):
                pass  # Help stays available; the actual command reports the failure.
        args = parser().parse_args()
        if args.command == "configure":
            token = sys.stdin.readline().rstrip("\r\n") if args.token_stdin else None
            configure(args.config, language=args.language, non_interactive=args.non_interactive,
                      admin_ids=args.admin_ids, bot_token=token)
        else:
            asyncio.run(execute(args))
    except (ValueError, OSError, ConnectionFailure) as exc:
        # Validation can contain user data; external exception bodies are never printed.
        print(exc.user_message() if isinstance(exc, ConnectionFailure) else str(exc) if isinstance(exc, ValueError) else tr('cli.main.1') + type(exc).__name__)
        raise SystemExit(1) from None
    except (EOFError, KeyboardInterrupt):
        print(tr('cli.main.2'))
        raise SystemExit(130) from None
    except Exception as exc:
        event(logging.getLogger(__name__), "cli_failed", level=logging.ERROR, exc=exc)
        print(tr('cli.main.3'))
        raise SystemExit(1) from None
