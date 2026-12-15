// Session Tools Demo — session-scoped custom tools for anna.agent.session.
//
// The app hands its agent session three of its own functions as tools. The
// model decides when to call them; the SDK runs the matching handler in this
// page and sends the result back; the host continues the same run. There is
// no tool loop in this file.
//
//   1. documentService   the app's ordinary functions (no agent concepts)
//   2. TOOLS             what the model sees: name, description, JSON Schema
//   3. TOOL_HANDLERS     what the SDK calls when the model picks a tool
//   4. session + run     the same code as any other agent session
//   5. the Executa twin  the same tools, defined and executed by the app's
//                        bundled Executa (executas/session-tools-python)
//
// Design: matrix-nexus docs/design/anna-app-agent-session-custom-tools.md

import { AnnaAppRuntime } from "/static/anna-apps/_sdk/latest/index.js";

const $ = (id) => document.getElementById(id);
const docEl = $("doc");
const promptEl = $("prompt");
const runBtn = $("run-btn");
const cancelBtn = $("cancel-btn");
const callsEl = $("calls");
const previewEl = $("preview");
const replyEl = $("reply");
const errorsEl = $("errors");
const sessionInfoEl = $("session-info");
const whereSel = $("where");
const whereNoteEl = $("where-note");

function showError(message) {
  errorsEl.textContent = message;
  errorsEl.hidden = false;
}

// ── 1. The app's own functions ────────────────────────────────────────────

const documentService = {
  read() {
    return docEl.value;
  },
  replaceAll(find, replacement) {
    const parts = docEl.value.split(find);
    if (parts.length === 1) {
      // The message goes to the model as the tool's error; say how to recover.
      throw new Error(
        `"${find}" does not occur in the document. Call read_document and use an exact substring.`
      );
    }
    docEl.value = parts.join(replacement);
    return parts.length - 1;
  },
  // Draws the document on a canvas and returns the PNG as base64.
  renderPng() {
    const canvas = document.createElement("canvas");
    canvas.width = 640;
    canvas.height = 360;
    const g = canvas.getContext("2d");
    g.fillStyle = "#ffffff";
    g.fillRect(0, 0, canvas.width, canvas.height);
    g.fillStyle = "#111111";
    g.font = "16px system-ui, sans-serif";
    docEl.value
      .split("\n")
      .slice(0, 16)
      .forEach((line, i) => g.fillText(line.slice(0, 80), 16, 28 + i * 20));
    const dataUrl = canvas.toDataURL("image/png");
    previewEl.src = dataUrl;
    previewEl.hidden = false;
    return dataUrl.slice(dataUrl.indexOf(",") + 1);
  },
};

// ── 2. Tool definitions — plain JSON, sent to the host at session create ──
//
// The host validates the model's arguments against inputSchema before the
// call reaches this page; a call that does not match never arrives.

const NO_ARGS = { type: "object", properties: {}, additionalProperties: false };

const TOOLS = [
  {
    name: "read_document",
    description:
      "Read the document open in the editor. Returns its text with 1-based line numbers.",
    inputSchema: NO_ARGS,
  },
  {
    name: "replace_text",
    description:
      "Replace every occurrence of an exact substring in the document. Fails if the substring does not occur.",
    inputSchema: {
      type: "object",
      properties: {
        find: { type: "string", minLength: 1, description: "Exact text to find." },
        replace: { type: "string", description: "Text to put in its place." },
      },
      required: ["find", "replace"],
      additionalProperties: false,
    },
  },
  {
    name: "render_preview",
    description:
      "Render the document as an image and return it, to check how it looks.",
    inputSchema: NO_ARGS,
  },
];

// ── 3. Handlers — local callbacks, never sent over the wire ───────────────
//
// Return a string, or { content, attachments } to include images. A thrown
// error is reported to the model as the tool's failure.

const TOOL_HANDLERS = {
  read_document: () =>
    documentService
      .read()
      .split("\n")
      .map((line, i) => `${i + 1}: ${line}`)
      .join("\n"),

  replace_text: ({ find, replace }) =>
    `Replaced ${documentService.replaceAll(find, replace)} occurrence(s).`,

  render_preview: () => ({
    content: "Preview of the current document.",
    attachments: [
      { type: "image/png", data: documentService.renderPng(), filename: "preview.png" },
    ],
  }),
};

