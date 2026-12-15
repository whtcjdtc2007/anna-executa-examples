# anna-app-session-tools-demo

**Session-scoped custom tools** for `anna.agent.session`: give a session
your app's own functions as tools, and let the SDK run the tool-calling
loop.

The app is a tiny document editor. Its agent session gets three tools —
`read_document`, `replace_text`, `render_preview` — that are ordinary
functions of the page. The model decides when to call them. No manifest
tool declaration, no loop in app code.

The same three tools can also run **in an Executa**: the app's optional
bundled Executa defines them with the Python SDK and executes the
handlers in its own process. A switch on the page picks where the tools
run — see [The same tools in an Executa](#the-same-tools-in-an-executa).

> **Requires** host ≥ 1.1.0-beta.250, `@anna-ai/app-runtime` ≥ 0.33.0
> (dispatcher 0.40.0) and `@anna-ai/cli` ≥ 0.1.73. On an older host the
> page says so and leaves **Run** disabled. Executing the tools in the
> Executa additionally needs host ≥ 1.1.0-beta.252, `@anna-ai/cli` ≥
> 0.1.74 and `executa-sdk` ≥ 0.5.0.

## The whole integration

```js
const session = await anna.agent.session({
  submode: "auto",
  tools: [
    {
      name: "replace_text",
      description: "Replace every occurrence of an exact substring in the document.",
      inputSchema: {
        type: "object",
        properties: { find: { type: "string" }, replace: { type: "string" } },
        required: ["find", "replace"],
        additionalProperties: false,
      },
    },
  ],
  toolHandlers: {
    replace_text: ({ find, replace }) =>
      `Replaced ${documentService.replaceAll(find, replace)} occurrence(s).`,
  },
});

for await (const frame of session.run({ content: "Fix the typos." })) {
  // tokens and progress frames, as with any agent session
}
```

- **`tools`** is plain JSON and goes to the host. It is what the model
  sees.
- **`toolHandlers`** stays in the page. The SDK calls the handler when the
  model picks the tool and sends its return value back; the host feeds it
  to the model and continues **the same run**.

`bundle/app.js` is laid out in that order: the app's functions, the tool
definitions, the handlers, then an unremarkable session + run.

## What a handler may return

| Handler does | The model receives |
| --- | --- |
| returns a string | that text |
| returns `{ content, attachments }` | the text, plus the images as visual input (vision models) |
| returns any other value | its JSON |
| throws | the error message, as a failed tool call — it can correct itself and retry |

`attachments` uses the same shape as `session.run({ attachments })`:
`{ type: "image/png", url }` or `{ type, data: "<base64>" }`.
`render_preview` returns a PNG drawn on a canvas this way.

`replace_text` throws when the text is not found. Ask for an edit that
cannot match (*"replace 'foo' with 'bar'"*) to watch the model read the
error and recover.

## What the run emits

Every call has one id, shared by all frames about it:

| Frame | Meaning |
| --- | --- |
| `{event: "sse"}` with `delta.tool_start {id, name, input}` | the model picked a tool |
| `{event: "tool_call", call_id, name, arguments, timeout_ms}` | the call was dispatched to the app — the SDK is running your handler |
| `{event: "sse"}` with `delta.tool_end {id, name, output, is_error?}` | the host has the result (or the failure) |

`call_id` equals the `id` of the matching `tool_start` and `tool_end`.
The page uses `tool_call` and `tool_end` to draw the live call log; it
does nothing else with them.

A call always ends. If the handler never answers — the page was closed,
the handler hung — the host fails the call after `timeout_ms` and the
model is told the tool timed out.

## Things to know

- The host checks the model's arguments against `inputSchema` first. A
  call that does not match is rejected back to the model and never
  reaches your handler.
- Tools belong to the session and are fixed when it is created. For a
  different set, create another session. One run can narrow the set with
  `session.run({ allowed_tools: [...] })`.
- This demo passes `quotaCaps: { allowed_tools: [] }` so the model has
  only the three custom tools. Leave it out to use platform tools
  (`web_search`, `doc_read`, …) alongside your own.
- After a reload, re-bind handlers to an existing session with
  `anna.agent.session.attach(uuid, { toolHandlers })`.
- The host does not run regular expressions from your schema: `pattern`
  is passed to the model but not enforced, and `patternProperties` is
  rejected.
- Limits: definitions 32 KB in total, the arguments of one call 48 KB, a
  result up to 50 000 characters (longer is truncated) and 6 images.
  There is no cap on the number of tools, but some model providers limit
  how many one request may carry.

## The same tools in an Executa

Choose **Tools run in → the bundled Executa** and press Run. Nothing in
the page's tool code is involved any more:
`executas/session-tools-python/session_tools_plugin.py` creates its own
session with the same three tools and runs the handlers in the plugin
process. The page sends the document text with one `anna.tools.invoke`
and gets the edited text, the reply and the call log back.

```python
session = await agent.create(
    tools=TOOLS,                       # same JSON as the page's TOOLS
    tool_handlers={
        "read_document": lambda args, call: doc.numbered(),
        "replace_text": lambda args, call:
            f"Replaced {doc.replace_all(args['find'], args['replace'])} occurrence(s).",
    },
)
async for frame in session.run("Fix the typos."):
    ...
```

The protocol is the page's, one hop further out: `tools` travels with
`agent/session.create`, the `tool_call` frame arrives as an
`agent/session.frame` notification, and the SDK answers it with
`agent/session.tool_result`. What changes is where things live:

| | In the page | In the Executa |
| --- | --- | --- |
| Definitions | `tools` on `anna.agent.session(...)` | `tools=` on `agent.create(...)` |
| Handlers | `toolHandlers`, run in the browser | `tool_handlers=`, run in the plugin process |
| Handler signature | `(args, { callId, name })` | `(arguments, call)` — sync or `async`; `call.call_id`, `call.name`, `call.run_id` |
| What the tools can reach | the page's DOM and state | the plugin's memory, the machine it runs on, its other reverse RPCs |
| Call log | live, from the frames | drawn when the invoke returns (one `tools.invoke` answers once). A page that wants it live subscribes with `anna.agent.onRunFrame(fn)`: it receives the frames of every run of this App's sessions that the page did not start itself — including this Executa's |

Return values follow the same table as above: a string, `{"content",
"attachments"}`, any JSON value, or raise to fail the call.
`render_preview` there returns a PNG built with the standard library.

Three things specific to an Executa:

- **Route notifications in the stdin loop.** Handlers fire when the
  `tool_call` frame arrives, so every message with a `method` must reach
  `agent.dispatch_notification(msg)`. If it does not, no handler ever
  runs, each call ends by timeout, and the SDK logs a warning when the
  run returns.
- **Handlers belong to whoever starts the run.** The definitions live
  with the session, but `tool_call` frames go only to the run that
  triggered them. To continue a session created elsewhere — by the page,
  or before a restart — bring handlers along:
  `agent.attach(uuid, tool_handlers=...)`. The plugin does this on every
  run after the first.
- **A session created in the conversation inherits its toolkit.** Called
  from an App, the session has exactly the tools you gave it (plus the
  platform tools the App declares). Called from the conversation, the
  same code gets the conversation's tools *and* yours; a session tool
  whose name is already taken there fails the run with
  `custom_tool_name_conflict` instead of shadowing it — prefix your names.

The Executa is optional: without it the page offers page execution only.

## Layout

```
anna-app-session-tools-demo/
├── app.json                  # store listing; bundled_executas → session-tools
├── manifest.json             # schema 4; ui.host_api.agent with no platform tools
├── bundle/
│   ├── index.html
│   ├── app.js                # functions → TOOLS → TOOL_HANDLERS → session + run → Executa twin
│   ├── anna-tool-ids.js      # generated: bundled handle → tool_id
│   └── style.css
├── executas/
│   └── session-tools-python/ # the same tools, defined and executed by an Executa
│       ├── session_tools_plugin.py
│       ├── executa.json
│       └── pyproject.toml
└── fixtures/
    └── happy-path.jsonl      # offline run: read_document, then replace_text
```

## Run

```bash
pnpm install          # or npm install

pnpm dev              # signed in (anna-app login): a real model drives the tools
pnpm dev:mock         # offline: replays fixtures/happy-path.jsonl
pnpm validate
```

In mock mode the frames come from the fixture, but the handlers are
real: the replayed `replace_text` call edits the textarea in front of
you. The `tool_end` output shown in the log is the fixture's. The same
fixture drives the Executa: its handlers edit the plugin's copy of the
document, which comes back into the textarea when the invoke returns.
