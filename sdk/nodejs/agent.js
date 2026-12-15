/**
 * AgentSessionClient — `agent/*` reverse JSON-RPC: the same agent sessions an
 * App page uses through `anna.agent.session`, from a stdio plugin.
 *
 *   client.create(opts)               → agent/session.create
 *   client.attach(uuid, opts)         → agent/session.refresh + a handle for an existing session
 *   client.catalog()                  → agent/session.catalog
 *   client.list(opts)                 → agent/session.list
 *   client.refresh(uuid, opts)        → agent/session.refresh
 *   client.runStatus(uuid, runId)     → agent/session.run.status
 *   client.frames(streamId, opts)     → agent/session.frames
 *   client.complete(opts)             → agent/complete
 *   session.run(opts)                 → agent/session.run (+ live agent/session.frame)
 *   session.cancel(runId)             → agent/session.cancel
 *   session.runStatus(runId)          → agent/session.run.status
 *   session.history()                 → agent/session.history
 *   session.refresh(opts)             → agent/session.refresh
 *   session.delete()                  → agent/session.delete
 *   session.toolResult(callId, ...)   → agent/session.tool_result
 *
 * Auth: the plugin never sees a session token — the host keeps it, keyed by
 * `app_session_uuid`.
 *
 * Frames: `run()` returns an async iterator. The host pushes each frame as an
 * `agent/session.frame` notification while the run is in flight and still
 * answers with the complete `frames` list, which stays authoritative. Frames
 * are yielded in `seq` order as soon as they form a contiguous prefix; the
 * rest comes from the response — no duplicates, no gaps, whether or not the
 * host pushes at all.
 *
 * A response carries at most 4096 frames. A longer run is delivered through
 * live frames only — its response has `frames: []` and `frames_omitted: true`
 * — so it needs the stdin loop wired to `dispatchNotification()`; unwired,
 * only the final text is recovered (and a warning is logged).
 *
 * Session tools: pass `tools` (definitions) and `toolHandlers` (local
 * functions) to `create`. The model picks a tool, the host pushes a
 * `tool_call` frame, the SDK runs your handler in this process and submits
 * what it returns — the whole tool-calling loop happens inside one `run()`:
 *
 *   const session = await agent.create({
 *     tools: [{ name: "read_document", description: "Read the document.",
 *               inputSchema: { type: "object", properties: {} } }],
 *     toolHandlers: { read_document: async (args, call) => DOCUMENT },
 *   });
 *   for await (const frame of session.run({ content: "Summarise the document." })) { ... }
 *
 * Handlers fire when the `tool_call` frame ARRIVES, not when your loop
 * reaches it, so the stdin loop must route notifications:
 *
 *   if (!("method" in msg)) { agent.dispatchResponse(msg) || sampling.dispatchResponse(msg); return; }
 *   if (agent.dispatchNotification(msg)) return;
 *
 * Without that wiring every tool call ends by timeout.
 *
 * Constants — keep in sync with matrix/src/executa/protocol.py.
 */

"use strict";

const crypto = require("node:crypto");

const { attachInvokeContext, bindInvoke, getCurrentInvokeId } = require("./context");
const { SamplingError } = require("./sampling");

const METHOD_AGENT_SESSION_CREATE = "agent/session.create";
const METHOD_AGENT_SESSION_RUN = "agent/session.run";
const METHOD_AGENT_SESSION_CANCEL = "agent/session.cancel";
const METHOD_AGENT_SESSION_HISTORY = "agent/session.history";
const METHOD_AGENT_SESSION_DELETE = "agent/session.delete";
const METHOD_AGENT_SESSION_LIST = "agent/session.list";
const METHOD_AGENT_SESSION_REFRESH = "agent/session.refresh";
const METHOD_AGENT_SESSION_RUN_STATUS = "agent/session.run.status";
const METHOD_AGENT_SESSION_FRAMES = "agent/session.frames";
const METHOD_AGENT_SESSION_CATALOG = "agent/session.catalog";
const METHOD_AGENT_SESSION_TOOL_RESULT = "agent/session.tool_result";
const METHOD_AGENT_COMPLETE = "agent/complete";
// Host → plugin notification (no `id`): one live frame of an in-flight run.
const METHOD_AGENT_SESSION_FRAME = "agent/session.frame";

