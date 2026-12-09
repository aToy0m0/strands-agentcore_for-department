"use strict";

const { pipeline } = require("node:stream/promises");
const { Readable, addAbortSignal } = require("node:stream");
const { TextDecoder } = require("node:util");
const { LambdaClient, InvokeCommand } = require("@aws-sdk/client-lambda");
const { BedrockAgentCoreClient, InvokeAgentRuntimeCommand } = require("@aws-sdk/client-bedrock-agentcore");
const { transformHttpEventStream, verifyEvents } = require("@ag-ui/client");
const { AGUIError, EventType } = require("@ag-ui/core");
const { EventSchemas } = require("@ag-ui/core/schemas");
const { EventEncoder } = require("@ag-ui/encoder");
const { Observable, defer, lastValueFrom, map, takeWhile, tap } = require("rxjs");

const lambda = new LambdaClient({ maxAttempts: 1 });
const runtime = new BedrockAgentCoreClient({ maxAttempts: 1 });
const MAX_STREAM_BYTES = 512 * 1024;
const ERROR_MESSAGE = "エージェントの実行に失敗しました";
const RUNTIME_ERRORS = new Set([
  "INVALID_REQUEST", "RUNTIME_DEADLINE", "UPSTREAM_FAILURE", "CONVERSATION_NOT_FOUND",
  "CONVERSATION_CONFLICT", "MODEL_BUDGET_EXCEEDED", "MODEL_USAGE_UNAVAILABLE", "PROVIDER_NOT_ENABLED",
]);
// A call-limit stop still ends the run normally with a saved progress report.
const INCOMPLETE_REASONS = new Set(["MODEL_CALL_LIMIT", "TOOL_CALL_LIMIT"]);
// The public stream carries run and message IDs, the visible answer text and fixed codes only.
const RELAYED_FIELDS = {
  [EventType.RUN_STARTED]: ["type", "threadId", "runId"],
  [EventType.TEXT_MESSAGE_START]: ["type", "messageId", "role"],
  [EventType.TEXT_MESSAGE_CONTENT]: ["type", "messageId", "delta"],
  [EventType.TEXT_MESSAGE_END]: ["type", "messageId"],
  [EventType.RUN_FINISHED]: ["type", "threadId", "runId", "result"],
  [EventType.RUN_ERROR]: ["type", "message", "code"],
};
// @ag-ui/client's HttpEventType values; the enum itself is only exported as a type.
const HTTP_HEADERS = "headers";
const HTTP_DATA = "data";

// The kind is logged without the body, field values or SDK messages.
class BridgeError extends Error {
  constructor(kind, message, status) {
    super(message);
    this.kind = kind;
    this.status = status;
  }
}
const fail = (kind, message, status) => { throw new BridgeError(kind, message, status); };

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
  if (result.FunctionError) fail("FUNCTION_ERROR", "Invocation Lambda failed");
  let reply;
  try {
    reply = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(result.Payload));
  } catch {
    fail("JSON", "Invalid invocation Lambda JSON");
  }
  if (reply === null || typeof reply !== "object" || !Number.isInteger(reply.statusCode)
      || typeof reply.body !== "string") {
    fail("EVENT_SHAPE", "Invalid invocation Lambda response");
  }
  return reply;
}

function failure(event, error) {
  const id = event.requestContext?.extendedRequestId ?? event.requestContext?.requestId;
  console.error("Invocation Lambda unavailable", id, errorKind(error), errorStatus(error) ?? "-");
  return {
    statusCode: 502,
    headers: { "content-type": "application/json", "cache-control": "no-store", "x-request-id": id },
    body: JSON.stringify({ error: "OUTCOME_UNKNOWN", requestId: id }),
  };
}

async function invoke(event, context) {
  try {
    return await callInvoke(event, context);
  } catch (error) {
    return failure(event, error);
  }
}

function errorKind(error) {
  if (error instanceof BridgeError) return error.kind;
  if (error?.name === "TimeoutError" || error?.name === "AbortError") return "TIMEOUT";
  if (error?.$metadata?.httpStatusCode) return "UPSTREAM_HTTP";
  // The 1.0.5 parser raises plain errors for invalid envelopes before schema validation.
  if (error instanceof SyntaxError) return "JSON";
  if (error?.name === "ZodError" || error?.message === "Invalid event: the frame is not a JSON object."
      || error?.message === "Invalid event: the frame carries no event type.") return "EVENT_SHAPE";
  if (error instanceof AGUIError) return "EVENT_ORDER";
  return "UNKNOWN";
}

function errorStatus(error) {
  const status = error instanceof BridgeError ? error.status : error?.$metadata?.httpStatusCode;
  return Number.isInteger(status) ? status : undefined;
}

// The SDK parses the Runtime SSE, validates each event with EventSchemas and checks the run lifecycle.
function runtimeEvents(body, contentType) {
  const http = new Observable((subscriber) => {
    subscriber.next({ type: HTTP_HEADERS, status: 200, headers: new Headers({ "content-type": contentType }) });
    let received = 0;
    (async () => {
      for await (const chunk of body) {
        received += chunk.length;
        if (received > MAX_STREAM_BYTES) fail("TOO_LARGE", "Runtime response too large");
        subscriber.next({ type: HTTP_DATA, data: chunk });
      }
      subscriber.complete();
    })().catch((error) => subscriber.error(error));
    return () => body.destroy();
  });
  return defer(() => transformHttpEventStream(http)).pipe(
    // Keep the original fields for the relay allowlist after validating their types.
    tap((event) => EventSchemas.parse(event)),
    verifyEvents(),
  );
}

