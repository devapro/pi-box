"""The tools of the voice service for Hermes: a minimal MCP server (stateless Streamable HTTP, JSON answers).

It lives in this process because only this process may open the sound card. Stateless means
that Hermes does not notice when the voice service restarts. What the tools do is the business of their groups.
"""
from __future__ import annotations

import base64
import hmac
import inspect
import json
import logging
from collections.abc import Awaitable, Callable, Sequence

from aiohttp import web

from ..errors import ToolError
from .base import Photo, ToolGroup

log = logging.getLogger(__name__)

VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")


class ToolServer:
    def __init__(self, key: str, groups: Sequence[ToolGroup]) -> None:
        self._key, self._groups = key, groups
        self._tools: dict[str, Callable[..., Awaitable]] = {}
        for handler in (handler for group in groups for handler in group.tools()):
            name = handler.schema["name"]
            if name in self._tools:
                raise ValueError(f"two tools are called {name}")
            self._tools[name] = handler
        self.prompts: list[str] = []  # empty until the server runs: nobody should promise tools that do not answer
        self._runner: web.AppRunner | None = None

    async def start(self, port: int) -> int:
        app = web.Application()
        app.router.add_post("/mcp", self._handle)  # GET gets 405: no server-sent events here
        self._runner = web.AppRunner(app, access_log=None, shutdown_timeout=1)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", port)
        await site.start()
        self.prompts = [group.prompt for group in self._groups if group.prompt]
        return site._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        for group in self._groups:
            try:
                await group.close()
            except Exception:  # the others still have to be closed
                log.exception("%s cannot be closed", type(group).__name__)
        if self._runner:
            await self._runner.cleanup()

    # --- MCP ---

    async def _handle(self, request: web.Request) -> web.Response:
        given = request.headers.get("Authorization", "")
        if not self._key or not hmac.compare_digest(given.encode(), f"Bearer {self._key}".encode()):
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            message = await request.json()
            method, params = message["method"], message.get("params") or {}
        except (ValueError, KeyError, TypeError, AttributeError):
            return web.json_response({"jsonrpc": "2.0", "id": None,
                                      "error": {"code": -32700, "message": "bad request"}}, status=400)
        if "id" not in message:
            return web.Response(status=202)
        answer = {"jsonrpc": "2.0", "id": message["id"]}
        match method:
            case "initialize":
                asked = params.get("protocolVersion")
                answer["result"] = {"protocolVersion": asked if asked in VERSIONS else VERSIONS[0],
                                    "capabilities": {"tools": {}},
                                    "serverInfo": {"name": "pibox", "version": "1.0"}}
            case "ping":
                answer["result"] = {}
            case "tools/list":
                answer["result"] = {"tools": [handler.schema for handler in self._tools.values()]}
            case "tools/call":
                answer["result"] = await self._call(params.get("name", ""), params.get("arguments") or {})
            case _:
                answer["error"] = {"code": -32601, "message": f"unknown method {method}"}
        return web.json_response(answer)

    async def _call(self, name: str, arguments: dict) -> dict:
        failed = True
        try:
            result = await self._run(name, arguments)
            failed = False
        except ToolError as exc:
            result = str(exc)
        except Exception as exc:
            log.exception("%s failed", name)
            result = f"внутренняя ошибка: {exc!r}"
        if isinstance(result, Photo):
            content = [{"type": "text", "text": result.note},
                       {"type": "image", "mimeType": "image/jpeg", "data": base64.b64encode(result.jpeg).decode()}]
        else:
            content = [{"type": "text", "text": result if isinstance(result, str)
                        else json.dumps(result, ensure_ascii=False)}]
        return {"content": content, "isError": failed}

    async def _run(self, name: str, arguments: dict) -> object:
        handler = self._tools.get(name)
        if not handler:
            raise ToolError(f"нет инструмента {name}")
        try:  # before the call: a TypeError from inside the tool is a bug, not a mistake of the model
            inspect.signature(handler).bind(**arguments)
        except TypeError as exc:
            log.warning("%s: %s", name, exc)
            raise ToolError(f"неверные аргументы: {exc}") from exc
        return await handler(**arguments)
