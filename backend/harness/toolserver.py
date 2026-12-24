"""MCP server on a loopback port. Each run has its own token and its own toolbox."""

import asyncio
import json
import secrets
import socket
from contextlib import asynccontextmanager, nullcontext

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .claude_client import McpAccess
from .toolbox import Toolbox


class _Server(uvicorn.Server):
    """Ctrl+C belongs to the app's own server, which then stops this one."""

    def capture_signals(self):
        return nullcontext()


class ToolServer:
    def __init__(self) -> None:
        self._boxes: dict[str, Toolbox] = {}
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task | None = None
        self.url = ""
        self.app = Starlette(routes=[Route("/mcp", self._handle, methods=["POST"])])

    async def start(self) -> None:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
        config = uvicorn.Config(self.app, log_level="warning", access_log=False, lifespan="off")
        self._server = _Server(config)
        self._task = asyncio.create_task(self._server.serve(sockets=[sock]))
        while not self._server.started:
            if self._task.done():
                await self._task
            await asyncio.sleep(0.01)

    async def stop(self) -> None:
        if self._server and self._task:
            self._server.should_exit = True
            await self._task
            self._server = None

    @asynccontextmanager
    async def serve(self, box: Toolbox):
        """Expose one toolbox while a run is active. Its token stops working afterwards."""
        token = secrets.token_urlsafe(32)
        self._boxes[token] = box
        try:
            yield McpAccess(self.url, token, box.names)
        finally:
            del self._boxes[token]

    async def _handle(self, request: Request) -> Response:
        header = request.headers.get("authorization", "")
        box = self._boxes.get(header.removeprefix("Bearer "))
        if box is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            message = json.loads(await request.body())
            method, params = message["method"], message.get("params") or {}
        except (ValueError, KeyError, TypeError, AttributeError):
            return JSONResponse({"error": "bad request"}, status_code=400)
        if "id" not in message:
            return Response(status_code=202)
        reply = {"jsonrpc": "2.0", "id": message["id"]}
        result = await self._answer(box, method, params)
        if result is None:
            return JSONResponse(reply | {"error": {"code": -32601, "message": "not supported"}})
        return JSONResponse(reply | {"result": result})

    async def _answer(self, box: Toolbox, method: str, params: dict) -> dict | None:
        if method == "initialize":
            return {
                "protocolVersion": params.get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "agentforge", "version": "1"},
            }
        if method == "tools/list":
            return {"tools": box.describe()}
        if method == "tools/call":
            answer = await box.call(params.get("name"), params.get("arguments") or {})
            text = json.dumps(answer, ensure_ascii=False)
            failed = answer.get("status") in ("denied", "error")
            return {"content": [{"type": "text", "text": text}], "isError": failed}
        return {} if method == "ping" else None
