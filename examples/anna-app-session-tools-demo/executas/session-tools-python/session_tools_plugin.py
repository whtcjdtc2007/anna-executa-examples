#!/usr/bin/env python3
"""session_tools_plugin.py — session tools whose handlers run in an Executa.

    page ── anna.tools.invoke ──▶ this Executa ── agent/session.* ──▶ host
                                       ▲                                │
                                       └──── tool_call frame ◀──────────┘

The page of this demo gives its agent session three of its own functions as
tools and runs them in the browser. This plugin does the same thing from an
Executa: the same three tools, defined at session create, with handlers that
run **in this process**. The document they edit lives here for the length of
the run; the page sends the text in and gets the edited text back.

The whole integration is the two keyword arguments to ``create``::

    session = await agent.create(tools=TOOLS, tool_handlers=handlers)
    async for frame in session.run(prompt):
        ...                      # tokens and progress, as with any session

``tools`` is plain JSON and goes to the host — it is what the model sees.
``tool_handlers`` stays here. When the model picks a tool the host pushes a
``tool_call`` frame, the SDK calls the handler and submits what it returns,
and the host continues the same run. There is no tool loop in this file.

The one thing a plugin must get right is the stdin loop: handlers fire when
the frame *arrives*, so ``agent/session.frame`` notifications have to reach
``AgentSessionClient.dispatch_notification`` while the run is in flight (see
``_handle_message``). A loop that only reads responses never runs a handler
and every tool call ends by timeout.

One tool, ``document_agent``; ``op`` selects ``run`` / ``cancel`` / ``close``.
Answers are ``{"op", "ok": true, "result"}`` or, for a session-level failure,
``{"op", "ok": false, "error": {code, name, message}}`` — in-band, so the code
survives every host.
"""

from __future__ import annotations

import asyncio
import base64
import json
import struct
import sys
import threading
import uuid
import zlib
from datetime import datetime, timezone
from pathlib import Path

# Fallback for fresh checkouts: locate the in-repo SDK when not pip-installed.
try:
    import executa_sdk  # noqa: F401
except ModuleNotFoundError:
    _SDK_PATH = Path(__file__).resolve().parents[4] / "sdk" / "python"
    if _SDK_PATH.is_dir():
        sys.path.insert(0, str(_SDK_PATH))

from executa_sdk import (  # noqa: E402
    PROTOCOL_VERSION_V2,
    AgentError,
    AgentSessionClient,
    ToolCall,
    bind_invoke,
)

# ─── 1. The plugin's own functions (no agent concepts) ────────────────


class Document:
    """The text being edited. Handlers may run in parallel, hence the lock."""

    def __init__(self, text: str) -> None:
        self._text = text
        self._lock = threading.Lock()

    @property
    def text(self) -> str:
        with self._lock:
            return self._text

    def numbered(self) -> str:
        return "\n".join(f"{i}: {line}" for i, line in enumerate(self.text.split("\n"), 1))

    def replace_all(self, find: str, replacement: str) -> int:
        with self._lock:
            count = self._text.count(find)
            if count == 0:
                # The message goes to the model as the tool's error; say how to recover.
                raise ValueError(
                    f'"{find}" does not occur in the document. '
                    "Call read_document and use an exact substring."
                )
            self._text = self._text.replace(find, replacement)
            return count

    def render_png(self) -> bytes:
        """The document's shape as a small greyscale PNG: one bar per line, as
        wide as the line is long. Standard library only."""
        lines = self.text.split("\n")[:40]
        width, bar, gap, margin = 336, 5, 3, 8
        height = margin * 2 + len(lines) * (bar + gap)
        blank = b"\xff" * width
        rows = [blank] * margin
        for line in lines:
            ink = min(len(line), 80) * 4
            row = b"\xff" * margin + b"\x30" * ink + b"\xff" * (width - margin - ink)
            rows += [row] * bar + [blank] * gap
        rows += [blank] * margin
        return _png(width, height, rows)


def _png(width: int, height: int, rows: list[bytes]) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)  # 8-bit greyscale
    pixels = zlib.compress(b"".join(b"\x00" + row for row in rows))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")


