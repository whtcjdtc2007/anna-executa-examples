// AgentSessionClient — wire names, live frames and session tools. Same cases
// as the Python SDK's tests/test_agent_stream.py; names and codes must match
// the host (matrix src/executa/protocol.py, src/executa/agent.py).
//   node --test test/
"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");

const sdk = require("../index");
const { AgentSessionClient, AgentError, bindInvoke } = sdk;

const FRAMES = [..."abcd"].map((text, seq) => ({ event: "delta", text, seq }));
const TOOLS = [{ name: "read_document", description: "Read the document.", inputSchema: { type: "object" } }];

const tick = () => new Promise((resolve) => setImmediate(resolve));
async function until(predicate, what) {
  for (let i = 0; i < 500; i++) {
    if (predicate()) return;
    await tick();
  }
  throw new Error(`timed out waiting for ${what}`);
}

/** A fake host on the other end of the plugin's stdio. */
function makeHost(toolHandlers) {
  const sent = [];
  const warnings = [];
  const client = new AgentSessionClient({
    writeFrame: (m) => sent.push(JSON.parse(JSON.stringify(m))),
    warn: (m) => warnings.push(m),
  });
  const of = (method) => sent.filter((f) => f.method === method);
  const host = {
    sent,
    warnings,
    client,
    of,
    /** The plugin's n-th (1-based) request of `method`, once it is sent. */
    async request(method, n = 1) {
      await until(() => of(method).length >= n, `${method} #${n}`);
      return of(method)[n - 1];
    },
    respond(env, result = {}) {
      assert.ok(client.dispatchResponse({ jsonrpc: "2.0", id: env.id, result }));
    },
    fail(env, code, message) {
      assert.ok(client.dispatchResponse({ jsonrpc: "2.0", id: env.id, error: { code, message } }));
    },
    push(run, seq, frame = FRAMES[seq]) {
      assert.ok(
        client.dispatchNotification({
          jsonrpc: "2.0",
          method: "agent/session.frame",
          params: { run_id: run.params.run_id, seq, frame: { ...frame, seq } },
        })
      );
    },
    finish(run, frames = FRAMES) {
      host.respond(run, { run_id: run.params.run_id, frames });
    },
    /** Start a run and collect its frames in the background. */
    async start(opts = {}) {
      const seen = [];
      const done = (async () => {
        for await (const frame of host.session.run({ content: "hi", ...opts })) seen.push(frame);
      })();
      return { seen, done, run: await host.request("agent/session.run") };
    },
    /** Accept the n-th tool_result and return its params. */
    async answer(n = 1) {
      const env = await host.request("agent/session.tool_result", n);
      host.respond(env, { accepted: true, truncated: false });
      return env.params;
    },
  };
  host.session = new sdk.AgentSession(client, { app_session_uuid: "aps_x", granted_tools: [] }, toolHandlers);
  return host;
}

const toolCall = (callId = "call-1", name = "read_document", args = {}) => ({
  event: "tool_call",
  call_id: callId,
  name,
  arguments: args,
  timeout_ms: 120000,
});

// ─── method table ─────────────────────────────────────────────────────

test("every method sends its wire name and wire parameters", async () => {
  const { sent, client, session } = makeHost();
  const aps = { app_session_uuid: "aps_x" };
  const calls = [
    ["agent/session.catalog", {}, () => client.catalog()],
    ["agent/session.list", { include_expired: false, limit: 50 }, () => client.list()],
    ["agent/session.refresh", { ...aps, ttl_seconds: 120 }, () => client.refresh("aps_x", { ttlSeconds: 120 })],
    ["agent/session.run.status", { ...aps, run_id: "r1" }, () => client.runStatus("aps_x", "r1")],
    ["agent/session.frames", { stream_id: "s1", after_seq: 3, limit: 500 }, () => client.frames("s1", { afterSeq: 3 })],
    [
      "agent/complete",
      { messages: [{ role: "user", content: "hi" }], maxTokens: 64, systemPrompt: "be brief" },
      () => client.complete({ messages: [{ role: "user", content: "hi" }], maxTokens: 64, systemPrompt: "be brief" }),
    ],
    ["agent/session.cancel", { ...aps, run_id: "r1" }, () => session.cancel("r1")],
    ["agent/session.run.status", { ...aps, run_id: "r2" }, () => session.runStatus("r2")],
    ["agent/session.history", aps, () => session.history()],
    ["agent/session.refresh", { ...aps, ttl_seconds: 600 }, () => session.refresh()],
    ["agent/session.delete", aps, () => session.delete()],
    [
      "agent/session.tool_result",
      { ...aps, call_id: "c1", content: "manual", attachments: [{ type: "image/png", data: "aGk=" }], is_error: true },
      () => session.toolResult("c1", "manual", { attachments: [{ type: "image/png", data: "aGk=" }], isError: true }),
    ],
  ];
  const pending = calls.map(([, , run]) => run());
  assert.deepEqual(sent.map((f) => [f.method, f.params]), calls.map(([m, p]) => [m, p]));
  for (const f of sent) client.dispatchResponse({ jsonrpc: "2.0", id: f.id, result: { sessions: [], expires_in: 42 } });
  await Promise.all(pending);
  assert.equal(session.expiresIn, 42);

  // Every agent method of the protocol is reachable from this SDK.
  const wire = Object.entries(sdk)
    .filter(([k]) => k.startsWith("METHOD_AGENT_"))
    .map(([, v]) => v)
    .sort();
  assert.deepEqual(wire, [
    "agent/complete",
    "agent/session.cancel",
    "agent/session.catalog",
    "agent/session.create",
    "agent/session.delete",
    "agent/session.frame",
    "agent/session.frames",
    "agent/session.history",
    "agent/session.list",
    "agent/session.refresh",
    "agent/session.run",
    "agent/session.run.status",
    "agent/session.tool_result",
  ]);
});

