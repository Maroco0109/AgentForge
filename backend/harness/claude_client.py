"""Call Claude Code with the owner's subscription login and nothing else enabled."""

import asyncio
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from backend.shared.config import settings

from .process import reap

MCP_SERVER = "agentforge"
PASS_THROUGH = ("HOME", "PATH", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "TMPDIR")
STREAM_LIMIT = 16 * 1024 * 1024

LOGIN_TIMEOUT = 20

MESSAGES = {
    "login_required": "Claude 구독 로그인이 필요합니다. 터미널에서 claude로 로그인해 주세요.",
    "not_subscription": "API 과금을 막기 위해, 구독 로그인이 아니면 시작하지 않습니다.",
    "usage_limit": "Claude 구독 사용 한도에 도달했습니다.",
    "extra_usage": "추가 과금이 발생할 수 있어 중단했습니다.",
    "step_limit": "정해진 단계 수를 넘어 중단했습니다.",
    "timeout": "제한 시간을 넘어 중단했습니다.",
    "wrong_model": "설정한 모델과 다른 모델이 응답해 중단했습니다.",
    "refused": "모델의 안전 장치가 이 요청을 막아 중단했습니다. 요청을 바꿔 다시 보내 주세요.",
    "wrong_tools": "등록하지 않은 도구가 노출되어 중단했습니다.",
    "login_slow": "로그인 확인이 늦어지고 있습니다. 잠시 뒤 다시 시도해 주세요.",
    "model_error": "모델 호출이 실패했습니다.",
    "session_gone": "이전 대화를 이어받지 못했습니다. 다시 보내면 앞선 내용 없이 새로 시작합니다.",
}


class ClaudeError(Exception):
    """A model call that failed for a known reason."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(MESSAGES[code])
        self.code = code
        self.detail = detail[:500]
        self.reply: Reply | None = None


@dataclass
class Reply:
    text: str = ""
    structured: Any = None
    session_id: str = ""
    model: str = ""
    turns: int = 0
    usage: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class McpAccess:
    url: str
    token: str
    tools: tuple[str, ...]


def clean_env() -> dict[str, str]:
    """Allowlist, so no API key or cloud provider variable can replace the subscription."""
    env = {k: os.environ[k] for k in PASS_THROUGH if k in os.environ}
    return env | {
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        # Otherwise "@/some/path" in a prompt could pull in a file no tool was allowed to read.
        "CLAUDE_CODE_DISABLE_ATTACHMENTS": "1",
    }


def command(
    system: str,
    *,
    max_turns: int,
    schema: dict | None = None,
    mcp: McpAccess | None = None,
    resume: str | None = None,
    keep_session: bool = False,
) -> list[str]:
    args = [settings.HARNESS_CLAUDE_BIN, "-p", "--model", settings.HARNESS_MODEL]
    args += ["--tools", "", "--strict-mcp-config", "--setting-sources", ""]
    args += ["--disable-slash-commands"]
    args += ["--output-format", "stream-json", "--verbose", "--max-turns", str(max_turns)]
    args += ["--system-prompt", system]
    if schema is not None:
        args += ["--json-schema", json.dumps(schema, ensure_ascii=False)]
    if mcp is not None:
        # The token comes from the environment so that it never shows up in a process list.
        server = {
            "type": "http",
            "url": mcp.url,
            "headers": {"Authorization": "Bearer ${AGENTFORGE_RUN_TOKEN}"},
        }
        args += ["--mcp-config", json.dumps({"mcpServers": {MCP_SERVER: server}})]
        args += ["--allowedTools", ",".join(f"mcp__{MCP_SERVER}__{t}" for t in mcp.tools)]
    if resume:
        args += ["--resume", resume]
    if not keep_session:
        args += ["--no-session-persistence"]
    return args


async def login_problem() -> str | None:
    """Return an error code unless the owner's subscription login is ready."""
    process = None
    try:
        process = await asyncio.create_subprocess_exec(
            settings.HARNESS_CLAUDE_BIN,
            "auth",
            "status",
            "--json",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=clean_env(),
            start_new_session=True,  # cut off by Ctrl+C it would look like a missing login
        )
        out, _ = await asyncio.wait_for(process.communicate(), LOGIN_TIMEOUT)
        status = json.loads(out)
    except TimeoutError:
        return "login_slow"  # a busy machine, not a missing login
    except (OSError, ValueError):
        return "login_required"
    finally:
        if process is not None:
            await asyncio.shield(reap(process))
    if not status.get("loggedIn"):
        return "login_required"
    if status.get("authMethod") != "claude.ai" or status.get("apiProvider") != "firstParty":
        return "not_subscription"
    return None if status.get("subscriptionType") else "not_subscription"


