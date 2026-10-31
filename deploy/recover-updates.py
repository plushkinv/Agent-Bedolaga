"""Boot-time recovery launcher. Job workers are independent of release code."""
import json
import re
import subprocess
from pathlib import Path

def recover(state: Path) -> None:
    health = state / "update-health.json"
    gate = json.loads(health.read_text("utf-8")) if health.exists() else {}
    for path in (state / "updates").glob("*/job.json"):
        if not re.fullmatch(r"[0-9a-f]{32}", path.parent.name):
            continue
        job = json.loads(path.read_text("utf-8"))
        # A terminal receipt is durable BEFORE gate removal. Resume cleanup after
        # power loss in that interval, even though promotion itself is complete.
        gated = gate.get("job") == str(path)
        if gated or job.get("phase") not in {"complete", "rolled_back", "not_started"}:
            # Nonblocking start avoids a dependency cycle when the worker starts the bot.
            subprocess.run(["systemctl", "start", "--no-block", f"bedolaga-agent-updater@{path.parent.name}.service"], check=True)


if __name__ == "__main__":
    recover(Path("/var/lib/bedolaga-agent"))