# ─── 2. Tool definitions — plain JSON, sent to the host at create ─────
#
# Same names and schemas as the page's TOOLS (bundle/app.js). The host checks
# the model's arguments against inputSchema before a call reaches a handler.

NO_ARGS = {"type": "object", "properties": {}, "additionalProperties": False}

TOOLS = [
    {
        "name": "read_document",
        "description": "Read the document open in the editor. Returns its text with 1-based line numbers.",
        "inputSchema": NO_ARGS,
    },
    {
        "name": "replace_text",
        "description": (
            "Replace every occurrence of an exact substring in the document. "
            "Fails if the substring does not occur."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "find": {"type": "string", "minLength": 1, "description": "Exact text to find."},
                "replace": {"type": "string", "description": "Text to put in its place."},
            },
            "required": ["find", "replace"],
            "additionalProperties": False,
        },
    },
    {
        "name": "render_preview",
        "description": (
            "Render the document's layout as an image and return it: one bar per line, "
            "as wide as the line is long."
        ),
        "inputSchema": NO_ARGS,
    },
]

# ─── 3. Handlers — local callables, never sent over the wire ──────────
#
# ``handler(arguments, call)``. Return a string, or {"content", "attachments"}
# to include images; raising reports the message to the model as the tool's
# failure. Plain functions run on a worker thread; ``async def`` works too.


def make_handlers(doc: Document, previews: list[str]) -> dict:
    def read_document(arguments: dict, call: ToolCall) -> str:
        return doc.numbered()

    def replace_text(arguments: dict, call: ToolCall) -> str:
        return f"Replaced {doc.replace_all(arguments['find'], arguments['replace'])} occurrence(s)."

    def render_preview(arguments: dict, call: ToolCall) -> dict:
        data = base64.b64encode(doc.render_png()).decode("ascii")
        previews.append(data)
        return {
            "content": "Preview of the current document.",
            "attachments": [{"type": "image/png", "data": data, "filename": "preview.png"}],
        }

    return {
        "read_document": read_document,
        "replace_text": replace_text,
        "render_preview": render_preview,
    }


# ─── 4. Session and run ───────────────────────────────────────────────

SYSTEM_PROMPT = (
    "You are an editing assistant for the document open in this app. "
    "Use the tools to read and change it. Never claim an edit you did not make with replace_text. "
    "Keep replies short."
)

_stdout_lock = threading.Lock()


def _write_frame(msg: dict) -> None:
    payload = json.dumps(msg, ensure_ascii=False)
    with _stdout_lock:
        sys.stdout.write(payload + "\n")
        sys.stdout.flush()


agent = AgentSessionClient(write_frame=_write_frame)
# Runs in flight, by run id — so a second invoke can cancel one.
_active_runs: dict = {}


async def _run(prompt: str, document: str, app_session_uuid: str, run_id: str) -> dict:
    doc = Document(document)
    previews: list[str] = []
    handlers = make_handlers(doc, previews)

    if app_session_uuid:
        # The definitions live with the session; the handlers belong to whoever
        # starts the run — tool_call frames only go to that run's frame stream.
        session = await agent.attach(app_session_uuid, tool_handlers=handlers)
    else:
        session = await agent.create(
            label="session-tools-demo (executa)",
            system_prompt=SYSTEM_PROMPT,
            # No platform tools: the model has exactly the three tools below.
            # Leave quota_caps out to use platform tools alongside them.
            quota_caps={"allowed_tools": []},
            tools=TOOLS,
            tool_handlers=handlers,
        )

    reply: list[str] = []
    calls: dict[str, dict] = {}
    error: dict | None = None
    cancelled = False
    # Fix the run id here so the answer can name it (the caller needs it to cancel).
    run_id = run_id or f"run_{uuid.uuid4().hex[:16]}"
    _active_runs[run_id] = session
    try:
        async for frame in session.run(prompt, run_id=run_id):
            event = frame.get("event")
            if event == "delta":
                reply.append(str(frame.get("text") or ""))
            elif event == "tool_call":
                # Shown for progress only: the SDK is already running the handler.
                calls[frame["call_id"]] = {
                    "call_id": frame["call_id"],
                    "name": frame.get("name"),
                    "arguments": frame.get("arguments"),
                }
            elif event == "error":
                error = {"code": frame.get("code"), "message": frame.get("message")}
            elif event == "raw":
                # tool_start / tool_end reach a plugin wrapped as {"event": "raw"}.
                # A call's id is the same in every frame about it.
                delta = ((frame.get("raw") or {}).get("choices") or [{}])[0].get("delta") or {}
                end = delta.get("tool_end")
                if isinstance(end, dict) and end.get("id") in calls:
                    calls[end["id"]].update(
                        output=end.get("output"), is_error=bool(end.get("is_error"))
                    )
                cancelled = cancelled or "task_cancelled" in delta
    finally:
        _active_runs.pop(run_id, None)

    return {
        "app_session_uuid": session.uuid,
        "run_id": run_id,
        "granted_tools": session.granted_tools,
        "document": doc.text,
        "reply": "".join(reply),
        "calls": list(calls.values()),
        "preview_png": previews[-1] if previews else None,
        "cancelled": cancelled,
        "error": error,
    }


