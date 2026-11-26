"""Offline RU/EN copy for one installation; Hub content is never translated."""
from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType

LANGUAGES = MappingProxyType({"ru": "Русский", "en": "English"})
DEFAULT_LANGUAGE = "ru"
CATALOG_ROOT = Path(__file__).with_name("locales")
_language = ContextVar("installation_language", default=DEFAULT_LANGUAGE)


def normalize_language(value: str) -> str:
    if not isinstance(value, str) or value not in LANGUAGES:
        # Do not echo an untrusted bootstrap value.
        raise ValueError("INSTALLATION_LANGUAGE: ru / en")
    return value


def language() -> str:
    return _language.get()


def set_language(value: str) -> None:
    """Bind before creating the installation's tasks (also inherited by to_thread)."""
    _language.set(normalize_language(value))


@contextmanager
def using_language(value: str):
    token = _language.set(normalize_language(value))
    try:
        yield
    finally:
        _language.reset(token)


@lru_cache(maxsize=4)
def catalog(code: str, namespace: str = "ui"):
    normalize_language(code)
    if namespace not in {"ui", "installer"}:
        raise ValueError("Unknown translation catalog")
    values = json.loads((CATALOG_ROOT / code / (namespace + ".json")).read_text("utf-8"))
    if not isinstance(values, dict) or any(not isinstance(v, str) for v in values.values()):
        raise ValueError("Invalid translation catalog")
    return MappingProxyType(values)


def text(key: str, *, locale: str | None = None, **values) -> str:
    """Render owned copy only; callers retain HTML escaping/markup ownership."""
    template = catalog(locale or language())[key]
    return template.format_map(values) if values else template


def matches(value: str, key: str) -> bool:
    """Recognize active copy and the already released Russian text commands."""
    return value in {text(key), text(key, locale="ru")}


def status_text(response: dict) -> str:
    """Hub prose passes through verbatim; only locally displayed codes get labels."""
    if response.get("response_text"):
        return response["response_text"]
    status = str(response.get("status", "unknown"))
    key = "status." + status
    return text(key) if key in catalog(language()) else status