// The department boundary: only this run's text and lifecycle leave the bridge.
function relayPolicy(threadId, runId) {
  let messages = 0;
  return (event) => {
    const fields = RELAYED_FIELDS[event.type];
    if (!fields || Object.keys(event).some((name) => !fields.includes(name))) {
      fail("EVENT_SHAPE", "Unexpected Runtime event");
    }
    const sameRun = event.threadId === threadId && event.runId === runId;
    if (event.type === EventType.RUN_STARTED && !sameRun) fail("EVENT_SHAPE", "Unexpected Runtime run");
    if (event.type === EventType.TEXT_MESSAGE_START) {
      if (event.role !== "assistant" || event.messageId !== `${runId}:${++messages}`) {
        fail("EVENT_SHAPE", "Unexpected Runtime message");
      }
    }
    if (event.type === EventType.RUN_FINISHED) {
      const incomplete = event.result?.incomplete;
      const result = event.result === undefined || (event.result !== null && typeof event.result === "object"
        && Object.keys(event.result).length === 1
        && incomplete !== null && typeof incomplete === "object" && Object.keys(incomplete).length === 1
        && INCOMPLETE_REASONS.has(incomplete.reason));
      if (!sameRun || !messages || !result) fail("EVENT_SHAPE", "Unexpected Runtime result");
    }
    if (event.type === EventType.RUN_ERROR && (!RUNTIME_ERRORS.has(event.code) || event.message !== ERROR_MESSAGE)) {
      fail("EVENT_SHAPE", "Unexpected Runtime error");
    }
    return event;
  };
}

const terminal = (event) => event.type === EventType.RUN_FINISHED || event.type === EventType.RUN_ERROR;

async function relay({ threadId, arn, payload }, context, send) {
  const runId = payload.requestId;
  let started = false;
  let openMessage;
  let last;
  let body;
  let code = "OUTCOME_UNKNOWN";
  let kind = "MISSING_TERMINAL";
  let status;
  const wait = Math.min(payload.deadline * 1000 + 1000 - Date.now(), context.getRemainingTimeInMillis() - 500);
  const signal = AbortSignal.timeout(Math.max(1, wait));
  const forward = (event) => {
    if (event.type === EventType.RUN_STARTED) started = true;
    if (event.type === EventType.TEXT_MESSAGE_START) openMessage = event.messageId;
    if (event.type === EventType.TEXT_MESSAGE_END) openMessage = undefined;
    send(event);
  };
  try {
    const reply = await runtime.send(new InvokeAgentRuntimeCommand({
      agentRuntimeArn: arn, qualifier: "DEFAULT", runtimeSessionId: payload.historySession,
      contentType: "application/json", accept: "text/event-stream", payload: Buffer.from(JSON.stringify(payload)),
    }), { abortSignal: signal });
    body = reply.response;
    if (reply.statusCode !== 200) fail("UPSTREAM_HTTP", "Unexpected Runtime status", reply.statusCode);
    if (reply.contentType?.split(";")[0].trim().toLowerCase() !== "text/event-stream" || !body) {
      fail("CONTENT_TYPE", "Unexpected Runtime content type", reply.statusCode);
    }
    addAbortSignal(signal, body);
    await lastValueFrom(runtimeEvents(body, reply.contentType).pipe(
      map(relayPolicy(threadId, runId)),
      takeWhile((event) => !terminal(event), true),
      tap((event) => {
        last = event;
        // A Runtime error ends the run below, with the same closing events as a bridge error.
        if (event.type !== EventType.RUN_ERROR) forward(event);
      }),
    ), { defaultValue: undefined });
    if (last?.type === EventType.RUN_FINISHED) return;
    if (last?.type === EventType.RUN_ERROR) {
      code = last.code;
      kind = "RUNTIME_REPORTED";
    }
  } catch (error) {
    kind = signal.aborted ? "TIMEOUT" : errorKind(error);
    status = errorStatus(error);
    if (signal.aborted || error.name === "TimeoutError") code = "RUNTIME_TIMEOUT";
    else if (error.name === "ConflictException") code = "CONVERSATION_BUSY";
    else if (error.$metadata?.httpStatusCode) code = "RUNTIME_INVOCATION_FAILED";
  } finally {
    body?.destroy();
  }
  console.info("Runtime stream ended with error", runId, code, kind, status ?? "-");
  // Every client stream starts with RUN_STARTED and closes an open message before RUN_ERROR.
  if (!started) send({ type: EventType.RUN_STARTED, threadId, runId });
  if (openMessage) send({ type: EventType.TEXT_MESSAGE_END, messageId: openMessage });
  send({ type: EventType.RUN_ERROR, message: ERROR_MESSAGE, code });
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
  const encoder = new EventEncoder();
  const sse = awslambda.HttpResponseStream.from(output, {
    statusCode: 200,
    headers: { ...reply.headers, "content-type": encoder.getContentType() },
  });
  await relay(reply.streamInvocation, context, (event) => sse.write(encoder.encode(event)));
  await new Promise((resolve, reject) => sse.end((error) => (error ? reject(error) : resolve())));
});
