"""Bounded read-only discovery. A checkout is never a running-version claim."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

from bedolaga_agent.configuration import Config
from bedolaga_agent.processes import run


def parse_env(path: Path) -> dict[str, str]:
    """Parse simple dotenv assignments as data, without shell evaluation."""
    if not path.is_file() or path.stat().st_size > 1024 * 1024:
        return {}
    values = {}
    for line in path.read_text("utf-8").splitlines():
        match = re.fullmatch(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*", line)
        if not match:
            continue
        key, value = match.groups()
        if value.startswith(("'", '"')):
            if len(value) < 2 or value[-1] != value[0]:
                continue
            value = value[1:-1]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0]
        if "$" in value or "`" in value:
            continue
        values[key] = value
    return values


def installation_id(root: str, project: str = "") -> str:
    return hashlib.sha256(json.dumps([root, project]).encode()).hexdigest()[:20]


def safe_environment(values: dict[str, str]) -> dict:
    """Positive allowlist only; no URL credentials, token values or DB names."""
    result = {}
    for key in ("WEB_API_ENABLED", "CABINET_ENABLED", "IS_DOCS_ENABLED"):
        if key in values and values[key].lower() in {"true", "false", "1", "0"}:
            result[key.lower()] = values[key].lower() in {"true", "1"}
    for key in ("WEB_API_PORT",):
        if values.get(key, "").isdigit() and 0 < int(values[key]) <= 65535:
            result[key.lower()] = int(values[key])
    for key in ("WEB_API_DEFAULT_TOKEN", "DATABASE_URL", "REMNAWAVE_API_KEY", "REMNAWAVE_API_TOKEN"):
        result[key.lower() + "_configured"] = bool(values.get(key))
    # Numeric Telegram identity is public and can catch accidental token reuse.
    prefix = values.get("BOT_TOKEN", "").split(":", 1)[0]
    result["managed_bot_id"] = int(prefix) if prefix.isdecimal() else None
    return result


class Discovery:
    def __init__(self, config: Config):
        self.config = config

    async def candidates(self) -> list[dict]:
        candidates: dict[str, dict] = {}
        for path in self.config.discovery_paths:
            facts = await self.path_facts(path)
            if facts["recognized"]:
                candidates[facts["id"]] = facts
        if shutil.which("docker"):
            result = await run(["docker", "ps", "-a", "--format", "{{.ID}}"], timeout=self.config.probe_timeout)
            if result.code == 0 and not result.truncated:
                ids = result.output.splitlines()[:100]
                for start in range(0, len(ids), 20):
                    items = await self._docker_inspect(ids[start:start + 20])
                    for item in items:
                        labels = item.get("Config", {}).get("Labels") or {}
                        root = labels.get("com.docker.compose.project.working_dir", "")
                        image = item.get("Config", {}).get("Image", "")
                        name = item.get("Name", "").lstrip("/")
                        evidence = (image + " " + name).lower()
                        if not any(word in evidence for word in ("bedolaga", "remnawave_bot")) and root not in {str(p) for p in self.config.discovery_paths}:
                            continue
                        # Database/cache containers alone are not a bot installation.
                        if any(word in image.lower() for word in ("postgres", "redis", "mysql")):
                            continue
                        project = labels.get("com.docker.compose.project", "")
                        identity = installation_id(root, project)
                        candidate = candidates.setdefault(identity, {"id": identity, "root": root or None,
                            "compose_project": project or None, "recognized": True, "components": [], "source_commit": None})
                        candidate.setdefault("components", []).append(self._docker_facts(item))
        if shutil.which("systemctl"):
            result = await run(["systemctl", "list-unit-files", "--type=service", "--no-legend", "--no-pager"], timeout=self.config.probe_timeout)
            if result.code == 0:
                for line in result.output.splitlines():
                    name = line.split()[0] if line.split() else ""
                    if ("bedolaga" in name.lower() or "remnawave_bot" in name.lower()) and "bedolaga-agent" not in name:
                        facts = await self.service_facts(name)
                        root = facts.get("root") or ""
                        identity = installation_id(root, name)
                        candidates[identity] = {"id": identity, "root": root or None, "recognized": True,
                            "components": [facts], "source_commit": None, "compose_project": None}
        # Prefer the running-instance evidence over a duplicate configured checkout.
        roots = {c.get("root") for c in candidates.values() if c.get("components")}
        return [c for c in candidates.values() if c.get("components") or c.get("root") not in roots]

    async def path_facts(self, root: Path) -> dict:
        root = root.resolve()
        recognized = ((root / "app/webapi").is_dir() and (root / "app/cabinet").is_dir())
        result = {"id": installation_id(str(root)), "root": str(root), "recognized": recognized,
                  "source": "configured_filesystem_and_git",
                  "components": [], "compose_project": None, "source_commit": None,
                  "state": "present" if root.is_dir() else "not_installed"}
        if recognized:
            try:
                result["configured"] = safe_environment(parse_env(root / ".env"))
            except (OSError, UnicodeError):
                result["configuration_error"] = "unreadable"
            if shutil.which("git"):
                revision = await run(["git", "-C", str(root), "rev-parse", "HEAD"], timeout=self.config.probe_timeout)
                if revision.code == 0 and re.fullmatch(r"[0-9a-f]{40}\s*", revision.output):
                    result["source_commit"] = revision.output.strip()
        return result

    async def _docker_inspect(self, identifiers: list[str]) -> list[dict]:
        if not identifiers:
            return []
        result = await run(["docker", "inspect", *identifiers], timeout=self.config.probe_timeout, limit=1024 * 1024)
        if result.code or result.truncated:
            return []
        try:
            data = json.loads(result.output)
            return data if isinstance(data, list) else []
        except ValueError:
            return []

    @staticmethod
    def _docker_facts(item: dict) -> dict:
        config = item.get("Config", {})
        image = config.get("Image", "")
        values = dict(entry.split("=", 1) for entry in config.get("Env", []) if "=" in entry)
        labels = config.get("Labels") or {}
        return {"kind": "cabinet_frontend" if "cabinet" in image.lower() else "bot",
                "source": "docker_inspect",
                "execution": "docker", "container": item.get("Name", "").lstrip("/"),
                "service": labels.get("com.docker.compose.service"), "state": item.get("State", {}).get("Status", "unknown"),
                "image_id": item.get("Image"), "image": image, "running_commit": None,
                "configured": safe_environment(values)}

    async def service_facts(self, service: str) -> dict:
        result = await run(["systemctl", "show", service, "--property=ActiveState,SubState,WorkingDirectory", "--no-pager"], timeout=self.config.probe_timeout)
        fields = dict(line.split("=", 1) for line in result.output.splitlines() if "=" in line) if result.code == 0 else {}
        return {"kind": "bot", "execution": "systemd", "service": service,
                "source": "systemctl_show",
                "root": fields.get("WorkingDirectory"), "state": fields.get("ActiveState", "unknown"), "running_commit": None}

    async def observe(self, binding: dict | None) -> dict:
        if not binding:
            return {"state": "unknown", "reason": "installation_not_selected"}
        result = {"id": binding["id"], "root": binding.get("root"), "components": [], "source_commit": None}
        if binding.get("root"):
            facts = await self.path_facts(Path(binding["root"]))
            result.update({k: v for k, v in facts.items() if k in {"state", "source", "source_commit", "configured", "configuration_error"}})
        for component in binding.get("components", []):
            if component.get("execution") == "docker" and shutil.which("docker"):
                items = await self._docker_inspect([component["container"]])
                current = self._docker_facts(items[0]) if items else {"kind": component["kind"], "state": "unknown", "reason": "container_unreachable"}
            elif component.get("execution") == "systemd" and shutil.which("systemctl"):
                current = await self.service_facts(component["service"])
            else:
                current = {"kind": component.get("kind", "bot"), "state": "unknown", "reason": "execution_unavailable"}
            result["components"].append(current)
        result["observed_at"] = datetime.now(timezone.utc).isoformat()
        return result
