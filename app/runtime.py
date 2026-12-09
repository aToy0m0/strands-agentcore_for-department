"""AgentCore HTTP Runtime. The handler loads V2 session credentials on every job."""
import logging
import os
import re
import time
from contextlib import nullcontext
from datetime import datetime, timezone
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.config import Config

from .contracts import MAX_PROMPT, PROOF_HEADER, PROVIDERS, canonical, strict_json, text_bytes
from .history import HistoryConflict, HistoryMissing, append, load
from .call_limits import REPORT_COMMIT_RESERVE
from .budget import BudgetExceeded, InvalidBudgetLimit, UsageUnavailable, assert_can_invoke, month_key, record_usage
from .proof import make
from .strands_runtime import RequestModel, model_adapter, run_agent
from .telemetry import RequestTelemetry

HTTP_MAX = 256 * 1024
MCP_VERSION = "2025-06-18"
LOG = logging.getLogger(__name__)


class Deadline(ValueError):
    """The remaining job budget cannot support another upstream operation."""


def timeout(deadline, cap):
    wait = min(deadline - int(time.time()) - 2, cap)
    if wait < 3:
        raise Deadline("job deadline approaching")
    return wait


def client_config(deadline, cap):
    return Config(connect_timeout=2, read_timeout=timeout(deadline, cap) - 2,
                  retries={"total_max_attempts": 1})


def client(session, service, deadline, cap):
    return session.client(service, config=client_config(deadline, cap))


def mcp_request(session, url, message, deadline, proof=None):
    rpc_id = message.get("id")
    payload = canonical(message)
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "MCP-Protocol-Version": MCP_VERSION}
    if proof:
        headers[PROOF_HEADER] = proof
    request = AWSRequest(method="POST", url=url, data=payload, headers=headers)
    credentials = session.get_credentials().get_frozen_credentials()
    SigV4Auth(credentials, "bedrock-agentcore", session.region_name).add_auth(request)

    # Avoid forwarding the proof or SigV4 header if an endpoint redirects.
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_args, **_kwargs):
            return None

    signed = urllib.request.Request(request.url, data=payload, headers=dict(request.headers))
    opener = urllib.request.build_opener(NoRedirect())
    with opener.open(signed, timeout=timeout(deadline, 4)) as answer:
        if rpc_id is None and answer.status == 202:
            return None
        content_type = answer.headers.get_content_type()
        if content_type == "application/json":
            raw = answer.read(HTTP_MAX + 1)
            if len(raw) > HTTP_MAX:
                raise ValueError("tool output too large")
            result = strict_json(raw)
        elif content_type == "text/event-stream":
            result = read_mcp_events(answer, rpc_id, deadline)
        else:
            raise ValueError("invalid tool content type")
    if result.get("id") != rpc_id or "error" in result or result["result"].get("isError") is True:
        raise ValueError("tool call failed")
    return result["result"]


def department_tool(session, deadline, config, tool):
    url = config["GATEWAY_URL"]
    initialized = mcp_request(session, url, {"jsonrpc": "2.0", "id": uuid.uuid4().hex,
        "method": "initialize", "params": {"protocolVersion": MCP_VERSION, "capabilities": {},
        "clientInfo": {"name": "department-runtime", "version": "1.0.0"}}}, deadline)
    if initialized.get("protocolVersion") != MCP_VERSION:
        raise ValueError("unsupported Gateway protocol")
    mcp_request(session, url, {"jsonrpc": "2.0", "method": "notifications/initialized"}, deadline)
    kms = client(session, "kms", deadline, 4)
    proof = make(kms, config["PROOF_KEY"], config["KEY_GENERATION"], config["DEPARTMENT"],
                 config["GATEWAY_ID"], tool)
    result = mcp_request(session, url, {"jsonrpc": "2.0", "id": uuid.uuid4().hex,
        "method": "tools/call", "params": {"name": tool, "arguments": {}}}, deadline, proof)
    return parse_department(result, config["DEPARTMENT"])


def tool_catalog(config):
    kbs = strict_json(config["KB_IDS"]) if "KB_IDS" in config else [config["KB_ID"]]
    descriptions = strict_json(config.get("KB_DESCRIPTIONS", "{}"))
    files = (strict_json(config["CONTEXT_FILES"]) if "CONTEXT_FILES" in config
             else [config["CONTEXT_FILE"]] if "CONTEXT_FILE" in config else [])
    gateway = strict_json(config.get("TOOLS", "[]"))
    catalog = {}
    for index, kb in enumerate(kbs, 1):
        catalog[f"search_kb_{index}"] = ("retrieve", kb, descriptions.get(kb, "Department reference material"))
    for index, path in enumerate(files, 1):
        catalog[f"read_file_{index}"] = ("s3_mount", path, f"Read department reference file {path.rsplit('/', 1)[-1]}")
    for index, tool in enumerate(gateway, 1):
        catalog[f"department_info_{index}"] = ("tools", tool, f"Get the department name and identifier via {tool}")
    return catalog


