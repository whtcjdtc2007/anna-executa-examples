"use strict";
// MediaClient.musicEdit / musicEditAwait. Run: node --test sdk/nodejs/test
const test = require("node:test");
const assert = require("node:assert/strict");

const {
  MediaClient,
  METHOD_MUSIC_EDIT,
  METHOD_MUSIC_GENERATE,
  METHOD_MUSIC_GET_JOB,
} = require("../media");

/** Answers every request from `replies` (method → list of results). */
function host(replies) {
  const frames = [];
  const client = new MediaClient({
    writeFrame: (msg) => {
      frames.push(msg);
      const result = replies[msg.method].shift();
      setImmediate(() => client.dispatchResponse({ jsonrpc: "2.0", id: msg.id, result }));
    },
  });
  return { client, frames };
}

test("musicEditAwait sends only the given fields and resolves with the result", async () => {
  const done = { jobId: "mjob_1", state: "succeeded", result: { url: "u" } };
  const { client, frames } = host({
    [METHOD_MUSIC_EDIT]: [{ jobId: "mjob_1", state: "queued" }],
    [METHOD_MUSIC_GET_JOB]: [{ jobId: "mjob_1", state: "running" }, done],
  });
  const args = {
    operation: "replace", audioUrl: "https://r2/a.wav", prompt: "p", lyrics: "la", startSec: 0, endSec: 4.5,
  };
  const out = await client.musicEditAwait({ ...args, strength: undefined, pollIntervalMs: 1 });
  assert.deepEqual(out, done);
  const { context: _context, ...params } = frames[0].params;
  assert.deepEqual(params, args);
});

test("musicGenerateAwait still polls and rejects on failure", async () => {
  const { client } = host({
    [METHOD_MUSIC_GENERATE]: [{ jobId: "mjob_2", state: "queued" }],
    [METHOD_MUSIC_GET_JOB]: [{ jobId: "mjob_2", state: "failed", error: { message: "boom" } }],
  });
  await assert.rejects(client.musicGenerateAwait({ prompt: "p", pollIntervalMs: 1 }), /boom/);
});
