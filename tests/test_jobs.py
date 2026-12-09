import json
import os
import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock, patch

from botocore.exceptions import ClientError

from app import handlers, jobs
from app.contracts import JOB_ROUTE
from test_api import ENV, event, runtime_response


def fail(operation, item=None):
    error = {"Error": {"Code": "ConditionalCheckFailedException"}}
    if item:
        error["Item"] = deepcopy(item)
    return ClientError(error, operation)


class Ledger:
    """Stateful test double for the conditional writes used by the job ledger."""

    def __init__(self):
        self.rows = {}
        self.fail_commit = False

    def put_item(self, *, Item, ConditionExpression, **_):
        assert ConditionExpression == "attribute_not_exists(pk)"
        pk = Item["pk"]["S"]
        if pk in self.rows:
            raise fail("PutItem", self.rows[pk])
        self.rows[pk] = deepcopy(Item)

    def get_item(self, *, Key, ConsistentRead, **_):
        assert ConsistentRead
        item = self.rows.get(Key["pk"]["S"])
        return {"Item": deepcopy(item)} if item else {}

    def update_item(self, *, Key, ConditionExpression, ExpressionAttributeValues, **_):
        row = self.rows[Key["pk"]["S"]]
        attrs = ExpressionAttributeValues
        now = int(attrs[":now"]["N"])
        if ":queued" in attrs:
            assert ConditionExpression == "#state = :queued AND startBy > :now"
            if row["state"] != attrs[":queued"] or int(row["startBy"]["N"]) <= now:
                raise fail("UpdateItem")
            old = deepcopy(row)
            row.update(state=attrs[":running"], runUntil=attrs[":until"])
            del row["data"]
            return {"Attributes": old}
        assert ConditionExpression == "#state = :running AND invocationId = :id AND runUntil > :now"
        if self.fail_commit:
            raise ClientError({"Error": {"Code": "InternalServerError"}}, "UpdateItem")
        if row["state"] != attrs[":running"] or row["invocationId"] != attrs[":id"] or int(row["runUntil"]["N"]) <= now:
            raise fail("UpdateItem")
        row.update(state=attrs[":finished"], statusCode=attrs[":status"], outcome=attrs[":outcome"])
        return {}


