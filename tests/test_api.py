import hashlib
import io
import json
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from botocore.exceptions import ClientError, ReadTimeoutError
from botocore.response import StreamingBody

from app import handlers
from app.contracts import ROUTE
from app.proof import encode

ENV = {"RUNTIMES": '{"sales":"arn:sales","systems":"arn:systems"}',
       "ACCEPTING_REQUESTS": "true", "KEY_TABLE": "keys"}


def event(body=None, system="source-a", dep="sales"):
    return {
        "routeKey": ROUTE, "pathParameters": {"departmentId": dep},
        "requestContext": {"requestId": "gateway-request-id",
                           "authorizer": {"lambda": {"systemId": system, "departments": '["sales","systems"]'}}},
        "body": json.dumps({"prompt": "sensitive body"} if body is None else body),
    }


def runtime_response(data):
    raw = json.dumps(data).encode()
    return {"statusCode": 200, "contentType": "application/json; charset=utf-8",
            "response": StreamingBody(io.BytesIO(raw), len(raw))}


class ApiTests(unittest.TestCase):
    def setUp(self):
        ctx = SimpleNamespace(get_remaining_time_in_millis=lambda: 28000)
        self.context = ctx
        self.env = patch.dict(os.environ, ENV, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_authorization_is_strong_and_revocation_is_immediate(self):
        kid, secret = encode(bytes(16)), encode(bytes(32))
        row = handlers.attributes({"pk": "KEY#" + kid, "systemId": "source-a", "departments": {"sales"},
                                   "expiresAt": int(time.time()) + 300, "revoked": False,
                                   "digest": hashlib.sha256(bytes(32)).hexdigest()})
        ddb = Mock()
        ddb.get_item.side_effect = [{"Item": row}, {"Item": {**row, "revoked": {"BOOL": True}}}]
        auth_event = {"routeKey": ROUTE, "headers": {"X-Department-Key": f"{kid}.{secret}"}}
        with patch.object(handlers.boto3, "client", return_value=ddb):
            approved = handlers.authorize(auth_event, None)
            self.assertEqual(approved["context"]["departments"], '["sales"]')
            self.assertNotIn(secret, json.dumps(approved))
            self.assertFalse(handlers.authorize(auth_event, None)["isAuthorized"])
            self.assertFalse(handlers.authorize({"routeKey": ROUTE, "headers": {
                "X-Department-Key": f"{kid}.{secret}", "x-department-key": f"{kid}.{secret}"
            }}, None)["isAuthorized"])
        ddb.get_item.assert_called_with(TableName="keys", Key={"pk": {"S": "KEY#" + kid}}, ConsistentRead=True)

    def test_success_launch_failure_and_timeout_each_call_once(self):
        request = event()
        good = {"ok": True, "result": {"answer": "sensitive result"}}
        for expected, failure in (
            (200, None),
            (502, ClientError({"Error": {"Code": "AccessDeniedException"}}, "InvokeAgentRuntime")),
            (504, ReadTimeoutError(endpoint_url="https://example.invalid")),
        ):
            with self.subTest(code=expected):
                sdk = Mock()
                if failure:
                    sdk.invoke_agent_runtime.side_effect = failure
                else:
                    sdk.invoke_agent_runtime.return_value = runtime_response(good)
                with patch.object(handlers.boto3, "client", return_value=sdk) as client:
                    with self.assertLogs(handlers.LOG, level="INFO") as logs:
                        reply = handlers.invoke(request, self.context)
                self.assertEqual(reply["statusCode"], expected)
                self.assertEqual(reply["headers"]["x-request-id"], "gateway-request-id")
                self.assertNotIn("sensitive", "\n".join(logs.output))
                self.assertEqual(sdk.invoke_agent_runtime.call_count, 1)
                self.assertEqual(client.call_args.kwargs["config"].retries["total_max_attempts"], 1)
                if expected == 200:
                    self.assertRegex(json.loads(reply["body"])["conversationId"], r"^[a-f0-9]{32}$")

    def test_conversation_id_is_namespaced_and_raw_session_rejected(self):
        sdk = Mock()
        sdk.invoke_agent_runtime.side_effect = lambda **_: runtime_response(
            {"ok": True, "result": {"answer": "complete"}})
        conv = {"prompt": "message", "conversationId": "a" * 32}
        with patch.object(handlers.boto3, "client", return_value=sdk):
            for req in (event(conv), event(conv), event(conv, "source-b"), event(conv, dep="systems")):
                self.assertEqual(handlers.invoke(req, self.context)["statusCode"], 200)
            self.assertEqual(handlers.invoke(event({**conv, "runtimeSessionId": "untrusted"}), self.context)["statusCode"], 400)
            self.assertEqual(handlers.invoke(event(conv, dep="support"), self.context)["statusCode"], 403)
        calls = [call.kwargs for call in sdk.invoke_agent_runtime.call_args_list]
        sessions = [c["runtimeSessionId"] for c in calls]
        self.assertEqual(sessions[0], sessions[1])
        self.assertEqual(len(set(sessions)), 3)
        self.assertEqual(["arn:sales"] * 3 + ["arn:systems"], [c["agentRuntimeArn"] for c in calls])
        self.assertNotIn("source-a", json.dumps(json.loads(calls[0]["payload"])))

    def test_runtime_conflict_does_not_restart(self):
        sdk = Mock()
        sdk.invoke_agent_runtime.side_effect = ClientError(
            {"Error": {"Code": "ConflictException"}}, "InvokeAgentRuntime")
        with patch.object(handlers.boto3, "client", return_value=sdk):
            self.assertEqual(handlers.invoke(event(), self.context)["statusCode"], 409)
        sdk.invoke_agent_runtime.assert_called_once()
