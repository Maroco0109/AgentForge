"""Run one tool call in a fresh container that has no network."""

import asyncio
import hashlib
import json
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path

from backend.shared.config import settings

from .bundle import home
from .process import reap

MAX_OUTPUT = 1_000_000
# Starting a container can be slow on a busy machine. That must not look like a slow tool.
STARTUP_GRACE = 10
LABEL = "agentforge.harness"
INSTANCE = "agentforge.instance"


def instance() -> str:
    """Containers of another AgentForge on this machine are not ours to remove."""
    return hashlib.sha256(str(home()).encode()).hexdigest()[:16]


class SandboxError(Exception):
    """The container could not produce a usable result.

    `safe` is what may be shown and stored when the input is the user's real data.
    """

    def __init__(self, message: str, safe: str | None = None):
        super().__init__(message)
        self.safe = safe or message


class SandboxTimeout(SandboxError):
    """The container did not end in time."""


@dataclass(frozen=True)
class Mount:
    source: Path
    target: str
    writable: bool = False

    def arg(self) -> str:
        source = str(self.source.resolve(strict=True))
        if "," in source or '"' in source:
            raise SandboxError("folder names with commas or quotes are not supported")
        return f"type=bind,source={source},target={self.target}" + (
            "" if self.writable else ",readonly"
        )


def docker_args(name: str, run_id: str, mounts: list[Mount], command: list[str]) -> list[str]:
    """Build the docker command. Every tool container goes through here."""
    args = ["docker", "run", "--rm", "-i", "--pull", "never", "--name", name]
    args += ["--label", f"{LABEL}={run_id}", "--label", f"{INSTANCE}={instance()}"]
    args += ["--network", "none", "--read-only"]
    args += ["--cap-drop", "ALL", "--security-opt", "no-new-privileges"]
    args += ["--memory", "256m", "--memory-swap", "256m", "--cpus", "1", "--pids-limit", "64"]
    args += ["--user", f"{os.getuid()}:{os.getgid()}", "--workdir", "/"]
    for mount in mounts:
        args += ["--mount", mount.arg()]
    return args + [settings.HARNESS_SANDBOX_IMAGE, "python", "-I", "-B", *command]


async def _read_limited(stream: asyncio.StreamReader, limit: int) -> bytes:
    data = bytearray()
    while chunk := await stream.read(65536):
        data += chunk
        if len(data) > limit:
            raise SandboxError("tool output is too large")
    return bytes(data)


async def run(
    run_id: str, mounts: list[Mount], command: list[str], payload: str, timeout: float
) -> str:
    """Run the command and return stdout. Always removes the container, also on cancel."""
    name = f"agentforge-{uuid.uuid4().hex[:16]}"
    process = await asyncio.create_subprocess_exec(
        *docker_args(name, run_id, mounts, command),
        start_new_session=True,  # Ctrl+C is for the app, which then ends the tool itself
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    async def feed() -> None:
        try:
            process.stdin.write(payload.encode())
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            process.stdin.close()

    jobs = [
        asyncio.create_task(feed()),
        asyncio.create_task(_read_limited(process.stdout, MAX_OUTPUT)),
        asyncio.create_task(_read_limited(process.stderr, MAX_OUTPUT)),
    ]
    finished = False
    try:
        async with asyncio.timeout(timeout + STARTUP_GRACE):
            _, out, err = await asyncio.gather(*jobs)
            code = await process.wait()
        finished = True
    except TimeoutError as exc:
        raise SandboxTimeout(f"tool did not finish within {timeout:.0f} seconds") from exc
    finally:
        if not finished:
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            await asyncio.shield(_remove(name, process))
    if code != 0:
        detail = err.decode("utf-8", "replace").strip()[-1500:]
        safe = f"tool failed (exit {code}): {hide_values(detail)}"
        raise SandboxError(f"tool failed (exit {code}): {detail}", safe)
    return out.decode("utf-8", "replace")


ERROR = re.compile(r"\b[A-Z]\w*(?:Error|Exception)\b")
PLACE = re.compile(r"[^\s:,;/]+\.(?:csv|tsv|txt)\b(?:\s+\d{1,7}행)?")


def hide_values(detail: str) -> str:
    """Say where a tool failed. The rest of its message may quote the input, so it is dropped."""
    line = detail.splitlines()[-1] if detail else ""
    line = re.sub(r"[\"'`].*[\"'`]", " ", line)
    # Only the first of each: a later "file name" may be a cell that looks like one.
    found = [match[0] for match in (ERROR.search(line), PLACE.search(line)) if match]
    return " ".join(found)[:200] or "no details"


# A stuck daemon never answers, and everything that waits for it would stop as well.
DOCKER_TIMEOUT = 30
NO_ANSWER = "Docker가 응답하지 않습니다. Docker를 다시 시작해 주세요."


async def _docker(*args: str) -> tuple[int, str]:
    process = await asyncio.create_subprocess_exec(
        "docker",
        *args,
        start_new_session=True,  # a second Ctrl+C must not end the cleanup half way
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        out, _ = await asyncio.wait_for(process.communicate(), DOCKER_TIMEOUT)
    except TimeoutError:
        raise SandboxError(NO_ANSWER, NO_ANSWER) from None
    finally:
        await asyncio.shield(reap(process))
    return process.returncode or 0, out.decode("utf-8", "replace").strip()


async def _remove(name: str, process: asyncio.subprocess.Process) -> None:
    # Stop the client first: a container it has not created yet can then never appear.
    await reap(process)
    # With --rm the daemon may already be removing it, so wait until it is really gone.
    for _ in range(50):
        await _docker("rm", "-f", name)
        _, left = await _docker("ps", "-aq", "--filter", f"name=^/?{name}$")
        if not left:
            return
        await asyncio.sleep(0.1)
    raise SandboxError("container could not be removed")


async def remove_leftovers(run_id: str | None = None) -> None:
    """Remove containers of one run, or of every run of this instance after a restart."""
    label = f"{INSTANCE}={instance()}" if run_id is None else f"{LABEL}={run_id}"
    _, ids = await _docker("ps", "-aq", "--filter", f"label={label}")
    if ids:
        await _docker("rm", "-f", *ids.split())


async def problem() -> str | None:
    """Say why tools cannot run right now, or None when they can."""
    try:
        code, _ = await _docker("version", "--format", "{{.Server.Version}}")
        if code:
            return "Docker가 실행 중이 아닙니다."
        code, _ = await _docker("image", "inspect", settings.HARNESS_SANDBOX_IMAGE)
    except FileNotFoundError:
        return "Docker가 설치되어 있지 않습니다."
    except SandboxError:
        return NO_ANSWER
    return f"이미지가 없습니다: docker pull {settings.HARNESS_SANDBOX_IMAGE}" if code else None


async def run_json(
    run_id: str, mounts: list[Mount], script: Path, payload: dict, timeout: float
) -> dict:
    """Run a Python file that reads JSON on stdin and prints one JSON object."""
    mounts = [*mounts, Mount(script, "/tool.py")]
    body = json.dumps(payload, ensure_ascii=False)
    out = await run(run_id, mounts, ["/tool.py"], body, timeout)
    try:
        # Python writes NaN and Infinity, which are not JSON and never a valid answer.
        value = json.loads(out, parse_constant=_no_constant)
    except ValueError as exc:
        message = "tool must print one JSON object"
        raise SandboxError(f"{message}, got: {out[:300]!r}", message) from exc
    if not isinstance(value, dict):
        raise SandboxError("tool must print one JSON object")
    return value


def _no_constant(name: str) -> None:
    raise ValueError(f"{name} is not allowed")