async def ask(
    prompt: str,
    system: str,
    *,
    cwd: Path,
    timeout: float,
    max_turns: int = 6,
    schema: dict | None = None,
    mcp: McpAccess | None = None,
    resume: str | None = None,
    keep_session: bool = False,
    on_text: Callable[[str], Any] | None = None,
) -> Reply:
    """Run one Claude Code call. The whole process group ends on error, timeout or cancel."""
    if problem := await login_problem():
        raise ClaudeError(problem)
    env = clean_env()
    if mcp is not None:
        env["AGENTFORGE_RUN_TOKEN"] = mcp.token
    args = command(
        system,
        max_turns=max_turns,
        schema=schema,
        mcp=mcp,
        resume=resume,
        keep_session=keep_session,
    )
    cwd.mkdir(parents=True, exist_ok=True)
    process = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=env,
        cwd=cwd,
        limit=STREAM_LIMIT,
        start_new_session=True,
    )
    reader = StreamReader(mcp, schema is not None, on_text)
    try:
        async with asyncio.timeout(timeout):
            try:
                process.stdin.write(prompt.encode())
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            process.stdin.close()
            async for line in process.stdout:
                await reader.feed(line)
            await process.wait()
    except ValueError as exc:
        # asyncio raises this for a single event larger than STREAM_LIMIT.
        raise ClaudeError("model_error", "event too large") from exc
    except TimeoutError as exc:
        error = ClaudeError("timeout")
        error.reply = reader.reply
        raise error from exc
    except ClaudeError as exc:
        exc.reply = reader.reply
        raise
    finally:
        await asyncio.shield(reap(process, group=True))
    try:
        return reader.finish()
    except ClaudeError as exc:
        exc.reply = reader.reply
        raise


class StreamReader:
    """Read stream-json events and stop as soon as one breaks an assumption."""

    def __init__(self, mcp: McpAccess | None, structured: bool, on_text=None):
        self.expected = {f"mcp__{MCP_SERVER}__{t}" for t in mcp.tools} if mcp else set()
        self.structured = structured
        self.on_text = on_text
        self.started = False
        self.result: dict | None = None
        self.reply = Reply()

    async def feed(self, line: bytes) -> None:
        try:
            event = json.loads(line)
        except ValueError:
            return
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            self._init(event)
        elif kind == "system" and event.get("subtype") == "model_refusal_fallback":
            # Claude Code would go on with another model, which nobody approved.
            raise ClaudeError("refused")
        elif kind == "rate_limit_event":
            info = event.get("rate_limit_info") or {}
            if info.get("isUsingOverage"):
                raise ClaudeError("extra_usage")
        elif kind == "assistant":
            await self._assistant(event.get("message") or {})
        elif kind == "result":
            self.result = event

    def _init(self, event: dict) -> None:
        if event.get("apiKeySource") != "none":
            raise ClaudeError("not_subscription")
        self._check_model(event.get("model", ""))
        tools = set(event.get("tools") or [])
        allowed = self.expected | ({"StructuredOutput"} if self.structured else set())
        if tools != allowed:
            raise ClaudeError("wrong_tools", f"{sorted(tools ^ allowed)}")
        self.started = True

    def _check_model(self, model: str) -> None:
        if model != settings.HARNESS_MODEL:
            raise ClaudeError("wrong_model", model)

    async def _assistant(self, message: dict) -> None:
        # Claude Code reports its own errors as messages from the model "<synthetic>".
        if message.get("model") != "<synthetic>":
            self._check_model(message.get("model", ""))
            self.reply.model = message["model"]
            for part in message.get("content") or []:
                if part.get("type") == "text" and part["text"].strip() and self.on_text:
                    await self.on_text(part["text"])

    def finish(self) -> Reply:
        result = self.result
        if result and result.get("startup_failure_reason") == "resume_target_not_found":
            raise ClaudeError("session_gone")
        if result is None or not self.started:
            raise ClaudeError("model_error", "no result")
        usage = result.get("usage") or {}
        self.reply.usage = {k: v for k, v in usage.items() if k.endswith("tokens") and v}
        self.reply.turns = result.get("num_turns", 0)
        self.reply.session_id = result.get("session_id", "")
        self.reply.text = result.get("result") or ""
        if result.get("subtype") == "error_max_turns":
            raise ClaudeError("step_limit")
        if result.get("is_error") or result.get("subtype") != "success":
            raise ClaudeError(_error_code(result), self.reply.text)
        self.reply.structured = result.get("structured_output")
        if self.structured and self.reply.structured is None:
            raise ClaudeError("model_error", "no structured output")
        return self.reply


def _error_code(result: dict) -> str:
    status, text = result.get("api_error_status"), (result.get("result") or "").lower()
    if status == 401 or "/login" in text or "authenticat" in text:
        return "login_required"
    if status == 429 or "usage limit" in text or re.search(r"hit your .*limit", text):
        return "usage_limit"
    return "model_error"