class JobsTests(unittest.TestCase):
    def setUp(self):
        self.context = SimpleNamespace(get_remaining_time_in_millis=lambda: 32000)
        self.ledger = Ledger()
        self.now = 1000
        self.sdk = Mock()
        self.sdk.invoke_agent_runtime.side_effect = lambda **_: runtime_response(
            {"ok": True, "result": {"answer": "private result"}})
        for patcher in (
            patch.dict(os.environ, {**ENV, "JOB_TABLE": "jobs"}, clear=True),
            patch.object(jobs.time, "time", side_effect=lambda: self.now),
            patch.object(jobs, "store", return_value=self.ledger),
            patch.object(handlers.boto3, "client", return_value=self.sdk),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def submit(self, *, prompt="test", dep="sales", system="source-a", key="same-key"):
        conv = {"prompt": prompt, "conversationId": "a" * 32, "provider": "openai", "responseMode": "async"}
        request = event(conv, system=system, dep=dep)
        request["headers"] = {"Idempotency-Key": key}
        result = handlers.invoke(request, self.context)
        return result["statusCode"], json.loads(result["body"])

    def poll(self, job_id, *, dep="sales", system="source-a", include_events=False):
        request = event(dep=dep, system=system, route=JOB_ROUTE)
        request["pathParameters"]["jobId"] = job_id
        if include_events:
            request["queryStringParameters"] = {"includeEvents": "true"}
        result = handlers.invoke(request, self.context)
        return result["statusCode"], json.loads(result["body"])

    def delivery(self):
        pk = next(iter(self.ledger.rows))
        return {"Records": [{"eventName": "INSERT", "dynamodb": {"Keys": jobs.attributes({"pk": pk})}}]}

    def test_acceptance_duplicate_delivery_and_same_department_model_and_session(self):
        code, body = self.submit()
        job_id = body["jobId"]
        self.assertEqual(code, 202)
        self.assertEqual(self.submit()[1]["jobId"], job_id)
        self.assertEqual(self.submit(prompt="different")[0], 409)
        self.assertEqual(len(self.ledger.rows), 1)
        self.sdk.invoke_agent_runtime.assert_not_called()
        self.assertNotIn("events", self.poll(job_id)[1])
        accepted = self.poll(job_id, include_events=True)[1]["events"]
        self.assertEqual([item["event"]["type"] for item in accepted], ["RUN_STARTED", "CUSTOM"])
        handlers.run_job(self.delivery(), self.context)
        handlers.run_job(self.delivery(), self.context)
        self.sdk.invoke_agent_runtime.assert_called_once()
        result = self.poll(job_id, include_events=True)[1]
        self.assertEqual((result["state"], result["result"]), ("succeeded", {"answer": "private result"}))
        self.assertNotIn("data", next(iter(self.ledger.rows.values())))
        replay = result["events"]
        self.assertEqual(replay[:2], accepted)
        self.assertEqual(replay, self.poll(job_id, include_events=True)[1]["events"])
        start, queued, running, finished = [item["event"] for item in replay]
        self.assertEqual((start["threadId"], start["runId"]), (job_id, result["invocationId"]))
        self.assertEqual((queued["value"]["state"], running["value"]["state"]), ("queued", "running"))
        self.assertEqual(finished, {**start, "type": "RUN_FINISHED"})
        self.assertEqual(len({item["eventId"] for item in replay}), 4)
        self.assertNotIn("private result", json.dumps(replay))
        stream = event({"prompt": "test", "conversationId": "a" * 32, "provider": "openai",
                        "responseMode": "stream"})
        stream["streamDeadline"] = self.now + 23
        plan = handlers.invoke(stream, self.context)["streamInvocation"]
        self.assertEqual(handlers.invoke(event({"prompt": "test", "conversationId": "a" * 32,
                                                "provider": "openai"}), self.context)["statusCode"], 200)
        calls = [call.kwargs for call in self.sdk.invoke_agent_runtime.call_args_list]
        self.assertEqual({call["agentRuntimeArn"] for call in calls}, {"arn:sales"})
        self.assertEqual(len({call["runtimeSessionId"] for call in calls}), 1)
        self.assertEqual(plan["payload"]["historySession"], calls[0]["runtimeSessionId"])
        self.assertEqual({json.loads(call["payload"])["provider"] for call in calls}, {"openai"})
        for forbidden in (self.poll(job_id, system="source-b", include_events=True),
                          self.poll(job_id, dep="systems", include_events=True)):
            self.assertEqual(forbidden[0], 404)
            self.assertNotIn("private result", json.dumps(forbidden))
            self.assertNotIn("events", forbidden[1])
        self.assertEqual(self.poll(job_id, dep="support", include_events=True)[0], 403)

    def test_expired_queue_never_starts_and_expired_result_is_hidden_before_ttl_removal(self):
        _, body = self.submit()
        self.now += jobs.QUEUE_SECONDS
        handlers.run_job(self.delivery(), self.context)
        self.sdk.invoke_agent_runtime.assert_not_called()
        result = self.poll(body["jobId"], include_events=True)[1]
        self.assertEqual(result["error"], "JOB_START_DEADLINE")
        self.assertEqual([item["event"]["type"] for item in result["events"]], ["RUN_STARTED", "CUSTOM", "RUN_ERROR"])
        self.assertEqual(result["events"][-1]["event"]["code"], "JOB_START_DEADLINE")
        self.now += jobs.RETENTION_SECONDS
        self.assertEqual(self.poll(body["jobId"], include_events=True)[0], 404)
        self.assertEqual(self.submit()[0], 409)

    def test_lost_result_write_cannot_repeat_inference(self):
        _, body = self.submit()
        self.ledger.fail_commit = True
        with self.assertRaises(ClientError):
            handlers.run_job(self.delivery(), self.context)
        handlers.run_job(self.delivery(), self.context)
        running = self.poll(body["jobId"], include_events=True)[1]
        self.assertEqual(running["state"], "running")
        self.now += 30
        expired = self.poll(body["jobId"], include_events=True)[1]
        self.assertEqual(expired["error"], "JOB_OUTCOME_UNKNOWN")
        self.assertEqual(expired["events"][:-1], running["events"])
        self.assertEqual(expired["events"][-1]["event"]["type"], "RUN_ERROR")
        self.sdk.invoke_agent_runtime.assert_called_once()

    def test_pause_keeps_status_readable_and_stops_new_execution(self):
        _, body = self.submit()
        with patch.dict(os.environ, {"ACCEPTING_REQUESTS": "false"}):
            self.assertEqual(self.submit()[0], 503)
            handlers.run_job(self.delivery(), self.context)
            self.assertEqual(self.poll(body["jobId"])[1]["error"], "INVOCATION_PAUSED")
        self.sdk.invoke_agent_runtime.assert_not_called()


class JobEventFormatTests(unittest.TestCase):
    """The replayed events are the ag-ui-protocol serialization of the same events."""

    def test_every_terminal_state_replays_sdk_valid_events(self):
        from ag_ui.core import Event
        from pydantic import TypeAdapter

        adapter = TypeAdapter(Event)
        row = {"invocationId": "invocation", "runUntil": 1}
        for result in ({"state": "running"}, {"state": "succeeded"},
                       {"state": "incomplete", "result": {"incomplete": {"reason": "MODEL_CALL_LIMIT"}}},
                       {"state": "failed", "error": "RUNTIME_TIMEOUT"}):
            with self.subTest(state=result["state"]):
                for item in jobs.job_events("job", row, result):
                    event = item["event"]
                    self.assertEqual(adapter.validate_python(event).model_dump(mode="json", by_alias=True), event)