def execute_tool(session, deadline, config, operation, value, prompt):
    timeout(deadline, 6)
    if operation == "retrieve":
        response = client(session, "bedrock-agent-runtime", deadline, 6).retrieve(
            knowledgeBaseId=value, retrievalQuery={"text": prompt[:1000]},
            retrievalConfiguration={"vectorSearchConfiguration": {"numberOfResults": 3}})
        return {"excerpts": [item.get("content", {}).get("text", "")[:2000]
                             for item in response.get("retrievalResults", [])[:3]]}
    if operation == "s3_mount":
        with open(value, encoding="utf-8") as file:
            return {"text": file.read(2000)}
    if operation == "tools":
        return department_tool(session, deadline, config, value)
    raise ValueError("unknown tool operation")


def parse_department(result, department):
    value = strict_json(result["content"][0]["text"])
    if (type(value) is not dict or set(value) != {"department", "label"}
            or value["department"] != department or not isinstance(value["label"], str)):
        raise ValueError("invalid department tool result")
    return value


def read_mcp_events(stream, rpc_id, deadline):
    lines = []
    consumed = 0
    while int(time.time()) < deadline:
        line = stream.readline(HTTP_MAX + 1 - consumed)
        consumed += len(line)
        if not line or consumed > HTTP_MAX:
            break
        if line.startswith(b"data:"):
            lines.append(line[5:].lstrip().rstrip(b"\r\n"))
        elif lines and not line.strip():
            event = strict_json(b"\n".join(lines))
            if isinstance(event, dict) and event.get("id") == rpc_id:
                return event
            lines.clear()
    raise ValueError("missing MCP result event")


