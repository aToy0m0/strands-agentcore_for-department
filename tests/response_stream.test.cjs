const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { once } = require("node:events");
const { join } = require("node:path");
const { PassThrough, Readable } = require("node:stream");
const { test } = require("node:test");
const { pathToFileURL } = require("node:url");
const { runInNewContext } = require("node:vm");

const headers = { "content-type": "application/json", "x-request-id": "request" };
const context = { getRemainingTimeInMillis: () => 28000 };
const request = { body: '{"prompt":"example","responseMode":"stream"}', headers: { "X-Department-Key": "private" } };
const reply = (statusCode, data) => ({ statusCode, headers, body: JSON.stringify(data) });
const plan = () => ({
  ...reply(200, {}),
  streamInvocation: {
    threadId: "thread",
    arn: "arn:sales",
    payload: { requestId: "request", prompt: "example", historySession: "session",
      deadline: Math.floor(Date.now() / 1000) + 23 },
  },
});
const sse = (response) => ({ statusCode: 200, contentType: "text/event-stream", response });
const record = (event) => `data: ${JSON.stringify(event)}\n\n`;

function bridge(invoke, startRuntime) {
  const exports = {};
  const requests = [];
  const runtimeRequests = [];
  runInNewContext(readFileSync("response_stream.js", "utf8"), {
    require: (name) => {
      if (name === "@aws-sdk/client-lambda") return {
        LambdaClient: function () {
          return { send: async ({ Payload }) => {
            const request = JSON.parse(Payload);
            requests.push(request);
            return { Payload: Buffer.from(JSON.stringify(await invoke(request))) };
          } };
        },
        InvokeCommand: function (input) { return input; },
      };
      if (name === "@aws-sdk/client-bedrock-agentcore") return {
        BedrockAgentCoreClient: function () {
          return { send: (input) => {
            runtimeRequests.push(input);
            return startRuntime();
          } };
        },
        InvokeAgentRuntimeCommand: function (input) { return input; },
      };
      return require(name);
    },
    exports, Buffer, AbortSignal, console,
    process: { env: { INVOKE_FUNCTION: "local" } },
    awslambda: {
      streamifyResponse: (handler) => handler,
      HttpResponseStream: { from(output, metadata) { return Object.assign(output, { metadata }); } },
    },
  });
  return { handler: exports.handler, requests, runtimeRequests };
}

function capture(handler, event = request) {
  const output = new PassThrough();
  const chunks = [];
  output.on("data", (chunk) => chunks.push(chunk));
  const finished = handler(event, output, context);
  const text = () => Buffer.concat(chunks).toString();
  return { output, text, finished, events: () => text().trimEnd().split("\n\n").map((part) => JSON.parse(part.slice(6))) };
}

// This is the text/lifecycle subset of the cost-control EventEncoder wire format.
const started = { type: "RUN_STARTED", threadId: "thread", runId: "request" };
const firstMessage = { messageId: "request:1" };
const messageStart = { type: "TEXT_MESSAGE_START", ...firstMessage, role: "assistant" };
const messageEnd = { type: "TEXT_MESSAGE_END", ...firstMessage };
const content = (delta) => ({ type: "TEXT_MESSAGE_CONTENT", ...firstMessage, delta });
const runFinished = { ...started, type: "RUN_FINISHED" };

test("AG-UI text arrives before the Runtime finishes, also across fragmented UTF-8 and SSE boundaries", async () => {
  const runtime = new PassThrough();
  const { handler, requests, runtimeRequests } = bridge(plan, () => sse(runtime));
  const call = capture(handler);
  assert.equal((await once(call.output, "data"))[0].toString(), record(started));
  const delta = Buffer.from(record({ delta: "一" }));
  const split = delta.indexOf(Buffer.from("一")) + 1;
  runtime.write(delta.subarray(0, split));
  runtime.write(delta.subarray(split, -1));
  const seenContent = new Promise((resolve) => call.output.on("data", (chunk) => {
    if (chunk.includes("TEXT_MESSAGE_CONTENT")) resolve();
  }));
  runtime.write(delta.subarray(-1));
  await seenContent;
  assert.deepEqual(call.events(), [started, messageStart, content("一")]);
  assert.equal(runtime.writableEnded, false);
  runtime.end(record({ delta: "\n二" }) + record({ end: true }) + record({ ok: true }));
  await call.finished;
  assert.equal(call.output.metadata.headers["content-type"], "text/event-stream; charset=utf-8");
  assert.deepEqual(call.events(), [started, messageStart, content("一"), content("\n二"), messageEnd, runFinished]);
  assert.equal(requests.length, 1);
  assert.equal(runtimeRequests.length, 1);
  assert.equal(runtimeRequests[0].accept, "text/event-stream");
  assert.equal(runtimeRequests[0].agentRuntimeArn, "arn:sales");
  assert.equal(runtimeRequests[0].runtimeSessionId, "session");
  assert.ok(Number.isInteger(requests[0].streamDeadline));
  assert.doesNotMatch(JSON.stringify(requests), /private/);
});

test("JSON and authorization errors never open a Runtime stream", async () => {
  for (const [event, expected] of [
    [{ body: '{"prompt":"x"}' }, 200],
    [{ body: '{"prompt":"x","responseMode":"async"}' }, 202],
    [request, 403],
  ]) {
    const { handler, requests, runtimeRequests } = bridge(() => reply(expected, { expected }));
    const call = capture(handler, event);
    await call.finished;
    assert.equal(call.output.metadata.statusCode, expected);
    assert.equal(call.output.metadata.headers["content-type"], "application/json");
    assert.deepEqual(JSON.parse(call.text()), { expected });
    assert.equal(requests.length, 1);
    assert.equal(runtimeRequests.length, 0);
  }
});

