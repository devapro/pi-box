"""A local stand-in for the OpenAI, OpenRouter and Yandex SpeechKit endpoints pi-box and Hermes use.

It follows the documented wire format, but it is not OpenAI: passing tests prove
that our side speaks the protocol, not that the real service accepts it.

Run alone: python tests/fake_openai.py PORT
"""
from __future__ import annotations

import asyncio
import base64
import json
import sys

import numpy as np
from aiohttp import web

KEY = "sk-test"
ROUTER_KEY = "sk-or-test"
YANDEX_KEY = "yandex-test"


class FakeOpenAI:
    def __init__(self) -> None:
        self.transcript = "Привет, как дела?"
        self.transcription_status = 200
        self.transcription_answer: dict = {}  # replaces the usual answer
        self.realtime_status = 101
        self.spoken: list[str] = []
        self.forms: list[dict] = []
        self.sessions: list[dict] = []
        self.audio_seconds = 0.6
        self.fail_speech = False
        self.malformed_speech = False
        self.speech: list[dict] = []
        self.speech_status = 200
        self.speech_rate: int | None = None
        self.yandex_stream_error: dict | None = None
        self.llm_requests: list[dict] = []
        self.llm_cancelled = 0

    def app(self) -> web.Application:
        app = web.Application(client_max_size=2**26)
        app.router.add_post("/v1/audio/transcriptions", self.transcriptions)
        app.router.add_get("/v1/realtime", self.realtime)
        app.router.add_post("/v1/responses", self.responses)
        app.router.add_get("/v1/models/{model}", self.model)
        app.router.add_get("/v1/models", self.models)
        app.router.add_post("/openrouter/audio/transcriptions", self.transcriptions)
        app.router.add_post("/openrouter/audio/speech", self.speak)
        app.router.add_post("/openrouter/chat/completions", self.chat)
        app.router.add_get("/openrouter/key", self.router_key)
        app.router.add_get("/openrouter/models/{model:.+}/endpoints", self.model)
        app.router.add_post("/yandex/tts/v3/utteranceSynthesis", self.yandex)
        app.router.add_get("/last_tools", self.last_tools)
        return app

    @staticmethod
    def _authorized(request: web.Request) -> bool:
        key = ROUTER_KEY if request.path.startswith("/openrouter/") else KEY
        return request.headers.get("Authorization") == f"Bearer {key}"

    @staticmethod
    def _error(status: int, code: str) -> web.Response:
        return web.json_response({"error": {"message": code, "type": "invalid_request_error", "code": code}},
                                 status=status)

    async def model(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return self._error(401, "invalid_api_key")
        return web.json_response({"id": request.match_info["model"], "object": "model"})

    async def models(self, request: web.Request) -> web.Response:
        return web.json_response({"object": "list", "data": [{"id": "gpt-6-luna", "object": "model"}]})

    async def last_tools(self, request: web.Request) -> web.Response:
        """What Hermes offered to the model in the latest request, side tasks without tools excluded."""
        body = next((b for b in reversed(self.llm_requests) if b.get("tools")), self.llm_requests[-1])
        return web.json_response({"model": body["model"], "reasoning": body.get("reasoning"),
                                  "tools": [tool.get("name") or tool["function"]["name"] for tool in body.get("tools", [])]})

    async def transcriptions(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return self._error(401, "invalid_api_key")
        if self.transcription_status != 200:
            return self._error(self.transcription_status, "insufficient_quota")
        if self.transcription_answer:
            return web.Response(**self.transcription_answer)
        posted = await request.post()
        form = dict(posted.items())
        if "languages[]" in posted:
            form["languages[]"] = posted.getall("languages[]")
        form["file"] = form["file"].file.read()
        self.forms.append(form)
        return web.json_response({"text": self.transcript, "languages": [{"code": "ru"}]})

    async def router_key(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return self._error(401, "User not found.")
        return web.json_response({"data": {"label": "test"}})

    async def speak(self, request: web.Request) -> web.StreamResponse:
        if not self._authorized(request):
            return self._error(401, "User not found.")
        if self.speech_status != 200:
            return self._error(self.speech_status, "failed")
        self.speech.append(await request.json())
        rate = self.speech_rate or 24000
        kind = "audio/pcm" + (f";rate={self.speech_rate}" if self.speech_rate else "")
        response = web.StreamResponse(headers={"Content-Type": kind})
        await response.prepare(request)
        pcm = (np.sin(np.arange(int(rate * self.audio_seconds)) * 2 * np.pi * 440 / rate) * 8000).astype("<i2").tobytes()
        for start in range(0, len(pcm), 4001):  # odd on purpose: samples are split between chunks
            await response.write(pcm[start:start + 4001])
        return response

    async def yandex(self, request: web.Request) -> web.StreamResponse:
        if request.headers.get("Authorization") != f"Api-Key {YANDEX_KEY}":
            return web.json_response({"error": {"httpCode": 401, "message": "Unknown api key"}}, status=401)
        if self.speech_status != 200:
            return web.json_response({"error": {"httpCode": self.speech_status, "message": "failed"}},
                                     status=self.speech_status)
        body = await request.json()
        self.speech.append(body)
        rate = int(body["outputAudioSpec"]["rawAudio"]["sampleRateHertz"])
        response = web.StreamResponse(headers={"Content-Type": "application/json"})
        await response.prepare(request)
        pcm = (np.sin(np.arange(int(rate * self.audio_seconds)) * 2 * np.pi * 440 / rate) * 8000).astype("<i2").tobytes()
        # One line above the 128 KB line limit of aiohttp, then odd pieces that split samples.
        size = 50001 if len(pcm) < 200000 else 150001
        for start in range(0, len(pcm), size):
            chunk = {"result": {"audioChunk": {"data": base64.b64encode(pcm[start:start + size]).decode()}}}
            await response.write(json.dumps(chunk).encode() + b"\n")
        if self.yandex_stream_error:
            await response.write(json.dumps({"error": self.yandex_stream_error}).encode() + b"\n")
        return response

    async def chat(self, request: web.Request) -> web.StreamResponse:
        """The LLM of OpenRouter: one fixed answer."""
        body = await request.json()
        self.llm_requests.append(body)
        if not self._authorized(request):
            return self._error(401, "User not found.")
        text = "Здравствуйте! Это ответ через OpenRouter."
        base = {"id": "gen-1", "created": 1, "model": body["model"]}
        usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        if not body.get("stream"):
            return web.json_response({**base, "object": "chat.completion", "usage": usage, "choices": [
                {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}]})
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        steps = [({"role": "assistant", "content": text[i:i + 10]}, None) for i in range(0, len(text), 10)]
        for delta, reason in [*steps, ({}, "stop")]:
            chunk = {**base, "object": "chat.completion.chunk",
                     "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
            await response.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
        await response.write(f"data: {json.dumps({**base, 'object': 'chat.completion.chunk', 'choices': [], 'usage': usage})}\n\n".encode())
        await response.write(b"data: [DONE]\n\n")
        return response

    async def realtime(self, request: web.Request) -> web.StreamResponse:
        if not self._authorized(request):
            return self._error(401, "invalid_api_key")
        if self.realtime_status != 101:
            return self._error(self.realtime_status, "server_error")
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        await socket.send_json({"type": "session.created", "session": {"id": "sess_1"}})
        async for message in socket:
            event = json.loads(message.data)
            if event["type"] == "session.update":
                self.sessions.append(event["session"])
                await socket.send_json({"type": "session.updated", "session": event["session"]})
            elif event["type"] == "response.create":
                text = event["response"]["input"][0]["content"][0]["text"]
                await socket.send_json({"type": "response.created", "response": {"id": "resp_1"}})
                if self.fail_speech:
                    await socket.send_json({"type": "response.done", "response": {
                        "id": "resp_1", "status": "failed",
                        "status_details": {"error": {"code": "server_error"}}}})
                    continue
                self.spoken.append(text)
                count = int(24000 * 0.1)
                block = (np.sin(np.arange(count) * 2 * np.pi * 440 / 24000) * 8000).astype("<i2").tobytes()
                delta = "A" if self.malformed_speech else base64.b64encode(block).decode()
                for _ in range(round(self.audio_seconds * 10)):
                    await socket.send_json({"type": "response.output_audio.delta", "response_id": "resp_1",
                                            "delta": delta})
                await socket.send_json({"type": "response.output_audio.done", "response_id": "resp_1"})
                await socket.send_json({"type": "response.output_audio_transcript.done",
                                        "response_id": "resp_1", "transcript": text})
                await socket.send_json({"type": "response.done",
                                        "response": {"id": "resp_1", "status": "completed"}})
        return socket

    # --- the LLM behind a real Hermes gateway: a few scripted behaviours ---

    async def responses(self, request: web.Request) -> web.StreamResponse:
        body = await request.json()
        self.llm_requests.append(body)
        if not self._authorized(request):
            return self._error(401, "invalid_api_key")
        items = body["input"] if isinstance(body["input"], list) else [{"role": "user", "content": body["input"]}]
        last = items[-1]
        question = json.dumps([i for i in items if i.get("role") == "user"][-1:], ensure_ascii=False).lower()
        tools = {tool.get("name") for tool in body.get("tools", [])}
        call = None
        if last.get("type") == "function_call_output":
            text = "Результат инструмента: " + str(last.get("output"))[:3000]
        elif "опасно" in question:
            call = ("terminal", {"command": "rm -rf /home/pi/precious"})
            text = "Сейчас сделаю."
        elif "браузер" in question:
            name = next((tool for tool in tools if tool and tool.endswith("markdown")), "missing")
            call = (name, {"url": question.split("url=")[1].split()[0].strip('"}]')})
            text = "Сейчас открою страницу."
        elif "найди" in question:
            call = ("web_search", {"query": "Raspberry Pi 4 GPIO pinout"})
            text = "Сейчас поищу."
        elif "медленно" in question:
            text = "Очень длинный ответ. " * 200
        else:
            text = "Здравствуйте! Это ответ поддельной модели."

        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        sequence = 0

        async def send(kind: str, **fields) -> None:
            nonlocal sequence
            sequence += 1
            data = json.dumps({"type": kind, "sequence_number": sequence, **fields}, ensure_ascii=False)
            await response.write(f"event: {kind}\ndata: {data}\n\n".encode())

        def snapshot(status: str, output: list) -> dict:
            return {"id": "resp_1", "object": "response", "created_at": 1, "status": status, "model": body["model"],
                    "output": output, "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
                    "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15,
                              "input_tokens_details": {"cached_tokens": 0},
                              "output_tokens_details": {"reasoning_tokens": 0}}}

        try:
            await send("response.created", response=snapshot("in_progress", []))
            message = {"id": "msg_1", "type": "message", "role": "assistant", "status": "in_progress", "content": []}
            await send("response.output_item.added", output_index=0, item=message)
            await send("response.content_part.added", item_id="msg_1", output_index=0, content_index=0,
                       part={"type": "output_text", "text": "", "annotations": []})
            for start in range(0, len(text), 20):
                await send("response.output_text.delta", item_id="msg_1", output_index=0, content_index=0,
                           delta=text[start:start + 20], logprobs=[])
                await asyncio.sleep(0.1 if "медленно" in question else 0.005)
            part = {"type": "output_text", "text": text, "annotations": []}
            await send("response.output_text.done", item_id="msg_1", output_index=0, content_index=0, text=text,
                       logprobs=[])
            await send("response.content_part.done", item_id="msg_1", output_index=0, content_index=0, part=part)
            output = [{**message, "status": "completed", "content": [part]}]
            await send("response.output_item.done", output_index=0, item=output[0])
            if call:
                item = {"id": "fc_1", "type": "function_call", "status": "completed", "call_id": f"call_{len(items)}",
                        "name": call[0], "arguments": json.dumps(call[1], ensure_ascii=False)}
                await send("response.output_item.added", output_index=1, item={**item, "arguments": ""})
                await send("response.function_call_arguments.delta", item_id="fc_1", output_index=1,
                           delta=item["arguments"])
                await send("response.function_call_arguments.done", item_id="fc_1", output_index=1,
                           arguments=item["arguments"], name=item["name"])
                await send("response.output_item.done", output_index=1, item=item)
                output.append(item)
            await send("response.completed", response=snapshot("completed", output))
        except (ConnectionResetError, asyncio.CancelledError):
            self.llm_cancelled += 1
            raise
        return response


if __name__ == "__main__":
    web.run_app(FakeOpenAI().app(), host="127.0.0.1", port=int(sys.argv[1]))
