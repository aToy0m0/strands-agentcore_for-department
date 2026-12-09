import json
import time
import unittest
from unittest.mock import Mock, patch

import httpx
import httpx2

from app import runtime


def events(*items):
    return "".join("data: " + json.dumps(item) + "\n\n" for item in items)


def anthropic_answer():
    items = [
        {"type": "message_start", "message": {"id": "msg_example", "type": "message", "role": "assistant",
            "model": "claude-haiku-5-5", "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 10, "output_tokens": 0}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "complete"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
         "usage": {"output_tokens": 2}},
        {"type": "message_stop"},
    ]
    return "".join(f"event: {item['type']}\n" + events(item) for item in items)


def openai_answer(tool=False):
    base = {"id": "chatcmpl-example", "object": "chat.completion.chunk", "created": 1, "model": "gpt-4o-mini"}
    delta = {"role": "assistant", "content": "complete"}
    finish = "stop"
    if tool:
        delta = {"role": "assistant", "tool_calls": [
            {"index": 0, "id": "call_example", "type": "function", "function": {"name": "search_kb_1", "arguments": "{}"}}]}
        finish = "tool_calls"
    return events(
        {**base, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
        {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
        {**base, "choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}},
    ) + "data: [DONE]\n\n"


class ModelProviderTests(unittest.TestCase):
    def payload(self, provider):
        return {"prompt": "hello", "deadline": int(time.time()) + 20, "requestId": "request-id",
                "threadId": "b" * 32, "historySession": "a" * 64, "newConversation": True, "provider": provider}

    def test_unconfigured_provider_is_rejected_before_accessing_aws(self):
        with patch.object(runtime.boto3, "Session") as session:
            self.assertEqual(runtime.run(self.payload("openai"), {"DEPARTMENT": "sales"}),
                             {"ok": False, "error": "PROVIDER_NOT_ENABLED"})
        session.assert_not_called()

    def test_each_external_sdk_runs_the_department_agent(self):
        gemini = events({"candidates": [{"content": {"role": "model", "parts": [{"text": "complete"}]},
                          "finishReason": "STOP", "index": 0}],
                         "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 2, "totalTokenCount": 12}})
        cases = (
            ("anthropic", "claude-haiku-5-5", "api.anthropic.com", [anthropic_answer()]),
            ("gemini", "gemini-2.5-flash", "generativelanguage.googleapis.com", [gemini]),
            ("openai", "gpt-4o-mini", "api.openai.com", [openai_answer(tool=True), openai_answer()]),
        )
        for provider, model, host, responses in cases:
            with self.subTest(provider=provider):
                self.check_sdk(provider, model, host, responses)

    def check_sdk(self, provider, model, host, responses):
        secret_arn = "arn:aws:secretsmanager:us-east-1:111111111111:secret:example/secret-AbCd12"
        config = {"DEPARTMENT": "sales", "CONVERSATIONS_TABLE": "history", "BUDGET_TABLE": "budget",
                  "KB_ID": "EXAMPLE001", "MODEL_ID": "bedrock",
                  "EXTERNAL_MODELS": json.dumps({provider: {
                      "secretArn": secret_arn, "modelId": model, "rates": {"inputRate": 7, "outputRate": 8},
                  }})}
        secrets = Mock()
        secrets.get_secret_value.return_value = {"SecretString": "fake-api-key"}
        aws = Mock()
        aws.client.side_effect = lambda service, **_: secrets if service == "secretsmanager" else Mock()
        pending = iter(responses)
        http_sdk = httpx if provider == "gemini" else httpx2

        async def send(_client, request, **_kwargs):
            self.assertEqual(request.url.host, host)
            self.assertIn(model, str(request.url) + request.content.decode())
            return http_sdk.Response(200, request=request, headers={"Content-Type": "text/event-stream"},
                                  content=next(pending).encode())

        with (patch.object(runtime.boto3, "Session", return_value=aws),
              patch.object(runtime, "load", return_value=(None, [])),
              patch.object(runtime, "append") as append,
              patch.object(runtime, "assert_can_invoke") as check,
              patch.object(runtime, "record_usage") as record,
              patch.object(runtime, "execute_tool", return_value={"excerpts": ["example"]}) as call_tool,
              patch.object(http_sdk.AsyncClient, "send", autospec=True, side_effect=send) as http):
            chunks = []

            def on_text(text):
                append.assert_not_called()
                chunks.append(text)

            result = runtime.run(self.payload(provider), config, on_text=on_text)
        self.assertEqual(result, {"ok": True, "result": {"answer": "complete"}})
        self.assertEqual(chunks, ["complete", None])
        secrets.get_secret_value.assert_called_once_with(SecretId=secret_arn, VersionStage="AWSCURRENT")
        append.assert_called_once()
        self.assertEqual(http.call_count, len(responses))
        self.assertEqual(check.call_count, len(responses))
        self.assertEqual(record.call_count, len(responses))
        for call in record.call_args_list:
            self.assertEqual(call.args[6], model)
            self.assertEqual(call.args[7]["inputTokens"], 10)
            self.assertEqual(call.args[8], {"inputRate": 7, "outputRate": 8})
        if len(responses) == 2:
            self.assertEqual(call_tool.call_args.args[3:5], ("retrieve", "EXAMPLE001"))
        else:
            call_tool.assert_not_called()