const AGENT_ERR_NOT_GRANTED = -32041;
const AGENT_ERR_SESSION_NOT_FOUND = -32042;
const AGENT_ERR_INVALID_REQUEST = -32043;
const AGENT_ERR_SUBMODE_MISMATCH = -32044;
const AGENT_ERR_QUOTA_EXCEEDED = -32045;
const AGENT_ERR_PROVIDER_ERROR = -32046;
const AGENT_ERR_RATE_LIMITED = -32047;
const AGENT_ERR_TOOL_NOT_GRANTED = -32048;
// `tool_result` for a call that is no longer waiting (already answered /
// timed out / cancelled / unknown). Safe to ignore.
const AGENT_ERR_TOOL_CALL_NOT_PENDING = -32049;
// Shared with the sampling surface (same auth plumbing).
const AGENT_ERR_TIMEOUT = -32005;
const AGENT_ERR_NOT_NEGOTIATED = -32008;

/** Extends SamplingError so one `catch` covers both surfaces. */
class AgentError extends SamplingError {
  constructor(code, message, data) {
    super(code, message, data);
    this.name = "AgentError";
  }
}

function toText(value) {
  if (typeof value === "string") return value;
  if (value == null) return "";
  try {
    return JSON.stringify(value) ?? String(value);
  } catch {
    return String(value);
  }
}

/**
 * Handler return value → `agent/session.tool_result` fields.
 *
 *   string                       → that text
 *   object with a `content` key  → `content` (+ optional `attachments`, e.g.
 *                                  `[{type: "image/png", data: "<base64>"}]`)
 *   null / undefined             → an empty result
 *   anything else                → its JSON serialization
 */
function normalizeToolResult(value) {
  if (value && typeof value === "object" && !Array.isArray(value) && "content" in value) {
    const out = { content: toText(value.content) };
    if (Array.isArray(value.attachments) && value.attachments.length) {
      out.attachments = value.attachments;
    }
    return out;
  }
  return { content: toText(value) };
}

function isFinal(frame) {
  return Boolean(frame) && typeof frame === "object" && frame.event === "final";
}

function toolNames(tools) {
  return (Array.isArray(tools) ? tools : [])
    .map((t) => (t && typeof t === "object" ? t.name : undefined))
    .filter((n) => typeof n === "string");
}

function dropNullish(obj) {
  return Object.fromEntries(Object.entries(obj).filter(([, v]) => v != null));
}

/**
 * Handle for one agent session. Create it with `client.create()` or
 * `client.attach()`.
 */
class AgentSession {
  constructor(client, info, toolHandlers) {
    const granted = Array.isArray(info.granted_tools) ? info.granted_tools : [];
    this._client = client;
    // Local handlers for this session's tools; never sent to the host.
    this._toolHandlers = toolHandlers && typeof toolHandlers === "object" ? toolHandlers : null;
    this.uuid = info.app_session_uuid;
    this.expiresIn = Number(info.expires_in) || 600;
    this.kind = info.kind || "agent";
    this.agentSubmode = info.agent_submode ?? null;
    this.fixedClientId = info.fixed_client_id ?? null;
    this.grantedTools = granted;
    // True when the session inherits the user's conversation toolkit —
    // `grantedTools` then starts with the "*" sentinel. False with an empty
    // `grantedTools` means a text-only session.
    this.inheritHostTools = Boolean(info.inherit_host_tools ?? granted.includes("*"));
    this.threadId = info.thread_id ?? null;
    this.systemPrompt = info.system_prompt ?? null;
    // Long-lived session: expires after 30 idle days, no absolute lifetime.
    this.persistent = info.persistent === true;
  }