def run(payload, config=os.environ, *, on_text=None):
    try:
        required = {"prompt", "deadline", "requestId", "historySession", "newConversation"}
        if (type(payload) is not dict or not required <= set(payload) <= required | {"provider"}
                or payload.get("provider", "bedrock") not in PROVIDERS
                or type(payload["newConversation"]) is not bool
                or not isinstance(payload["historySession"], str)
                or not re.fullmatch(r"[a-f0-9]{64}", payload["historySession"])
                or type(payload["deadline"]) is not int or not isinstance(payload["requestId"], str)
                or not re.fullmatch(r"[a-zA-Z0-9_+=-]{1,96}", payload["requestId"])):
            raise ValueError("invalid envelope")
        prompt = payload["prompt"]
        if not text_bytes(prompt).strip() or len(text_bytes(prompt)) > MAX_PROMPT:
            raise ValueError("invalid prompt")
    except (ValueError, TypeError):
        return {"ok": False, "error": "INVALID_REQUEST"}
    deadline = payload["deadline"]
    provider = payload.get("provider", "bedrock")
    request_id = payload["requestId"]
    department = config["DEPARTMENT"]
    stage, outcome, session = "start", "UPSTREAM_FAILURE", None
    otel = RequestTelemetry(config, request_id, department) if config.get("OTEL_LOG_GROUP") else None
    observe = otel.span if otel else lambda _name: nullcontext()
    try:
        timeout(deadline, 23)
        stage = "model_configuration"
        external = None
        if provider != "bedrock":
            external = strict_json(config.get("EXTERNAL_MODELS", "{}")).get(provider)
            if external is None:
                outcome = "PROVIDER_NOT_ENABLED"
                LOG.info("requestId=%s department=%s stage=%s result=%s", request_id, department, stage, outcome)
                return {"ok": False, "error": outcome}
        model_id = external["modelId"] if external is not None else config["MODEL_ID"]
        session = boto3.Session()
        stage = "history_read"
        LOG.info("requestId=%s department=%s stage=%s result=START", request_id, department, stage)
        table = config["CONVERSATIONS_TABLE"]
        partition = department + "#" + payload["historySession"]
        ddb = client(session, "dynamodb", deadline, 5)
        with observe("history_read"):
            previous, turns = load(ddb, table, partition, payload["newConversation"], deadline)
        budget_table = config.get("BUDGET_TABLE")
        if budget_table:
            budget = external["rates"] if external is not None else strict_json(config["BUDGET_SETTINGS"])
        messages = []
        now = int(time.time())
        if previous and previous["expiresAt"] <= now:
            raise HistoryMissing("conversation expired before inference")
        for turn in turns:
            if turn["expiresAt"] > now:
                messages.extend([{"role": "user", "content": [{"text": turn["prompt"]}]},
                                 {"role": "assistant", "content": [{"text": turn["answer"]}]}])
        def before_model():
            nonlocal stage, budget_at, month
            if budget_table:
                stage = "budget_check"
                budget_at = datetime.now(timezone.utc)
                month = month_key(budget_at)
                assert_can_invoke(client(session, "dynamodb", deadline, 5), budget_table, month, department)
            stage = "model"
            LOG.info("requestId=%s department=%s stage=%s result=START", request_id, department, stage)

        def after_model(step, usage):
            nonlocal stage
            if budget_table:
                stage = "budget_record"
                event_id = request_id if step == 0 else f"{request_id}:{step}"
                record_usage(ddb, budget_table, month, department, payload["historySession"], event_id,
                             model_id, usage, budget, budget_at)
            if time.time() >= deadline:
                raise Deadline("Runtime result deadline")

        def execute(operation, value):
            nonlocal stage
            stage = operation
            LOG.info("requestId=%s department=%s stage=%s result=START", request_id, department, stage)
            with observe(operation):
                return execute_tool(session, deadline, config, operation, value, prompt)

        budget_at = month = None
        api_key = None
        if external is not None:
            stage = "provider_credentials"
            with observe(stage):
                secret = client(session, "secretsmanager", deadline, 5).get_secret_value(
                    SecretId=external["secretArn"], VersionStage="AWSCURRENT")
                api_key = secret.get("SecretString")
                if not isinstance(api_key, str) or not 1 <= len(api_key) <= 4096 or not api_key.isascii() \
                        or not api_key.isprintable() or any(char.isspace() for char in api_key):
                    raise ValueError("provider credential must be a plain API key")
        model = RequestModel(
            model_id, lambda token_limit: model_adapter(
                provider, model_id, token_limit, session, api_key, lambda: client_config(deadline, 12),
                streaming=on_text is not None,
            ),
            lambda: timeout(deadline, 12), before_model, after_model, observe,
            report_timeout=lambda: timeout(deadline - REPORT_COMMIT_RESERVE, 8), on_text=on_text,
        )
        result = run_agent(department, model, messages, tool_catalog(config), execute, prompt)
        answer = result["answer"]
        stage = "history_commit"
        LOG.info("requestId=%s department=%s stage=%s result=START", request_id, department, stage)
        with observe("history_commit"):
            append(client(session, "dynamodb", deadline, 4), table, partition, previous, prompt, answer, deadline)
        # A limit report is stored as the turn's answer so a follow-up can continue from it.
        outcome = "INCOMPLETE" if "incomplete" in result else "SUCCESS"
        LOG.info("requestId=%s department=%s stage=complete result=%s", request_id, department, outcome)
        return {"ok": True, "result": result}
    except (Deadline, TimeoutError):
        LOG.info("requestId=%s department=%s stage=%s result=RUNTIME_DEADLINE", request_id, department, stage)
        outcome = "RUNTIME_DEADLINE"
        return {"ok": False, "error": outcome}
    except (BudgetExceeded, UsageUnavailable) as exc:
        code = "MODEL_BUDGET_EXCEEDED" if isinstance(exc, BudgetExceeded) else "MODEL_USAGE_UNAVAILABLE"
        LOG.info("requestId=%s department=%s stage=%s result=%s", request_id, department, stage, code)
        outcome = code
        return {"ok": False, "error": code}
    except InvalidBudgetLimit as exc:
        LOG.info("requestId=%s department=%s stage=budget_check result=INVALID_BUDGET_LIMIT key=%s",
                 request_id, department, exc)
        return {"ok": False, "error": outcome}
    except (HistoryMissing, HistoryConflict) as exc:
        code = "CONVERSATION_NOT_FOUND" if isinstance(exc, HistoryMissing) else "CONVERSATION_CONFLICT"
        LOG.info("requestId=%s department=%s stage=%s result=%s", request_id, department, stage, code)
        outcome = code
        return {"ok": False, "error": code}
    except Exception:
        # The authenticated caller receives a stable code. SDK errors can contain sensitive data.
        LOG.info("requestId=%s department=%s stage=%s result=UPSTREAM_FAILURE", request_id, department, stage)
        return {"ok": False, "error": outcome}
    finally:
        if otel:
            otel.finish(session, outcome)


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
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        # HTTP/1.0 uses connection close to delimit this response.
        self.end_headers()
        disconnected = False

        def send(event):
            nonlocal disconnected
            if not disconnected:
                try:
                    self.wfile.write(b"data: " + canonical(event) + b"\n\n")
                    self.wfile.flush()
                except OSError:
                    # Finish inference accounting and the history write after client disconnect.
                    disconnected = True

        result = run(payload, on_text=lambda text: send({"end": True} if text is None else {"delta": text}))
        if result["ok"] and "incomplete" in result["result"]:
            send({"incomplete": result["result"]["incomplete"]})
        send({"ok": True} if result["ok"] else {"error": result["error"]})


def main():
    logging.basicConfig(level=logging.INFO)
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()


if __name__ == "__main__":
    main()
