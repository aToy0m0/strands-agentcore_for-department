const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { once } = require("node:events");
const { join } = require("node:path");
const { PassThrough, Readable } = require("node:stream");
const { test } = require("node:test");
const { pathToFileURL } = require("node:url");
const { compileFunction } = require("node:vm");
const { HttpAgent } = require("@ag-ui/client");
const { buildBridge } = require("../scripts/build-bridge.cjs");

// The tests run the bundle that package_lambda.py puts in the Lambda ZIP.
const bundle = readFileSync(buildBridge(), "utf8");
const headers = { "content-type": "application/json", "x-request-id": "request" };
const context = { getRemainingTimeInMillis: () => 28000 };
const request = { body: '{"prompt":"example","responseMode":"stream"}', headers: { "X-Department-Key": "private" } };
const reply = (statusCode, data) => ({ statusCode, headers, body: JSON.stringify(data) });
const plan = () => ({
  ...reply(200, {}),
  streamInvocation: {
    threadId: "thread",
    arn: "arn:sales",
    payload: { requestId: "request", threadId: "thread", prompt: "example", historySession: "session",
      deadline: Math.floor(Date.now() / 1000) + 23 },
  },
});
const sse = (response) => ({ statusCode: 200, contentType: "text/event-stream", response });
// The Runtime writes ag_ui.encoder.EventEncoder output: one compact JSON event per data line.
const record = (event) => `data: ${JSON.stringify(event)}\n\n`;
const body = (events) => () => sse(Readable.from([Buffer.from(events.map(record).join(""))]));