  /**
   * Run one agent turn; iterate the frames as the host produces them.
   *
   * A failed run throws {@link AgentError} after the frames that had already
   * arrived. Leaving the loop early (`break` / throw) cancels the upstream
   * run on a best-effort basis so it stops consuming quota.
   *
   * A run of more than 4096 frames does not fit in a response: the live
   * frames — ending with the `final` frame — are then the whole sequence.
   * With an unwired stdin loop only the `final` frame is yielded.
   *
   * Session tools: when the session has `toolHandlers`, each `tool_call`
   * frame runs its handler the moment it arrives and the result is submitted
   * for you — whether or not you iterate. The frame is still yielded, for
   * display. Handlers run in the invoke this `run()` was called from; the
   * time they take counts against `timeoutMs` when one is set.
   *
   * @param {object} opts
   * @param {string} opts.content
   * @param {object[]} [opts.attachments]
   * @param {number} [opts.recursionLimit]     raises the run's step limit above
   *   the user's own setting (clamped by the platform); not sent when omitted
   * @param {string} [opts.runId]              generated when omitted
   * @param {string} [opts.systemPrompt]       this turn only
   * @param {object} [opts.modelPreferences]   this turn only (soft preference)
   * @param {string[]} [opts.allowedTools]     narrow this turn's tools by name
   * @param {boolean|object} [opts.thinking]   this turn only: `false` off,
   *   `true` on at the model's default level, or `{enabled, effort}` /
   *   `{budgetTokens}`. Same shape as `sampling/createMessage`. Not sent when
   *   omitted — the model's own default applies; the `run_meta` frame's
   *   `thinking` field reports what took effect.
   * @param {number} [opts.timeoutMs]          how long to wait for the run's
   *   response. Omitted: until the host answers — a run has no fixed length,
   *   and the host fails it when the connection to the platform goes silent.
   * @returns {AsyncGenerator<object>}
   */
  run(opts = {}) {
    // Captured now: frames arrive from the stdin loop, which has no invoke
    // bound, and the generator body only starts on the first `next()`.
    return this._run(opts, getCurrentInvokeId());
  }

  async *_run(opts, invokeId) {
    const client = this._client;
    // `run_id` is the only key tying live frames to this run before the
    // response arrives, so it is always sent.
    const runId = opts.runId || `run_${crypto.randomBytes(8).toString("hex")}`;
    const body = {
      app_session_uuid: this.uuid,
      content: opts.content,
      attachments: opts.attachments,
      recursion_limit: opts.recursionLimit,
      run_id: runId,
      stream: true,
      systemPrompt: opts.systemPrompt,
      modelPreferences: opts.modelPreferences,
      allowed_tools: opts.allowedTools && opts.allowedTools.length ? [...opts.allowedTools] : undefined,
      thinking: opts.thinking ?? undefined,
    };

    const stream = { items: [], wake: null };
    client._streams.set(runId, stream);
    if (this._toolHandlers) {
      // Registered before the request goes out: the first `tool_call` frame
      // can arrive right behind it.
      client._toolRuns.set(runId, { session: this, invokeId, seen: new Set() });
    }
    let settled = null;
    const request = bindInvoke(invokeId, () =>
      client._request(METHOD_AGENT_SESSION_RUN, body, opts.timeoutMs ?? null)
    );
    request.promise
      .then(
        (result) => (settled = { result }),
        (error) => (settled = { error })
      )
      .then(() => stream.wake && stream.wake());

    let nextSeq = 0;
    let live = 0;
    let sawFinal = false; // a `final` frame was yielded
    const early = new Map();
    let finished = false;
    try {
      for (;;) {
        while (stream.items.length) {
          const item = stream.items.shift();
          live += 1;
          if (Number.isInteger(item.seq) && item.seq >= nextSeq) early.set(item.seq, item.frame);
          while (early.has(nextSeq)) {
            const frame = early.get(nextSeq);
            early.delete(nextSeq);
            nextSeq += 1;
            sawFinal = sawFinal || isFinal(frame);
            yield frame;
          }
        }
        if (settled) break;
        await new Promise((resolve) => (stream.wake = resolve));
        stream.wake = null;
      }
      if (settled.error) throw settled.error;
      const rest = (settled.result.frames || []).slice(nextSeq);
      const toolRun = client._toolRuns.get(runId);
      if (toolRun) client._warnUndeliveredToolCalls(rest, live, toolRun.seen);
      for (const frame of rest) {
        sawFinal = sawFinal || isFinal(frame);
        yield frame;
      }
      if (settled.result.frames_omitted) {
        // Too long for a response: the live frames were the delivery.
        if (live === 0) client._warnUnwiredLongRun(runId);
        if (!sawFinal && isFinal(settled.result.final)) yield settled.result.final;
      }
      finished = true;
    } finally {
      client._streams.delete(runId);
      client._toolRuns.delete(runId);
      if (!finished && !settled) {
        // The caller left the loop early: stop waiting, and stop the upstream
        // run so it does not keep burning quota.
        client._forget(request.id);
        try {
          await bindInvoke(invokeId, () => this.cancel(runId));
        } catch {
          /* best effort */
        }
      }
    }
  }