// ── 4. Session and run ────────────────────────────────────────────────────

const SYSTEM_PROMPT =
  "You are an editing assistant for the document open in this app. " +
  "Use the tools to read and change it. Never claim an edit you did not make with replace_text. " +
  "Keep replies short.";

let anna = null;
let session = null;
let activeRun = null;

async function getSession() {
  if (!session) {
    session = await anna.agent.session({
      submode: "auto",
      label: "session-tools-demo",
      systemPrompt: SYSTEM_PROMPT,
      // No platform tools in this session: the model has exactly the three
      // tools below. Leave quotaCaps out to use platform tools alongside them.
      quotaCaps: { allowed_tools: [] },
      tools: TOOLS,
      toolHandlers: TOOL_HANDLERS,
    });
    sessionInfoEl.textContent =
      `${session.app_session_uuid} · tools: ${session.granted_tools.join(", ")}`;
  }
  return session;
}

// A call's id is the same in every frame about it: tool_call.call_id and the
// id of the tool_end that closes it.
function logCall(frame) {
  const li = document.createElement("li");
  li.dataset.callId = frame.call_id;
  li.textContent = `▶ ${frame.name}(${JSON.stringify(frame.arguments)})`;
  callsEl.appendChild(li);
}

function logEnd(end) {
  const li = [...callsEl.children].find((el) => el.dataset.callId === end.id);
  if (!li) return;
  const mark = end.is_error ? "✗" : "✓";
  li.className = end.is_error ? "failed" : "ok";
  li.textContent = `${mark}${li.textContent.slice(1)}\n   → ${String(end.output).slice(0, 200)}`;
}

async function runInPage() {
  const s = await getSession();
  activeRun = s.run({ content: promptEl.value });
  cancelBtn.disabled = false;
  for await (const frame of activeRun) {
    if (frame.event === "tool_call") {
      // Shown for progress only: the SDK is already running the handler.
      logCall(frame);
    } else if (frame.event === "error") {
      showError(`${frame.code}: ${frame.message}`);
    } else if (frame.event === "sse") {
      if (frame.error) showError(String(frame.error));
      const delta = frame.choices?.[0]?.delta;
      if (delta?.content) replyEl.textContent += delta.content;
      if (delta?.tool_end) logEnd(delta.tool_end);
      if (delta?.task_cancelled) replyEl.textContent += "\n[cancelled]";
    }
  }
}

// ── 5. The same tools, executed in the bundled Executa ────────────────────
//
// Nothing above is involved. The Executa creates its own session with the
// same three tools (Python SDK: tools + tool_handlers) and runs the handlers
// in its own process; the document travels there with the invoke and comes
// back edited. One tools.invoke answers once, so the call log is drawn when
// the turn ends rather than live.

// `anna-tool-ids.js` (generated by `anna-app dev` / `apps publish`) maps the
// bundled handle to the server-minted tool_id. The literal is only a
// fallback for runs where no sidecar is present.
const EXECUTA_HANDLE = "session-tools";
const EXECUTA_TOOL_ID =
  (window.__ANNA_TOOL_IDS__ && window.__ANNA_TOOL_IDS__[EXECUTA_HANDLE]) ||
  "tool-test-session-tools-12345678";
// One tools.invoke holds the whole agent turn, tool calls included.
const EXECUTA_RUN_TIMEOUT_MS = 180000;

let executaSessionUuid = "";
let executaTools = [];
let executaRunId = null;

// One document_agent(op) call. The Executa answers in-band —
// {ok:true, result} or {ok:false, error:{code, name, message}}.
async function invokeExecuta(op, args = {}, timeoutMs = undefined) {
  const payload = { tool_id: EXECUTA_TOOL_ID, method: "document_agent", args: { op, ...args } };
  let opts;
  if (timeoutMs !== undefined) {
    // Into the payload (server-side deadline) AND the SDK's local timer.
    payload.timeoutMs = timeoutMs;
    opts = { timeoutMs: timeoutMs + 5000 };
  }
  const reply = await anna.tools.invoke(payload, opts);
  if (reply && reply.ok === false) {
    const e = reply.error || {};
    throw new Error(`${e.name || e.code}: ${e.message || "agent session error"}`);
  }
  return reply && reply.result;
}

