"use strict";

const { pipeline } = require("node:stream/promises");
const { Readable, addAbortSignal } = require("node:stream");
const { TextDecoder } = require("node:util");
const { LambdaClient, InvokeCommand } = require("@aws-sdk/client-lambda");
const { BedrockAgentCoreClient, InvokeAgentRuntimeCommand } = require("@aws-sdk/client-bedrock-agentcore");

const lambda = new LambdaClient({ maxAttempts: 1 });
const runtime = new BedrockAgentCoreClient({ maxAttempts: 1 });
const MAX_STREAM_BYTES = 512 * 1024;
const RUNTIME_ERRORS = new Set([
  "INVALID_REQUEST", "RUNTIME_DEADLINE", "UPSTREAM_FAILURE", "CONVERSATION_NOT_FOUND",
  "CONVERSATION_CONFLICT", "MODEL_BUDGET_EXCEEDED", "MODEL_USAGE_UNAVAILABLE", "PROVIDER_NOT_ENABLED",
]);
// A call-limit stop still ends the run normally with a saved progress report.
const INCOMPLETE_REASONS = new Set(["MODEL_CALL_LIMIT", "TOOL_CALL_LIMIT"]);

async function callInvoke(event, context) {
  const { headers, multiValueHeaders, ...request } = event;
  // The authorizer has already consumed the key. Only forward idempotency metadata.
  const retain = (values) => Object.fromEntries(
    Object.entries(values ?? {}).filter(([name]) => name.toLowerCase() === "idempotency-key"),
  );
  const result = await lambda.send(new InvokeCommand({
    FunctionName: process.env.INVOKE_FUNCTION,
    Payload: Buffer.from(JSON.stringify({
      ...request, headers: retain(headers), multiValueHeaders: retain(multiValueHeaders),
    })),
  }), { abortSignal: AbortSignal.timeout(Math.max(1, context.getRemainingTimeInMillis() - 500)) });
  if (result.FunctionError) throw new Error("Invocation Lambda failed");
  const reply = JSON.parse(Buffer.from(result.Payload).toString("utf8"));
  if (!Number.isInteger(reply.statusCode) || typeof reply.body !== "string") {
    throw new Error("Invalid invocation Lambda response");
  }
  return reply;
}

function failure(event) {
  const id = event.requestContext?.extendedRequestId ?? event.requestContext?.requestId;
  console.error("Invocation Lambda unavailable", id);
  return {
    statusCode: 502,
    headers: { "content-type": "application/json", "cache-control": "no-store", "x-request-id": id },
    body: JSON.stringify({ error: "OUTCOME_UNKNOWN", requestId: id }),
  };
}

async function invoke(event, context) {
  try {
    return await callInvoke(event, context);
  } catch {
    return failure(event);
  }
}

const frame = (type, fields) => `data: ${JSON.stringify({ type, ...fields })}\n\n`;

// The Runtime owns this narrower SSE format. Only complete data frames cross
// the bridge, even when AWS splits a UTF-8 character or SSE delimiter.
async function* runtimeFrames(stream) {
  const decoder = new TextDecoder("utf-8", { fatal: true });
  let pending = Buffer.alloc(0);
  let received = 0;
  for await (const chunk of stream) {
    received += chunk.length;
    if (received > MAX_STREAM_BYTES) throw new Error("Runtime response too large");
    pending = Buffer.concat([pending, chunk]);
    let delimiter;
    while ((delimiter = pending.indexOf("\n\n")) !== -1) {
      const line = decoder.decode(pending.subarray(0, delimiter));
      pending = pending.subarray(delimiter + 2);
      if (!line.startsWith("data: ") || line.includes("\n")) throw new Error("Invalid Runtime SSE");
      const record = JSON.parse(line.slice(6));
      if (!record || Object.keys(record).length !== 1) throw new Error("Invalid Runtime event");
      yield record;
    }
  }
  if (pending.length) throw new Error("Truncated Runtime SSE");
}

const isIncomplete = (value) => value !== null && typeof value === "object" && !Array.isArray(value)
  && Object.keys(value).length === 1 && INCOMPLETE_REASONS.has(value.reason);

async function* events({ threadId, arn, payload }, context) {
  const runId = payload.requestId;
  let messageId;
  let message = 0;
  let incomplete;
  let body;
  let failure = "OUTCOME_UNKNOWN";
  const wait = Math.min(payload.deadline * 1000 + 1000 - Date.now(), context.getRemainingTimeInMillis() - 500);
  const signal = AbortSignal.timeout(Math.max(1, wait));
  yield frame("RUN_STARTED", { threadId, runId });
  try {
    const reply = await runtime.send(new InvokeAgentRuntimeCommand({
      agentRuntimeArn: arn, qualifier: "DEFAULT", runtimeSessionId: payload.historySession,
      contentType: "application/json", accept: "text/event-stream", payload: Buffer.from(JSON.stringify(payload)),
    }), { abortSignal: signal });
    body = reply.response;
    if (reply.statusCode !== 200 || reply.contentType?.split(";")[0] !== "text/event-stream" || !body) {
      throw new Error("Unexpected Runtime response");
    }
    addAbortSignal(signal, body);
    for await (const record of runtimeFrames(body)) {
      if (typeof record.delta === "string" && record.delta.length) {
        if (!messageId) {
          messageId = `${runId}:${++message}`;
          yield frame("TEXT_MESSAGE_START", { messageId, role: "assistant" });
        }
        yield frame("TEXT_MESSAGE_CONTENT", { messageId, delta: record.delta });
      } else if (record.end === true && messageId) {
        yield frame("TEXT_MESSAGE_END", { messageId });
        messageId = undefined;
      } else if (!incomplete && !messageId && message && isIncomplete(record.incomplete)) {
        incomplete = { reason: record.incomplete.reason };
      } else if (record.ok === true && !messageId && message) {
        yield frame("RUN_FINISHED", { threadId, runId, ...(incomplete && { result: { incomplete } }) });
        return;
      } else if (RUNTIME_ERRORS.has(record.error)) {
        failure = record.error;
        break;
      } else {
        throw new Error("Unexpected Runtime event");
      }
    }
  } catch (error) {
    if (signal.aborted || error.name === "TimeoutError") failure = "RUNTIME_TIMEOUT";
    else if (error.name === "ConflictException") failure = "CONVERSATION_BUSY";
    else if (error.$metadata?.httpStatusCode) failure = "RUNTIME_INVOCATION_FAILED";
  } finally {
    body?.destroy();
  }
  console.info("Runtime stream ended with error", runId, failure);
  if (messageId) yield frame("TEXT_MESSAGE_END", { messageId });
  yield frame("RUN_ERROR", { code: failure, message: "エージェントの実行に失敗しました" });
}

exports.handler = awslambda.streamifyResponse(async (event, output, context) => {
  const reply = await invoke({ ...event,
    streamDeadline: Math.floor((Date.now() + context.getRemainingTimeInMillis()) / 1000) - 3,
  }, context);
  if (!reply.streamInvocation) {
    const json = awslambda.HttpResponseStream.from(output, {
      statusCode: reply.statusCode, headers: reply.headers,
    });
    await pipeline(Readable.from([reply.body]), json);
    return;
  }
  const sse = awslambda.HttpResponseStream.from(output, {
    statusCode: 200,
    headers: { ...reply.headers, "content-type": "text/event-stream; charset=utf-8" },
  });
  await pipeline(Readable.from(events(reply.streamInvocation, context)), sse);
});
