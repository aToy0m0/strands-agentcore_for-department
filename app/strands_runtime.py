"""Run a department Strands agent within the existing request and budget limits."""
import asyncio
import logging
import re
from contextlib import aclosing, asynccontextmanager
from importlib import import_module

from strands import tool
from strands.hooks import AfterToolCallEvent, BeforeToolsEvent
from strands.models import BedrockModel
from strands.models.model import Model

from agents import build_agent
from .call_limits import (
    REPORT_MODEL_CALLS, REPORT_SYSTEM_PROMPT, CallBudget, fallback_body, report_header, report_request,
)
from .contracts import DEPARTMENT

LOG = logging.getLogger(__name__)
REASONING_MARKERS = tuple(tag for name in ("reasoning", "think", "thinking") for tag in (f"<{name}>", f"</{name}>"))
REASONING_TAG = re.compile("|".join(REASONING_MARKERS), re.IGNORECASE)
TAG_PREFIXES = frozenset(
    tag[:size] for tag in REASONING_MARKERS for size in range(1, len(tag))
)

# SDK diagnostics can include assistant messages and tool output. Application logs use stage and request IDs.
logging.getLogger("strands").setLevel(logging.CRITICAL + 1)


class AnswerText:
    """Suppress reasoning markers delivered within provider text deltas."""

    def __init__(self):
        self.pending = ""
        self.open_tags = []

    def push(self, delta):
        data = self.pending + delta
        start = 0
        visible = []
        for match in REASONING_TAG.finditer(data):
            if not self.open_tags:
                visible.append(data[start:match.start()])
            marker = match[0][1:-1].lower()
            if not marker.startswith("/"):
                self.open_tags.append(marker)
            elif self.open_tags and self.open_tags[-1] == marker[1:]:
                self.open_tags.pop()
            start = match.end()
        tail = data[start:]
        last_tag = tail.rfind("<")
        self.pending = tail[last_tag:] if last_tag >= 0 and tail[last_tag:].lower() in TAG_PREFIXES else ""
        if not self.open_tags:
            visible.append(tail[:len(tail) - len(self.pending)])
        return "".join(visible)

    def finish(self):
        return "" if self.open_tags else self.pending


@asynccontextmanager
async def model_adapter(provider, model_id, max_tokens, session, api_key, bedrock_config, *, streaming=False):
    if provider == "bedrock":
        yield BedrockModel(boto_session=session, boto_client_config=bedrock_config(),
                           model_id=model_id, max_tokens=max_tokens, streaming=streaming,
                           use_native_token_count=False)
        return
    if provider == "anthropic":
        from anthropic import AsyncAnthropic
        from strands.models.anthropic import AnthropicModel

        async with AsyncAnthropic(api_key=api_key, max_retries=0, base_url="https://api.anthropic.com") as client:
            yield AnthropicModel(client=client, model_id=model_id, max_tokens=max_tokens)
        return
    if provider == "gemini":
        from google import genai
        from strands.models.gemini import GeminiModel

        yield GeminiModel(
            model_id=model_id, params={"max_output_tokens": max_tokens},
            client_args={"api_key": api_key, "vertexai": False, "http_options": genai.types.HttpOptions(
                base_url="https://generativelanguage.googleapis.com",
                retry_options=genai.types.HttpRetryOptions(attempts=1),
            )},
        )
        return
    if provider == "openai":
        from strands.models.openai import OpenAIModel

        yield OpenAIModel(model_id=model_id, params={"max_completion_tokens": max_tokens},
                          client_args={"api_key": api_key, "max_retries": 0, "base_url": "https://api.openai.com/v1"})
        return
    raise ValueError("unsupported provider")


class RequestModel(Model):
    """Apply the same deadline, budget and call-limit checks to every inference round."""

    def __init__(self, model_id, adapter, timeout, before_call, after_call, observe, report_timeout=None, *,
                 on_text=None):
        self.config = {"model_id": model_id}
        self.adapter = adapter
        self.timeout = timeout
        self.report_timeout = report_timeout or timeout
        self.before_call = before_call
        self.after_call = after_call
        self.observe = observe
        self.on_text = on_text
        self.budget = CallBudget()
        self.report_calls = 0
        self.calls = 0

    def update_config(self, **model_config):
        self.config.update(model_config)

    def get_config(self):
        return self.config

    async def structured_output(self, *args, **kwargs):
        raise NotImplementedError("the department agent uses tool calls and text responses")

    async def stream(self, messages, tool_specs=None, system_prompt=None, **kwargs):
        # The usage line is built from the counters before this call and is never stored in history.
        status = self.budget.status()
        self.budget.start_model_call()
        system = f"{system_prompt}\n\n{status}" if system_prompt else status
        options = {**kwargs, "system_prompt_content": [{"text": system}]}
        async for event in self.invoke(self.timeout, messages, tool_specs, system, **options):
            yield event

    async def invoke(self, timeout, *args, stream_text=True, **kwargs):
        self.before_call()
        usage = None
        text = AnswerText() if self.on_text is not None and stream_text else None
        had_text = False
        next_block = False
        with self.observe("model"):
            async with asyncio.timeout(timeout()), self.adapter(self.config["max_tokens"]) as model:
                async with aclosing(model.stream(*args, **kwargs)) as events:
                    async for event in events:
                        if "usage" in event.get("metadata", {}):
                            usage = event["metadata"]["usage"]
                        if text is not None:
                            delta = event.get("contentBlockDelta", {}).get("delta", {})
                            if set(delta) == {"text"} and delta["text"]:
                                visible = text.push(("\n" if next_block else "") + delta["text"])
                                if visible:
                                    self.on_text(visible)
                                    had_text = True
                                next_block = False
                            elif had_text and "contentBlockStop" in event:
                                next_block = True
                        yield event
        if text is not None and (tail := text.finish()):
            self.on_text(tail)
            had_text = True
        self.after_call(self.calls, usage)
        self.calls += 1
        if had_text:
            self.on_text(None)

    async def report_text(self, messages):
        """Use the single accounted report slot. No tool specifications are sent."""
        if self.report_calls >= REPORT_MODEL_CALLS:
            raise ValueError("report call limit")
        system = (f"{REPORT_SYSTEM_PROMPT}\n\n{self.budget.stopped_status()}\n"
                  f"Report model calls: {self.report_calls} used of {REPORT_MODEL_CALLS}; "
                  f"{REPORT_MODEL_CALLS - self.report_calls - 1} remaining after this call.")
        self.report_calls += 1
        parts, stop, requested_tool = [], None, False
        # The report is validated as a whole and streamed later together with its header.
        async for event in self.invoke(self.report_timeout, messages, None, system, stream_text=False,
                                       system_prompt_content=[{"text": system}]):
            # Consume usage metadata before discarding invalid output.
            requested_tool |= "toolUse" in event.get("contentBlockStart", {}).get("start", {})
            parts.append(event.get("contentBlockDelta", {}).get("delta", {}).get("text", ""))
            stop = event.get("messageStop", {}).get("stopReason", stop)
        visible = AnswerText()
        text = (visible.push("".join(parts)) + visible.finish()).strip()
        if requested_tool or stop not in {"end_turn", "max_tokens", "stop_sequence"} or not text:
            raise ValueError("invalid report output")
        return text


