import http.client
import json
import os
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app import call_limits, handlers, runtime
from app import server as http_server
from test_api import event, runtime_response
import test_jobs

KBS = ["EXAMPLE001", "EXAMPLE002", "EXAMPLE003", "EXAMPLE004", "EXAMPLE005", "EXAMPLE006", "EXAMPLE007"]


def tool_turn(*names):
    content = [{"toolUse": {"toolUseId": name, "name": name, "input": {}}} for name in names]
    return {"stopReason": "tool_use", "output": {"message": {"role": "assistant", "content": content}}}


def stream_turn(*blocks, stop):
    """Bedrock ConverseStream events for text and tool-use blocks."""
    events = [{"messageStart": {"role": "assistant"}}]
    for index, block in enumerate(blocks):
        if "text" in block:
            events.append({"contentBlockDelta": {"contentBlockIndex": index, "delta": {"text": block["text"]}}})
        else:
            name = block["tool"]
            events.append({"contentBlockStart": {"contentBlockIndex": index, "start": {
                "toolUse": {"toolUseId": name, "name": name}}}})
            events.append({"contentBlockDelta": {"contentBlockIndex": index, "delta": {"toolUse": {"input": "{}"}}}})
        events.append({"contentBlockStop": {"contentBlockIndex": index}})
    events.append({"messageStop": {"stopReason": stop}})
    return {"stream": iter(events)}


def text_turn(text):
    return {"stopReason": "end_turn", "output": {"message": {"role": "assistant", "content": [{"text": text}]}}}


