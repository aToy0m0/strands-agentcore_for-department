import hashlib
import hmac
import http.client
import json
import os
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock, patch

from botocore.exceptions import ClientError

from app import history, proof, runtime, tools
from app import server as http_server


class HistoryTests(unittest.TestCase):
    def test_ttl_key_range_pagination_and_order(self):
        now = 2000000
        metadata = {"createdAt": now, "expiresAt": now + history.HISTORY_SECONDS, "turnVersion": 8}
        ddb = Mock()
        ddb.get_item.return_value = {"Item": history.encode(metadata)}
        pagination = {"sk": {"S": "page-end"}}
        def item(version, expires):
            return history.encode({"turnVersion": version, "expiresAt": expires})
        ddb.query.side_effect = [
            {"Items": [item(8, now + 1), item(7, now), item(6, now - 1)],
             "LastEvaluatedKey": pagination},
            {"Items": [item(5, now + 1), item(4, now + 1), item(3, now + 1),
                       item(2, now + 1), item(1, now + 1)]},
        ]
        with patch.object(history.time, "time", return_value=now):
            meta, turns = history.load(ddb, "history", "sales#partition", False, now + 5)
        self.assertEqual(meta["turnVersion"], 8)
        self.assertEqual([t["turnVersion"] for t in turns], [1, 2, 3, 4, 5, 8])
        self.assertTrue(ddb.get_item.call_args.kwargs["ConsistentRead"])
        self.assertTrue(ddb.query.call_args.kwargs["ConsistentRead"])
        self.assertEqual(ddb.query.call_args.kwargs["ExclusiveStartKey"], pagination)
        self.assertEqual(ddb.query.call_args.kwargs["ExpressionAttributeValues"][":lower"]["S"],
                         history.sort_key(now - history.HISTORY_SECONDS + 1, 0))

    def test_ttl_meta_boundary_and_missing_fail_closed(self):
        ddb = Mock()
        for raw in ({}, history.encode({"expiresAt": 100}), history.encode({"expiresAt": 99})):
            ddb.get_item.return_value = {"Item": raw}
            with patch.object(history.time, "time", return_value=100):
                with self.assertRaises(history.HistoryMissing):
                    history.load(ddb, "history", "different#partition", False, 105)
        ddb.query.assert_not_called()

    def test_turn_and_meta_commit_once_at_same_version(self):
        ddb = Mock()
        lock = threading.Lock()
        saved = []
        previous = {"turnVersion": 1, "createdAt": 98, "expiresAt": 98 + history.HISTORY_SECONDS}
        def transact(TransactItems):
            with lock:
                if saved:
                    raise ClientError({"Error": {"Code": "TransactionCanceledException"},
                        "CancellationReasons": [{"Code": "ConditionalCheckFailed"}, {"Code": "None"}]},
                        "TransactWriteItems")
                saved.extend(TransactItems)
        ddb.transact_write_items.side_effect = transact

        def contender(prompt):
            try:
                history.append(ddb, "history", "sales#partition", previous, prompt, "answer", 110)
            except history.HistoryConflict:
                return "conflict"
            return "committed"

        with patch.object(history.time, "time", return_value=100), ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(contender, ["one", "two"]))
        self.assertCountEqual(outcomes, ["committed", "conflict"])
        self.assertEqual(len(saved), 2)
        self.assertEqual(saved[0]["Put"]["ExpressionAttributeValues"][":expected"], {"N": "1"})
        turn = history.decode(saved[1]["Put"]["Item"])
        self.assertEqual(turn["turnVersion"], 2)
        self.assertEqual(turn["expiresAt"], 100 + 7 * 86400)
        self.assertEqual(saved[1]["Put"]["ConditionExpression"], "attribute_not_exists(pk)")
        self.assertEqual(previous["expiresAt"], 98 + history.HISTORY_SECONDS)


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.ddb = Mock()
        self.kb = Mock()
        self.kb.retrieve.return_value = {"retrievalResults": [{"content": {"text": "reference"}}]}
        self.bedrock = Mock()
        self.bedrock.converse.return_value = {"stopReason": "end_turn",
            "output": {"message": {"role": "assistant", "content": [{"text": "completion"}]}}}
        self.cfg = {"KB_ID": "EXAMPLE001", "MODEL_ID": "example", "DEPARTMENT": "sales",
                    "CONVERSATIONS_TABLE": "history"}
        self.session = SimpleNamespace(region_name="us-east-1", client=lambda service_name, config, **_: {
            "dynamodb": self.ddb, "bedrock-agent-runtime": self.kb, "bedrock-runtime": self.bedrock,
        }[service_name])
        self.call = {"prompt": "next question", "requestId": "request-id", "threadId": "b" * 32, "historySession": "a" * 64,
                     "newConversation": False, "deadline": int(time.time()) + 20}

    def test_restore_from_ddb_and_commit_with_a_fresh_sdk_session(self):
        now = int(time.time())
        self.ddb.get_item.return_value = {"Item": history.encode({
            "createdAt": now - 1, "turnVersion": 1, "expiresAt": now + 30,
        })}
        self.ddb.query.return_value = {"Items": [history.encode({
            "prompt": "previous question", "answer": "previous answer",
            "turnVersion": 1, "expiresAt": now + 30,
        })]}
        with patch.object(runtime.boto3, "Session", return_value=self.session) as sdk, \
                patch.object(runtime, "department_tool"):
            result = runtime.run(self.call, self.cfg)
        self.assertTrue(result["ok"])
        sdk.assert_called_once()
        messages = self.bedrock.converse.call_args.kwargs["messages"]
        self.assertEqual([row["role"] for row in messages], ["user", "assistant", "user"])
        self.assertEqual(messages[1]["content"][0]["text"], "previous answer")
        self.assertEqual(self.ddb.get_item.call_args.kwargs["Key"]["pk"]["S"], "sales#" + "a" * 64)
        self.ddb.transact_write_items.assert_called_once()

    def test_direct_answer_does_not_access_any_reference(self):
        cfg = {**self.cfg, "CONTEXT_FILE": "/mnt/one/first.txt", "TOOLS": '["target___get_department_info"]'}
        with patch.object(runtime.boto3, "Session", return_value=self.session), \
                patch.object(runtime, "department_tool") as gateway, patch("builtins.open") as open_file:
            result = runtime.run({**self.call, "newConversation": True}, cfg)
        self.assertTrue(result["ok"])
        self.kb.retrieve.assert_not_called()
        open_file.assert_not_called()
        gateway.assert_not_called()
        self.bedrock.converse.assert_called_once()

    def test_http_stream_forwards_live_bedrock_text_and_waits_for_history_commit(self):
        resume = threading.Event()

        def model_events():
            yield {"messageStart": {"role": "assistant"}}
            yield {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {
                "reasoningContent": {"text": "private reasoning"}}}}
            yield {"contentBlockStop": {"contentBlockIndex": 0}}
            yield {"contentBlockDelta": {"contentBlockIndex": 1, "delta": {"text": "前半"}}}
            if not resume.wait(5):
                raise TimeoutError("client did not receive the first delta")
            for text in ("<reas", "oning>private tagged text</reason", "ing>後半"):
                yield {"contentBlockDelta": {"contentBlockIndex": 1, "delta": {"text": text}}}
            yield {"contentBlockStop": {"contentBlockIndex": 1}}
            yield {"messageStop": {"stopReason": "end_turn"}}

        self.bedrock.converse_stream.return_value = {"stream": model_events()}
        with (http_server.ThreadingHTTPServer(("127.0.0.1", 0), http_server.Handler) as server,
              patch.dict(os.environ, self.cfg),
              patch.object(runtime.boto3, "Session", return_value=self.session),
              patch.object(runtime, "load", return_value=(None, [])),
              patch.object(runtime, "append") as append):
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                connection.request("POST", "/invocations", json.dumps({**self.call, "newConversation": True}),
                                   {"Accept": "text/event-stream", "Content-Type": "application/json"})
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(response.getheader("Content-Type"), "text/event-stream")
                run = {"threadId": "b" * 32, "runId": "request-id"}
                message = {"messageId": "request-id:1"}
                first = []
                for _ in range(3):
                    first.append(json.loads(response.readline().removeprefix(b"data: ")))
                    self.assertEqual(response.readline(), b"\n")
                self.assertEqual(first, [{"type": "RUN_STARTED", **run},
                                         {"type": "TEXT_MESSAGE_START", **message, "role": "assistant"},
                                         {"type": "TEXT_MESSAGE_CONTENT", **message, "delta": "前半"}])
                append.assert_not_called()
                resume.set()
                frames = [json.loads(line.removeprefix(b"data: ")) for line in response.read().splitlines() if line]
                self.assertEqual(frames, [{"type": "TEXT_MESSAGE_CONTENT", **message, "delta": "後半"},
                                          {"type": "TEXT_MESSAGE_END", **message},
                                          {"type": "RUN_FINISHED", **run}])
                self.assertEqual(append.call_args.args[-2], "前半後半")
            finally:
                resume.set()
                connection.close()
                server.shutdown()
                thread.join()
        self.bedrock.converse_stream.assert_called_once()
        self.bedrock.converse.assert_not_called()

    def test_only_enabled_runtime_queues_telemetry_and_preserves_response(self):
        from app import telemetry

        enabled = {**self.cfg, "OTEL_LOG_GROUP": "/example/otel", "OTEL_LOG_STREAM": "sales",
                   "OTEL_AWS_REGION": "us-east-1", "OTEL_SERVICE_NAME": "example-sales"}
        self.session.get_credentials = Mock()
        with patch.object(runtime.boto3, "Session", return_value=self.session), \
                patch.object(telemetry.POOL, "submit") as submit, \
                patch.object(telemetry.SLOTS, "acquire", return_value=True):
            call = {**self.call, "newConversation": True}
            self.assertTrue(runtime.run(call, self.cfg)["ok"])
            submit.assert_not_called()
            self.session.get_credentials.assert_not_called()
            self.assertTrue(runtime.run(call, enabled)["ok"])
            submit.assert_called_once()
            _, region, _, payloads = submit.call_args.args
            self.assertEqual(region, "us-east-1")
            self.assertEqual([signal for signal, _, _ in payloads], ["logs", "traces", "metrics"])
            for _, _, body in payloads:
                self.assertNotIn(b"next question", body)

    def test_converse_receives_only_the_selected_departments_python_agent(self):
        from agents import BASE_PROMPT
        from agents.sales import SYSTEM_PROMPT as sales_prompt
        from agents.systems import SYSTEM_PROMPT as systems_prompt

        with patch.object(runtime.boto3, "Session", return_value=self.session):
            result = runtime.run({**self.call, "newConversation": True}, {**self.cfg, "DEPARTMENT": "systems"})
        self.assertTrue(result["ok"])
        request = self.bedrock.converse.call_args.kwargs
        self.assertIn(systems_prompt, request["system"][0]["text"])
        self.assertIn(BASE_PROMPT, request["system"][0]["text"])
        self.assertNotIn(sales_prompt, request["system"][0]["text"])
        self.assertEqual(request["inferenceConfig"]["maxTokens"], 768)

    def test_executes_only_model_selected_references(self):
        from io import StringIO

        cfg = {**self.cfg, "KB_IDS": '["EXAMPLE001","EXAMPLE004"]',
               "CONTEXT_FILES": '["/mnt/one/first.txt","/mnt/two/second.txt"]',
               "TOOLS": '["first___get_department_info","second___get_department_info"]'}
        calls = [{"toolUse": {"toolUseId": name, "name": name, "input": {}}}
                 for name in ("read_file_2", "search_kb_2", "department_info_2")]
        self.bedrock.converse.side_effect = [
            {"stopReason": "tool_use", "output": {"message": {"role": "assistant", "content": calls}}},
            self.bedrock.converse.return_value,
        ]
        with patch.object(runtime.boto3, "Session", return_value=self.session), \
                patch.object(runtime, "department_tool", return_value={"department": "sales"}) as gateway, \
                patch("builtins.open", return_value=StringIO("second file")) as open_file:
            result = runtime.run({**self.call, "newConversation": True}, cfg)
        self.assertTrue(result["ok"])
        self.kb.retrieve.assert_called_once()
        self.assertEqual(self.kb.retrieve.call_args.kwargs["knowledgeBaseId"], "EXAMPLE004")
        open_file.assert_called_once_with("/mnt/two/second.txt", encoding="utf-8")
        self.assertEqual(gateway.call_args.args[-1], "second___get_department_info")
        self.assertEqual(self.bedrock.converse.call_count, 2)
        results = self.bedrock.converse.call_args.kwargs["messages"][-1]["content"]
        self.assertEqual([r["toolResult"]["content"][0]["json"] for r in results],
                         [{"text": "second file"}, {"excerpts": ["reference"]}, {"department": "sales"}])

    def test_invalid_model_tool_request_fails_before_any_tool_executes(self):
        calls = [{"toolUse": {"name": name, "toolUseId": name, "input": arguments}}
                 for name, arguments in (("search_kb_1", {}), ("read_file_1", {"path": "/etc/passwd"}))]
        self.bedrock.converse.return_value = {
            "stopReason": "tool_use", "output": {"message": {"role": "assistant", "content": calls}},
        }
        cfg = {**self.cfg, "CONTEXT_FILE": "/mnt/one/first.txt"}
        with patch.object(runtime.boto3, "Session", return_value=self.session), patch("builtins.open") as open_file:
            self.assertEqual(runtime.run({**self.call, "newConversation": True}, cfg)["error"], "UPSTREAM_FAILURE")
        open_file.assert_not_called()
        self.kb.retrieve.assert_not_called()

    def test_selected_source_failure_stops_remaining_tools_and_model(self):
        calls = [{"toolUse": {"name": name, "toolUseId": name, "input": {}}}
                 for name in ("search_kb_1", "read_file_1")]
        self.bedrock.converse.return_value = {
            "stopReason": "tool_use", "output": {"message": {"role": "assistant", "content": calls}},
        }
        self.kb.retrieve.side_effect = OSError("sensitive tool failure")
        cfg = {**self.cfg, "CONTEXT_FILE": "/mnt/one/first.txt"}
        with patch.object(runtime.boto3, "Session", return_value=self.session), \
                patch("builtins.open") as open_file, self.assertLogs(runtime.LOG, level="INFO") as logs:
            self.assertEqual(runtime.run({**self.call, "newConversation": True}, cfg)["error"], "UPSTREAM_FAILURE")
        self.assertNotIn("sensitive", "\n".join(logs.output))
        open_file.assert_not_called()
        self.bedrock.converse.assert_called_once()
        self.ddb.transact_write_items.assert_not_called()

    def test_read_or_commit_failure_is_not_an_empty_history_success(self):
        self.ddb.get_item.side_effect = OSError("sensitive output")
        with patch.object(runtime.boto3, "Session", return_value=self.session), \
                patch.object(runtime, "department_tool"), \
                self.assertLogs(runtime.LOG, level="INFO") as logs:
            failed = runtime.run(self.call, self.cfg)
            self.assertEqual(failed, {"ok": False, "error": "UPSTREAM_FAILURE"})
            self.bedrock.converse.assert_not_called()
            self.ddb.transact_write_items.side_effect = OSError("sensitive output")
            failed = runtime.run({**self.call, "newConversation": True}, self.cfg)
            self.assertEqual(failed, {"ok": False, "error": "UPSTREAM_FAILURE"})
        self.assertNotIn("sensitive", "\n".join(logs.output))
        self.ddb.transact_write_items.assert_called_once()


