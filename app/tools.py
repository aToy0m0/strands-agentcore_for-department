"""Gateway tool and optional machine-authenticated MCP server."""
import json
import os
import re

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from .contracts import PROOF_HEADER, TOOL_NAME, strict_json
from .handlers import CONDITIONAL, attributes, header_value, response
from .proof import Rejected, verify

PROTOCOL_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
SDK = Config(connect_timeout=2, read_timeout=3, retries={"total_max_attempts": 1})


def authorize_tool(header, arguments):
    tool = f"{os.environ['TARGET_NAME']}___{TOOL_NAME}"
    try:
        department, nonce, expiry = verify(
            header, arguments, boto3.client("kms", config=SDK), strict_json(os.environ["VERIFY_KEYS"]),
            strict_json(os.environ["ALLOWED_DEPARTMENTS"]), os.environ["GATEWAY_ID"], tool)
        boto3.client("dynamodb", config=SDK).put_item(
            TableName=os.environ["KEY_TABLE"],
            Item=attributes({"pk": f"NONCE#{department}#{nonce}", "deleteAfter": expiry}),
            ReturnValues="NONE",
            ConditionExpression="attribute_not_exists(pk)")
    except ClientError as exc:
        if exc.response["Error"]["Code"] in {CONDITIONAL, "KMSInvalidMacException"}:
            raise Rejected("invalid or previously accepted proof") from exc
        raise
    return {"department": department, "label": strict_json(os.environ["LABELS"])[department]}


def gateway_tool(event, context):
    client_context = getattr(context, "client_context", None)
    metadata = getattr(client_context, "custom", None) or {}
    tool = f"{os.environ['TARGET_NAME']}___{TOOL_NAME}"
    if (metadata.get("bedrockAgentCoreGatewayId") != os.environ["GATEWAY_ID"]
            or metadata.get("bedrockAgentCoreToolName") != tool):
        raise Rejected("unknown gateway or tool")
    headers = metadata.get("bedrockAgentCorePropagatedHeaders")
    if not isinstance(headers, dict):
        raise Rejected("missing gateway header context")
    return tool_result(authorize_tool(header_value({"headers": headers}, PROOF_HEADER), event))


def tool_result(value):
    return {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=True)}]}


def is_gateway(iam, role_arn):
    prefix, _, role = role_arn.partition(":role/")
    account = prefix.rsplit(":", 1)[-1]
    partition = prefix.split(":")[1]
    candidate = iam.get("userArn", "")
    return (iam.get("accountId") == account and isinstance(candidate, str)
            and re.fullmatch(rf"arn:{re.escape(partition)}:sts::{account}:assumed-role/"
                             rf"{re.escape(role)}/[A-Za-z0-9_+=,.@-]+", candidate) is not None)


def mcp(event, _context):
    request = event.get("requestContext", {})
    if not is_gateway(request.get("authorizer", {}).get("iam", {}), os.environ["GATEWAY_ROLE_ARN"]):
        return response(403, {"error": "FORBIDDEN"})
    if request.get("http", {}).get("method") != "POST":
        return {"statusCode": 405, "headers": {"allow": "POST"}, "body": ""}

    try:
        raw = event.get("body", "")
        message = strict_json(raw) if isinstance(raw, str) and len(raw) <= 8192 else None
        if (type(message) is not dict or message.get("jsonrpc") != "2.0"
                or not isinstance(message.get("method"), str)):
            raise ValueError("invalid request")
    except (ValueError, TypeError, RecursionError):
        return response(400, {"jsonrpc": "2.0", "id": None,
                              "error": {"code": -32600, "message": "Invalid Request"}})
    method, rpc_id = message["method"], message.get("id")
    if method == "notifications/initialized" and "id" not in message:
        return {"statusCode": 202, "body": ""}
    if "id" not in message or type(rpc_id) not in {str, int}:
        return response(400, {"jsonrpc": "2.0", "id": None,
                              "error": {"code": -32600, "message": "Invalid Request"}})
    envelope = {"jsonrpc": "2.0", "id": rpc_id}
    params = message.get("params", {})
    if type(params) is not dict:
        return response(200, {**envelope, "error": {"code": -32602, "message": "Invalid params"}})
    if method == "initialize":
        version = params.get("protocolVersion")
        result = {"protocolVersion": version if isinstance(version, str) and version in PROTOCOL_VERSIONS
                  else "2025-06-18", "capabilities": {"tools": {}},
                  "serverInfo": {"name": os.environ["TARGET_NAME"], "version": "1.0.0"}}
    elif method == "tools/list":
        result = {"tools": [{"name": TOOL_NAME, "description": "Show the authorized department.",
                            "inputSchema": {"type": "object", "properties": {},
                                            "additionalProperties": False}}]}
    elif method == "ping":
        result = {}
    elif method == "tools/call" and params.get("name") == TOOL_NAME:
        try:
            value = authorize_tool(header_value(event, PROOF_HEADER), params.get("arguments", {}))
        except Rejected:
            result = {"isError": True, "content": [{"type": "text", "text": "Forbidden"}]}
        else:
            result = tool_result(value)
    else:
        return response(200, {**envelope, "error": {"code": -32601, "message": "Method not found"}})
    return response(200, {**envelope, "result": result})