class ToolBoundary:
    """Validate the whole batch before any configured source is called."""

    def __init__(self, catalog, execute, budget):
        self.catalog = catalog
        self.execute = execute
        self.budget = budget
        self.seen = set()
        self.results = []
        self.failure = None

    def validate(self, event):
        calls = [block["toolUse"] for block in event.message["content"] if "toolUse" in block]
        if not calls:
            raise ValueError("invalid model tool request")
        names, ids = set(), set()
        for call in calls:
            name, tool_id = call["name"], call["toolUseId"]
            if (name not in self.catalog or name in self.seen or name in names or call["input"] != {}
                    or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,64}", tool_id) or tool_id in ids):
                raise ValueError("invalid model tool request")
            names.add(name)
            ids.add(tool_id)
        self.budget.start_tool_round(len(calls))
        self.seen.update(names)

    def make_tool(self, name, operation, value, description):
        @tool(name=name, description=description, inputSchema={
            "type": "object", "properties": {}, "additionalProperties": False,
        })
        def invoke_source():
            try:
                result = self.execute(operation, value)
                self.results.append((name, result))
                return {"status": "success", "content": [{"json": result}]}
            except Exception as exc:
                self.failure = exc
                return {"status": "error", "content": [{"text": "Source operation failed"}]}

        return invoke_source

    def reject_failure(self, event):
        if self.failure is not None:
            raise self.failure
        if isinstance(event.result, Exception) or event.result["status"] == "error":
            raise ValueError("Strands tool execution failed")


def run_agent(department, model, messages, catalog, execute, prompt):
    if not DEPARTMENT.fullmatch(department):
        raise ValueError("invalid Strands agent department")
    module = f"agents.{department}"
    try:
        factory = import_module(module).create_agent
    except ModuleNotFoundError as exc:
        if exc.name != module:
            raise
        # Newly configured departments can use the shared Strands behavior.
        factory = build_agent
    boundary = ToolBoundary(catalog, execute, model.budget)
    tools = [boundary.make_tool(name, *source) for name, source in catalog.items()]
    agent = factory(model, messages, tools)
    agent.hooks.add_callback(BeforeToolsEvent, boundary.validate)
    agent.hooks.add_callback(AfterToolCallEvent, boundary.reject_failure)
    try:
        result = agent(prompt)
    except Exception:
        # Strands may wrap hook and model exceptions; the budget records whether a limit stopped the loop.
        if model.budget.stop_reason is None:
            raise
        return limit_report(model, prompt, model.budget.stop_reason, boundary.results)
    if result.stop_reason not in {"end_turn", "max_tokens", "stop_sequence"}:
        raise ValueError("invalid model stop reason")
    text = AnswerText()
    answer = text.push("\n".join(block["text"] for block in result.message["content"] if "text" in block))
    answer += text.finish()
    if not answer.strip():
        raise ValueError("missing model output")
    return {"answer": answer}


def limit_report(model, prompt, reason, results):
    """Report a stopped request from confirmed results only. Tools are never executed again."""
    header = report_header(reason, results)
    try:
        body, source = asyncio.run(model.report_text(report_request(prompt, reason, results))), "model"
    except Exception as exc:
        body, source = fallback_body(), "fallback"
        LOG.info("stage=limit_report result=FALLBACK error=%s", type(exc).__name__)
    LOG.info("stage=limit_report reason=%s source=%s confirmed=%d", reason, source, len(results))
    answer = f"{header}\n\n{body}"
    if model.on_text is not None:
        # Streaming clients receive the same report as one complete text message.
        model.on_text(answer)
        model.on_text(None)
    return {"answer": answer, "incomplete": {"reason": reason}}