test("errors are AgentError with the host's code; a disabled client fails fast", async () => {
  const { client, sent, fail } = makeHost();
  const p = client.catalog();
  fail(sent[0], -32042, "unknown session");
  await assert.rejects(p, (e) => e instanceof AgentError && e instanceof sdk.SamplingError && e.code === -32042);

  client.disable("host did not negotiate v2");
  await assert.rejects(client.catalog(), (e) => e.code === -32008);
  assert.equal(sent.length, 1);
});

test("attach refreshes first and returns a handle", async () => {
  const host = makeHost();
  const p = host.client.attach("aps_shared", { toolHandlers: { read_document: () => "x" } });
  const env = await host.request("agent/session.refresh");
  assert.deepEqual(env.params, { app_session_uuid: "aps_shared", ttl_seconds: 600 });
  host.respond(env, { expires_in: 300, agent_submode: "auto" });
  const session = await p;
  assert.deepEqual([session.uuid, session.expiresIn, session.agentSubmode], ["aps_shared", 300, "auto"]);
  assert.deepEqual(Object.keys(session._toolHandlers), ["read_document"]);
});

// ─── frame delivery ───────────────────────────────────────────────────

test("frames are yielded before the response", async () => {
  const host = makeHost();
  const { seen, done, run } = await host.start();
  assert.equal(run.params.stream, true);
  assert.match(run.params.run_id, /^run_[0-9a-f]{16}$/);
  assert.equal("recursion_limit" in run.params, false); // the host's default applies

  host.push(run, 0);
  host.push(run, 1);
  await until(() => seen.length === 2, "two live frames");
  assert.deepEqual(seen, FRAMES.slice(0, 2));

  host.finish(run);
  await done;
  assert.deepEqual(seen, FRAMES);
  assert.equal(host.client._streams.size, 0);
});

test("a host that never pushes delivers everything with the response", async () => {
  const host = makeHost();
  const { seen, done, run } = await host.start();
  host.finish(run);
  await done;
  assert.deepEqual(seen, FRAMES);
});

// forum #642 — a run too long for its response is delivered live only.
const FINAL = { event: "final", text: "abcd", seq: FRAMES.length, synthesized: true };
const omitted = (run) => ({
  run_id: run.params.run_id,
  frames: [],
  frames_omitted: true,
  final: FINAL,
  frame_count: FRAMES.length + 1,
});

test("a run without response frames is exactly its live frames", async () => {
  const host = makeHost();
  const { seen, done, run } = await host.start();
  FRAMES.forEach((_, seq) => host.push(run, seq));
  host.push(run, FINAL.seq, FINAL);
  host.respond(run, omitted(run));
  await done;
  // `final` arrived live as the last frame: it is not yielded twice.
  assert.deepEqual(seen, [...FRAMES, FINAL]);
  assert.deepEqual(host.warnings, []);
});

test("an unwired plugin recovers the final text of a long run", async () => {
  const host = makeHost();
  const { seen, done, run } = await host.start();
  host.respond(run, omitted(run));
  await done;
  assert.deepEqual(seen, [FINAL]);
  assert.equal(host.warnings.length, 1);
  assert.match(host.warnings[0], /dispatchNotification/);
});