class CallLimitTests(unittest.TestCase):
    def setUp(self):
        self.ddb = Mock()
        self.kb = Mock()
        self.kb.retrieve.side_effect = lambda **kw: {
            "retrievalResults": [{"content": {"text": f"excerpt from {kw['knowledgeBaseId']}"}}]}
        self.bedrock = Mock()
        self.cfg = {"KB_IDS": json.dumps(KBS), "MODEL_ID": "example", "DEPARTMENT": "sales",
                    "CONVERSATIONS_TABLE": "history"}
        session = SimpleNamespace(region_name="us-east-1", client=lambda service_name, config, **_: {
            "dynamodb": self.ddb, "bedrock-agent-runtime": self.kb, "bedrock-runtime": self.bedrock,
        }[service_name])
        patcher = patch.object(runtime.boto3, "Session", return_value=session)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.call = {"prompt": "compare the references", "requestId": "request-id", "threadId": "b" * 32, "historySession": "a" * 64,
                     "newConversation": True, "deadline": int(time.time()) + 20}

    def run_turns(self, *turns):
        self.bedrock.converse.side_effect = list(turns)
        return runtime.run(self.call, self.cfg)

    def requests(self):
        return [call.kwargs for call in self.bedrock.converse.call_args_list]

    def committed_answer(self):
        items = self.ddb.transact_write_items.call_args.kwargs["TransactItems"]
        return items[1]["Put"]["Item"]["answer"]["S"]

    def test_normal_completion_passes_usage_and_keeps_the_result_contract(self):
        result = self.run_turns(tool_turn("search_kb_1"), text_turn("final answer"))
        self.assertEqual(result, {"ok": True, "result": {"answer": "final answer"}})
        systems = [request["system"][0]["text"] for request in self.requests()]
        self.assertIn("Model calls: 0 used of 3; this is call 1; 2 remaining after this call.", systems[0])
        self.assertIn("Tool operations: 0 used of 5; 5 remaining.", systems[0])
        self.assertIn("Model calls: 1 used of 3; this is call 2; 1 remaining after this call.", systems[1])
        self.assertIn("Tool rounds: 1 used of 2; 1 remaining.", systems[1])
        self.assertIn("Tool operations: 1 used of 5; 4 remaining.", systems[1])
        self.assertEqual(self.committed_answer(), "final answer")

    def test_tool_limit_allows_exactly_five_operations_then_reports(self):
        first = [f"search_kb_{index}" for index in range(1, 6)]
        result = self.run_turns(tool_turn(*first), tool_turn("search_kb_6"), text_turn("partial summary"))
        self.assertEqual(self.kb.retrieve.call_count, 5)
        self.assertNotIn("EXAMPLE006", [c.kwargs["knowledgeBaseId"] for c in self.kb.retrieve.call_args_list])
        self.assertTrue(result["ok"])
        self.assertEqual(result["result"]["incomplete"], {"reason": "TOOL_CALL_LIMIT"})
        answer = result["result"]["answer"]
        self.assertIn("元の依頼は完了していません", answer)
        self.assertIn("ツール呼び出しの上限", answer)
        self.assertIn("search_kb_5", answer)
        self.assertNotIn("search_kb_6", answer)
        self.assertTrue(answer.endswith("partial summary"))
        loop_system = self.requests()[1]["system"][0]["text"]
        self.assertIn("Tool operations: 5 used of 5; 0 remaining.", loop_system)
        self.assertIn("Do not request tools now.", loop_system)
        report = self.requests()[2]
        self.assertNotIn("toolConfig", report)
        report_system = report["system"][0]["text"]
        self.assertIn(call_limits.REPORT_SYSTEM_PROMPT, report_system)
        self.assertIn("Main model calls: 2 used of 3; 1 remaining", report_system)
        self.assertIn("Tool rounds: 1 used of 2; 1 remaining", report_system)
        self.assertIn("Tool operations: 5 used of 5; 0 remaining", report_system)
        self.assertIn("Report model calls: 0 used of 1; 0 remaining after this call.", report_system)
        payload = json.loads(report["messages"][0]["content"][0]["text"])
        self.assertEqual(payload["stopReason"], "TOOL_CALL_LIMIT")
        self.assertEqual([item["tool"] for item in payload["confirmedToolResults"]], first)
        self.assertEqual(len(report["messages"]), 1)
        self.assertEqual(self.committed_answer(), answer)

    def test_tool_round_limit_stops_the_third_round(self):
        result = self.run_turns(tool_turn("search_kb_1"), tool_turn("search_kb_2"), tool_turn("search_kb_3"),
                                text_turn("partial summary"))
        self.assertEqual(self.kb.retrieve.call_count, 2)
        self.assertEqual(result["result"]["incomplete"], {"reason": "TOOL_CALL_LIMIT"})
        systems = [request["system"][0]["text"] for request in self.requests()]
        self.assertIn("Model calls: 2 used of 3; this is call 3; 0 remaining after this call.", systems[2])
        self.assertIn("Tool rounds: 2 used of 2; 0 remaining.", systems[2])
        self.assertEqual(self.bedrock.converse.call_count, 4)

    def test_model_limit_stops_before_tools_whose_results_could_not_be_used(self):
        with patch.object(call_limits, "MAX_MODEL_CALLS", 2):
            result = self.run_turns(tool_turn("search_kb_1"), tool_turn("search_kb_2"), text_turn("summary"))
        self.assertEqual(self.kb.retrieve.call_count, 1)
        self.assertEqual(result["result"]["incomplete"], {"reason": "MODEL_CALL_LIMIT"})
        self.assertIn("モデル呼び出しの上限", result["result"]["answer"])
        self.assertIn("Model calls: 1 used of 2; this is call 2; 0 remaining after this call.",
                      self.requests()[1]["system"][0]["text"])
        self.assertEqual(self.bedrock.converse.call_count, 3)

    def test_report_failure_still_returns_reason_and_confirmed_progress(self):
        failures = [tool_turn("search_kb_1"), tool_turn("search_kb_2"), tool_turn("search_kb_3"),
                    OSError("sensitive provider error")]
        result = self.run_turns(*failures)
        self.assertTrue(result["ok"])
        self.assertEqual(result["result"]["incomplete"], {"reason": "TOOL_CALL_LIMIT"})
        answer = result["result"]["answer"]
        self.assertIn("search_kb_1", answer)
        self.assertIn("search_kb_2", answer)
        self.assertEqual(answer.count("検索で本文のある抜粋を1件取得"), 2)
        self.assertIn(call_limits.fallback_body(), answer)
        self.assertNotIn("sensitive", answer)
        self.assertNotIn("excerpt from", answer)
        self.assertEqual(self.kb.retrieve.call_count, 2)

    def test_report_that_requests_a_tool_is_accounted_and_falls_back_without_running_it(self):
        usage = {"inputTokens": 100, "outputTokens": 20, "totalTokens": 120}
        self.cfg.update(BUDGET_TABLE="budget", BUDGET_SETTINGS='{"inputRate":1,"outputRate":1}')
        with patch.object(runtime, "assert_can_invoke") as check, patch.object(runtime, "record_usage") as record:
            result = self.run_turns(*({**tool_turn(f"search_kb_{index}"), "usage": usage}
                                      for index in range(1, 5)))
        self.assertIn(call_limits.fallback_body(), result["result"]["answer"])
        self.assertEqual(self.kb.retrieve.call_count, 2)
        self.assertEqual(check.call_count, 4)
        self.assertEqual([call.args[5] for call in record.call_args_list],
                         ["request-id", "request-id:1", "request-id:2", "request-id:3"])
        self.assertEqual(record.call_args.args[7], usage)

    def test_http_stream_sends_the_limit_report_as_text_then_marks_the_run_incomplete(self):
        self.bedrock.converse_stream.side_effect = [
            stream_turn({"text": "調べます"}, {"tool": "search_kb_1"}, stop="tool_use"),
            stream_turn({"tool": "search_kb_2"}, stop="tool_use"),
            stream_turn({"text": "途中<thinking>private</thinking>経過"}, stop="end_turn"),
        ]
        with (patch.object(call_limits, "MAX_MODEL_CALLS", 2),
              http_server.ThreadingHTTPServer(("127.0.0.1", 0), http_server.Handler) as server,
              patch.dict(os.environ, self.cfg)):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                connection.request("POST", "/invocations", json.dumps(self.call),
                                   {"Accept": "text/event-stream", "Content-Type": "application/json"})
                response = connection.getresponse()
                frames = [json.loads(line.removeprefix(b"data: ")) for line in response.read().splitlines() if line]
            finally:
                connection.close()
                server.shutdown()
                thread.join()
        answer = self.committed_answer()
        self.assertTrue(answer.startswith("元の依頼は完了していません。モデル呼び出しの上限"))
        self.assertTrue(answer.endswith("途中経過"))
        # The report is one complete message; no fragment of the unvalidated report is streamed first.
        run = {"threadId": "b" * 32, "runId": "request-id"}
        first, second = {"messageId": "request-id:1"}, {"messageId": "request-id:2"}
        self.assertEqual(frames, [
            {"type": "RUN_STARTED", **run},
            {"type": "TEXT_MESSAGE_START", **first, "role": "assistant"},
            {"type": "TEXT_MESSAGE_CONTENT", **first, "delta": "調べます"}, {"type": "TEXT_MESSAGE_END", **first},
            {"type": "TEXT_MESSAGE_START", **second, "role": "assistant"},
            {"type": "TEXT_MESSAGE_CONTENT", **second, "delta": answer}, {"type": "TEXT_MESSAGE_END", **second},
            {"type": "RUN_FINISHED", **run, "result": {"incomplete": {"reason": "MODEL_CALL_LIMIT"}}}])
        self.assertEqual(self.kb.retrieve.call_count, 1)
        self.bedrock.converse.assert_not_called()

    def test_streaming_report_that_requests_a_tool_never_leaks_its_text(self):
        on_text = Mock()
        self.bedrock.converse_stream.side_effect = [
            stream_turn({"tool": "search_kb_1"}, stop="tool_use"),
            stream_turn({"tool": "search_kb_2"}, stop="tool_use"),
            stream_turn({"text": "unvalidated draft"}, {"tool": "search_kb_3"}, stop="tool_use"),
        ]
        with patch.object(call_limits, "MAX_MODEL_CALLS", 2):
            result = runtime.run(self.call, self.cfg, on_text=on_text)
        self.assertEqual(result["result"]["incomplete"], {"reason": "MODEL_CALL_LIMIT"})
        self.assertIn(call_limits.fallback_body(), result["result"]["answer"])
        self.assertEqual([call.args[0] for call in on_text.call_args_list], [result["result"]["answer"], None])
        self.assertNotIn("unvalidated", result["result"]["answer"])
        self.assertEqual(self.kb.retrieve.call_count, 1)