async function runInExecuta() {
  // Chosen here so Cancel can name the run while this invoke is in flight.
  executaRunId = `run_${crypto.randomUUID().replaceAll("-", "").slice(0, 16)}`;
  cancelBtn.disabled = false;
  const r = await invokeExecuta(
    "run",
    {
      prompt: promptEl.value,
      document: docEl.value,
      app_session_uuid: executaSessionUuid,
      run_id: executaRunId,
    },
    EXECUTA_RUN_TIMEOUT_MS
  );
  executaSessionUuid = r.app_session_uuid;
  // Only a create reports the tool surface; a later run attaches to the session.
  if (r.granted_tools.length) executaTools = r.granted_tools;
  sessionInfoEl.textContent =
    `${r.app_session_uuid} · tools: ${executaTools.join(", ")} · handlers in the Executa`;
  docEl.value = r.document;
  for (const call of r.calls) {
    logCall(call);
    if ("output" in call) logEnd({ id: call.call_id, output: call.output, is_error: call.is_error });
  }
  if (r.preview_png) {
    previewEl.src = `data:image/png;base64,${r.preview_png}`;
    previewEl.hidden = false;
  }
  replyEl.textContent = r.reply + (r.cancelled ? "\n[cancelled]" : "");
  if (r.error) showError(`${r.error.code}: ${r.error.message}`);
}

// tools.list() names the Executas this window may invoke; hosts that track
// deployment also report a per-tool status.
async function checkExecuta() {
  let reason = null;
  try {
    const r = await anna.tools.list();
    const entry = ((r && r.tools) || []).find((t) => t.tool_id === EXECUTA_TOOL_ID);
    if (!entry) reason = "the optional bundled Executa is not installed for this app";
    else if (entry.status && entry.status !== "available") reason = `the bundled Executa is ${entry.status} on your agent`;
  } catch (err) {
    reason = `tools.list failed: ${(err && err.message) || err}`;
  }
  whereSel.querySelector('option[value="executa"]').disabled = Boolean(reason);
  if (reason) whereSel.value = "page";
  whereNoteEl.textContent = reason ? `Executa execution is off — ${reason}.` : "";
}

async function run() {
  errorsEl.hidden = true;
  callsEl.replaceChildren();
  replyEl.textContent = "";
  runBtn.disabled = true;
  whereSel.disabled = true;
  try {
    await (whereSel.value === "executa" ? runInExecuta() : runInPage());
  } catch (err) {
    showError(err.message || String(err));
  } finally {
    activeRun = null;
    executaRunId = null;
    cancelBtn.disabled = true;
    runBtn.disabled = false;
    whereSel.disabled = false;
  }
}

async function main() {
  anna = await AnnaAppRuntime.connect();
  // Follow the host's theme, not the OS: style.css keys its colours off
  // <html data-theme>. Fires once with the current value, then on changes.
  anna.onThemeChange(({ theme }) => {
    document.documentElement.dataset.theme = theme;
  });
  // Hosts that ship session tools expose this raw RPC on the namespace.
  if (typeof anna.agent.session.toolResult !== "function") {
    showError(
      "This host does not provide session tools (anna.agent.session tools + toolHandlers) yet. " +
        "See README.md for the required versions."
    );
    return;
  }
  runBtn.addEventListener("click", run);
  cancelBtn.addEventListener("click", () => {
    if (session && activeRun?.runId) session.cancel(activeRun.runId).catch(() => {});
    // A second invoke, while the one holding the run is still in flight.
    if (executaRunId) invokeExecuta("cancel", { run_id: executaRunId }).catch(() => {});
  });
  window.addEventListener("pagehide", () => {
    if (session) session.delete().catch(() => {});
    if (executaSessionUuid) {
      invokeExecuta("close", { app_session_uuid: executaSessionUuid }).catch(() => {});
    }
  });
  await checkExecuta();
  runBtn.disabled = false;
}

main().catch((err) => showError(`runtime.connect: ${err.message || err}`));