  /**
   * Answer a `tool_call` frame yourself. Only needed for a session created
   * with `tools` but without `toolHandlers`.
   *
   * @param {string} callId
   * @param {string} [content]  what the model reads (the error message on `isError`)
   * @param {object} [opts]
   * @param {object[]} [opts.attachments]  images for a vision model
   * @param {boolean} [opts.isError]
   * @param {number} [opts.timeoutMs=30000]
   * @returns {Promise<{accepted: boolean, truncated: boolean}>} A call that
   *   is no longer waiting rejects with `AGENT_ERR_TOOL_CALL_NOT_PENDING` —
   *   safe to ignore.
   */
  toolResult(callId, content = "", opts = {}) {
    return this._client._call(
      METHOD_AGENT_SESSION_TOOL_RESULT,
      {
        app_session_uuid: this.uuid,
        call_id: callId,
        content,
        attachments: opts.attachments && opts.attachments.length ? opts.attachments : undefined,
        is_error: opts.isError ? true : undefined,
      },
      opts.timeoutMs ?? 30_000
    );
  }

  /** Run the handler for one `tool_call` frame and submit its result. Never
   *  rejects: every outcome becomes a `tool_result`, so the call ends now
   *  instead of at the host's tool timeout. */
  async _answerToolCall(frame, runId) {
    const callId = frame.call_id;
    const name = String(frame.name || "");
    let answer;
    try {
      const handler = Object.prototype.hasOwnProperty.call(this._toolHandlers, name)
        ? this._toolHandlers[name]
        : undefined;
      if (typeof handler !== "function") {
        throw new Error(`no handler registered for tool "${name}"`);
      }
      const args = frame.arguments && typeof frame.arguments === "object" ? frame.arguments : {};
      answer = normalizeToolResult(await handler(args, { callId, name, runId }));
    } catch (e) {
      answer = { content: String((e && e.message) || e), isError: true };
    }
    try {
      await this.toolResult(callId, answer.content, answer);
    } catch (e) {
      // A late result (the call timed out or the run was cancelled meanwhile)
      // is expected; anything else is worth a line.
      if (!e || e.code !== AGENT_ERR_TOOL_CALL_NOT_PENDING) {
        this._client._warn(`tool_result for ${name} (${callId}) was rejected: ${(e && e.message) || e}`);
      }
    }
  }

  cancel(runId) {
    return this._client._call(METHOD_AGENT_SESSION_CANCEL, { app_session_uuid: this.uuid, run_id: runId });
  }

  /** Point-in-time status of one run. Check it before re-running after a
   *  broken `run()`: `"completed"` means the run executed and was billed. */
  runStatus(runId, opts = {}) {
    return this._client.runStatus(this.uuid, runId, opts);
  }

  history() {
    return this._client._call(METHOD_AGENT_SESSION_HISTORY, { app_session_uuid: this.uuid });
  }

  delete() {
    return this._client._call(METHOD_AGENT_SESSION_DELETE, { app_session_uuid: this.uuid });
  }

  /** Re-mint this session's token and slide its idle window. */
  async refresh(opts = {}) {
    const res = await this._client.refresh(this.uuid, opts);
    if (res && res.expires_in != null && Number.isFinite(Number(res.expires_in))) {
      this.expiresIn = Number(res.expires_in);
    }
    return res;
  }
}

