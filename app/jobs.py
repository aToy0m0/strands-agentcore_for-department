"""Durable, system- and department-scoped asynchronous invocations."""
import hashlib
import logging
import os
import re
import time
import uuid

import boto3
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.config import Config
from botocore.exceptions import ClientError

from .contracts import RUNTIME_BUDGET, canonical, strict_json

LOG = logging.getLogger(__name__)
LOG.setLevel(logging.INFO)
JOB_ID = re.compile(r"[a-f0-9]{32}")
IDEMPOTENCY_KEY = re.compile(r"[a-zA-Z0-9_-]{1,128}")
QUEUE_SECONDS = 60
RETENTION_SECONDS = 86400
SERIALIZER = TypeSerializer()
DESERIALIZER = TypeDeserializer()


def attributes(item):
    return {key: SERIALIZER.serialize(value) for key, value in item.items()}


def store():
    return boto3.client("dynamodb", config=Config(
        connect_timeout=1, read_timeout=2, retries={"mode": "standard", "total_max_attempts": 2}))


def scope(department, system):
    return hashlib.sha256(canonical([department, system])).hexdigest()


def conditional(exc):
    return exc.response["Error"]["Code"] == "ConditionalCheckFailedException"


def submit(department, system, payload, provider, idempotency_key):
    owner = scope(department, system)
    invocation_id = uuid.uuid4().hex
    job_id = (hashlib.sha256(canonical([owner, idempotency_key])).hexdigest()[:32]
              if idempotency_key else invocation_id)
    pk = f"JOB#{owner}#{job_id}"
    now = int(time.time())
    data = {"prompt": payload["prompt"], "provider": provider, "conversationId": payload.get("conversationId")}
    digest = hashlib.sha256(canonical(data)).hexdigest()
    row = {"pk": pk, "state": "queued", "invocationId": invocation_id, "department": department,
           "system": system, "data": data, "digest": digest, "startBy": now + QUEUE_SECONDS,
           "expiresAt": now + RETENTION_SECONDS}
    client, table = store(), os.environ["JOB_TABLE"]
    try:
        client.put_item(TableName=table, Item=attributes(row), ConditionExpression="attribute_not_exists(pk)",
                        ReturnValuesOnConditionCheckFailure="ALL_OLD")
    except ClientError as exc:
        if not conditional(exc):
            raise
        item = exc.response.get("Item", {})
        if item.get("digest", {}).get("S") != digest:
            return 409, {"error": "IDEMPOTENCY_CONFLICT"}
        if int(item["expiresAt"]["N"]) <= now:
            return 409, {"error": "IDEMPOTENCY_KEY_EXPIRED"}
    return 202, {"jobId": job_id}


def lookup(department, system, job_id, *, include_events=False):
    item = store().get_item(TableName=os.environ["JOB_TABLE"], ConsistentRead=True,
                            Key=attributes({"pk": f"JOB#{scope(department, system)}#{job_id}"})).get("Item")
    if not item:
        return 404, {"error": "JOB_NOT_FOUND"}
    row = {key: DESERIALIZER.deserialize(value) for key, value in item.items()}
    now = int(time.time())
    if row["expiresAt"] <= now:
        return 404, {"error": "JOB_NOT_FOUND"}
    state = row["state"]
    result = {"jobId": job_id, "state": state}
    if state in ("succeeded", "incomplete", "failed"):
        result.update({"statusCode": int(row["statusCode"]), **strict_json(row["outcome"]),
                       "invocationId": row["invocationId"]})
    elif state == "queued" and row["startBy"] <= now:
        result.update(state="failed", error="JOB_START_DEADLINE", statusCode=504)
    elif state == "running" and row["runUntil"] <= now:
        result.update(state="failed", error="JOB_OUTCOME_UNKNOWN", statusCode=502,
                      invocationId=row["invocationId"])
    if include_events:
        result["events"] = job_events(job_id, row, result)
    return 200, result


