"use strict";

const { pipeline } = require("node:stream/promises");
const { Readable } = require("node:stream");
// This bridge streams the HTTP response. The Python invocation owns validation
// and executes the same department Runtime used by HTTP API clients and jobs.
const { LambdaClient, InvokeCommand } = require("@aws-sdk/client-lambda");

const lambda = new LambdaClient({ maxAttempts: 1 });

function selectedMode(event) {
  if (typeof event.body !== "string" || event.body.length > 64 * 1024) return undefined;
  try {
    const body = event.isBase64Encoded ? Buffer.from(event.body, "base64").toString("utf8") : event.body;
    return JSON.parse(body)?.responseMode;
  } catch (error) {
    if (error instanceof SyntaxError) return undefined;
    throw error;
  }
}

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

const frame = (type, data) => `event: ${type}\ndata: ${data}\n\n`;

exports.handler = awslambda.streamifyResponse(async (event, output, context) => {
  const stream = selectedMode(event) === "stream";
  const reply = await invoke({ ...event, streamPreflight: stream }, context);
  if (!stream || reply.statusCode !== 204) {
    const json = awslambda.HttpResponseStream.from(output, {
      statusCode: reply.statusCode, headers: reply.headers,
    });
    await pipeline(Readable.from([reply.body]), json);
    return;
  }
  const requestId = reply.headers["x-request-id"];
  const sse = awslambda.HttpResponseStream.from(output, {
    statusCode: 200,
    headers: { ...reply.headers, "content-type": "text/event-stream; charset=utf-8" },
  });
  async function* events() {
    yield frame("started", JSON.stringify({ requestId }));
    const result = await invoke({ ...event, streamPreflight: false,
      streamDeadline: Math.floor((Date.now() + context.getRemainingTimeInMillis()) / 1000) - 3 }, context);
    if (result.statusCode === 200) {
      yield frame("result", result.body);
    } else {
      yield frame("invocation_error", JSON.stringify({ ...JSON.parse(result.body), statusCode: result.statusCode }));
    }
  }
  await pipeline(Readable.from(events()), sse);
});
