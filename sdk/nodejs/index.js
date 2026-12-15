/**
 * @anna/executa-sdk — Node.js helpers for Executa plugins.
 *
 * Exposes:
 *   - SamplingClient (./sampling.js)
 *   - StorageClient + FilesClient (./storage.js) for Anna Persistent Storage
 *   - InvokeContext (./context.js) — typed view of params.context with
 *     remainingS() / expired() helpers honouring the host deadline_ms.
 *   - PeersClient (./peers.js) — cross-user messaging (`peers/*`).
 *   - AgentSessionClient (./agent.js) — agent sessions (`agent/*`): live
 *     frames, and session tools whose handlers run in this process.
 *   - emitProgress (./progress.js) — long-job progress notifications for
 *     the tools.invokeAsync channel.
 *   - makeResponseRouter helper to multiplex stdin frames across clients.
 */

const sampling = require("./sampling");
const storage = require("./storage");
const image = require("./image");
const media = require("./media");
const hostUpload = require("./host_upload");
const web = require("./web");
const peers = require("./peers");
const agent = require("./agent");
const context = require("./context");
const progress = require("./progress");

module.exports = {
  ...sampling,
  ...storage,
  ...image,
  ...media,
  ...hostUpload,
  ...web,
  ...peers,
  ...agent,
  ...context,
  ...progress,
};