def job_events(job_id, row, result):
    # The ledger's conditional transitions are the durable source of order.
    # A poll always returns the same prefix, including for rows created before SSE support.
    run_id = row["invocationId"]
    run = {"threadId": job_id, "runId": run_id}
    events = [{"type": "RUN_STARTED", **run},
              {"type": "CUSTOM", "name": "department.job.status", "value": {"state": "queued"}}]
    if "runUntil" in row:
        events.append({"type": "CUSTOM", "name": "department.job.status", "value": {"state": "running"}})
    if result["state"] == "succeeded":
        events.append({"type": "RUN_FINISHED", **run})
    elif result["state"] == "incomplete":
        # The run ended normally with a progress report; the original request is not complete.
        events.append({"type": "RUN_FINISHED", **run, "result": {"incomplete": result["result"]["incomplete"]}})
    elif result["state"] == "failed":
        events.append({"type": "RUN_ERROR", "code": result["error"], "message": "ジョブの実行に失敗しました"})
    return [{"eventId": f"{run_id}:{index}", "event": event} for index, event in enumerate(events, 1)]


def run(event, context, run_request):
    client, table = store(), os.environ["JOB_TABLE"]
    runtimes = strict_json(os.environ["RUNTIMES"])
    for record in event["Records"]:
        if record["eventName"] != "INSERT":
            continue
        key = record["dynamodb"]["Keys"]
        now = int(time.time())
        budget = min(RUNTIME_BUDGET, context.get_remaining_time_in_millis() // 1000 - 6)
        if budget < 4:
            raise TimeoutError("insufficient worker time before claim")
        # Claim before any side effect. A lost claim response must never launch inference twice.
        try:
            old = client.update_item(
                TableName=table, Key=key, ConditionExpression="#state = :queued AND startBy > :now",
                UpdateExpression="SET #state = :running, runUntil = :until REMOVE #data",
                ExpressionAttributeNames={"#state": "state", "#data": "data"},
                ExpressionAttributeValues=attributes({
                    ":queued": "queued", ":running": "running", ":now": now, ":until": now + budget + 5}),
                ReturnValues="ALL_OLD",
            )["Attributes"]
        except ClientError as exc:
            if conditional(exc):
                continue
            raise
        job = {name: DESERIALIZER.deserialize(value) for name, value in old.items()}
        invocation_id, department, data = job["invocationId"], job["department"], job["data"]
        if os.environ["ACCEPTING_REQUESTS"] != "true" or department not in runtimes:
            status, outcome = 503, {"error": "INVOCATION_PAUSED"}
        else:
            status, outcome = run_request(department, job["system"], runtimes[department], invocation_id,
                                          data["prompt"], now + budget, data["conversationId"], data["provider"])
        state = "failed" if status != 200 else "incomplete" if "incomplete" in outcome["result"] else "succeeded"
        final = attributes({"state": state, "statusCode": status,
                            "outcome": canonical(outcome).decode("ascii"), "invocationId": invocation_id})
        try:
            client.update_item(
                TableName=table, Key=key,
                ConditionExpression="#state = :running AND invocationId = :id AND runUntil > :now",
                UpdateExpression="SET #state = :finished, statusCode = :status, outcome = :outcome",
                ExpressionAttributeNames={"#state": "state"},
                ExpressionAttributeValues=attributes({
                    ":running": "running", ":now": int(time.time()),
                }) | {":id": final["invocationId"], ":finished": final["state"],
                      ":status": final["statusCode"], ":outcome": final["outcome"]},
                ReturnValuesOnConditionCheckFailure="ALL_OLD",
            )
        except ClientError as exc:
            # A retry may observe the result written by the first attempt.
            stored = exc.response.get("Item", {})
            if conditional(exc) and all(stored.get(key) == value for key, value in final.items()):
                continue
            LOG.error("requestId=%s department=%s stage=job_commit result=STORE_FAILURE", invocation_id, department)
            raise
        except OSError:
            LOG.error("requestId=%s department=%s stage=job_commit result=STORE_FAILURE", invocation_id, department)
            raise