function bridge(invoke, startRuntime) {
  const module = { exports: {} };
  const requests = [];
  const runtimeRequests = [];
  const logs = [];
  const log = (...values) => logs.push(values.join(" "));
  const fakeRequire = (name) => {
    if (name === "@aws-sdk/client-lambda") return {
      LambdaClient: function () {
        return { send: async ({ Payload }) => {
          const request = JSON.parse(Payload);
          requests.push(request);
          const value = await invoke(request);
          return value instanceof Uint8Array ? { Payload: value } : { Payload: Buffer.from(JSON.stringify(value)) };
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
  };
  const awslambda = {
    streamifyResponse: (handler) => handler,
    HttpResponseStream: { from(output, metadata) { return Object.assign(output, { metadata }); } },
  };
  compileFunction(bundle, ["require", "module", "exports", "awslambda", "console", "process"])(
    fakeRequire, module, module.exports, awslambda, { info: log, error: log, warn: log },
    { env: { INVOKE_FUNCTION: "local" } },
  );
  return { handler: module.exports.handler, requests, runtimeRequests, logs };
}

function capture(handler, event = request) {
  const output = new PassThrough();
  const chunks = [];
  output.on("data", (chunk) => chunks.push(chunk));
  const finished = handler(event, output, context);
  const text = () => Buffer.concat(chunks).toString();
  return { output, text, finished, events: () => text().trimEnd().split("\n\n").map((part) => JSON.parse(part.slice(6))) };
}

// The text/lifecycle subset of the cost-control EventEncoder wire format.
const started = { type: "RUN_STARTED", threadId: "thread", runId: "request" };
const first = { messageId: "request:1" };
const second = { messageId: "request:2" };
const messageStart = (id = first) => ({ type: "TEXT_MESSAGE_START", ...id, role: "assistant" });
const messageEnd = (id = first) => ({ type: "TEXT_MESSAGE_END", ...id });
const content = (delta, id = first) => ({ type: "TEXT_MESSAGE_CONTENT", ...id, delta });
const runFinished = { ...started, type: "RUN_FINISHED" };
const ERROR_MESSAGE = "エージェントの実行に失敗しました";
const runError = (code = "OUTCOME_UNKNOWN") => ({ type: "RUN_ERROR", message: ERROR_MESSAGE, code });
const answer = (...deltas) => [started, messageStart(), ...deltas.map((delta) => content(delta)), messageEnd()];

test("AG-UI text arrives before the Runtime finishes, also across fragmented UTF-8 and SSE boundaries", async () => {
  const runtime = new PassThrough();
  const { handler, requests, runtimeRequests } = bridge(plan, () => sse(runtime));
  const call = capture(handler);
  runtime.write(record(started));
  assert.equal((await once(call.output, "data"))[0].toString(), record(started));
  const delta = Buffer.from(record(messageStart()) + record(content("一")));
  const split = delta.indexOf(Buffer.from("一")) + 1;
  runtime.write(delta.subarray(0, split));
  runtime.write(delta.subarray(split, -1));
  const seenContent = new Promise((resolve) => call.output.on("data", (chunk) => {
    if (chunk.includes("TEXT_MESSAGE_CONTENT")) resolve();
  }));
  runtime.write(delta.subarray(-1));
  await seenContent;
  assert.deepEqual(call.events(), [started, messageStart(), content("一")]);
  assert.equal(runtime.writableEnded, false);
  runtime.end([content("\n二"), messageEnd(), runFinished].map(record).join(""));
  await call.finished;
  assert.equal(call.output.metadata.headers["content-type"], "text/event-stream");
  assert.deepEqual(call.events(), [...answer("一", "\n二"), runFinished]);
  assert.equal(requests.length, 1);
  assert.equal(runtimeRequests.length, 1);
  assert.equal(runtimeRequests[0].accept, "text/event-stream");
  assert.equal(runtimeRequests[0].agentRuntimeArn, "arn:sales");
  assert.equal(runtimeRequests[0].runtimeSessionId, "session");
  assert.deepEqual(JSON.parse(runtimeRequests[0].payload), plan().streamInvocation.payload);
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

test("messages from successive model rounds and the first terminal event are relayed unchanged", async () => {
  const events = [...answer("one"), messageStart(second), content("two", second), messageEnd(second),
    runFinished, runFinished];
  const { handler, logs } = bridge(plan, body(events));
  const call = capture(handler);
  await call.finished;
  assert.deepEqual(call.events(), events.slice(0, -1));
  assert.deepEqual(logs, []);
});

test("a Runtime error closes the open message and ends the run once with its code", async () => {
  for (const events of [
    [...answer("one"), runError("MODEL_BUDGET_EXCEEDED")],
    [started, messageStart(), content("one"), runError("MODEL_BUDGET_EXCEEDED")],
  ]) {
    const { handler, logs } = bridge(plan, body(events));
    const call = capture(handler);
    await call.finished;
    assert.deepEqual(call.events(), [...answer("one"), runError("MODEL_BUDGET_EXCEEDED")]);
    assert.deepEqual(logs, ["Runtime stream ended with error request MODEL_BUDGET_EXCEEDED RUNTIME_REPORTED -"]);
  }
});

test("an invalid envelope reported before RUN_STARTED still reaches the client as a whole run", async () => {
  const { handler } = bridge(plan, body([runError("INVALID_REQUEST")]));
  const call = capture(handler);
  await call.finished;
  assert.deepEqual(call.events(), [started, runError("INVALID_REQUEST")]);
});

test("a call-limit report ends the run normally and marks the original request incomplete", async () => {
  const report = "元の依頼は完了していません。";
  const finished = { ...runFinished, result: { incomplete: { reason: "TOOL_CALL_LIMIT" } } };
  const events = [...answer("searching"), messageStart(second), content(report, second), messageEnd(second), finished];
  const { handler } = bridge(plan, body(events));
  const call = capture(handler);
  await call.finished;
  assert.deepEqual(call.events(), events);
});

test("only known results, codes, IDs and fields of this run cross the bridge", async () => {
  const finishedWith = (result) => ({ ...runFinished, result });
  for (const events of [
    [started, runFinished],
    [...answer("x"), finishedWith({ incomplete: { reason: "OTHER" } })],
    [...answer("x"), finishedWith({ incomplete: { reason: "TOOL_CALL_LIMIT", detail: "private" } })],
    [...answer("x"), finishedWith({ incomplete: { reason: "TOOL_CALL_LIMIT" }, private: true })],
    [...answer("x"), finishedWith("private")],
    [...answer("x"), { ...runFinished, runId: "private" }],
    [{ ...started, threadId: "private" }],
    [started, { ...messageStart(), messageId: "private" }],
    [started, { ...messageStart(), role: "user" }],
    [...answer("x"), { ...runError("PRIVATE"), code: "PRIVATE" }],
    [...answer("x"), { ...runError("RUNTIME_DEADLINE"), message: "private" }],
    [started, { ...messageStart(), rawEvent: "private" }],
    [started, { type: "TOOL_CALL_START", toolCallId: "private", toolCallName: "private" }],
    [started, { type: "REASONING_START", messageId: "private" }],
    [started, { type: "CUSTOM", name: "private", value: "private" }],
  ]) {
    const { handler } = bridge(plan, body(events));
    const call = capture(handler);
    await call.finished;
    assert.deepEqual(call.events().at(-1), runError(), JSON.stringify(events.at(-1)));
    assert.doesNotMatch(call.text(), /private|RUN_FINISHED/);
  }
});

test("each failure kind is logged without Runtime values and ends the run with one RUN_ERROR", async () => {
  const raw = (text) => () => sse(Readable.from([Buffer.from(text)]));
  const cases = [
    ["JSON", raw('data: {"type":"RUN_STARTED","threadId":"private"\n\n')],
    ["EVENT_SHAPE", raw('data: ["private"]\n\n')],
    ["EVENT_SHAPE", raw('data: {"type":42,"value":"private"}\n\n')],
    ["EVENT_SHAPE", raw('data: {"type":"PRIVATE"}\n\n')],
    ["EVENT_SHAPE", raw(record({ type: "TEXT_MESSAGE_CONTENT", messageId: "private", delta: 1 }))],
    ["EVENT_SHAPE", body([...answer("x"), { ...runFinished, result: null }])],
    ["EVENT_ORDER", body([messageStart()])],
    ["EVENT_ORDER", body([started, content("private")])],
    ["EVENT_ORDER", body([started, messageStart(), content("x"), runFinished])],
    ["TOO_LARGE", () => sse(Readable.from([Buffer.alloc(512 * 1024 + 1, 0x3a)]))],
    ["MISSING_TERMINAL", raw(': private\n\n')],
    ["MISSING_TERMINAL", body(answer("x"))],
    ["UPSTREAM_HTTP 503", () => ({ ...sse(Readable.from([])), statusCode: 503 })],
    ["CONTENT_TYPE 200", () => ({ ...sse(Readable.from([Buffer.from('{"ok":true}')])), contentType: "application/json" })],
    ["UPSTREAM_HTTP 500", () => Promise.reject(Object.assign(new Error("private"), {
      name: "InternalServerException", $metadata: { httpStatusCode: 500 } }))],
  ];
  for (const [expected, start] of cases) {
    const { handler, logs } = bridge(plan, start);
    const call = capture(handler);
    await call.finished;
    const code = expected === "UPSTREAM_HTTP 500" ? "RUNTIME_INVOCATION_FAILED" : "OUTCOME_UNKNOWN";
    const events = call.events();
    assert.deepEqual(events[0], started, expected);
    assert.deepEqual(events.at(-1), runError(code), expected);
    assert.equal(events.filter((event) => event.type.startsWith("RUN_")).length, 2, expected);
    const [kind, status = "-"] = expected.split(" ");
    assert.deepEqual(logs, [`Runtime stream ended with error request ${code} ${kind} ${status}`], expected);
    assert.doesNotMatch(call.text() + logs.join(), /private/);
  }
});

test("a Runtime that misses the deadline or is busy ends the run with a fixed code", async () => {
  for (const [code, start] of [
    ["RUNTIME_TIMEOUT", () => Promise.reject(Object.assign(new Error("private"), { name: "TimeoutError" }))],
    ["CONVERSATION_BUSY", () => Promise.reject(Object.assign(new Error("private"), {
      name: "ConflictException", $metadata: { httpStatusCode: 409 } }))],
  ]) {
    const { handler } = bridge(plan, start);
    const call = capture(handler);
    await call.finished;
    assert.deepEqual(call.events(), [started, runError(code)]);
  }
});

test("an invalid invocation Lambda payload is logged by kind and returns a JSON outcome-unknown error", async () => {
  for (const [kind, payload] of [
    ["JSON", Buffer.from('{"statusCode":200,"body":"private"')],
    ["JSON", Buffer.from([0x7b, 0xff, 0x7d])],
    ["EVENT_SHAPE", Buffer.from('{"statusCode":"200","body":"private"}')],
    ["EVENT_SHAPE", Buffer.from("null")],
  ]) {
    const { handler, runtimeRequests, logs } = bridge(() => payload);
    const call = capture(handler, { ...request, requestContext: { requestId: "gateway" } });
    await call.finished;
    assert.equal(call.output.metadata.statusCode, 502);
    assert.deepEqual(JSON.parse(call.text()), { error: "OUTCOME_UNKNOWN", requestId: "gateway" });
    assert.deepEqual(logs, [`Invocation Lambda unavailable gateway ${kind} -`]);
    assert.equal(runtimeRequests.length, 0);
  }
});

async function streamed(events) {
  const { handler } = bridge(plan, body(events));
  const call = capture(handler);
  await call.finished;
  return new Response(call.text(), { headers: call.output.metadata.headers });
}

const finishedOrError = (failing, incomplete) => (failing ? runError("RUNTIME_DEADLINE")
  : { ...runFinished, ...(incomplete && { result: { incomplete: { reason: "MODEL_CALL_LIMIT" } } }) });

test("@ag-ui/client HttpAgent applies the relayed text and reports the run outcome", async () => {
  for (const [failing, incomplete] of [[false, false], [false, true], [true, false]]) {
    const response = await streamed([...answer("前半", "後半"), finishedOrError(failing, incomplete)]);
    const agent = new HttpAgent({ url: "https://example.invalid", threadId: "thread", fetch: async () => response });
    const seen = [];
    const finished = [];
    const failed = [];
    await agent.runAgent({ runId: "request" }, {
      onEvent: ({ event }) => { seen.push(event.type); },
      onRunFinishedEvent: ({ result }) => { finished.push(result); },
      onRunErrorEvent: ({ event }) => { failed.push(event.code); },
    });
    assert.equal(agent.messages.at(-1).role, "assistant");
    assert.equal(agent.messages.at(-1).content, "前半後半");
    assert.equal(seen.at(-1), failing ? "RUN_ERROR" : "RUN_FINISHED");
    assert.deepEqual(failed, failing ? ["RUNTIME_DEADLINE"] : []);
    assert.deepEqual(finished, failing ? [] : [incomplete ? { incomplete: { reason: "MODEL_CALL_LIMIT" } } : undefined]);
  }
});

// The reference client's standard HttpAgent and assistant-ui thread controller.
const reference = process.env.AG_UI_REFERENCE_PATH;
const fromReference = (path) => import(pathToFileURL(join(reference, path)).href);
const referenceHttpAgent = async () => (await fromReference("node_modules/@ag-ui/client/dist/index.mjs")).HttpAgent;

test("the reference client's HttpAgent applies emitted text and reports run termination", { skip: !reference }, async () => {
  const ReferenceHttpAgent = await referenceHttpAgent();
  for (const failing of [false, true]) {
    const response = await streamed([...answer("前半", "後半"), finishedOrError(failing)]);
    const agent = new ReferenceHttpAgent({ url: "https://example.invalid", threadId: "thread", fetch: async () => response });
    const seen = [];
    const errors = [];
    await agent.runAgent({ runId: "request" }, {
      onEvent: ({ event }) => { seen.push(event); },
      onRunErrorEvent: ({ event }) => { errors.push(event.code); },
    });
    assert.equal(agent.messages.at(-1).content, "前半後半");
    assert.equal(seen.at(-1).type, failing ? "RUN_ERROR" : "RUN_FINISHED");
    assert.deepEqual(errors, failing ? ["RUNTIME_DEADLINE"] : []);
  }
});

test("the reference client's assistant-ui thread shows the relayed answer and the run outcome", { skip: !reference }, async () => {
  const ReferenceHttpAgent = await referenceHttpAgent();
  const { AgUiThreadController } = await fromReference(
    "node_modules/@assistant-ui/react-ag-ui/dist/runtime/AgUiThreadController.js");
  const quiet = { debug() {}, info() {}, warn() {}, error() {} };
  // By default each AG-UI messageId is its own assistant message; the reference client joins
  // one run's messages with concat-content.
  const shown = (failing) => ({
    default: { text: [["前半後半"], ["報告"]], status: ["complete", failing ? "incomplete" : "complete"] },
    "concat-content": { text: [["前半後半", "報告"]], status: [failing ? "incomplete" : "complete"] },
  });
  for (const joinStrategy of ["default", "concat-content"]) {
    for (const [failing, incomplete] of [[false, false], [false, true], [true, false]]) {
      const report = [...answer("前半", "後半"), messageStart(second), content("報告", second), messageEnd(second),
        finishedOrError(failing, incomplete)];
      const response = await streamed(report);
      const errors = [];
      const rejected = [];
      const controller = new AgUiThreadController({
        agent: new ReferenceHttpAgent({ url: "https://example.invalid", threadId: "thread", fetch: async () => response }),
        logger: quiet, showThinking: false, onError: (error) => errors.push(error.code),
        ...(joinStrategy !== "default" && { joinStrategy }),
      });
      await controller.append({
        role: "user", content: [{ type: "text", text: "質問" }], parentId: null, sourceId: null,
        runConfig: {}, attachments: [], metadata: { custom: {} }, createdAt: new Date(),
      }).catch((error) => rejected.push(error.code));
      const [user, ...assistants] = controller.getMessages();
      const expected = shown(failing)[joinStrategy];
      assert.equal(user.role, "user");
      assert.deepEqual(assistants.map((message) => message.role), expected.text.map(() => "assistant"));
      assert.deepEqual(assistants.map((message) => message.content.filter((part) => part.type === "text")
        .map((part) => part.text)), expected.text);
      assert.deepEqual(assistants.map((message) => message.status.type), expected.status);
      assert.deepEqual(errors, failing ? ["RUNTIME_DEADLINE"] : []);
      assert.deepEqual(rejected, failing ? ["RUNTIME_DEADLINE"] : []);
    }
  }
});
