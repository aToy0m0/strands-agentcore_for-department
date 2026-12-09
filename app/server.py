"""AgentCore HTTP contract: GET /ping and POST /invocations as JSON or AG-UI SSE."""
import logging
import os
import queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from ag_ui.core import (
    RunErrorEvent, RunFinishedEvent, RunStartedEvent, TextMessageContentEvent, TextMessageEndEvent,
    TextMessageStartEvent,
)
from ag_ui.encoder import EventEncoder

from .contracts import canonical, strict_json
from .runtime import run, valid_envelope

HTTP_MAX = 256 * 1024
ERROR_MESSAGE = "エージェントの実行に失敗しました"


def agent_events(payload, config=os.environ):
    """Yield the AG-UI events of one request while the agent runs in a worker thread.

    A closed generator (client disconnect) stops the events only. The worker still finishes
    inference accounting and the history write.
    """
    if not valid_envelope(payload):
        yield RunErrorEvent(code="INVALID_REQUEST", message=ERROR_MESSAGE)
        return
    run_id, thread_id = payload["requestId"], payload["threadId"]
    updates = queue.SimpleQueue()

    def work():
        try:
            result = run(payload, config, on_text=lambda text: updates.put(("text", text)))
        except Exception:
            # run() returns stable codes; an escape here is a defect, reported without its message.
            result = {"ok": False, "error": "UPSTREAM_FAILURE"}
        updates.put(("result", result))

    yield RunStartedEvent(thread_id=thread_id, run_id=run_id)
    threading.Thread(target=work, name=f"run-{run_id}").start()
    messages, message_id = 0, None
    while True:
        kind, value = updates.get()
        if kind == "text" and value is not None:
            if message_id is None:
                messages += 1
                message_id = f"{run_id}:{messages}"
                yield TextMessageStartEvent(message_id=message_id, role="assistant")
            yield TextMessageContentEvent(message_id=message_id, delta=value)
            continue
        if message_id is not None:
            yield TextMessageEndEvent(message_id=message_id)
            message_id = None
        if kind == "result":
            break
    if not value["ok"]:
        yield RunErrorEvent(code=value["error"], message=ERROR_MESSAGE)
        return
    incomplete = value["result"].get("incomplete")
    # A call-limit report ends the run normally; the original request is not complete.
    yield RunFinishedEvent(thread_id=thread_id, run_id=run_id,
                           result={"incomplete": incomplete} if incomplete else None)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, _format, *_args):
        pass

    def send_json(self, status, body):
        raw = canonical(body)
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        self.send_json(200 if self.path == "/ping" else 404, {"status": "Healthy"})

    def do_POST(self):
        if self.path != "/invocations":
            self.send_json(404, {"error": "NOT_FOUND"})
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= HTTP_MAX:
                raise ValueError("invalid size")
            payload = strict_json(self.rfile.read(size))
        except (ValueError, TypeError, RecursionError):
            self.send_json(200, {"ok": False, "error": "INVALID_REQUEST"})
            return
        if self.headers.get("Accept") != "text/event-stream":
            self.send_json(200, run(payload))
            return
        encoder = EventEncoder(accept=self.headers.get("Accept"))
        self.send_response(200)
        self.send_header("Content-Type", encoder.get_content_type())
        self.send_header("Cache-Control", "no-store")
        # HTTP/1.0 uses connection close to delimit this response.
        self.end_headers()
        events = agent_events(payload)
        try:
            for event in events:
                self.wfile.write(encoder.encode(event).encode("utf-8"))
                self.wfile.flush()
        except OSError:
            # The client left. The worker thread still completes accounting and history.
            events.close()


def main():
    logging.basicConfig(level=logging.INFO)
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
