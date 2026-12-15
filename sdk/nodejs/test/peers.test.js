// PeersClient — wire names, params and error mapping. The names and codes
// must match the host (matrix src/executa/protocol.py, src/executa/peers.py).
//   node --test test/
"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");

const sdk = require("../index");
const { PeersClient, PeersError } = sdk;

function makeHost() {
  const frames = [];
  const client = new PeersClient({ writeFrame: (m) => frames.push(JSON.parse(JSON.stringify(m))) });
  return { frames, client };
}

test("every method sends its wire name and its arguments unchanged", async () => {
  const { frames, client } = makeHost();
  const calls = [
    ["peers/me", {}, () => client.me()],
    ["peers/lookup", { username: "bob" }, () => client.lookup({ username: "bob" })],
    ["peers/block", { username: "bob", blocked: false }, () => client.block({ username: "bob", blocked: false })],
    ["peers/report", { channel_uuid: "c", reason: "spam" }, () => client.report({ channel_uuid: "c", reason: "spam" })],
    ["peers/keys.publish", { public: "AA==" }, () => client.keys.publish({ public: "AA==" })],
    ["peers/channel.open", { username: "bob" }, () => client.channel.open({ username: "bob" })],
    ["peers/channel.list", {}, () => client.channel.list()],
    ["peers/channel.respond", { channel_uuid: "c", accept: true }, () => client.channel.respond({ channel_uuid: "c", accept: true })],
    ["peers/channel.leave", { channel_uuid: "c" }, () => client.channel.leave({ channel_uuid: "c" })],
    ["peers/channel.append", { channel_uuid: "c", client_msg_id: "m-12345678", body: "AA==" }, () => client.channel.append({ channel_uuid: "c", client_msg_id: "m-12345678", body: "AA==" })],
    ["peers/channel.read", { channel_uuid: "c", after_seq: 0 }, () => client.channel.read({ channel_uuid: "c", after_seq: 0 })],
    ["peers/blob.create", { channel_uuid: "c", size: 16 }, () => client.blob.create({ channel_uuid: "c", size: 16 })],
    ["peers/blob.url", { channel_uuid: "c", blob_id: "0".repeat(32) }, () => client.blob.url({ channel_uuid: "c", blob_id: "0".repeat(32) })],
  ];
  assert.equal(calls.length, 13);
  assert.deepEqual(calls.map(([m]) => m).sort(), sdk.PEERS_METHODS.map((m) => `peers/${m}`).sort());

  const pending = calls.map(([, , run]) => run());
  assert.deepEqual(frames.map((f) => [f.method, f.params]), calls.map(([m, p]) => [m, p]));
  for (const f of frames) client.dispatchResponse({ jsonrpc: "2.0", id: f.id, result: { echo: f.method } });
  assert.deepEqual((await Promise.all(pending)).map((r) => r.echo), calls.map(([m]) => m));
});

test("the caller's argument object is not mutated", async () => {
  const { frames, client } = makeHost();
  const { bindInvoke } = sdk;
  const args = { username: "bob" };
  await bindInvoke({ context: { invoke_id: "inv-1" } }, async () => {
    const p = client.lookup(args);
    client.dispatchResponse({ jsonrpc: "2.0", id: frames[0].id, result: {} });
    await p;
  });
  assert.deepEqual(frames[0].params, { username: "bob", context: { invoke_id: "inv-1" } });
  assert.deepEqual(args, { username: "bob" });
});

test("host errors keep their code; timeouts and disable are local errors", async () => {
  const { frames, client } = makeHost();
  const p = client.channel.read({ channel_uuid: "c" });
  client.dispatchResponse({
    jsonrpc: "2.0",
    id: frames[0].id,
    error: { code: -32084, message: "join first", data: { nexus_code: "forbidden" } },
  });
  await assert.rejects(p, (err) => {
    assert.ok(err instanceof PeersError);
    assert.equal(err.code, sdk.PEERS_ERR_FORBIDDEN);
    assert.deepEqual(err.data, { nexus_code: "forbidden" });
    return true;
  });

  await assert.rejects(client.me(undefined, { timeoutMs: 5 }), (err) => err.code === sdk.PEERS_ERR_TIMEOUT);
  assert.equal(client.dispatchResponse({ jsonrpc: "2.0", id: "someone-else", result: {} }), false);

  client.disable("host does not support peers");
  await assert.rejects(client.me(), (err) => err.code === sdk.PEERS_ERR_NOT_GRANTED);
});
