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
from .contracts import DEPARTMENT

MAX_TOOL_ROUNDS = 2
MAX_TOOL_CALLS = 5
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
    """Apply the same deadline and budget checks to every inference round."""

    def __init__(self, model_id, adapter, timeout, before_call, after_call, observe, *, on_text=None):
        self.config = {"model_id": model_id}
        self.adapter = adapter
        self.timeout = timeout
        self.before_call = before_call
        self.after_call = after_call
        self.observe = observe
        self.on_text = on_text
        self.calls = 0

    def update_config(self, **model_config):
        self.config.update(model_config)

    def get_config(self):
        return self.config

    async def structured_output(self, *args, **kwargs):
        raise NotImplementedError("the department agent uses tool calls and text responses")

    async def stream(self, *args, **kwargs):
        if self.calls > MAX_TOOL_ROUNDS:
            raise ValueError("model execution limit")
        self.before_call()
        usage = None
        text = AnswerText() if self.on_text is not None else None
        had_text = False
        next_block = False
        with self.observe("model"):
            async with asyncio.timeout(self.timeout()), self.adapter(self.config["max_tokens"]) as model:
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


class ToolBoundary:
    """Validate the whole batch before any configured source is called."""

    def __init__(self, catalog, execute):
        self.catalog = catalog
        self.execute = execute
        self.seen = set()
        self.rounds = 0
        self.failure = None

    def validate(self, event):
        calls = [block["toolUse"] for block in event.message["content"] if "toolUse" in block]
        if self.rounds >= MAX_TOOL_ROUNDS or not calls or len(self.seen) + len(calls) > MAX_TOOL_CALLS:
            raise ValueError("tool execution limit")
        names, ids = set(), set()
        for call in calls:
            name, tool_id = call["name"], call["toolUseId"]
            if (name not in self.catalog or name in self.seen or name in names or call["input"] != {}
                    or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,64}", tool_id) or tool_id in ids):
                raise ValueError("invalid model tool request")
            names.add(name)
            ids.add(tool_id)
        self.rounds += 1
        self.seen.update(names)

    def make_tool(self, name, operation, value, description):
        @tool(name=name, description=description, inputSchema={
            "type": "object", "properties": {}, "additionalProperties": False,
        })
        def invoke_source():
            try:
                result = self.execute(operation, value)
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
    boundary = ToolBoundary(catalog, execute)
    tools = [boundary.make_tool(name, *source) for name, source in catalog.items()]
    agent = factory(model, messages, tools)
    agent.hooks.add_callback(BeforeToolsEvent, boundary.validate)
    agent.hooks.add_callback(AfterToolCallEvent, boundary.reject_failure)
    result = agent(prompt)
    if result.stop_reason not in {"end_turn", "max_tokens", "stop_sequence"}:
        raise ValueError("invalid model stop reason")
    text = AnswerText()
    answer = text.push("\n".join(block["text"] for block in result.message["content"] if "text" in block))
    answer += text.finish()
    if not answer.strip():
        raise ValueError("missing model output")
    return answer