class ReportHeaderTests(unittest.TestCase):
    def test_fallback_header_describes_each_result_without_its_content(self):
        results = [("search_kb_1", {"excerpts": ["secret excerpt", " "]}),
                   ("read_file_1", {"text": "secret body"}),
                   ("department_info_1", {"department": "sales", "label": "secret label"})]
        header = call_limits.report_header(call_limits.MODEL_LIMIT, results)
        self.assertIn("元の依頼は完了していません。モデル呼び出しの上限", header)
        self.assertIn("完了したツール操作は3件です。", header)
        self.assertIn("- search_kb_1（検索で本文のある抜粋を1件取得）", header)
        self.assertIn("- read_file_1（資料の本文を11文字読み取り）", header)
        self.assertIn("- department_info_1（所属部署を確認）", header)
        self.assertNotIn("secret", header)

    def test_fallback_header_without_results(self):
        header = call_limits.report_header(call_limits.TOOL_LIMIT, [])
        self.assertIn("完了したツール操作は0件です。", header)


class IncompleteDeliveryTests(unittest.TestCase):
    """Sync, stream and async all deliver the report and mark the request incomplete."""

    setUp = test_jobs.JobsTests.setUp
    submit = test_jobs.JobsTests.submit
    poll = test_jobs.JobsTests.poll
    delivery = test_jobs.JobsTests.delivery

    def test_incomplete_report_reaches_every_response_mode(self):
        report = {"answer": "progress report", "incomplete": {"reason": "TOOL_CALL_LIMIT"}}
        self.sdk.invoke_agent_runtime.side_effect = lambda **_: runtime_response({"ok": True, "result": report})
        sync = handlers.invoke(event({"prompt": "test"}), self.context)
        self.assertEqual((sync["statusCode"], json.loads(sync["body"])["result"]), (200, report))
        # AG-UI streams go from the bridge to the Runtime; see the HTTP stream test and response_stream.test.cjs.
        stream = event({"prompt": "test", "responseMode": "stream"})
        stream["streamDeadline"] = self.now + 23
        self.assertIn("streamInvocation", handlers.invoke(stream, self.context))
        job_id = self.submit()[1]["jobId"]
        handlers.run_job(self.delivery(), self.context)
        polled = self.poll(job_id, include_events=True)[1]
        self.assertEqual((polled["state"], polled["result"]), ("incomplete", report))
        events = [item["event"] for item in polled["events"]]
        self.assertEqual([item["type"] for item in events], ["RUN_STARTED", "CUSTOM", "CUSTOM", "RUN_FINISHED"])
        self.assertEqual(events[-1], {"type": "RUN_FINISHED", "threadId": job_id, "runId": polled["invocationId"],
                                      "result": {"incomplete": {"reason": "TOOL_CALL_LIMIT"}}})

    def test_unknown_incomplete_reason_is_rejected(self):
        self.sdk.invoke_agent_runtime.side_effect = lambda **_: runtime_response(
            {"ok": True, "result": {"answer": "x", "incomplete": {"reason": "OTHER"}}})
        self.assertEqual(handlers.invoke(event({"prompt": "test"}), self.context)["statusCode"], 502)


class PackagingTests(unittest.TestCase):
    def test_runtime_package_contains_every_relative_import(self):
        import re
        from pathlib import Path

        import package_runtime

        root = Path(package_runtime.__file__).parent / "app"
        for module in package_runtime.MODULES:
            source = (root / f"{module}.py").read_text(encoding="utf-8")
            for imported in re.findall(r"^from \.(\w+) import", source, re.MULTILINE):
                self.assertIn(imported, package_runtime.MODULES, f"{module} imports {imported}")


if __name__ == "__main__":
    unittest.main()
