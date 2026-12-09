"""Gateway authorization, request validation and shared Runtime invocation."""
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import time
import uuid

import boto3
from boto3.dynamodb.types import TypeSerializer
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError, ConnectTimeoutError, ReadTimeoutError

from .contracts import (
    DEPARTMENT, JOB_ROUTE, MAX_PROMPT, MAX_RESULT, PROVIDERS, ROUTE, RUNTIME_BUDGET, SYSTEM, canonical,
    strict_json, text_bytes,
)
from . import jobs
from .proof import decode

LOG = logging.getLogger(__name__)
LOG.setLevel(logging.INFO)
SERIALIZER = TypeSerializer()
CONDITIONAL = "ConditionalCheckFailedException"
KEY_FORMAT = re.compile(r"([A-Za-z0-9_-]{22})\.([A-Za-z0-9_-]{43})")
REQUEST_ID = re.compile(r"[a-zA-Z0-9_+=-]{1,96}")
CONVERSATION_ID = re.compile(r"[a-f0-9]{32}")
# A call limit stopped the agent; the answer is a progress report, not a final answer.
INCOMPLETE = ({"reason": "MODEL_CALL_LIMIT"}, {"reason": "TOOL_CALL_LIMIT"})


def attributes(item):
    return {key: SERIALIZER.serialize(value) for key, value in item.items()}


def header_value(event, name):
    headers = event.get("headers") or {}
    multi = [value for key, values in (event.get("multiValueHeaders") or {}).items()
             if key.lower() == name for value in values]
    if multi and (len(multi) != 1 or multi[0] != next(
            (value for key, value in headers.items() if key.lower() == name), None)):
        return None
    matches = [value for key, value in headers.items() if key.lower() == name]
    if len(matches) != 1 or not isinstance(matches[0], str) or "," in matches[0]:
        return None
    return matches[0]


def route_key(event):
    return f"{event.get('httpMethod', '')} {event.get('resource', '')}"


def authorize(event, _context):
    identity = authorize_key(event)
    return {"principalId": identity.get("systemId", "denied"),
            "policyDocument": {"Version": "2012-10-17", "Statement": [
                {"Action": "execute-api:Invoke", "Effect": "Allow" if identity else "Deny",
                 "Resource": event["methodArn"]}
            ]}, "context": identity}


def authorize_key(event):
    match = KEY_FORMAT.fullmatch(header_value(event, "x-department-key") or "")
    if not match or route_key(event) not in (ROUTE, JOB_ROUTE):
        return {}
    kid, secret = match.groups()
    try:
        if len(decode(kid)) != 16:
            return {}
        digest = hashlib.sha256(decode(secret)).hexdigest()
    except ValueError:
        return {}
    row = boto3.client("dynamodb", config=Config(
        connect_timeout=2, read_timeout=3, retries={"total_max_attempts": 1}
    )).get_item(TableName=os.environ["KEY_TABLE"], Key={"pk": {"S": f"KEY#{kid}"}},
                ConsistentRead=True).get("Item", {})
    system = row.get("systemId", {}).get("S", "")
    departments = row.get("departments", {}).get("SS", [])
    expires = row.get("expiresAt", {}).get("N", "0")
    stored = row.get("digest", {}).get("S", "")
    if (row.get("revoked", {}).get("BOOL") is not False or not expires.isdecimal()
            or int(expires) <= int(time.time()) or not hmac.compare_digest(stored, digest)
            or not SYSTEM.fullmatch(system) or not 1 <= len(departments) <= 10
            or not all(DEPARTMENT.fullmatch(d) for d in departments)):
        return {}
    return {
        "systemId": system, "departments": json.dumps(departments, separators=(",", ":"))
    }


def response(code, body, request_id=None):
    headers = {"content-type": "application/json", "cache-control": "no-store"}
    if request_id:
        headers["x-request-id"] = request_id
        body = {**body, "requestId": request_id}
    return {"statusCode": code, "headers": headers, "body": json.dumps(body, ensure_ascii=True)}