test("Runtime error, unexpected private data, and unexpected EOF each close text and end the run once", async () => {
  for (const [lastFrame, code] of [
    [record({ error: "MODEL_BUDGET_EXCEEDED" }), "MODEL_BUDGET_EXCEEDED"],
    [record({ reasoningContent: "private" }), "OUTCOME_UNKNOWN"],
    [record({ delta: "truncated" }).slice(0, -1), "OUTCOME_UNKNOWN"],
    ["", "OUTCOME_UNKNOWN"],
  ]) {
    const bytes = Buffer.from(record({ delta: "one" }) + lastFrame);
    const { handler, runtimeRequests } = bridge(plan, () => sse(Readable.from([bytes])));
    const call = capture(handler);
    await call.finished;
    assert.deepEqual(call.events(), [started, messageStart, content("one"), messageEnd,
      { type: "RUN_ERROR", code, message: "エージェントの実行に失敗しました" }]);
    assert.equal(runtimeRequests.length, 1);
    assert.doesNotMatch(call.text(), /private|truncated/);
  }
});

test("messages opened in successive model rounds have distinct IDs and stop at the first terminal record", async () => {
  const body = [{ delta: "one" }, { end: true }, { delta: "two" }, { end: true }, { ok: true }, { ok: true }]
    .map(record).join("");
  const { handler } = bridge(plan, () => sse(Readable.from([Buffer.from(body)])));
  const call = capture(handler);
  await call.finished;
  const second = { messageId: "request:2" };
  assert.deepEqual(call.events(), [started, messageStart, content("one"), messageEnd,
    { ...messageStart, ...second }, { ...content("two"), ...second }, { ...messageEnd, ...second }, runFinished]);
});

const reference = process.env.AG_UI_REFERENCE_PATH;
test("cost-control's error-aware HttpAgent applies emitted text and reports run termination", { skip: !reference }, async () => {
  const adapter = join(reference, "src/components/runtime/run-error-aware-http-agent.ts");
  const { RunErrorAwareHttpAgent } = await import(pathToFileURL(adapter).href);
  for (const failing of [false, true]) {
    const body = record({ delta: "前半" }) + record({ delta: "後半" }) + record({ end: true }) +
      record(failing ? { error: "RUNTIME_DEADLINE" } : { ok: true });
    const { handler } = bridge(plan, () => sse(Readable.from([Buffer.from(body)])));
    const call = capture(handler);
    await call.finished;
    const agent = new RunErrorAwareHttpAgent({
      url: "https://example.invalid", threadId: "thread",
      fetch: async () => new Response(call.text(), { headers: call.output.metadata.headers }),
    });
    const seen = [];
    const errors = [];
    await agent.runAgent({ runId: "request" }, {
      onEvent: ({ event }) => { seen.push(event); },
      onRunFailed: ({ error }) => { errors.push(error.code); },
    });
    assert.equal(agent.messages.at(-1).content, "前半後半");
    assert.equal(seen.at(-1).type, failing ? "RUN_ERROR" : "RUN_FINISHED");
    assert.deepEqual(errors, failing ? ["RUNTIME_DEADLINE"] : []);
  }
});

test("a call-limit report ends the run normally and marks the original request incomplete", async () => {
  const report = "元の依頼は完了していません。";
  const body = [{ delta: "searching" }, { end: true }, { delta: report }, { end: true },
    { incomplete: { reason: "TOOL_CALL_LIMIT" } }, { ok: true }].map(record).join("");
  const { handler } = bridge(plan, () => sse(Readable.from([Buffer.from(body)])));
  const call = capture(handler);
  await call.finished;
  const second = { messageId: "request:2" };
  assert.deepEqual(call.events(), [started, messageStart, content("searching"), messageEnd,
    { ...messageStart, ...second }, { ...content(report), ...second }, { ...messageEnd, ...second },
    { ...runFinished, result: { incomplete: { reason: "TOOL_CALL_LIMIT" } } }]);
});

test("an incomplete marker is accepted only once, after a closed message, with a known reason", async () => {
  for (const frames of [
    [{ incomplete: { reason: "TOOL_CALL_LIMIT" } }, { ok: true }],
    [{ delta: "x" }, { incomplete: { reason: "TOOL_CALL_LIMIT" } }, { end: true }, { ok: true }],
    [{ delta: "x" }, { end: true }, { incomplete: { reason: "OTHER" } }, { ok: true }],
    [{ delta: "x" }, { end: true }, { incomplete: { reason: "TOOL_CALL_LIMIT", detail: "private" } }, { ok: true }],
    [{ delta: "x" }, { end: true }, { incomplete: { reason: "TOOL_CALL_LIMIT" } },
      { incomplete: { reason: "MODEL_CALL_LIMIT" } }, { ok: true }],
  ]) {
    const { handler } = bridge(plan, () => sse(Readable.from([Buffer.from(frames.map(record).join(""))])));
    const call = capture(handler);
    await call.finished;
    const last = call.events().at(-1);
    assert.deepEqual(last, { type: "RUN_ERROR", code: "OUTCOME_UNKNOWN", message: "エージェントの実行に失敗しました" });
    assert.doesNotMatch(call.text(), /private|RUN_FINISHED/);
  }
});