async def _document_agent(
    op: str,
    *,
    prompt: str = "",
    document: str = "",
    app_session_uuid: str = "",
    run_id: str = "",
) -> dict:
    if op == "run":
        if not prompt.strip():
            raise ValueError("op='run' requires 'prompt'")
        return await _run(prompt, document, app_session_uuid, run_id)
    if op == "cancel":
        # Addressed by run id alone: the first run of a session is in flight
        # before its caller has learnt the session's uuid.
        session = _active_runs.get(run_id)
        if session is None:
            return {"cancelled": False, "run_id": run_id, "reason": "no such run in flight"}
        return await session.cancel(run_id)
    if op == "close":
        if not app_session_uuid:
            raise ValueError("op='close' requires 'app_session_uuid'")
        return await (await agent.attach(app_session_uuid)).delete()
    raise ValueError(f"unknown op={op!r}; expected run, cancel or close")


# ─── Manifest ────────────────────────────────────────────────────────

MANIFEST = {
    "display_name": "Session Tools (Executa)",
    "version": "0.1.0",
    "description": (
        "Runs an agent session whose three document tools (read_document, "
        "replace_text, render_preview) are defined at session create and "
        "executed inside this plugin process."
    ),
    "author": "Anna Developer",
    "tools": [
        {
            "name": "document_agent",
            # op=run holds this invoke for the whole agent turn, tool calls included.
            "timeout": 180,
            "description": (
                "Edit a document with an agent session that has three session tools "
                "(read_document, replace_text, render_preview) executed by this plugin. "
                "op=run takes 'prompt' and 'document' and returns the edited document, "
                "the reply and the tool-call log; op=cancel stops a run; op=close "
                "deletes the session."
            ),
            "parameters": [
                {
                    "name": "op",
                    "type": "string",
                    "description": "run | cancel | close",
                    "required": True,
                    "enum": ["run", "cancel", "close"],
                },
                {
                    "name": "prompt",
                    "type": "string",
                    "description": "op=run: what to do with the document.",
                    "required": False,
                    "default": "",
                },
                {
                    "name": "document",
                    "type": "string",
                    "description": "op=run: the document text the tools read and edit.",
                    "required": False,
                    "default": "",
                },
                {
                    "name": "app_session_uuid",
                    "type": "string",
                    "description": (
                        "op=run: continue this session instead of creating one. "
                        "Required for close."
                    ),
                    "required": False,
                    "default": "",
                },
                {
                    "name": "run_id",
                    "type": "string",
                    "description": (
                        "op=run: optional caller-chosen run id — choose it up front to "
                        "be able to cancel while this invoke is in flight. op=cancel: the run to stop."
                    ),
                    "required": False,
                    "default": "",
                },
            ],
        },
    ],
    "runtime": {"type": "uv", "min_version": "0.1.0"},
}


# ─── JSON-RPC dispatch ───────────────────────────────────────────────