test("out-of-order frames are yielded by seq without duplicates", async () => {
  const host = makeHost();
  const { seen, done, run } = await host.start();
  host.push(run, 1); // a gap: nothing may be yielded yet
  await tick();
  assert.deepEqual(seen, []);
  host.push(run, 0);
  host.push(run, 0);
  host.push(run, 3); // fills the gap; a repeat and a frame past a new gap
  await until(() => seen.length === 2, "the contiguous prefix");
  await tick();
  assert.deepEqual(seen, FRAMES.slice(0, 2));
  host.finish(run);
  await done;
  assert.deepEqual(seen, FRAMES);
});

test("leaving the loop early cancels the upstream run", async () => {
  const host = makeHost();
  const first = (async () => {
    for await (const frame of host.session.run({ content: "hi", runId: "run_mine" })) return frame;
  })();
  const run = await host.request("agent/session.run");
  host.push(run, 0);
  const cancel = await host.request("agent/session.cancel");
  assert.deepEqual(cancel.params, { app_session_uuid: "aps_x", run_id: "run_mine" });
  host.respond(cancel);
  assert.deepEqual(await first, FRAMES[0]);
  // The abandoned request no longer holds a timer or a registration.
  assert.equal(host.client._pending.size, 0);
  assert.equal(host.client._streams.size, 0);
});

test("an error after partial frames throws after yielding them", async () => {
  const host = makeHost();
  const { seen, done, run } = await host.start();
  host.push(run, 0);
  await until(() => seen.length === 1, "one live frame");
  host.fail(run, -32046, "upstream error");
  await assert.rejects(done, (e) => e instanceof AgentError && e.code === -32046);
  assert.deepEqual(seen, FRAMES.slice(0, 1));
});

// ─── session tools ────────────────────────────────────────────────────

test("create sends tools but never the handlers", async () => {
  const host = makeHost();
  const p = host.client.create({ agentSubmode: "auto", tools: TOOLS, toolHandlers: { read_document: () => "x" } });
  const env = await host.request("agent/session.create");
  assert.deepEqual(env.params, { kind: "agent", agent_submode: "auto", ttl_seconds: 600, tools: TOOLS });
  host.respond(env, { app_session_uuid: "aps_new", granted_tools: ["*", "read_document"] });
  const session = await p;
  assert.deepEqual(session.grantedTools, ["*", "read_document"]);
  assert.equal(session.inheritHostTools, true);

  // A plugin that does not use session tools sends no `tools` key at all.
  const plain = host.client.create();
  const second = await host.request("agent/session.create", 2);
  assert.equal("tools" in second.params, false);
  host.respond(second, { app_session_uuid: "aps_plain" });
  assert.equal((await plain)._toolHandlers, null);
});

test("a host that drops tools is refused and the session deleted", async () => {
  const host = makeHost();
  const p = host.client.create({ tools: TOOLS });
  // An older host forwards nothing: the session exists but has no such tool.
  host.respond(await host.request("agent/session.create"), { app_session_uuid: "aps_old", granted_tools: ["*"] });
  const del = await host.request("agent/session.delete");
  assert.equal(del.params.app_session_uuid, "aps_old");
  host.fail(del, -32046, "delete failed"); // best effort
  await assert.rejects(p, (e) => e instanceof AgentError && e.code === -32008 && /read_document/.test(e.message));
});

// ─── long-running sessions (matrix-nexus docs/design/apps/code/code.md §4.8) ───

test("persistent is sent only when asked for", async () => {
  const host = makeHost();
  const long = host.client.create({ persistent: true });
  const first = await host.request("agent/session.create");
  assert.equal(first.params.persistent, true);
  host.respond(first, { app_session_uuid: "aps_long", persistent: true });
  assert.equal((await long).persistent, true);

  const plain = host.client.create();
  const second = await host.request("agent/session.create", 2);
  assert.equal("persistent" in second.params, false);
  host.respond(second, { app_session_uuid: "aps_plain" });
  assert.equal((await plain).persistent, false);
});

test("a host that drops persistent is refused and the session deleted", async () => {
  const host = makeHost();
  const p = host.client.create({ persistent: true });
  // An older host does not forward the flag: the answer does not confirm it.
  host.respond(await host.request("agent/session.create"), { app_session_uuid: "aps_short" });
  const del = await host.request("agent/session.delete");
  assert.equal(del.params.app_session_uuid, "aps_short");
  host.respond(del, { deleted: true });
  await assert.rejects(p, (e) => e instanceof AgentError && e.code === -32008 && /persistent/.test(e.message));
});

