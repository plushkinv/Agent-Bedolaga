"""Local secret references; never log the file or submitted values."""
from __future__ import annotations

import json
import re
import uuid
from pathlib import Path

from bedolaga_agent.configuration import atomic_write
from bedolaga_agent.locking import FileLock


def validate_hub_key(value: str) -> str:
    key = value.strip()
    if not re.fullmatch(r"[A-Za-z0-9\-._~+/]+=*", key, re.ASCII):
        raise ValueError("API-ключ должен быть одним Bearer-токеном без пробелов и пояснений.")
    return key


class SecretStore:
    """Private JSON store, accessed synchronously in short event-loop sections."""
    def __init__(self, path: Path):
        self.path = path

    def _read(self) -> dict[str, str]:
        if not self.path.exists():
            return {}
        data = json.loads(self.path.read_text("utf-8"))
        if not isinstance(data, dict) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in data.items()):
            raise ValueError("Invalid local secret store")
        return data

    def get(self, reference: str) -> str:
        try:
            return self._read()[reference]
        except KeyError:
            raise ValueError("Локальный секрет не настроен.") from None

    def has(self, reference: str) -> bool:
        return reference in self._read()

    def adapter_secret(self, value: str) -> str:
        """Create an immutable reference instead of replacing a pending operation's value."""
        reference = "bedolaga_" + uuid.uuid4().hex
        self.put(reference, value)
        return reference

    def put(self, reference: str, value: str) -> None:
        if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", reference) or not value:
            raise ValueError("Invalid secret reference or empty value")
        with FileLock(self.path.with_suffix(".lock")):
            data = self._read()
            data[reference] = value
            atomic_write(self.path, json.dumps(data, ensure_ascii=False).encode())

    def remove(self, reference: str) -> None:
        with FileLock(self.path.with_suffix(".lock")):
            data = self._read()
            data.pop(reference, None)
            atomic_write(self.path, json.dumps(data).encode())
