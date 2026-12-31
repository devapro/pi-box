"""A stand-in for the Hermes Runs API; event shapes were copied from a real v1.1.0 gateway."""
from __future__ import annotations

import asyncio
import json

from aiohttp import web

KEY = "hermes-test-key"


class FakeHermes:
    def __init__(self) -> None:
        self.answer = ["Здравствуйте! ", "Это поддельный ответ. ", "Он состоит из трёх предложений."]
        self.delay = 0.01
        self.start_delay = 0.0
        self.approval = False
        self.failure: str | None = None
        self.hung = False  # the run gives keepalives and nothing else
        self.start_answer: dict = {}  # replaces the usual answer to a new run
        self.runs: list[dict] = []
        self.stopped: list[str] = []
        self.approvals: list[dict] = []
        self._stop = asyncio.Event()

    def app(self) -> web.Application:
        @web.middleware
        async def authorize(request, handler):
            if request.headers.get("Authorization") != f"Bearer {KEY}":
                return web.json_response({"error": "unauthorized"}, status=401)
            return await handler(request)
        app = web.Application(middlewares=[authorize])
        app.router.add_get("/v1/capabilities", self.capabilities)
        app.router.add_post("/v1/runs", self.start)
        app.router.add_get("/v1/runs/{id}/events", self.events)
        app.router.add_post("/v1/runs/{id}/stop", self.stop)
        app.router.add_post("/v1/runs/{id}/approval", self.approve)
        return app

    async def capabilities(self, request):
        return web.json_response({"features": {"run_submission": True, "run_stop": True}})

    async def start(self, request):
        self.runs.append(await request.json())
        self._stop.clear()
        await asyncio.sleep(self.start_delay)
        if self.start_answer:
            return web.Response(**self.start_answer)
        return web.json_response({"run_id": f"run_{len(self.runs)}", "status": "started"}, status=202)

    async def events(self, request):
        run_id = request.match_info["id"]
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)

        async def send(event, **data):
            data = json.dumps({"event": event, "run_id": run_id, **data}, ensure_ascii=False)
            await response.write(f"event: {event}\ndata: {data}\n\n".encode())

        if self.approval:
            await send("approval.request", kind="approval", prompt_id="p1", execution_generation=1,
                       description="recursive delete", choices=["once", "deny"])
            while not self.approvals:
                await asyncio.sleep(0.005)
        if self.failure:
            await send("run.failed", error=self.failure)
            return response
        while self.hung and not self._stop.is_set():
            await response.write(b": keepalive\n\n")
            await asyncio.sleep(0.05)
        for delta in self.answer:
            try:
                await asyncio.wait_for(self._stop.wait(), self.delay)
                await send("run.cancelled", completed=False, interrupted=True)
                return response
            except TimeoutError:
                await send("message.delta", delta=delta)
        await response.write(b": keepalive\n\n")
        await send("run.completed", output="".join(self.answer), completed=True)
        return response

    async def stop(self, request):
        self.stopped.append(request.match_info["id"])
        self._stop.set()
        return web.json_response({"status": "stopping"})

    async def approve(self, request):
        self.approvals.append(await request.json())
        return web.json_response({"status": "resolved"})