def _make_response(req_id, *, result=None, error=None) -> dict:
    out = {"jsonrpc": "2.0", "id": req_id}
    if error is not None:
        out["error"] = error
    else:
        out["result"] = result
    return out


def _handle_initialize(req_id, params: dict) -> dict:
    proto = (params or {}).get("protocolVersion") or "1.1"
    if proto != PROTOCOL_VERSION_V2:
        agent.disable(
            f"host did not negotiate v2 (offered protocolVersion={proto!r}); "
            "agent/* requires Executa protocol 2.0"
        )
    return _make_response(
        req_id,
        result={
            "protocolVersion": proto if proto in ("1.1", "2.0") else "2.0",
            "serverInfo": {"name": MANIFEST["display_name"], "version": MANIFEST["version"]},
            "client_capabilities": (
                {"agent": {"submodes": ["auto", "fixed"]}} if proto == PROTOCOL_VERSION_V2 else {}
            ),
            "capabilities": {},
        },
    )


_loop = asyncio.new_event_loop()
_loop_thread = threading.Thread(target=_loop.run_forever, daemon=True)
_loop_thread.start()


async def _invoke(req_id, params: dict) -> None:
    tool = params.get("tool")
    args = dict(params.get("arguments") or {})
    if tool != "document_agent":
        _write_frame(_make_response(req_id, error={"code": -32601, "message": f"Unknown tool: {tool}"}))
        return

    op = str(args.pop("op", "") or "").strip().lower()
    try:
        # Stamps context.invoke_id on every reverse RPC issued below — including
        # the tool results: a handler runs in the invoke its run was started from.
        with bind_invoke(params):
            data = {"op": op, "ok": True, "result": await _document_agent(op, **args)}
    except AgentError as e:
        info = e.data if isinstance(e.data, dict) else {}
        data = {
            "op": op,
            "ok": False,
            "error": {"code": e.code, "name": info.get("errorCode"), "message": e.message},
        }
    except (TypeError, ValueError) as e:
        _write_frame(_make_response(req_id, error={"code": -32602, "message": f"Invalid params: {e}"}))
        return
    except Exception as e:  # noqa: BLE001
        _write_frame(
            _make_response(req_id, error={"code": -32603, "message": f"Tool execution failed: {e}"})
        )
        return
    _write_frame(_make_response(req_id, result={"success": True, "tool": tool, "data": data}))


def _handle_message(line: str) -> None:
    try:
        msg = json.loads(line)
    except json.JSONDecodeError:
        _write_frame(_make_response(None, error={"code": -32700, "message": "Parse error"}))
        return

    # Reverse-RPC reply from the host → resolve the pending agent/* call.
    if "method" not in msg:
        if not agent.dispatch_response(msg):
            print(f"⚠️  unmatched response id={msg.get('id')!r}", file=sys.stderr)
        return
    # Live frame of an in-flight run. This line is what makes session tools
    # work: a tool_call frame starts its handler right here, on arrival.
    if agent.dispatch_notification(msg):
        return

    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "invoke":
        # Runs on the asyncio loop and answers from there: this thread goes
        # straight back to stdin, so frames and replies are never queued
        # behind the run that is waiting for them.
        asyncio.run_coroutine_threadsafe(_invoke(req_id, params), _loop)
        return

    if method == "initialize":
        resp = _handle_initialize(req_id, params)
    elif method == "describe":
        resp = _make_response(req_id, result=MANIFEST)
    elif method == "health":
        resp = _make_response(
            req_id,
            result={
                "status": "healthy",
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "version": MANIFEST["version"],
            },
        )
    elif method == "shutdown":
        resp = _make_response(req_id, result={"ok": True})
    else:
        resp = _make_response(req_id, error={"code": -32601, "message": f"Method not found: {method}"})

    if req_id is not None:
        _write_frame(resp)


def main() -> None:
    print("🔌 session-tools plugin started", file=sys.stderr)
    try:
        for raw in sys.stdin:
            line = raw.strip()
            if line:
                _handle_message(line)
    finally:
        _loop.call_soon_threadsafe(_loop.stop)


if __name__ == "__main__":
    main()