test("run sends thinking as given, and not at all by default", async () => {
  const plain = makeHost();
  const first = await plain.start({});
  assert.equal("thinking" in first.run.params, false); // the model's own default applies
  plain.finish(first.run);
  await first.done;

  for (const thinking of [false, true, { enabled: true, effort: "low" }]) {
    const host = makeHost();
    const { done, run } = await host.start({ thinking });
    // `false` is a setting of its own, not "left out".
    assert.deepEqual(run.params.thinking, thinking);
    host.finish(run);
    await done;
  }
});

test("run forwards recursionLimit and has no deadline of its own", async () => {
  const host = makeHost();
  const { done, run } = await host.start({ recursionLimit: 5000 });
  assert.equal(run.params.recursion_limit, 5000);
  // No timer is armed for the run: nothing would ever reject it but the host.
  const [pending] = [...host.client._pending.values()];
  assert.equal(pending.timer, undefined);
  host.finish(run);
  await done;

  // An explicit timeout still applies.
  const bounded = makeHost();
  await assert.rejects(
    (async () => {
      for await (const _ of bounded.session.run({ content: "hi", timeoutMs: 10 })) void _;
    })(),
    (e) => e instanceof AgentError && /timed out after 10ms/.test(e.message)
  );
});

test("a live tool_call runs its handler once and the frame is still yielded", async () => {
  const calls = [];
  const host = makeHost({
    read_document: async (args, call) => {
      calls.push([args, call]);
      return "1: Hello";
    },
  });
  const { seen, done, run } = await host.start({ runId: "run_tools" });
  const frame = toolCall("call-1", "read_document", { page: 2 });
  host.push(run, 0, frame);
  host.push(run, 0, frame); // delivered twice: still one handler call

  assert.deepEqual(await host.answer(), { app_session_uuid: "aps_x", call_id: "call-1", content: "1: Hello" });
  assert.deepEqual(calls, [[{ page: 2 }, { callId: "call-1", name: "read_document", runId: "run_tools" }]]);

  host.finish(run, [{ ...frame, seq: 0 }]);
  await done;
  assert.deepEqual(seen.map((f) => f.event), ["tool_call"]);
  await tick();
  assert.equal(host.of("agent/session.tool_result").length, 1);
  assert.equal(host.client._toolRuns.size, 0);
  assert.deepEqual(host.warnings, []);
});

test("handlers fire on arrival, not on iteration or seq order", async () => {
  const host = makeHost({ read_document: () => "sync result" });
  // The caller starts the run but is stuck on its first frame.
  let release;
  const gate = new Promise((resolve) => (release = resolve));
  const consumer = (async () => {
    for await (const _frame of host.session.run({ content: "hi" })) await gate;
  })();
  const run = await host.request("agent/session.run");
  host.push(run, 0, { event: "delta", text: "a" });
  // seq 1 is missing — the tool_call at seq 2 cannot be yielded yet.
  host.push(run, 2, toolCall());

  assert.equal((await host.answer()).content, "sync result");
  release();
  host.finish(run, [{ event: "delta", seq: 0 }, { event: "delta", seq: 1 }, { ...toolCall(), seq: 2 }]);
  await consumer;
  assert.deepEqual(host.warnings, []);
});

test("a tool_call that only arrives with the response is not run", async () => {
  let ran = 0;
  const host = makeHost({ read_document: () => ++ran });
  const { seen, done, run } = await host.start();
  host.finish(run, [{ ...toolCall(), seq: 0 }]);
  await done;
  await tick();
  assert.deepEqual(seen.map((f) => f.event), ["tool_call"]);
  assert.equal(ran, 0);
  assert.equal(host.of("agent/session.tool_result").length, 0);
  // The usual cause: the stdin loop does not route notifications.
  assert.equal(host.warnings.length, 1);
  assert.match(host.warnings[0], /dispatchNotification/);
  assert.match(host.warnings[0], /read_document/);
});

test("handler return values are normalized", async () => {
  const image = [{ type: "image/png", data: "aGk=" }];
  const cases = [
    ["text", { content: "text" }],
    [{ content: "with image", attachments: image }, { content: "with image", attachments: image }],
    [{ content: { rows: 2 }, attachments: [] }, { content: '{"rows":2}' }],
    [null, { content: "" }],
    [undefined, { content: "" }],
    [{ lines: ["a", "b"], n: 2 }, { content: '{"lines":["a","b"],"n":2}' }],
    [[1, "二"], { content: '[1,"二"]' }],
  ];
  for (const [returned, expected] of cases) {
    const host = makeHost({ read_document: () => returned });
    const { done, run } = await host.start();
    host.push(run, 0, toolCall());
    assert.deepEqual(await host.answer(), { app_session_uuid: "aps_x", call_id: "call-1", ...expected });
    host.finish(run, []);
    await done;
  }
});