def invoke(event, context):
    request = event.get("requestContext", {})
    native_id = request.get("extendedRequestId", request.get("requestId", ""))
    request_id = native_id if isinstance(native_id, str) and REQUEST_ID.fullmatch(native_id) else uuid.uuid4().hex
    department = (event.get("pathParameters") or {}).get("departmentId", "")
    auth = request.get("authorizer", {})
    system = auth.get("systemId", "")
    try:
        permitted = strict_json(auth.get("departments", "[]"))
    except (TypeError, ValueError, RecursionError):
        permitted = []
    runtimes = strict_json(os.environ["RUNTIMES"])
    route = route_key(event)
    if (route not in (ROUTE, JOB_ROUTE) or not isinstance(system, str) or not SYSTEM.fullmatch(system)
            or not isinstance(department, str) or not DEPARTMENT.fullmatch(department)
            or not isinstance(permitted, list) or department not in permitted
            or department not in runtimes):
        LOG.info("requestId=%s stage=authorization result=FORBIDDEN", request_id)
        return response(403, {"error": "FORBIDDEN"}, request_id)
    if route == JOB_ROUTE:
        job_id = event["pathParameters"].get("jobId")
        if not isinstance(job_id, str) or not jobs.JOB_ID.fullmatch(job_id):
            return response(404, {"error": "JOB_NOT_FOUND"}, request_id)
        try:
            include_events = (event.get("queryStringParameters") or {}).get("includeEvents") == "true"
            return response(*jobs.lookup(department, system, job_id, include_events=include_events), request_id)
        except (BotoCoreError, ClientError):
            LOG.warning("requestId=%s stage=job_lookup result=STORE_UNAVAILABLE", request_id)
            return response(503, {"error": "JOB_STORE_UNAVAILABLE"}, request_id)
    if os.environ["ACCEPTING_REQUESTS"] != "true":
        return response(503, {"error": "INVOCATION_PAUSED"}, request_id)
    try:
        raw = event.get("body", "")
        if not isinstance(raw, str) or len(raw) > 2 * MAX_PROMPT:
            raise ValueError("invalid body size")
        raw = base64.b64decode(raw, validate=True) if event.get("isBase64Encoded") else text_bytes(raw)
        if len(raw) > MAX_PROMPT:
            raise ValueError("invalid body size")
        payload = strict_json(raw)
        if (type(payload) is not dict or not {"prompt"} <= set(payload) <= {"prompt", "conversationId", "provider", "responseMode"}
                or not text_bytes(payload["prompt"]).strip()):
            raise ValueError("invalid body")
        if "conversationId" in payload and (not isinstance(payload["conversationId"], str)
                                             or not CONVERSATION_ID.fullmatch(payload["conversationId"])):
            raise ValueError("invalid conversation ID")
        provider = payload.get("provider", "bedrock")
        mode = payload.get("responseMode", "sync")
        if provider not in PROVIDERS or mode not in ("sync", "stream", "async"):
            raise ValueError("invalid provider or response mode")
    except (ValueError, TypeError, RecursionError):
        LOG.info("requestId=%s department=%s stage=input result=INVALID_REQUEST", request_id, department)
        return response(400, {"error": "INVALID_REQUEST"}, request_id)

    if mode == "async":
        key = header_value(event, "idempotency-key")
        key_present = any(name.lower() == "idempotency-key"
                          for headers in (event.get("headers"), event.get("multiValueHeaders"))
                          for name in headers or {})
        if key_present and (not key or not jobs.IDEMPOTENCY_KEY.fullmatch(key)):
            return response(400, {"error": "INVALID_IDEMPOTENCY_KEY"}, request_id)
        try:
            return response(*jobs.submit(department, system, payload, provider, key), request_id)
        except (BotoCoreError, ClientError):
            LOG.warning("requestId=%s stage=job_submit result=STORE_UNAVAILABLE", request_id)
            return response(503, {"error": "JOB_STORE_UNAVAILABLE"}, request_id)

    now = int(time.time())
    budget = min(RUNTIME_BUDGET, context.get_remaining_time_in_millis() // 1000 - 4)
    if mode == "stream":
        deadline = event.get("streamDeadline")
        if type(deadline) is not int:
            return response(400, {"error": "INVALID_REQUEST"}, request_id)
        budget = min(budget, deadline - now)
    if budget < 4:
        return response(504, {"error": "INVOCATION_DEADLINE"}, request_id)
    if mode == "stream":
        thread_id, envelope = runtime_request(department, system, request_id, payload["prompt"],
                                              now + budget, payload.get("conversationId"), provider)
        return {**response(200, {}, request_id),
                "streamInvocation": {"threadId": thread_id, "arn": runtimes[department], "payload": envelope}}
    return response(*run_request(department, system, runtimes[department], request_id, payload["prompt"],
                                 now + budget, payload.get("conversationId"), provider), request_id)


def runtime_request(department, system, request_id, prompt, deadline, conversation, provider):
    new = conversation is None
    conversation = uuid.uuid4().hex if new else conversation
    identity = [department, system, conversation]
    if provider != "bedrock":
        identity.append(provider)
    session = hashlib.sha256(canonical(identity)).hexdigest()
    payload = {"prompt": prompt, "deadline": deadline, "requestId": request_id, "threadId": conversation,
               "historySession": session, "newConversation": new}
    if provider != "bedrock":
        payload["provider"] = provider
    return conversation, payload


def run_request(department, system, arn, request_id, prompt, deadline, conversation, provider):
    conversation, payload = runtime_request(department, system, request_id, prompt, deadline, conversation, provider)
    LOG.info("requestId=%s department=%s stage=invoke sessionId=%s result=START",
             request_id, department, payload["historySession"])
    try:
        answer = invoke_runtime(arn, payload)
    except (ConnectTimeoutError, ReadTimeoutError, TimeoutError):
        status, outcome = 504, {"error": "RUNTIME_TIMEOUT"}
    except ClientError as exc:
        in_use = exc.response["Error"]["Code"] == "ConflictException"
        status, outcome = ((409, {"error": "CONVERSATION_BUSY"}) if in_use
                           else (502, {"error": "RUNTIME_INVOCATION_FAILED"}))
    except (BotoCoreError, OSError, ValueError, KeyError, TypeError, RecursionError):
        status, outcome = 502, {"error": "OUTCOME_UNKNOWN"}
    else:
        if answer.get("ok") is True:
            status, outcome = 200, {"result": answer["result"], "conversationId": conversation}
        else:
            code = answer["error"]
            status = {"RUNTIME_DEADLINE": 504, "CONVERSATION_NOT_FOUND": 404,
                      "CONVERSATION_CONFLICT": 409, "MODEL_BUDGET_EXCEEDED": 429,
                      "PROVIDER_NOT_ENABLED": 403}.get(code, 502)
            outcome = {"error": code}
    LOG.info("requestId=%s department=%s stage=invoke result=%s", request_id, department,
             outcome.get("error", "SUCCESS"))
    return status, outcome


def run_job(event, context):
    return jobs.run(event, context, run_request)


def invoke_runtime(arn, payload):
    deadline = payload["deadline"]
    remaining = deadline - int(time.time())
    if remaining < 4:
        raise TimeoutError("deadline before invocation")
    runtime = boto3.client("bedrock-agentcore", config=Config(
        connect_timeout=2, read_timeout=remaining - 2, retries={"total_max_attempts": 1}))
    answer = runtime.invoke_agent_runtime(
        agentRuntimeArn=arn, qualifier="DEFAULT", runtimeSessionId=payload["historySession"],
        payload=canonical(payload),
        contentType="application/json", accept="application/json")
    stream = answer["response"]
    try:
        if answer.get("statusCode") != 200 or answer.get("contentType", "").split(";")[0] != "application/json":
            raise ValueError("invalid Runtime response")
        body = bytearray()
        for chunk in stream.iter_chunks(chunk_size=8192):
            body.extend(chunk)
            if int(time.time()) >= deadline:
                raise TimeoutError("Runtime response deadline")
            if len(body) > MAX_RESULT:
                raise ValueError("Runtime response too large")
        value = strict_json(body)
    finally:
        stream.close()
    if type(value) is dict and set(value) == {"ok", "result"} and value["ok"] is True:
        result = value["result"]
        if (type(result) is dict and isinstance(result.get("answer"), str)
                and (set(result) == {"answer"} or (set(result) == {"answer", "incomplete"}
                                                   and result["incomplete"] in INCOMPLETE))):
            return value
    if type(value) is dict and set(value) == {"ok", "error"} and value["ok"] is False:
        if value["error"] in {"INVALID_REQUEST", "RUNTIME_DEADLINE", "UPSTREAM_FAILURE",
                              "CONVERSATION_NOT_FOUND", "CONVERSATION_CONFLICT",
                              "MODEL_BUDGET_EXCEEDED", "MODEL_USAGE_UNAVAILABLE", "PROVIDER_NOT_ENABLED"}:
            return value
    raise ValueError("malformed Runtime response")
