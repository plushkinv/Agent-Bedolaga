"""Observed installed code identity, separate from upstream Bedolaga versions."""
from pathlib import Path
from bedolaga_agent.configuration import Config
from bedolaga_agent.processes import run


async def release_info(config: Config) -> dict:
    directory = config.code_dir / "current"
    if not directory.is_dir():
        directory = Path(__file__).resolve().parent.parent
    try:
        result = await run(["git", "-C", str(directory), "log", "-1", "--format=%H%n%s"], timeout=3)
        if result.code == 0:
            commit, _, subject = result.output.strip().partition("\n")
            return {"release": subject[:200], "commit": commit, "source": "installed_git_head"}
    except OSError:
        pass
    return {"release": "0.1.0", "commit": "unknown", "source": "package_version"}
