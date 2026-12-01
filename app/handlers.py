"""HTTP REQUEST authorization and synchronous invocation."""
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
    DEPARTMENT, MAX_PROMPT, MAX_RESULT, ROUTE, RUNTIME_BUDGET, SYSTEM, canonical, strict_json, text_bytes,
)
from .proof import decode

LOG = logging.getLogger(__name__)
LOG.setLevel(logging.INFO)
SERIALIZER = TypeSerializer()
CONDITIONAL = "ConditionalCheckFailedException"
KEY_FORMAT = re.compile(r"([A-Za-z0-9_-]{22})\.([A-Za-z0-9_-]{43})")
REQUEST_ID = re.compile(r"[a-zA-Z0-9_+=-]{1,96}")
CONVERSATION_ID = re.compile(r"[a-f0-9]{32}")


def attributes(item):
    return {key: SERIALIZER.serialize(value) for key, value in item.items()}


def header_value(event, name):
    headers = event.get("headers") or {}
    matches = [value for key, value in headers.items() if key.lower() == name]
    if len(matches) != 1 or not isinstance(matches[0], str) or "," in matches[0]:
        return None
    return matches[0]


def authorize(event, _context):
    denied = {"isAuthorized": False}
    match = KEY_FORMAT.fullmatch(header_value(event, "x-department-key") or "")
    if not match or event.get("routeKey") != ROUTE:
        return denied
    kid, secret = match.groups()
    try:
        if len(decode(kid)) != 16:
            return denied
        digest = hashlib.sha256(decode(secret)).hexdigest()
    except ValueError:
        return denied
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
        return denied
    return {"isAuthorized": True, "context": {
        "systemId": system, "departments": json.dumps(departments, separators=(",", ":"))
    }}


def response(code, body, request_id=None):
    headers = {"content-type": "application/json", "cache-control": "no-store"}
    if request_id:
        headers["x-request-id"] = request_id
        body = {**body, "requestId": request_id}
    return {"statusCode": code, "headers": headers, "body": json.dumps(body, ensure_ascii=True)}


def invoke(event, context):
    request = event.get("requestContext", {})
    native_id = request.get("requestId", "")
    request_id = native_id if isinstance(native_id, str) and REQUEST_ID.fullmatch(native_id) else uuid.uuid4().hex
    department = (event.get("pathParameters") or {}).get("departmentId", "")
    auth = request.get("authorizer", {}).get("lambda", {})
    system = auth.get("systemId", "")
    try:
        permitted = strict_json(auth.get("departments", "[]"))
    except (TypeError, ValueError, RecursionError):
        permitted = []
    runtimes = strict_json(os.environ["RUNTIMES"])
    if (event.get("routeKey") != ROUTE or not isinstance(system, str) or not SYSTEM.fullmatch(system)
            or not isinstance(department, str) or not DEPARTMENT.fullmatch(department)
            or not isinstance(permitted, list) or department not in permitted
            or department not in runtimes):
        LOG.info("requestId=%s stage=authorization result=FORBIDDEN", request_id)
        return response(403, {"error": "FORBIDDEN"}, request_id)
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
        if (type(payload) is not dict or not {"prompt"} <= set(payload) <= {"prompt", "conversationId"}
                or not text_bytes(payload["prompt"]).strip()):
            raise ValueError("invalid body")
        if "conversationId" in payload and (not isinstance(payload["conversationId"], str)
                                             or not CONVERSATION_ID.fullmatch(payload["conversationId"])):
            raise ValueError("invalid conversation ID")
    except (ValueError, TypeError, RecursionError):
        LOG.info("requestId=%s department=%s stage=input result=INVALID_REQUEST", request_id, department)
        return response(400, {"error": "INVALID_REQUEST"}, request_id)

    budget = min(RUNTIME_BUDGET, context.get_remaining_time_in_millis() // 1000 - 4)
    if budget < 4:
        return response(504, {"error": "INVOCATION_DEADLINE"}, request_id)
    new = "conversationId" not in payload
    conversation = uuid.uuid4().hex if new else payload["conversationId"]
    session = hashlib.sha256(canonical([department, system, conversation])).hexdigest()
    deadline = int(time.time()) + budget
    LOG.info("requestId=%s department=%s stage=invoke sessionId=%s result=START",
             request_id, department, session)
    try:
        answer = invoke_runtime(runtimes[department], session, request_id, payload["prompt"], deadline, new)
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
                      "CONVERSATION_CONFLICT": 409, "MODEL_BUDGET_EXCEEDED": 429}.get(code, 502)
            outcome = {"error": code}
    LOG.info("requestId=%s department=%s stage=invoke result=%s", request_id, department,
             outcome.get("error", "SUCCESS"))
    return response(status, outcome, request_id)


def invoke_runtime(arn, session, request_id, prompt, deadline, new):
    remaining = deadline - int(time.time())
    if remaining < 4:
        raise TimeoutError("deadline before invocation")
    runtime = boto3.client("bedrock-agentcore", config=Config(
        connect_timeout=2, read_timeout=remaining - 2, retries={"total_max_attempts": 1}))
    answer = runtime.invoke_agent_runtime(
        agentRuntimeArn=arn, qualifier="DEFAULT", runtimeSessionId=session,
        payload=canonical({"prompt": prompt, "deadline": deadline, "requestId": request_id,
                           "historySession": session, "newConversation": new}),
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
        if type(result) is dict and set(result) == {"answer"} and isinstance(result["answer"], str):
            return value
    if type(value) is dict and set(value) == {"ok", "error"} and value["ok"] is False:
        if value["error"] in {"INVALID_REQUEST", "RUNTIME_DEADLINE", "UPSTREAM_FAILURE",
                              "CONVERSATION_NOT_FOUND", "CONVERSATION_CONFLICT",
                              "MODEL_BUDGET_EXCEEDED", "MODEL_USAGE_UNAVAILABLE"}:
            return value
    raise ValueError("malformed Runtime response")
