const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { once } = require("node:events");
const { PassThrough } = require("node:stream");
const { test } = require("node:test");
const { runInNewContext } = require("node:vm");

function bridge(reply) {
  const exports = {};
  const requests = [];
  const client = { send: async ({ Payload }) => {
    const request = JSON.parse(Payload);
    requests.push(request);
    return { Payload: Buffer.from(JSON.stringify(await reply(request))) };
  } };
  runInNewContext(readFileSync("response_stream.js", "utf8"), {
    require: (name) => name === "@aws-sdk/client-lambda" ? {
      LambdaClient: function () { return client; },
      InvokeCommand: function (input) { return input; },
    } : require(name),
    exports, Buffer, AbortSignal, console,
    process: { env: { INVOKE_FUNCTION: "local" } },
    awslambda: {
      streamifyResponse: (handler) => handler,
      HttpResponseStream: { from(output, metadata) { return Object.assign(output, { metadata }); } },
    },
  });
  return { handler: exports.handler, requests };
}

const headers = { "content-type": "application/json", "x-request-id": "request" };
const context = { get_remaining_time_in_millis: () => 28000, getRemainingTimeInMillis: () => 28000 };
const reply = (statusCode, data) => ({ statusCode, headers, body: JSON.stringify(data) });

test("SSE writes started before the shared invocation returns and streams its real final result", async () => {
  let finish;
  const { handler, requests } = bridge((request) => request.streamPreflight ? reply(204, {}) :
    new Promise((resolve) => { finish = resolve; }));
  const output = new PassThrough();
  const first = once(output, "data");
  const frames = [];
  output.on("data", (chunk) => frames.push(chunk.toString()));
  const completion = handler({
    body: '{"prompt":"example","responseMode":"stream"}',
    headers: { "X-Department-Key": "private" },
  }, output, context);
  assert.match((await first)[0].toString(), /^event: started\ndata: {"requestId":"request"}\n\n$/);
  assert.equal(output.metadata.headers["content-type"], "text/event-stream; charset=utf-8");
  finish(reply(200, { result: { answer: "one\ntwo" } }));
  await completion;
  assert.equal(frames.length, 2);
  assert.match(frames[1], /^event: result\ndata: {"result":{"answer":"one\\ntwo"}}\n\n$/);
  assert.equal(requests.length, 2);
  assert.ok(Number.isInteger(requests[1].streamDeadline));
  assert.doesNotMatch(JSON.stringify(requests), /private/);
});

test("JSON and preflight failures retain their status and never enter an SSE stream", async () => {
  for (const [body, expected] of [
    ['{"prompt":"x"}', 200],
    ['{"prompt":"x","responseMode":"async"}', 202],
    ['{"prompt":"x","responseMode":"stream"}', 403],
  ]) {
    const { handler, requests } = bridge(() => reply(expected, { expected }));
    const output = new PassThrough();
    const chunks = [];
    output.on("data", (chunk) => chunks.push(chunk));
    await handler({ body }, output, context);
    assert.equal(output.metadata.statusCode, expected);
    assert.equal(output.metadata.headers["content-type"], "application/json");
    assert.deepEqual(JSON.parse(Buffer.concat(chunks)), { expected });
    assert.equal(requests.length, 1);
  }
});

test("Runtime errors after SSE start are terminal events with the original status", async () => {
  const { handler } = bridge((request) => request.streamPreflight ? reply(204, {}) :
    reply(429, { error: "MODEL_BUDGET_EXCEEDED", requestId: "request" }));
  const output = new PassThrough();
  const chunks = [];
  output.on("data", (chunk) => chunks.push(chunk));
  await handler({ body: '{"responseMode":"stream"}' }, output, context);
  assert.match(Buffer.concat(chunks).toString(),
    /event: invocation_error\ndata: {"error":"MODEL_BUDGET_EXCEEDED","requestId":"request","statusCode":429}/);
});

test("SSE sends an incomplete report in the result event", async () => {
  const report = { answer: "progress", incomplete: { reason: "MODEL_CALL_LIMIT" } };
  const { handler } = bridge((request) => request.streamPreflight ? reply(204, {}) :
    reply(200, { result: report, conversationId: "conversation" }));
  const output = new PassThrough();
  const chunks = [];
  output.on("data", (chunk) => chunks.push(chunk));
  await handler({ body: '{"responseMode":"stream"}' }, output, context);
  const events = Buffer.concat(chunks).toString().trimEnd().split("\n\n");
  assert.equal(events.length, 2);
  const [event, data] = events[1].split("\n");
  assert.equal(event, "event: result");
  assert.deepEqual(JSON.parse(data.slice("data: ".length)), { result: report, conversationId: "conversation" });
});
