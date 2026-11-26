"""Local configuration and atomic private-file persistence outside release data."""
from __future__ import annotations

from bedolaga_agent.localization import text as tr, normalize_language, set_language

import json
import os
import tempfile
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

DEFAULT_CONFIG = Path("/etc/bedolaga-agent/config.py")
HUB_ORIGINS = ("https://admin.yadreno.ru", "https://admin-en.yadreno.ru")
PUBLIC_REPOSITORY = "https://github.com/plushkinv/Agent-Bedolaga.git"
DEFAULT_TELEGRAM_API = "https://api.telegram.org"
DATABASE_SETTINGS = {"update_check_time", "update_notifications"}


def check_time(value: str) -> str:
    import datetime
    try:
        return datetime.datetime.strptime(value, "%H:%M").strftime("%H:%M")
    except (TypeError, ValueError):
        raise ValueError(tr('configuration.check_time.1')) from None


def config_source(path: Path) -> Path:
    # Old installed service units still pass agent.json explicitly.
    if path.name == "agent.json" and path.with_name("config.py").exists():
        return path.with_name("config.py")
    if path.name == "config.py" and not path.exists() and path.with_name("agent.json").exists():
        return path.with_name("agent.json")
    return path


def private_dir(path: Path) -> None:
    """Create private directories without changing existing parents."""
    if not path.exists():
        private_dir(path.parent)
        path.mkdir(mode=0o700, exist_ok=True)