class AgentSessionClient {
  /**
   * @param {object} [opts]
   * @param {(msg: object) => void} [opts.writeFrame]  defaults to one
   *   newline-delimited JSON object on `process.stdout`.
   * @param {(message: string) => void} [opts.warn]  defaults to `console.warn`
   *   (stderr — stdout is the protocol channel).
   */
  constructor(opts = {}) {
    this._writeFrame =
      opts.writeFrame ||
      ((msg) => {
        process.stdout.write(JSON.stringify(msg) + "\n");
      });
    this._warn = opts.warn || ((message) => console.warn(`[executa-sdk] ${message}`));
    /** @type {Map<string, {resolve: Function, reject: Function, timer: NodeJS.Timeout}>} */
    this._pending = new Map();
    this._disabledReason = null;
    // In-flight runs awaiting live frames, keyed by `run_id`.
    this._streams = new Map();
    // In-flight runs whose session answers its own tool calls.
    this._toolRuns = new Map();
  }

  /** Mark the agent surface unavailable (e.g. the host did not negotiate v2). */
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
        new AgentError(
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

  /**
   * Route a host → plugin notification (a live `agent/session.frame`). Call
   * it from the stdin loop for every message that carries a `method`.
   * Returns true when the message was an agent frame — even if no run is
   * waiting for it any more.
   */
  dispatchNotification(msg) {
    if (!msg || typeof msg !== "object" || msg.method !== METHOD_AGENT_SESSION_FRAME) return false;
    const params = msg.params;
    if (!params || typeof params !== "object") return true;
    const runId = params.run_id;
    const frame = params.frame;
    const toolRun = this._toolRuns.get(runId);
    if (
      toolRun &&
      frame &&
      frame.event === "tool_call" &&
      typeof frame.call_id === "string" &&
      frame.call_id &&
      !toolRun.seen.has(frame.call_id)
    ) {
      // Before the frame is queued, and regardless of `seq` order: the call
      // must be answered even if the caller never iterates or an earlier
      // frame is still missing. Bound to the invoke the run was started from,
      // so the result (and any reverse RPC the handler makes) is attributed
      // to it.
      toolRun.seen.add(frame.call_id);
      bindInvoke(toolRun.invokeId, () => {
        void toolRun.session._answerToolCall(frame, runId);
      });
    }
    const stream = this._streams.get(runId);
    if (stream) {
      stream.items.push(params);
      if (stream.wake) stream.wake();
    }
    return true;
  }

  /** A run too long for its response is delivered through live frames only;
   *  none reached this SDK, so all but the final text is gone. */
  _warnUnwiredLongRun(runId) {
    this._warn(
      `agent run ${runId} produced more frames than a response carries and no live frame reached this SDK, ` +
        "so only its final text was recovered. Route every stdin message that has a `method` to " +
        "AgentSessionClient.dispatchNotification()."
    );
  }

  /** `tool_call` frames that only arrived with the run's response were never
   *  answered by this SDK — by then the run is over. Say why. */
  _warnUndeliveredToolCalls(lateFrames, live, seen) {
    const names = [
      ...new Set(
        lateFrames
          .filter((f) => f && f.event === "tool_call" && !seen.has(f.call_id))
          .map((f) => String(f.name))
      ),
    ].sort();
    if (!names.length) return;
    this._warn(
      live === 0
        ? `session tools ${JSON.stringify(names)} were called but no live frame reached this SDK, so their ` +
            "handlers never ran. Route every stdin message that has a `method` to " +
            "AgentSessionClient.dispatchNotification()."
        : `session tools ${JSON.stringify(names)} were called after the host stopped pushing live frames ` +
            "(the plugin fell behind reading stdin); their handlers did not run."
    );
  }

  /** `timeoutMs === null` waits until the host answers. */
  _request(method, params, timeoutMs = 60_000) {
    if (this._disabledReason) {
      return { id: null, promise: Promise.reject(new AgentError(AGENT_ERR_NOT_NEGOTIATED, this._disabledReason)) };
    }
    const id = crypto.randomUUID();
    const promise = new Promise((resolve, reject) => {
      const timer =
        timeoutMs === null
          ? undefined
          : setTimeout(() => {
              if (this._pending.delete(id)) {
                reject(new AgentError(AGENT_ERR_TIMEOUT, `${method} timed out after ${timeoutMs}ms`));
              }
            }, timeoutMs);
      this._pending.set(id, { resolve, reject, timer });
      try {
        this._writeFrame({
          jsonrpc: "2.0",
          id,
          method,
          params: attachInvokeContext(dropNullish(params || {})),
        });
      } catch (err) {
        clearTimeout(timer);
        this._pending.delete(id);
        reject(err);
      }
    });
    return { id, promise };
  }

  _call(method, params, timeoutMs) {
    return this._request(method, params, timeoutMs).promise;
  }

  /** Stop waiting for a response (its eventual arrival is ignored). */
  _forget(id) {
    const pending = this._pending.get(id);
    if (!pending) return;
    this._pending.delete(id);
    clearTimeout(pending.timer);
  }

  /**
   * Create a session.
   *
   * @param {object} [opts]
   * @param {"agent"|"complete"} [opts.kind="agent"]
   * @param {"auto"|"fixed"} [opts.agentSubmode="auto"]  `"fixed"` needs `fixedClientId`
   * @param {string} [opts.fixedClientId]
   * @param {string} [opts.label]
   * @param {object} [opts.quotaCaps]
   * @param {string} [opts.systemPrompt]   session-level system prompt
   * @param {number} [opts.ttlSeconds=600]
   * @param {object[]} [opts.tools]  tools that exist only in this session:
   *   `[{name, description, inputSchema}]`. They are executed by this plugin
   *   — the host only forwards calls and results. Fixed for the session's
   *   lifetime; `run({allowedTools})` can narrow them per turn.
   * @param {Object<string, (args: object, call: {callId: string, name: string, runId: string}) => any>} [opts.toolHandlers]
   *   local functions by tool name; they stay in this process. Without it,
   *   handle `tool_call` frames yourself and call `session.toolResult()`.
   * @param {boolean} [opts.persistent]  a long-lived session: it expires
   *   after 30 idle days and has no absolute lifetime, where a regular session
   *   lasts 30 idle minutes and at most 24 hours. A host that cannot honour
   *   it is refused the same way as one that drops `tools`.
   * @param {number} [opts.timeoutMs=30000]
   * @returns {Promise<AgentSession>}
   *
   * A host that predates session tools drops `tools` silently and the model
   * would then make results up. That is detected here (a requested name
   * missing from `granted_tools`): the session is deleted and an
   * {@link AgentError} (`-32008`) thrown.
   */
  async create(opts = {}) {
    const kind = opts.kind || "agent";
    const tools = Array.isArray(opts.tools) && opts.tools.length ? opts.tools : undefined;
    const result = await this._call(
      METHOD_AGENT_SESSION_CREATE,
      {
        kind,
        agent_submode: kind === "agent" ? opts.agentSubmode || "auto" : undefined,
        fixed_client_id: opts.fixedClientId,
        label: opts.label,
        quota_caps: opts.quotaCaps,
        system_prompt: opts.systemPrompt,
        ttl_seconds: opts.ttlSeconds ?? 600,
        tools,
        persistent: opts.persistent ? true : undefined,
      },
      opts.timeoutMs ?? 30_000
    );
    const granted = Array.isArray(result.granted_tools) ? result.granted_tools : [];
    const missing = toolNames(tools).filter((n) => !granted.includes(n));
    // A host that predates a feature drops it silently. Never hand back a
    // session without its tools, or a "persistent" one that dies within a day.
    const unsupported = missing.length
      ? `session tools (not granted: ${JSON.stringify(missing)})`
      : opts.persistent && result.persistent !== true
        ? "persistent sessions"
        : null;
    if (unsupported) {
      await this._call(METHOD_AGENT_SESSION_DELETE, { app_session_uuid: result.app_session_uuid }, 10_000).catch(
        () => {} // best effort; the session expires anyway
      );
      throw new AgentError(AGENT_ERR_NOT_NEGOTIATED, `this host does not support ${unsupported}`);
    }
    return new AgentSession(this, { kind, ...result }, opts.toolHandlers);
  }

  /**
   * A usable handle for a session that already exists — one this plugin
   * created earlier (found via `list()`), or one created by the App's page or
   * another Executa of the same App. Refreshes the session (sliding its idle
   * window) to learn what the host knows about it, and binds `toolHandlers`.
   *
   * Attaching is not a precondition: the host obtains and renews a session's
   * ticket on its own, so `run` / `cancel` / `history` / `delete` work on any
   * session this plugin may access, for as long as a run takes. (Hosts older
   * than matrix 1.1.0-beta.62 need the attach, and lose the ticket after ten
   * minutes.)
   *
   * `toolHandlers`: the tool definitions live with the session, but handlers
   * belong to whoever starts a run — `tool_call` frames only go to that run's
   * frame stream. A plugin continuing a session created elsewhere brings its
   * own.
   */
  async attach(appSessionUuid, opts = {}) {
    const result = await this.refresh(appSessionUuid, opts);
    return new AgentSession(this, { ...result, app_session_uuid: result.app_session_uuid || appSessionUuid }, opts.toolHandlers);
  }

  /** Which platform tools a session created right now would resolve. */
  catalog(opts = {}) {
    return this._call(METHOD_AGENT_SESSION_CATALOG, {}, opts.timeoutMs ?? 15_000);
  }

  /** The active sessions this plugin can reach for the current user. */
  async list(opts = {}) {
    const result = await this._call(
      METHOD_AGENT_SESSION_LIST,
      { include_expired: Boolean(opts.includeExpired), limit: opts.limit ?? 50 },
      opts.timeoutMs ?? 15_000
    );
    return Array.isArray(result.sessions) ? result.sessions : [];
  }

  /** Re-mint a session's token and slide its idle window. */
  refresh(appSessionUuid, opts = {}) {
    return this._call(
      METHOD_AGENT_SESSION_REFRESH,
      { app_session_uuid: appSessionUuid, ttl_seconds: opts.ttlSeconds ?? 600 },
      opts.timeoutMs ?? 15_000
    );
  }

  runStatus(appSessionUuid, runId, opts = {}) {
    return this._call(
      METHOD_AGENT_SESSION_RUN_STATUS,
      { app_session_uuid: appSessionUuid, run_id: runId },
      opts.timeoutMs ?? 15_000
    );
  }

  /** Replay a run's archived frames by `seq`. `streamId` must come from
   *  `runStatus()` — the id echoed by `run()` is host-local. */
  frames(streamId, opts = {}) {
    return this._call(
      METHOD_AGENT_SESSION_FRAMES,
      { stream_id: streamId, after_seq: opts.afterSeq ?? 0, limit: opts.limit ?? 500 },
      opts.timeoutMs ?? 30_000
    );
  }

  /** Stateless completion (the reverse-RPC twin of `anna.llm.complete`). */
  complete(opts = {}) {
    return this._call(
      METHOD_AGENT_COMPLETE,
      {
        messages: opts.messages,
        maxTokens: opts.maxTokens,
        systemPrompt: opts.systemPrompt,
        temperature: opts.temperature,
        stopSequences: opts.stopSequences && opts.stopSequences.length ? opts.stopSequences : undefined,
        modelPreferences: opts.modelPreferences,
        metadata: opts.metadata,
      },
      opts.timeoutMs ?? 120_000
    );
  }
}

module.exports = {
  AgentSessionClient,
  AgentSession,
  AgentError,
  METHOD_AGENT_SESSION_CREATE,
  METHOD_AGENT_SESSION_RUN,
  METHOD_AGENT_SESSION_CANCEL,
  METHOD_AGENT_SESSION_HISTORY,
  METHOD_AGENT_SESSION_DELETE,
  METHOD_AGENT_SESSION_LIST,
  METHOD_AGENT_SESSION_REFRESH,
  METHOD_AGENT_SESSION_RUN_STATUS,
  METHOD_AGENT_SESSION_FRAMES,
  METHOD_AGENT_SESSION_CATALOG,
  METHOD_AGENT_SESSION_TOOL_RESULT,
  METHOD_AGENT_SESSION_FRAME,
  METHOD_AGENT_COMPLETE,
  AGENT_ERR_NOT_GRANTED,
  AGENT_ERR_SESSION_NOT_FOUND,
  AGENT_ERR_INVALID_REQUEST,
  AGENT_ERR_SUBMODE_MISMATCH,
  AGENT_ERR_QUOTA_EXCEEDED,
  AGENT_ERR_PROVIDER_ERROR,
  AGENT_ERR_RATE_LIMITED,
  AGENT_ERR_TOOL_NOT_GRANTED,
  AGENT_ERR_TOOL_CALL_NOT_PENDING,
};
