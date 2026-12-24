"""End a child process without hanging on output that nobody reads."""

import asyncio
import os
import signal


async def reap(process: asyncio.subprocess.Process, group: bool = False) -> None:
    """Kill the process and wait for it.

    asyncio's wait() returns only after the pipes are closed. A pipe that is full and unread
    never closes, so the rest of the output has to be read and thrown away.
    """
    try:
        if group:
            os.killpg(process.pid, signal.SIGKILL)
        elif process.returncode is None:
            process.kill()
    except (ProcessLookupError, PermissionError):
        pass

    async def drain(stream: asyncio.StreamReader | None) -> None:
        while stream is not None and await stream.read(65536):
            pass

    await asyncio.gather(drain(process.stdout), drain(process.stderr))
    await process.wait()
