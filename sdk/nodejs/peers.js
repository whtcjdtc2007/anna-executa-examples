/**
 * PeersClient — cross-user messaging over reverse JSON-RPC.
 *
 * `peers` lets an App under one user's account exchange opaque events with
 * the same App under another user's account: exact-username addressing,
 * invitation and consent, a per-channel append-only event log, a public-key
 * directory and channel-scoped blobs. The platform stores and relays bytes
 * it never parses — `body` and `public` are standard base64 strings.
 *
 * Every method is the reverse-RPC twin of the App UI's Host API method of
 * the same name (`peers/channel.open` ↔ `anna.peers.channel.open`): same
 * parameters, same result, same rules, same data.
 *
 * Identity: the host authorizes these calls with the `storage_token` it
 * minted for the invoke. The token must carry an App identity — the Executa
 * runs for an App's window / job, or is owned by an App. An Executa with no
 * owning App is refused (PEERS_ERR_NOT_GRANTED); the host does not pick an
 * App for it. The App's manifest must declare `ui.host_api.peers = true`.
 *
 * Receiving: there is no push to an Executa. Poll `channel.list()` (each
 * channel reports `last_seq`) and `channel.read({after_seq})`.
 *
 * Two things to know: an Executa that decrypts holds keys and plaintext on
 * the Agent's machine; and events are written by other users — treat their
 * content as untrusted input before handing it to anything that can call
 * tools.
 *
 * Threading model identical to SamplingClient / WebClient:
 *   - Construct one PeersClient per process.
 *   - Feed every parsed JSON-RPC frame received on stdin to
 *     `peers.dispatchResponse(msg)`; pair with `makeResponseRouter()`.
 *
 * Error codes — keep in sync with matrix/src/executa/peers.py:
 *   PEERS_ERR_NOT_GRANTED         = -32081
 *   PEERS_ERR_INVALID_REQUEST     = -32082
 *   PEERS_ERR_NOT_FOUND           = -32083
 *   PEERS_ERR_FORBIDDEN           = -32084
 *   PEERS_ERR_CHANNEL_UNAVAILABLE = -32085
 *   PEERS_ERR_PAYLOAD_TOO_LARGE   = -32086
 *   PEERS_ERR_UPSTREAM            = -32089
 *
 * See matrix-nexus docs/design/apps/chat-e2ee.md §6 for the contract.
 */

"use strict";

const crypto = require("node:crypto");

const { attachInvokeContext } = require("./context");

// Wire methods — keep in sync with matrix/src/executa/protocol.py.
const PEERS_METHODS = [
  "me",
  "lookup",
  "block",
  "report",
  "keys.publish",
  "channel.open",
  "channel.list",
  "channel.respond",
  "channel.leave",
  "channel.append",
  "channel.read",
  "blob.create",
  "blob.url",
];

const PEERS_ERR_NOT_GRANTED = -32081;
const PEERS_ERR_INVALID_REQUEST = -32082;
const PEERS_ERR_NOT_FOUND = -32083;
const PEERS_ERR_FORBIDDEN = -32084;
const PEERS_ERR_CHANNEL_UNAVAILABLE = -32085;
const PEERS_ERR_PAYLOAD_TOO_LARGE = -32086;
const PEERS_ERR_TIMEOUT = -32087; // SDK-local: no reply within the timeout
const PEERS_ERR_UPSTREAM = -32089;

class PeersError extends Error {
  constructor(code, message, data) {
    super(`[${code}] ${message}`);
    this.name = "PeersError";
    this.code = code;
    this.data = data || {};
  }
}

/**
 * The surface mirrors `anna.peers` in the App runtime SDK:
 *
 *   peers.me()                                   → {username, display_name, avatar_url, public, key_updated_at}
 *   peers.lookup({username})                     → same shape; exact match only
 *   peers.block({username, blocked})             → {blocked}
 *   peers.report({channel_uuid, reason, evidence?}) → {reported}
 *   peers.keys.publish({public})                 → {key_updated_at}
 *   peers.channel.open({username})               → Channel
 *   peers.channel.list()                         → {channels}
 *   peers.channel.respond({channel_uuid, accept}) → Channel
 *   peers.channel.leave({channel_uuid})          → {left}
 *   peers.channel.append({channel_uuid, client_msg_id, body}) → {seq, created_at}
 *   peers.channel.read({channel_uuid, after_seq?, before_seq?, limit?}) → {events, last_seq}
 *   peers.blob.create({channel_uuid, size})      → {blob_id, put_url, headers, expires_at}
 *   peers.blob.url({channel_uuid, blob_id})      → {get_url, expires_at}
 *
 * Each takes an optional second argument `{timeoutMs}` (default 30_000).
 */
class PeersClient {
  constructor(opts = {}) {
    this._writeFrame =
      opts.writeFrame ||
      ((msg) => {
        process.stdout.write(JSON.stringify(msg) + "\n");
      });
    /** @type {Map<string, {resolve: Function, reject: Function, timer: NodeJS.Timeout}>} */
    this._pending = new Map();
    this._disabledReason = null;

    for (const method of PEERS_METHODS) {
      const call = (args, callOpts) =>
        this._call(`peers/${method}`, { ...(args || {}) }, (callOpts && callOpts.timeoutMs) || 30_000);
      const [group, name] = method.split(".");
      if (name) (this[group] = this[group] || {})[name] = call;
      else this[group] = call;
    }
  }

  disable(reason) {
    this._disabledReason = reason;
  }

  dispatchResponse(msg) {
    if (!msg || typeof msg !== "object" || "method" in msg) return false;
    const id = msg.id;
    if (id == null) return false;
    const pending = this._pending.get(id);
    if (!pending) return false;
    this._pending.delete(id);
    clearTimeout(pending.timer);
    if (msg.error) {
      pending.reject(
        new PeersError(
          Number(msg.error.code) || -32603,
          String(msg.error.message || "unknown error"),
          msg.error.data
        )
      );
    } else {
      pending.resolve(msg.result || {});
    }
    return true;
  }

  _call(method, params, timeoutMs) {
    if (this._disabledReason) {
      return Promise.reject(new PeersError(PEERS_ERR_NOT_GRANTED, this._disabledReason));
    }
    const reqId = crypto.randomUUID();
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        if (this._pending.delete(reqId)) {
          reject(new PeersError(PEERS_ERR_TIMEOUT, `${method} timed out after ${timeoutMs}ms`));
        }
      }, timeoutMs);
      this._pending.set(reqId, { resolve, reject, timer });
      try {
        this._writeFrame({
          jsonrpc: "2.0",
          id: reqId,
          method,
          params: attachInvokeContext(params),
        });
      } catch (err) {
        clearTimeout(timer);
        this._pending.delete(reqId);
        reject(err);
      }
    });
  }
}

module.exports = {
  PeersClient,
  PeersError,
  PEERS_METHODS,
  PEERS_ERR_NOT_GRANTED,
  PEERS_ERR_INVALID_REQUEST,
  PEERS_ERR_NOT_FOUND,
  PEERS_ERR_FORBIDDEN,
  PEERS_ERR_CHANNEL_UNAVAILABLE,
  PEERS_ERR_PAYLOAD_TOO_LARGE,
  PEERS_ERR_TIMEOUT,
  PEERS_ERR_UPSTREAM,
};
