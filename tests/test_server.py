import json
import unittest
from unittest.mock import patch

from ag_ui.core import Event
from ag_ui.encoder import EventEncoder
from pydantic import TypeAdapter

from app import server

CALL = {"prompt": "question", "deadline": 2000000000, "requestId": "request-id", "threadId": "b" * 32,
        "historySession": "a" * 64, "newConversation": True}
RUN = {"threadId": "b" * 32, "runId": "request-id"}
FIRST = {"messageId": "request-id:1"}
ERROR = {"type": "RUN_ERROR", "message": server.ERROR_MESSAGE}


def wire(payload, outcome):
    """Run agent_events with a fake run() and return the SSE events as the bridge receives them."""
    def run(_payload, _config, *, on_text):
        for text in outcome["texts"]:
            on_text(text)
        if "raise" in outcome:
            raise outcome["raise"]
        return outcome["result"]

    encoder = EventEncoder()
    with patch.object(server, "run", side_effect=run):
        frames = "".join(encoder.encode(event) for event in server.agent_events(payload, {}))
    adapter = TypeAdapter(Event)
    events = [json.loads(frame.removeprefix("data: ")) for frame in frames.split("\n\n") if frame]
    for event in events:
        adapter.validate_python(event)
    return events


class AgentEventTests(unittest.TestCase):
    def test_answer_and_incomplete_report_end_the_run_normally(self):
        events = wire(CALL, {"texts": ["前半", "後半", None],
                             "result": {"ok": True, "result": {"answer": "前半後半"}}})
        self.assertEqual(events, [{"type": "RUN_STARTED", **RUN},
                                  {"type": "TEXT_MESSAGE_START", **FIRST, "role": "assistant"},
                                  {"type": "TEXT_MESSAGE_CONTENT", **FIRST, "delta": "前半"},
                                  {"type": "TEXT_MESSAGE_CONTENT", **FIRST, "delta": "後半"},
                                  {"type": "TEXT_MESSAGE_END", **FIRST},
                                  {"type": "RUN_FINISHED", **RUN}])
        report = {"answer": "報告", "incomplete": {"reason": "TOOL_CALL_LIMIT"}}
        events = wire(CALL, {"texts": ["報告", None], "result": {"ok": True, "result": report}})
        self.assertEqual(events[-1], {"type": "RUN_FINISHED", **RUN, "result": {"incomplete": report["incomplete"]}})

    def test_errors_close_the_open_message_and_carry_only_a_fixed_code(self):
        events = wire(CALL, {"texts": ["途中"], "result": {"ok": False, "error": "RUNTIME_DEADLINE"}})
        self.assertEqual(events[-2:], [{"type": "TEXT_MESSAGE_END", **FIRST}, {**ERROR, "code": "RUNTIME_DEADLINE"}])
        events = wire(CALL, {"texts": [], "raise": RuntimeError("private")})
        self.assertEqual(events, [{"type": "RUN_STARTED", **RUN}, {**ERROR, "code": "UPSTREAM_FAILURE"}])
        self.assertNotIn("private", json.dumps(events))

    def test_invalid_envelope_is_rejected_before_the_run_starts(self):
        for payload in ({**CALL, "threadId": "private"}, {k: v for k, v in CALL.items() if k != "threadId"},
                        {**CALL, "extra": 1}, []):
            with self.subTest(payload=payload):
                self.assertEqual(wire(payload, {"texts": [], "result": None}),
                                 [{**ERROR, "code": "INVALID_REQUEST"}])


if __name__ == "__main__":
    unittest.main()