class FakeKms:
    def generate_mac(self, KeyId, Message, MacAlgorithm):
        return {"Mac": hmac.new(KeyId.encode(), Message, hashlib.sha256).digest()}

    def verify_mac(self, KeyId, Message, Mac, MacAlgorithm):
        return {"MacValid": hmac.compare_digest(Mac, self.generate_mac(KeyId, Message, MacAlgorithm)["Mac"])}


class ToolsTests(unittest.TestCase):
    def test_signature_scope_time_and_rotation(self):
        kms = FakeKms()
        gateway, target = "gateway", "target___get_department_info"
        keys = {"sales": {"v1": "old-key", "v2": "new-key"}, "systems": {"v1": "other-key"}}
        for generation, key in keys["sales"].items():
            mac = proof.make(kms, key, generation, "sales", gateway, target, now=100)
            valid = proof.verify(mac, {}, kms, keys, ["sales"], gateway, target, now=165)
            self.assertEqual(valid[0], "sales")
            for arguments, allowed, tool, now in (({}, ["systems"], target, 100),
                    ({"department": "systems"}, ["sales"], target, 100),
                    ({}, ["sales"], "other___get_department_info", 100),
                    ({}, ["sales"], target, 94), ({}, ["sales"], target, 166)):
                with self.assertRaises(proof.Rejected):
                    proof.verify(mac, arguments, kms, keys, allowed, gateway, tool, now=now)
        forged = proof.make(kms, "other-key", "v1", "sales", gateway, target, now=100)
        with self.assertRaises(proof.Rejected):
            proof.verify(forged, {}, kms, keys, ["sales"], gateway, target, now=100)

    def test_tool_nonce_is_consumed_and_backend_failure_blocks_operation(self):
        kms, ddb = FakeKms(), Mock()
        envelope = {"KEY_TABLE": "keys", "ALLOWED_DEPARTMENTS": '["sales"]',
                    "VERIFY_KEYS": '{"sales":{"v1":"key"}}', "TARGET_NAME": "target", "GATEWAY_ID": "gateway",
                    "LABELS": '{"sales":"Sales"}'}
        tool = "target___get_department_info"
        mac = proof.make(kms, "key", "v1", "sales", "gateway", tool)
        ctx = SimpleNamespace(client_context=SimpleNamespace(custom={
            "bedrockAgentCoreGatewayId": "gateway", "bedrockAgentCoreToolName": tool,
            "bedrockAgentCorePropagatedHeaders": {"x-department-proof": mac},
        }))
        ddb.put_item.side_effect = [{}, ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "PutItem"),
                                    OSError("DynamoDB unavailable")]
        with patch.dict(os.environ, envelope), patch.object(
            tools.boto3, "client", side_effect=lambda service, **kw: kms if service == "kms" else ddb
        ):
            text = tools.gateway_tool({}, ctx)["content"][0]["text"]
            self.assertEqual(json.loads(text)["department"], "sales")
            with self.assertRaises(proof.Rejected):
                tools.gateway_tool({}, ctx)
            with self.assertRaises(OSError):
                tools.gateway_tool({}, ctx)
        self.assertEqual(ddb.put_item.call_args.kwargs["ConditionExpression"], "attribute_not_exists(pk)")
        self.assertIn("deleteAfter", ddb.put_item.call_args.kwargs["Item"])

    def test_mcp_catalog_machine_identity_and_no_unsigned_business_call(self):
        role = "arn:aws:iam::" + "0" * 12 + ":role/gateway"
        caller = "arn:aws:sts::" + "0" * 12 + ":assumed-role/gateway/test"
        base = {"requestContext": {"authorizer": {"iam": {
            "accountId": "0" * 12, "userArn": caller}}, "http": {"method": "POST"}}}
        def request(method, params=None):
            return {**base, "body": json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                                                "params": params or {}})}
        with patch.dict(os.environ, {"GATEWAY_ROLE_ARN": role, "TARGET_NAME": "target"}):
            self.assertEqual(tools.mcp({"body": "{}"}, None)["statusCode"], 403)
            catalog = tools.mcp(request("tools/list"), None)
            self.assertEqual(json.loads(catalog["body"])["result"]["tools"][0]["name"], "get_department_info")
            with patch.object(tools, "authorize_tool", side_effect=proof.Rejected("missing proof")) as verify:
                denied = tools.mcp(request("tools/call", {"name": "get_department_info"}), None)
                self.assertTrue(json.loads(denied["body"])["result"]["isError"])
                verify.assert_called_once_with(None, {})
            self.assertEqual(json.loads(tools.mcp(request("resources/list"), None)["body"])["error"]["code"], -32601)
