"""Small observed request context; no prompt instructions or credential values."""
from __future__ import annotations

import asyncio
import json
import os
import platform
import shutil
from pathlib import Path
from datetime import datetime, timezone

from bedolaga_agent.configuration import Config
from bedolaga_agent.connections import Connections
from bedolaga_agent.discovery import Discovery
from bedolaga_agent.storage import Store
from bedolaga_agent.release import release_info


class Runtime:
    def __init__(self, config: Config, store: Store, discovery: Discovery, connections: Connections):
        self.config, self.store, self.discovery, self.connections = config, store, discovery, connections

    async def collect(self, mode: str, target: dict | None, *, html: bool = False) -> dict:
        context = {"agent_version": "0.1.0", "invocation": {"mode": mode},
            "environment": {"os": platform.system().lower(), "execution": "host",
                "uid": os.geteuid() if hasattr(os, "geteuid") else None,
                "docker_available": bool(shutil.which("docker")), "systemd_available": bool(shutil.which("systemctl"))},
            "observed_at": datetime.now(timezone.utc).isoformat()}
        context["agent"] = await release_info(self.config)
        context["installation_language"] = self.store.installation_language
        context["agent"].update(working_directory=str(Path.cwd()), code_directory=str(Path(__file__).resolve().parent.parent),
                                path_source="local_agent_process")
        chosen_root = Path(target["root"]) if target and target.get("root") else None
        context["environment"]["working_directory"] = str(chosen_root if chosen_root and chosen_root.is_dir() else self.config.code_dir)
        context["environment"]["working_directory_source"] = "selected_root" if chosen_root and chosen_root.is_dir() else "agent_fallback"
        if html:
            context["task_format"] = "telegram_html"
        try:
            async with asyncio.timeout(self.config.probe_timeout * 3 + 1):
                observation = await self.discovery.observe(target)
                if target:
                    observation["api"] = await self.connections.inspect(target["id"])
                context["bedolaga"] = observation
        except (OSError, ValueError, asyncio.TimeoutError):
            context["bedolaga"] = {"id": target["id"] if target else None, "state": "unknown", "error": "observation_failed"}
        if len(json.dumps(context, ensure_ascii=False, separators=(",", ":")).encode()) > 8192:
            context["bedolaga"] = {"id": target["id"] if target else None, "state": "unknown", "error": "context_size_limit"}
        return context