def atomic_write(path: Path, content: bytes, mode: int = 0o600) -> None:
    """Durably replace one file; callers own domain validation."""
    private_dir(path.parent)
    fd, temporary = tempfile.mkstemp(prefix=".agent-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(temporary).unlink(missing_ok=True)


class Config(BaseModel):
    """Saved installation values override defaults; no automatic rewrite."""
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    admin_ids: list[int] = Field(default_factory=list)
    installation_language: str = "ru"
    bot_token: SecretStr | None = Field(default=None, repr=False)
    telegram_api_url: str | list[str] = DEFAULT_TELEGRAM_API
    github_repo_url: str = PUBLIC_REPOSITORY
    code_dir: Path = Path("/opt/bedolaga-agent")
    state_dir: Path = Path("/var/lib/bedolaga-agent")
    secrets_file: Path = Path("/etc/bedolaga-agent/secrets.json")
    bot_token_ref: str = "telegram_bot"
    hub_key_ref: str = "hub_key"
    server_ip: str | None = None
    discovery_paths: list[Path] = Field(default_factory=list)
    probe_timeout: float = Field(default=3, gt=0, le=30)
    upload_retention_days: int = Field(default=7, ge=1)
    snapshot_retention_days: int = Field(default=7, ge=1)
    album_delay: float = Field(default=1, gt=0, le=5)
    max_album_files: int = Field(default=10, ge=1, le=10)
    output_bytes: int = Field(default=32768, ge=1024)
    # Legacy JSON import only; these are never exported to Python configuration.
    update_notifications: bool = True
    update_check_time: str = "12:00"

    @field_validator("installation_language")
    @classmethod
    def validate_language(cls, value: str) -> str:
        return normalize_language(value)

    @field_validator("admin_ids")
    @classmethod
    def validate_admins(cls, value: list[int]) -> list[int]:
        if any(x <= 0 for x in value) or len(value) != len(set(value)):
            raise ValueError(tr("configuration.admin_ids"))
        return value

    @field_validator("update_check_time")
    @classmethod
    def validate_time(cls, value: str) -> str:
        return check_time(value)

    @field_validator("telegram_api_url")
    @classmethod
    def validate_telegram_api(cls, value: str | list[str]) -> str | list[str]:
        from urllib.parse import urlsplit
        urls = [value] if isinstance(value, str) else value
        if not urls:
            raise ValueError(tr('configuration.validate_telegram_api.1'))
        normalized = []
        for item in urls:
            item = item.strip().rstrip("/")
            parsed = urlsplit(item)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
                raise ValueError(tr('configuration.validate_telegram_api.2'))
            normalized.append(item)
        return normalized[0] if isinstance(value, str) else normalized

    @field_validator("github_repo_url")
    @classmethod
    def validate_repository(cls, value: str) -> str:
        import re
        from urllib.parse import urlsplit
        value = value.strip()
        if re.fullmatch(r"git@[A-Za-z0-9.-]+:[A-Za-z0-9_./-]+", value):
            return value
        parsed = urlsplit(value)
        if (parsed.scheme not in {"https", "ssh"} or not parsed.hostname or not parsed.path.strip("/")
                or parsed.password or parsed.query or parsed.fragment
                or (parsed.scheme == "https" and parsed.username)):
            raise ValueError(tr('configuration.validate_repository.1'))
        return value

    def telegram_token(self) -> str:
        if self.bot_token is not None:
            return self.bot_token.get_secret_value()
        from bedolaga_agent.secrets import SecretStore
        return SecretStore(self.secrets_file).get(self.bot_token_ref)

    @property
    def database(self) -> Path:
        return self.state_dir / "agent.sqlite3"

    @property
    def temporary_dir(self) -> Path:
        return self.code_dir / "tmp"

    @classmethod
    def load(cls, path: Path = DEFAULT_CONFIG) -> Config:
        path = config_source(path)
        if path.suffix == ".py":
            from bedolaga_agent.config_python import read
            namespace = read(path)
            values = {name: namespace[name.upper()] for name in cls.model_fields
                      if name not in DATABASE_SETTINGS and name.upper() in namespace}
            # Import only absent DB defaults later; never override existing DB settings.
            legacy = path.with_name("agent.json")
            if legacy.exists():
                old = json.loads(legacy.read_bytes())
                values.update({name: old[name] for name in DATABASE_SETTINGS if name in old})
        else:
            values = json.loads(path.read_bytes())
        from bedolaga_agent.storage import read_installation_language
        state = Path(values.get("state_dir", cls.model_fields["state_dir"].default))
        saved = read_installation_language(state / "agent.sqlite3")
        values["installation_language"] = saved if saved is not None else values.get("installation_language", "ru")
        set_language(values["installation_language"])
        if path.suffix == ".py" and "BOT_TOKEN" not in namespace:
            raise ValueError(tr('configuration.load.1'))
        return cls.model_validate(values)

    def save(self, path: Path = DEFAULT_CONFIG) -> None:
        if path.suffix != ".py":
            atomic_write(path, (self.model_dump_json(indent=2, exclude={"bot_token"}) + "\n").encode())
            return
        from bedolaga_agent.config_python import patch, read
        from bedolaga_agent.locking import FileLock
        with FileLock(path.with_suffix(".lock")):
            source = path.read_text("utf-8") if path.exists() else (Path(__file__).resolve().parent.parent / "config.py.example").read_text("utf-8")
            existing = read(path) if path.exists() else {}
            values = self.model_dump(mode="json", exclude=DATABASE_SETTINGS | {"bot_token"})
            defaults = Config().model_dump(mode="json")
            values = {name.upper(): value for name, value in values.items()
                      if name.upper() in existing or value != defaults[name] or name in {"admin_ids", "installation_language", "telegram_api_url", "github_repo_url", "upload_retention_days", "probe_timeout", "output_bytes"}}
            values["BOT_TOKEN"] = self.telegram_token()
            changes = {key: value for key, value in values.items() if key not in existing or existing[key] != value}
            atomic_write(path, patch(source, changes).encode("utf-8"))


def load_configuration(path: Path = DEFAULT_CONFIG) -> tuple[Config, Path]:
    """Migrate old bootstrap files without deleting rollback/old-worker inputs."""
    source = config_source(path)
    config = Config.load(source)
    if source.name == "agent.json":
        # A failed first upgrade must not leave an authoritative Python file
        # that shadows later credential/settings edits made by restored old code.
        if (config.state_dir / "update-health.json").exists():
            return config, source
        destination = source.with_name("config.py")
        from bedolaga_agent.locking import FileLock
        with FileLock(destination.with_name("config-import.lock")):
            if not destination.exists():
                config.save(destination)
        return Config.load(destination), destination
    return config, source
