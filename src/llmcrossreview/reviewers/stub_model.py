"""A scripted stand-in for the Anthropic Messages API, on loopback, for free checks.

The first main call (one that offers tools) is answered with the scripted tool calls, all at
once; every later call with the scripted final text. Calls without tools (titles and the like)
get the final text too. Every main request body is kept, so a check can see exactly what the
CLI would have sent a model.

No key is checked and nothing leaves the machine: the CLI is pointed here with
``ANTHROPIC_BASE_URL`` and given a dummy key.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from typing import Any


class _Script:
    def __init__(self, tool_calls: list[tuple[str, dict[str, Any]]], final_text: str) -> None:
        self.tool_calls = tool_calls
        self.final_text = final_text
        self.bodies: list[dict[str, Any]] = []
        self.responses = 0
        self.lock = threading.Lock()


def _handler(script: _Script) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def do_HEAD(self) -> None:  # noqa: N802 (the stdlib's name)
            self.send_response(200)
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            self._json({"data": []})

        def _json(self, value: object) -> None:
            body = json.dumps(value).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            raw = self.rfile.read(int(self.headers.get("content-length", 0)))
            if "/v1/messages" not in self.path or "count_tokens" in self.path:
                self._json({"input_tokens": 1})
                return
            request = json.loads(raw)
            main = bool(request.get("tools"))
            answered = "tool_result" in json.dumps(request.get("messages", []))
            with script.lock:
                if main:
                    script.bodies.append(request)
                script.responses += 1
                message_id = f"msg_stub_{script.responses}"
            if main and not answered and script.tool_calls:
                blocks = [
                    {"type": "tool_use", "id": f"toolu_{i:02d}", "name": name, "input": args}
                    for i, (name, args) in enumerate(script.tool_calls)
                ]
            else:
                blocks = [{"type": "text", "text": script.final_text}]
            self._stream(str(request.get("model", "stub")), blocks, message_id)

        def _stream(self, model: str, blocks: list[dict[str, Any]], message_id: str) -> None:
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()

            def send(kind: str, data: dict[str, Any]) -> None:
                payload = json.dumps({"type": kind, **data})
                self.wfile.write(f"event: {kind}\ndata: {payload}\n\n".encode())

            usage = {"input_tokens": 1, "output_tokens": 1}
            message = {
                "id": message_id,
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [],
                "stop_reason": None,
                "usage": usage,
            }
            send("message_start", {"message": message})
            for index, block in enumerate(blocks):
                if block["type"] == "text":
                    start: dict[str, Any] = {"type": "text", "text": ""}
                    delta = {"type": "text_delta", "text": block["text"]}
                else:
                    start = {**block, "input": {}}
                    delta = {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}
                send("content_block_start", {"index": index, "content_block": start})
                send("content_block_delta", {"index": index, "delta": delta})
                send("content_block_stop", {"index": index})
            stop = "tool_use" if blocks[0]["type"] == "tool_use" else "end_turn"
            send("message_delta", {"delta": {"stop_reason": stop}, "usage": usage})
            send("message_stop", {})

    return Handler


class StubModel:
    def __init__(self, script: _Script, port: int) -> None:
        self._script = script
        self.port = port

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def bodies(self) -> list[dict[str, Any]]:
        with self._script.lock:
            return list(self._script.bodies)


@contextmanager
def serve(tool_calls: list[tuple[str, dict[str, Any]]], final_text: str) -> Iterator[StubModel]:
    script = _Script(tool_calls, final_text)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(script))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield StubModel(script, server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()