test("a throwing handler and a missing handler answer with an error", async () => {
  const host = makeHost({
    replace_text: () => {
      throw new Error("substring not found");
    },
  });
  const { done, run } = await host.start();
  host.push(run, 0, toolCall("call-1", "replace_text"));
  assert.deepEqual(await host.answer(1), {
    app_session_uuid: "aps_x",
    call_id: "call-1",
    content: "substring not found",
    is_error: true,
  });
  // Not on the handler table — including names that exist on every object.
  host.push(run, 1, toolCall("call-2", "toString"));
  assert.deepEqual(await host.answer(2), {
    app_session_uuid: "aps_x",
    call_id: "call-2",
    content: 'no handler registered for tool "toString"',
    is_error: true,
  });
  host.finish(run, []);
  await done;
});

test("parallel calls run concurrently", async () => {
  let release;
  const gate = new Promise((resolve) => (release = resolve));
  const started = [];
  const host = makeHost({
    read_document: async (_args, call) => {
      started.push(call.callId);
      await gate;
      return call.callId;
    },
  });
  const { done, run } = await host.start();
  host.push(run, 0, toolCall("call-1"));
  host.push(run, 1, toolCall("call-2"));
  await tick();
  assert.deepEqual(started.sort(), ["call-1", "call-2"]);
  assert.equal(host.of("agent/session.tool_result").length, 0);
  release();
  const answers = [await host.answer(1), await host.answer(2)];
  assert.deepEqual(answers.map((a) => a.content).sort(), ["call-1", "call-2"]);
  host.finish(run, []);
  await done;
});

test("results carry the invoke the run was started from", async () => {
  // Frames come in on the stdin reader, which has no invoke bound; with two
  // invokes in flight the host would refuse a result it cannot attribute.
  const inner = [];
  let host;
  host = makeHost({
    read_document: async () => {
      // A reverse RPC issued by the handler itself is attributed the same way.
      const p = host.session.history();
      const env = await host.request("agent/session.history");
      inner.push(env.params);
      host.respond(env);
      await p;
      return "ok";
    },
  });
  const started = await bindInvoke("invoke-A", () => host.start());
  assert.deepEqual(started.run.params.context, { invoke_id: "invoke-A" });

  // Deliver the frame from an unrelated async context, as a stdin `line`
  // callback does — and one where a different invoke happens to be bound.
  await new Promise((resolve) =>
    setImmediate(() => {
      bindInvoke("invoke-B", () => host.push(started.run, 0, toolCall()));
      resolve();
    })
  );

  const answer = await host.answer();
  assert.deepEqual(answer.context, { invoke_id: "invoke-A" });
  assert.deepEqual(inner, [{ app_session_uuid: "aps_x", context: { invoke_id: "invoke-A" } }]);
  host.finish(started.run, []);
  await started.done;
});

test("a late result is dropped silently; other rejections are logged", async () => {
  const host = makeHost({ read_document: () => "late" });
  const { done, run } = await host.start();
  host.push(run, 0, toolCall("call-1"));
  host.fail(await host.request("agent/session.tool_result", 1), sdk.AGENT_ERR_TOOL_CALL_NOT_PENDING, "not pending");
  await tick();
  assert.equal(sdk.AGENT_ERR_TOOL_CALL_NOT_PENDING, -32049);
  assert.deepEqual(host.warnings, []);

  host.push(run, 1, toolCall("call-2"));
  host.fail(await host.request("agent/session.tool_result", 2), -32004, "attachment rejected");
  await tick();
  assert.equal(host.warnings.length, 1);
  assert.match(host.warnings[0], /attachment rejected/);

  // Neither outcome reaches the code iterating the run.
  host.finish(run, []);
  await done;
});

test("without handlers the caller answers tool calls itself", async () => {
  const host = makeHost();
  const { seen, done, run } = await host.start();
  host.push(run, 0, toolCall());
  await until(() => seen.length === 1, "the tool_call frame");
  assert.equal(host.of("agent/session.tool_result").length, 0);

  const p = host.session.toolResult("call-1", "manual");
  assert.deepEqual(await host.answer(), { app_session_uuid: "aps_x", call_id: "call-1", content: "manual" });
  assert.deepEqual(await p, { accepted: true, truncated: false });
  host.finish(run, [{ ...toolCall(), seq: 0 }]);
  await done;
  assert.deepEqual(host.warnings, []);
});
