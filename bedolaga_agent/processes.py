"""Bounded asynchronous child processes; no blocking event-loop communicate."""
from __future__ import annotations

import asyncio
import os
import signal
from dataclasses import dataclass
from pathlib import Path


@dataclass
class ProcessResult:
    code: int
    output: str
    truncated: bool
    timed_out: bool = False


async def run(argv: list[str], *, cwd: Path | None = None, timeout: float = 60,
              limit: int = 32768, stdin: bytes | None = None, env: dict | None = None,
              started=None) -> ProcessResult:
    """Drain both streams while retaining bounded output, kill a process group on timeout."""
    process = await asyncio.create_subprocess_exec(*argv, cwd=cwd, env=env,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        start_new_session=os.name == "posix")
    if started:
        started(process.pid)
    chunks = bytearray()
    truncated = False

    async def drain() -> None:
        nonlocal truncated
        while chunk := await process.stdout.read(65536):
            available = max(0, limit - len(chunks))
            chunks.extend(chunk[:available])
            truncated |= len(chunk) > available

    async def feed() -> None:
        if stdin is not None:
            try:
                process.stdin.write(stdin)
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                process.stdin.close()

    async def finish() -> None:
        await asyncio.gather(drain(), feed(), process.wait())

    work = asyncio.create_task(finish())
    timed_out = False
    try:
        await asyncio.wait_for(asyncio.shield(work), timeout)
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        timed_out = isinstance(exc, asyncio.TimeoutError)
        try:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        except ProcessLookupError:
            pass
        await work
        if not timed_out:
            raise
    output = chunks.decode("utf-8", errors="replace")
    if truncated:
        output += "\n[output truncated]"
    return ProcessResult(process.returncode, output, truncated, timed_out)
