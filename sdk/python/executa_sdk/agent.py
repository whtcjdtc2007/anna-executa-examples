"""Anna Executa Python SDK — Agent / App Session support

Brings stdio plugins to **parity** with anna-app iframes for LLM access:

- ``AgentSessionClient.create(...)``    →  reverse-RPC ``agent/session.create``
- ``AgentSessionClient.attach(uuid)``   →  ``agent/session.refresh`` + handle for an existing session
- ``AgentSessionClient.catalog()``      →  ``agent/session.catalog`` (which tools a session would get)
- ``AgentSession.run(content, ...)``    →  ``agent/session.run`` (frames delivered live)
- ``AgentSession.cancel(run_id)``       →  ``agent/session.cancel``
- ``AgentSession.history()``            →  ``agent/session.history``
- ``AgentSession.refresh(...)``         →  ``agent/session.refresh`` (re-mint token + slide idle window)
- ``AgentSession.delete()``             →  ``agent/session.delete``
- ``AgentSession.run_status(run_id)``   →  ``agent/session.run.status`` (did it execute/bill? forum #341)
- ``AgentSessionClient.frames(...)``    →  ``agent/session.frames`` (archived frame replay by seq)
- ``AgentSessionClient.complete(...)``  →  ``agent/complete`` (L1 stateless)
- ``AgentSession.tool_result(...)``     →  ``agent/session.tool_result`` (answer a ``tool_call`` frame)

Session tools: pass ``tools`` (definitions) and ``tool_handlers`` (local
callables) to :meth:`AgentSessionClient.create`. The model picks a tool, the
host pushes a ``tool_call`` frame, the SDK runs your handler **in this
process** and submits its return value — the whole tool-calling loop happens
inside one ``run()``::

    session = await agent.create(
        tools=[{"name": "read_document", "description": "Read the document.",
                "inputSchema": {"type": "object", "properties": {}}}],
        tool_handlers={"read_document": lambda args, call: DOCUMENT},
    )
    async for frame in session.run("Summarise the document."):
        ...

Handlers fire when the ``tool_call`` frame *arrives* — not when your loop
reaches it — so they need :meth:`AgentSessionClient.dispatch_notification`
wired into the stdin loop (below). Without it every call ends by timeout.

Wire / auth model (plugin POV):
- Plugin **never** sees an ``app_session_token`` — the host ``matrix``
  caches it internally, keyed by ``app_session_uuid``.
- ``run`` delivers frames **while the run is in flight**: the host pushes
  each one as an ``agent/session.frame`` notification and still answers
  with the complete ``frames`` list, which stays authoritative. Iterate
  with ``async for frame in session.run(...)``. Against a host that does
  not push (or with an unwired stdin loop, see below) the same code simply
  receives every frame when the run completes.
- A response carries at most 4096 frames. A **longer run** is delivered
  through live frames only — its response has ``frames: []`` and
  ``frames_omitted: true`` — so it needs the stdin loop wired; unwired, only
  the final text is recovered (and a warning is logged).

Threading: shares the same dispatch infrastructure as
:class:`SamplingClient` — the plugin's stdin loop must call
:meth:`dispatch_response` on every JSON message that has no ``method``
field, and :meth:`AgentSessionClient.dispatch_notification` on the ones
that do (live frames)::

    if "method" not in msg:
        ...  # route the reverse-RPC response
    elif agent_client.dispatch_notification(msg):
        return
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import json
import logging
import threading
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Set, Tuple, Union

from .context import attach_invoke_context
from .sampling import (
    SAMPLING_ERR_NOT_NEGOTIATED,
    SAMPLING_ERR_TIMEOUT,
    SamplingError,
    _Pending,
    _write_frame,
)

logger = logging.getLogger(__name__)

# ─── Constants — keep in sync with matrix/src/executa/protocol.py ─────

METHOD_AGENT_SESSION_CREATE = "agent/session.create"
METHOD_AGENT_SESSION_RUN = "agent/session.run"
METHOD_AGENT_SESSION_CANCEL = "agent/session.cancel"
METHOD_AGENT_SESSION_HISTORY = "agent/session.history"
METHOD_AGENT_SESSION_DELETE = "agent/session.delete"
METHOD_AGENT_SESSION_LIST = "agent/session.list"
METHOD_AGENT_SESSION_REFRESH = "agent/session.refresh"
METHOD_AGENT_SESSION_RUN_STATUS = "agent/session.run.status"
METHOD_AGENT_SESSION_FRAMES = "agent/session.frames"
METHOD_AGENT_SESSION_CATALOG = "agent/session.catalog"
METHOD_AGENT_SESSION_TOOL_RESULT = "agent/session.tool_result"
METHOD_AGENT_COMPLETE = "agent/complete"
# Host → plugin notification (no ``id``): one live frame of an in-flight run.
METHOD_AGENT_SESSION_FRAME = "agent/session.frame"

# Queue sentinel: the ``run`` response (or its error) has arrived.
_RUN_DONE = object()

# Mirror matrix/src/executa/protocol.py AGENT_ERR_*
AGENT_ERR_NOT_GRANTED = -32041
AGENT_ERR_SESSION_NOT_FOUND = -32042
AGENT_ERR_INVALID_REQUEST = -32043
AGENT_ERR_SUBMODE_MISMATCH = -32044
AGENT_ERR_QUOTA_EXCEEDED = -32045
AGENT_ERR_PROVIDER_ERROR = -32046
AGENT_ERR_RATE_LIMITED = -32047
AGENT_ERR_TOOL_NOT_GRANTED = -32048
# ``tool_result`` for a call that is no longer waiting (already answered /
# timed out / cancelled / unknown). Safe to ignore.
AGENT_ERR_TOOL_CALL_NOT_PENDING = -32049


class AgentError(SamplingError):
    """Specialization of :class:`SamplingError` for agent.* errors.

    Reuses the base class so existing ``except SamplingError`` blocks
    catch both surfaces — convenient since they share the same auth
    plumbing.
    """


# ─── Session tools ────────────────────────────────────────────────────


@dataclass(frozen=True)
class ToolCall:
    """Identifies the tool call a handler is answering."""

    call_id: str
    name: str
    run_id: str


# ``handler(arguments, call)``. May be sync or async; a sync handler runs on a
# worker thread so it cannot stall the plugin's event loop. Several calls can
# be in flight at once (the model may issue them in parallel).
#
# Return value → what the model sees:
#   str                         → that text
#   dict with a "content" key   → ``content`` (+ optional ``attachments``, e.g.
#                                 ``[{"type": "image/png", "data": "<base64>"}]``)
#   None                        → an empty result
#   anything else               → its JSON serialization
#   raising                     → the error message, flagged as a failure
ToolHandler = Callable[[dict, ToolCall], Any]


def _to_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)


def _normalize_tool_result(value: Any) -> dict:
    """Handler return value → ``agent/session.tool_result`` fields."""
    if isinstance(value, dict) and "content" in value:
        out: Dict[str, Any] = {"content": _to_text(value["content"])}
        attachments = value.get("attachments")
        if isinstance(attachments, list) and attachments:
            out["attachments"] = attachments
        return out
    return {"content": _to_text(value)}


def _tool_names(tools: Optional[List[dict]]) -> List[str]:
    return [t["name"] for t in tools or [] if isinstance(t, dict) and isinstance(t.get("name"), str)]


@dataclass
class _ToolRun:
    """One in-flight run of a session that answers its own tool calls."""

    session: "AgentSession"
    # The invoke binding at the time ``run()`` was called. Frames arrive from
    # the stdin loop, which carries no binding of its own.
    context: contextvars.Context
    # call_ids already handed to a handler (a frame delivered twice fires once).
    seen: Set[str] = field(default_factory=set)


def _is_final(frame: Any) -> bool:
    return isinstance(frame, dict) and frame.get("event") == "final"


def _warn_unwired_long_run(run_id: str) -> None:
    """A run too long for its response is delivered through live frames
    only; none reached this SDK, so all but the final text is gone."""
    logger.warning(
        "agent run %s produced more frames than a response carries and no live "
        "frame reached this SDK, so only its final text was recovered. Route "
        "every stdin message that has a `method` to "
        "AgentSessionClient.dispatch_notification().",
        run_id,
    )


def _warn_undelivered_tool_calls(late_frames: List[dict], live: int, seen: Set[str]) -> None:
    """``tool_call`` frames that only arrived with the run's response were
    never answered by this SDK — by then the run is over. Say why."""
    names = sorted(
        {
            str(f.get("name"))
            for f in late_frames
            if isinstance(f, dict) and f.get("event") == "tool_call" and f.get("call_id") not in seen
        }
    )
    if not names:
        return
    if live == 0:
        logger.warning(
            "session tools %s were called but no live frame reached this SDK, so "
            "their handlers never ran. Route every stdin message that has a "
            "`method` to AgentSessionClient.dispatch_notification().",
            names,
        )
    else:
        logger.warning(
            "session tools %s were called after the host stopped pushing live "
            "frames (the plugin fell behind reading stdin); their handlers did not run.",
            names,
        )


# ─── Session handle returned by .create() ─────────────────────────────


@dataclass
class AgentSession:
    """Lightweight handle returned by :meth:`AgentSessionClient.create`.

    Holds the ``app_session_uuid`` plus convenience accessors to issue
    further reverse-RPC calls scoped to this session. The actual
    ``app_session_token`` is held server-side by the matrix host and is
    deliberately **never** exposed to the plugin.
    """

    uuid: str
    expires_in: int
    kind: str
    agent_submode: Optional[str]
    fixed_client_id: Optional[str]
    granted_tools: List[str]
    # True when the session inherits the user's host tools (files, browser,
    # commands…) — in which case granted_tools is the ["*"] sentinel. When
    # False with an EMPTY granted_tools, the session is TEXT-ONLY: it cannot
    # touch local files and any claimed side effects are hallucinated.
    # Hosts < 1.1.0-beta.45 omit the field; we then infer it from "*".
    inherit_host_tools: bool = False
    thread_id: Optional[str] = None
    system_prompt: Optional[str] = None
    # Long-lived session: expires after 30 idle days, no absolute lifetime.
    persistent: bool = False
    _client: "AgentSessionClient" = None  # type: ignore[assignment]
    # Local handlers for this session's tools; never sent to the host.
    _tool_handlers: Optional[Dict[str, ToolHandler]] = field(default=None, repr=False)

    async def run(
        self,
        content: str,
        *,
        attachments: Optional[List[dict]] = None,
        recursion_limit: Optional[int] = None,
        run_id: Optional[str] = None,
        system_prompt: Optional[str] = None,
        model_preferences: Optional[dict] = None,
        allowed_tools: Optional[List[str]] = None,
        thinking: Optional[Union[bool, dict]] = None,
        timeout: Optional[float] = None,
    ) -> AsyncIterator[dict]:
        """Run one agent turn and yield each frame as the host produces it.

        The host pushes frames live (``agent/session.frame``) and still
        answers with the complete ``{run_id, stream_id, frames: [...],
        final}`` response. Frames are yielded in ``seq`` order as soon as
        they form a contiguous prefix; whatever was not delivered live is
        yielded from the response, so the sequence you iterate always equals
        the response's ``frames`` — no duplicates, no gaps — whether or not
        the host pushes at all. A failed run raises :class:`AgentError`
        after the frames that had already arrived.

        A run of more than 4096 frames does not fit in a response: the host
        answers with ``frames: []`` and ``frames_omitted: true``, and the
        live frames — ending with the ``final`` frame — are the whole
        sequence. That needs the stdin loop wired to
        :meth:`AgentSessionClient.dispatch_notification`; without it only
        the ``final`` frame is yielded and a warning is logged.

        Leaving the loop early (``break`` / exception) cancels the upstream
        run on a best-effort basis so it stops consuming quota.

        ``timeout`` (seconds) bounds the wait for the run's response. The
        default ``None`` waits until the host answers: a run has no fixed
        length, and the host itself fails it when the connection to the
        platform goes silent.

        ``recursion_limit`` (optional) raises the number of steps (model
        calls + tool rounds) this run may take above the user's own setting;
        the platform clamps it to its maximum. Left out, it is not sent and
        the user's setting applies.

        ``system_prompt`` (optional) overrides the session-level system
        prompt for **this turn only**; it does not change the stored
        session value. Subject to the platform safety floor.

        ``model_preferences`` (optional) is the MCP-shaped
        ``{"hints": [{"name": ...}], "costPriority": ..., ...}`` dict,
        applied to **this turn only**. It is a *soft* preference: the
        host substring-matches hints against its active models and falls
        back to the user's saved model when nothing matches — it never
        fails the run. Same semantics as ``sampling/createMessage``.

        ``allowed_tools`` (optional) narrows THIS run's tool surface to a
        subset of the session's granted tools (sandbox sessions only —
        inherit-host-tools sessions keep the full host kit regardless).
        Session tools are narrowed by name in every session.

        ``thinking`` (optional) sets the model's thinking / reasoning mode
        for **this turn only**: ``False`` turns it off (when the model
        allows), ``True`` turns it on at the model's default level, and
        ``{"enabled": True, "effort": "low" | "medium" | "high" | ...}`` or
        ``{"budgetTokens": n}`` selects a depth. Same shape as
        ``sampling/createMessage`` and the page's ``agent.session.run``.
        Left out, it is not sent and the model's own default applies. A
        model that cannot honour it ignores it; the ``run_meta`` frame's
        ``thinking`` field reports what took effect.

        Session tools: when the session has ``tool_handlers``, each
        ``tool_call`` frame runs its handler the moment it arrives and the
        result is submitted for you — whether or not you iterate the frames.
        The frame is still yielded here, for display. Handlers run in the
        invoke context this ``run()`` was called from. The time they take
        counts against ``timeout`` when one is set.
        """
        if self._client is None:
            raise RuntimeError("AgentSession was not created via AgentSessionClient")
        # ``run_id`` is the only key tying live frames to this run before the
        # response arrives, so it is always sent.
        run_id = run_id or f"run_{uuid.uuid4().hex[:16]}"
        body = {
            "app_session_uuid": self.uuid,
            "content": content,
            "attachments": attachments,
            "recursion_limit": recursion_limit,
            "run_id": run_id,
            "stream": True,
        }
        if system_prompt is not None:
            body["systemPrompt"] = system_prompt
        if model_preferences:
            body["modelPreferences"] = model_preferences
        if allowed_tools:
            body["allowed_tools"] = list(allowed_tools)
        if thinking is not None:
            body["thinking"] = thinking
        client = self._client
        queue: asyncio.Queue = asyncio.Queue()
        with client._lock:
            client._streams[run_id] = queue
            if self._tool_handlers is not None:
                # Registered before the request goes out: the first
                # ``tool_call`` frame can arrive right behind it.
                client._tool_runs[run_id] = _ToolRun(self, contextvars.copy_context())
        call = asyncio.ensure_future(
            client._call(METHOD_AGENT_SESSION_RUN, body, timeout=timeout)
        )
        call.add_done_callback(lambda _t: queue.put_nowait(_RUN_DONE))

        next_seq = 0
        early: Dict[int, dict] = {}
        finished = False
        live = 0  # notifications received for this run
        saw_final = False  # a ``final`` frame was yielded
        try:
            while True:
                item = await queue.get()
                if item is _RUN_DONE:
                    break
                live += 1
                seq = item.get("seq")
                if isinstance(seq, int) and seq >= next_seq:
                    early[seq] = item.get("frame")
                # Reorder by seq: a plugin may read stdin on a thread pool.
                while next_seq in early:
                    frame = early.pop(next_seq)
                    next_seq += 1
                    saw_final = saw_final or _is_final(frame)
                    yield frame
            result = call.result()  # a failed run raises AgentError here
            rest = (result.get("frames") or [])[next_seq:]
            with client._lock:
                tool_run = client._tool_runs.get(run_id)
            if tool_run is not None:
                _warn_undelivered_tool_calls(rest, live, tool_run.seen)
            for frame in rest:
                saw_final = saw_final or _is_final(frame)
                yield frame
            if result.get("frames_omitted"):
                # Too long for a response: the live frames were the delivery.
                if live == 0:
                    _warn_unwired_long_run(run_id)
                if not saw_final and _is_final(result.get("final")):
                    yield result["final"]
            finished = True
        finally:
            with client._lock:
                client._streams.pop(run_id, None)
                client._tool_runs.pop(run_id, None)
            if not finished and not call.done():
                # The caller left the loop early: stop waiting, and stop the
                # upstream run so it does not keep burning quota.
                call.cancel()
                try:
                    await self.cancel(run_id)
                except Exception:
                    pass

    async def tool_result(
        self,
        call_id: str,
        content: str = "",
        *,
        attachments: Optional[List[dict]] = None,
        is_error: bool = False,
        timeout: float = 30.0,
    ) -> dict:
        """Answer a ``tool_call`` frame yourself.

        Only needed for sessions created with ``tools`` but **without**
        ``tool_handlers`` — with handlers the SDK submits their return value.
        ``content`` is what the model reads (on ``is_error`` the error
        message); ``attachments`` are images returned to a vision model, same
        shape as ``run(attachments=...)``.

        Returns ``{"accepted": True, "truncated": bool}``. A call that is no
        longer waiting (already answered, timed out, cancelled) raises
        :class:`AgentError` with ``AGENT_ERR_TOOL_CALL_NOT_PENDING`` — safe to
        ignore.
        """
        if self._client is None:
            raise RuntimeError("AgentSession was not created via AgentSessionClient")
        return await self._client._call(
            METHOD_AGENT_SESSION_TOOL_RESULT,
            {
                "app_session_uuid": self.uuid,
                "call_id": call_id,
                "content": content,
                "attachments": attachments or None,
                "is_error": True if is_error else None,
            },
            timeout=timeout,
        )

    async def _answer_tool_call(self, frame: dict, run_id: str) -> None:
        """Run the handler for one ``tool_call`` frame and submit its result.

        Never raises: every outcome becomes a ``tool_result`` so the call ends
        now instead of at the host's tool timeout.
        """
        call_id = frame.get("call_id")
        if not isinstance(call_id, str) or not call_id:
            return
        name = str(frame.get("name") or "")
        handler = (self._tool_handlers or {}).get(name)
        if handler is None:
            answer: Dict[str, Any] = {
                "content": f'no handler registered for tool "{name}"',
                "is_error": True,
            }
        else:
            arguments = frame.get("arguments")
            call = ToolCall(call_id=call_id, name=name, run_id=run_id)
            try:
                if inspect.iscoroutinefunction(handler):
                    value = await handler(arguments if isinstance(arguments, dict) else {}, call)
                else:
                    # ``to_thread`` carries the current context (the invoke
                    # binding) into the worker thread.
                    value = await asyncio.to_thread(
                        handler, arguments if isinstance(arguments, dict) else {}, call
                    )
                    if inspect.isawaitable(value):
                        value = await value
                answer = _normalize_tool_result(value)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — the model is told what failed
                answer = {"content": str(e) or type(e).__name__, "is_error": True}
        try:
            await self.tool_result(call_id, **answer)
        except AgentError as e:
            # A late result (the call timed out or the run was cancelled
            # meanwhile) is expected; anything else is worth a line.
            if e.code != AGENT_ERR_TOOL_CALL_NOT_PENDING:
                logger.warning("tool_result for %s (%s) was rejected: %s", name, call_id, e)
        except Exception as e:  # noqa: BLE001
            logger.warning("tool_result for %s (%s) failed: %s", name, call_id, e)

    async def cancel(self, run_id: str) -> dict:
        return await self._client._call(
            METHOD_AGENT_SESSION_CANCEL,
            {"app_session_uuid": self.uuid, "run_id": run_id},
        )

    async def run_status(self, run_id: str, *, timeout: float = 15.0) -> dict:
        """Point-in-time status of one run (push pairs with pull, forum #341).

        Check this BEFORE re-running after a broken/timed-out ``run()`` —
        ``"completed"`` means the run executed and was billed; recover its
        output via :meth:`AgentSessionClient.frames` (use the ``stream_id``
        from THIS response — the one echoed by ``run()`` is host-local and
        not valid for frame replay). Statuses: ``queued | running |
        completed | failed | cancelled``; unknown / foreign / aged-out
        (>1h) runs raise ``AGENT_ERR_SESSION_NOT_FOUND``-class errors.
        """
        return await self._client._call(
            METHOD_AGENT_SESSION_RUN_STATUS,
            {"app_session_uuid": self.uuid, "run_id": run_id},
            timeout=timeout,
        )

    async def history(self) -> dict:
        return await self._client._call(
            METHOD_AGENT_SESSION_HISTORY,
            {"app_session_uuid": self.uuid},
        )

    async def delete(self) -> dict:
        return await self._client._call(
            METHOD_AGENT_SESSION_DELETE,
            {"app_session_uuid": self.uuid},
        )

    async def refresh(self, *, ttl_seconds: int = 600) -> dict:
        """Re-mint this session's token and slide its idle window.

        Identity-scoped on the invoke ``sampling_token`` host-side, so it
        recovers a session even after the host's in-memory token cache
        lapsed (process restart / long idle). Updates ``self.expires_in``
        from the response and returns the fresh lifecycle metadata
        (``expires_at`` / ``max_lifetime_at`` / ``idle_ttl_seconds`` / ...).
        """
        res = await self._client.refresh(
            self.uuid, ttl_seconds=ttl_seconds
        )
        if isinstance(res, dict) and res.get("expires_in") is not None:
            try:
                self.expires_in = int(res["expires_in"])
            except (TypeError, ValueError):
                pass
        return res


# ─── Client (multiplexes pending reverse RPCs) ────────────────────────


class AgentSessionClient:
    """Issue reverse ``agent/*`` RPCs to the host.

    A single instance per process is enough; it multiplexes outstanding
    requests by their JSON-RPC ``id``. Constructed with the same
    ``write_frame`` callable as :class:`SamplingClient`, so plugins
    typically share the underlying stdout writer.
    """

    def __init__(self, *, write_frame: Callable[[dict], None] | None = None):
        self._write_frame = write_frame or _write_frame
        self._pending: Dict[str, _Pending] = {}
        self._lock = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._disabled_reason: Optional[str] = None
        # In-flight runs awaiting live frames, keyed by ``run_id``.
        self._streams: Dict[str, asyncio.Queue] = {}
        # In-flight runs whose session answers its own tool calls.
        self._tool_runs: Dict[str, _ToolRun] = {}
        # Strong references to running handler tasks (the loop only keeps weak ones).
        self._tool_tasks: Set["asyncio.Task[None]"] = set()

    # — wiring (mirrors SamplingClient API) —

    def disable(self, reason: str) -> None:
        self._disabled_reason = reason

    def is_response_envelope(self, msg: dict) -> bool:
        if not isinstance(msg, dict) or "method" in msg:
            return False
        return "id" in msg and msg.get("id") in self._pending

    def dispatch_response(self, msg: dict) -> bool:
        if not isinstance(msg, dict) or "method" in msg:
            return False
        req_id = msg.get("id")
        if req_id is None:
            return False
        with self._lock:
            pending = self._pending.pop(req_id, None)
        if pending is None:
            return False
        loop = self._loop
        if loop is None or pending.future.done():
            return True

        def _resolve():
            if pending.future.done():
                return
            err = msg.get("error")
            if err:
                pending.future.set_exception(
                    AgentError(
                        code=int(err.get("code", -32603)),
                        message=str(err.get("message", "unknown error")),
                        data=err.get("data"),
                    )
                )
            else:
                pending.future.set_result(msg.get("result") or {})

        try:
            loop.call_soon_threadsafe(_resolve)
        except RuntimeError:
            if not pending.future.done():
                err = msg.get("error")
                if err:
                    pending.future.set_exception(
                        AgentError(
                            code=int(err.get("code", -32603)),
                            message=str(err.get("message", "unknown error")),
                            data=err.get("data"),
                        )
                    )
                else:
                    pending.future.set_result(msg.get("result") or {})
        return True

    def dispatch_notification(self, msg: dict) -> bool:
        """Route a host → plugin notification (a live ``agent/session.frame``).

        Call it from the stdin loop for every message that carries a
        ``method``. Returns True when the message was an agent frame — even
        if no run is waiting for it any more — so the loop can stop looking
        for another handler. Safe to call from any thread.
        """
        if not isinstance(msg, dict) or msg.get("method") != METHOD_AGENT_SESSION_FRAME:
            return False
        params = msg.get("params")
        if not isinstance(params, dict):
            return True
        run_id = params.get("run_id")
        frame = params.get("frame")
        tool_run: Optional[_ToolRun] = None
        with self._lock:
            queue = self._streams.get(run_id)
            if isinstance(frame, dict) and frame.get("event") == "tool_call":
                candidate = self._tool_runs.get(run_id)
                call_id = frame.get("call_id")
                if candidate is not None and isinstance(call_id, str) and call_id not in candidate.seen:
                    candidate.seen.add(call_id)
                    tool_run = candidate
        loop = self._loop
        if loop is None:
            return True
        try:
            if tool_run is not None:
                # Before the frame is queued, and regardless of ``seq`` order:
                # the call must be answered even if the caller never iterates
                # or an earlier frame is still missing.
                loop.call_soon_threadsafe(self._start_tool_call, tool_run, frame, run_id)
            if queue is not None:
                loop.call_soon_threadsafe(queue.put_nowait, params)
        except RuntimeError:
            pass  # loop closed — the response path still delivers every frame
        return True

    def _start_tool_call(self, tool_run: _ToolRun, frame: dict, run_id: str) -> None:
        """Start the handler task inside the invoke context of its ``run()``.

        A task copies the context it is created in; creating it through
        ``Context.run`` makes that the run's context rather than the stdin
        loop's (``create_task(context=...)`` needs Python 3.11).
        """
        coro = tool_run.session._answer_tool_call(frame, run_id)
        try:
            task = tool_run.context.run(asyncio.get_running_loop().create_task, coro)
        except Exception:
            coro.close()
            raise
        self._tool_tasks.add(task)
        task.add_done_callback(self._tool_tasks.discard)

    # — internal —

    async def _call(
        self, method: str, params: dict, *, timeout: Optional[float] = 60.0
    ) -> dict:
        if self._disabled_reason:
            raise AgentError(SAMPLING_ERR_NOT_NEGOTIATED, self._disabled_reason)
        loop = asyncio.get_running_loop()
        self._loop = loop
        req_id = uuid.uuid4().hex
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        future: asyncio.Future[dict] = loop.create_future()
        with self._lock:
            self._pending[req_id] = _Pending(future=future)
        envelope = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": attach_invoke_context(clean)}
        try:
            self._write_frame(envelope)
        except Exception:
            with self._lock:
                self._pending.pop(req_id, None)
            raise
        try:
            return await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError:
            with self._lock:
                self._pending.pop(req_id, None)
            raise AgentError(
                SAMPLING_ERR_TIMEOUT,
                f"{method} timed out after {timeout}s",
            )

    # — public API —

    async def create(
        self,
        *,
        kind: str = "agent",
        agent_submode: str = "auto",
        fixed_client_id: Optional[str] = None,
        label: Optional[str] = None,
        quota_caps: Optional[dict] = None,
        system_prompt: Optional[str] = None,
        ttl_seconds: int = 600,
        tools: Optional[List[dict]] = None,
        tool_handlers: Optional[Dict[str, ToolHandler]] = None,
        persistent: bool = False,
        timeout: float = 30.0,
    ) -> AgentSession:
        """Mint an Anna App Session and return a typed handle.

        - ``kind="agent"`` (default) uses the LangGraph agent loop.
        - ``agent_submode="auto"`` lets the host's auto-router pick a
          tool from the user's grant; ``"fixed"`` requires
          ``fixed_client_id``.
        - ``system_prompt`` (optional) sets a session-level system prompt
          applied to every ``run()``. The app fully controls identity /
          persona / tone; the platform only enforces a minimal,
          non-overridable safety floor. ≤ 4000 chars.
        - ``tools`` (optional) defines tools that exist only in this session:
          ``[{"name", "description", "inputSchema"}]``. They are executed by
          this plugin — the host only forwards calls and results. The set is
          fixed for the session's lifetime; ``run(allowed_tools=...)`` can
          narrow it per turn.
        - ``tool_handlers`` (optional) maps tool names to local callables
          (see :data:`ToolHandler`); they stay in this process. Without it,
          handle ``tool_call`` frames yourself and call
          :meth:`AgentSession.tool_result`.

        - ``persistent`` (optional) asks for a long-lived session: it expires
          after 30 idle days and has no absolute lifetime, where a regular
          session lasts 30 idle minutes and at most 24 hours. Use it for
          conversations a user comes back to; delete it when done.

        A host that predates session tools drops ``tools`` silently and the
        model would then make results up. That is detected here (a requested
        name missing from ``granted_tools``): the session is deleted and
        :class:`AgentError` (``-32008``) raised. The same goes for
        ``persistent``: a host that cannot honour it is never silently
        downgraded to a short-lived session.
        """
        result = await self._call(
            METHOD_AGENT_SESSION_CREATE,
            {
                "kind": kind,
                "agent_submode": agent_submode if kind == "agent" else None,
                "fixed_client_id": fixed_client_id,
                "label": label,
                "quota_caps": quota_caps,
                "system_prompt": system_prompt,
                "ttl_seconds": ttl_seconds,
                "tools": tools or None,
                "persistent": True if persistent else None,
            },
            timeout=timeout,
        )
        granted = list(result.get("granted_tools") or [])
        missing = [n for n in _tool_names(tools) if n not in granted]
        unsupported = (
            f"session tools (not granted: {missing})"
            if missing
            else "persistent sessions"
            if persistent and result.get("persistent") is not True
            else None
        )
        if unsupported:
            try:
                await self._call(
                    METHOD_AGENT_SESSION_DELETE,
                    {"app_session_uuid": result.get("app_session_uuid")},
                    timeout=10.0,
                )
            except Exception:  # noqa: BLE001 — best effort; the session expires anyway
                pass
            raise AgentError(
                SAMPLING_ERR_NOT_NEGOTIATED,
                f"this host does not support {unsupported}",
            )
        sess = AgentSession(
            uuid=result["app_session_uuid"],
            expires_in=int(result.get("expires_in") or ttl_seconds),
            kind=str(result.get("kind") or kind),
            agent_submode=result.get("agent_submode"),
            fixed_client_id=result.get("fixed_client_id"),
            granted_tools=granted,
            inherit_host_tools=bool(
                result.get("inherit_host_tools", "*" in granted)
            ),
            thread_id=result.get("thread_id"),
            system_prompt=result.get("system_prompt"),
            persistent=bool(result.get("persistent")),
            _tool_handlers=tool_handlers,
        )
        sess._client = self
        return sess

    async def attach(
        self,
        app_session_uuid: str,
        *,
        ttl_seconds: int = 600,
        tool_handlers: Optional[Dict[str, ToolHandler]] = None,
        timeout: float = 15.0,
    ) -> AgentSession:
        """Return a usable handle for a session that already exists.

        Works for a session this plugin created earlier (e.g. before a
        restart, found via :meth:`list`) and for one created by someone else
        inside the same App — the App's page, or another Executa it invokes.
        It refreshes the session (sliding its idle window) to learn what the
        host knows about it, and binds ``tool_handlers``. A session this
        plugin may not access raises ``AGENT_ERR_SESSION_NOT_FOUND``.

        Attaching is not a precondition for using a session: the host
        obtains and renews the session's ticket on its own, so
        ``run`` / ``cancel`` / ``history`` / ``delete`` work on any session
        this plugin may access, for as long as a run takes. (Hosts older than
        matrix 1.1.0-beta.62 need the attach, and lose the ticket after ten
        minutes.)

        The refresh response does not describe the tool surface, so
        ``granted_tools`` / ``inherit_host_tools`` are only filled when the
        host reports them; read the ``run_meta`` frame of a run instead.

        ``tool_handlers``: handlers for the session's tools. The definitions
        live with the session; the handlers belong to whoever starts a run,
        because ``tool_call`` frames only go to that run's frame stream. So a
        plugin continuing a session created elsewhere brings its own.
        """
        result = await self.refresh(
            app_session_uuid, ttl_seconds=ttl_seconds, timeout=timeout
        )
        granted = list(result.get("granted_tools") or [])
        sess = AgentSession(
            uuid=str(result.get("app_session_uuid") or app_session_uuid),
            expires_in=int(result.get("expires_in") or ttl_seconds),
            kind=str(result.get("kind") or "agent"),
            agent_submode=result.get("agent_submode"),
            fixed_client_id=result.get("fixed_client_id"),
            granted_tools=granted,
            inherit_host_tools=bool(result.get("inherit_host_tools", "*" in granted)),
            thread_id=result.get("thread_id"),
            system_prompt=result.get("system_prompt"),
            persistent=bool(result.get("persistent")),
            _tool_handlers=tool_handlers,
        )
        sess._client = self
        return sess

    async def catalog(self, *, timeout: float = 15.0) -> dict:
        """Which platform tools a session created right now would resolve.

        The reverse-RPC twin of the page's ``anna.agent.session.catalog()``.
        Returns ``{"platform_tools": [{name, description, eligible,
        blocked_by?, ...}], "manifest_declared": [...], "declared_wildcard":
        bool}``; ``"inherit_host_tools": True`` is added when sessions would
        also inherit the conversation's tool kit. Read-only, no quota.
        """
        return await self._call(METHOD_AGENT_SESSION_CATALOG, {}, timeout=timeout)

    async def list(
        self,
        *,
        include_expired: bool = False,
        limit: int = 50,
        timeout: float = 15.0,
    ) -> List[dict]:
        """Enumerate the active sessions this plugin can reach for the current user.

        Inside an App that is every session of that App (shared with its
        page); in the conversation it is the sessions this plugin created
        there. Authenticates with the invoke ``sampling_token`` host-side,
        so it works even after a process restart wiped the in-memory token
        cache — the canonical way to recover and clean up orphaned sessions.

        Returns a list of summary dicts::

            [{"app_session_uuid": "aps_...", "kind": "agent",
              "submode": "auto", "fixed_client_id": None, "label": "...",
              "created_at": "...", "last_active_at": "...",
              "expires_at": "..."}, ...]
        """
        result = await self._call(
            METHOD_AGENT_SESSION_LIST,
            {"include_expired": include_expired, "limit": limit},
            timeout=timeout,
        )
        return list(result.get("sessions") or [])

    async def refresh(
        self,
        app_session_uuid: str,
        *,
        ttl_seconds: int = 600,
        timeout: float = 15.0,
    ) -> dict:
        """Re-mint an existing session's token and slide its idle window.

        Identity/executa-scoped (NOT dependent on a cached token): the host
        authenticates with the invoke ``sampling_token``, so this recovers a
        session by ``app_session_uuid`` even after a process restart or long
        idle wiped the in-memory token cache — the companion to :meth:`list`
        for the "resume after losing handles" flow.

        Returns the fresh lifecycle metadata::

            {"app_session_uuid": "aps_...", "expires_in": 600,
             "kind": "agent", "agent_submode": "auto",
             "fixed_client_id": None, "expires_at": "...",
             "max_lifetime_at": "...", "idle_ttl_seconds": 1800,
             "session_expires_in": 1800}

        (The underlying ``app_session_token`` is held host-side and is
        deliberately never returned to the plugin.)
        """
        return await self._call(
            METHOD_AGENT_SESSION_REFRESH,
            {"app_session_uuid": app_session_uuid, "ttl_seconds": ttl_seconds},
            timeout=timeout,
        )

    async def run_status(
        self,
        app_session_uuid: str,
        run_id: str,
        *,
        timeout: float = 15.0,
    ) -> dict:
        """Point-in-time status of one run (client-level form of
        :meth:`AgentSession.run_status` — works from a bare uuid after a
        process restart). Returns ``{status, run_id, task_id, stream_id,
        started_at?, finished_at?, model?, error?}``.
        """
        return await self._call(
            METHOD_AGENT_SESSION_RUN_STATUS,
            {"app_session_uuid": app_session_uuid, "run_id": run_id},
            timeout=timeout,
        )

    async def frames(
        self,
        stream_id: str,
        *,
        after_seq: int = 0,
        limit: int = 500,
        timeout: float = 30.0,
    ) -> dict:
        """Replay a run's archived stream frames by ``seq``.

        ``stream_id`` must come from :meth:`run_status` (the id echoed by
        ``run()`` is host-local). Page with ``after_seq`` = last seen seq
        until a frame carries ``done: true``. Rate limit 30/min/user shared
        with the platform's other pull channels — back off on
        ``AGENT_ERR_RATE_LIMITED``. Archive window ~1h.

        Returns ``{"frames": [{seq>=1, payload, done, ...}], "complete"}``.
        """
        return await self._call(
            METHOD_AGENT_SESSION_FRAMES,
            {"stream_id": stream_id, "after_seq": after_seq, "limit": limit},
            timeout=timeout,
        )

    async def complete(
        self,
        *,
        messages: List[dict],
        max_tokens: Optional[int] = None,
        system_prompt: Optional[str] = None,
        temperature: Optional[float] = None,
        stop_sequences: Optional[List[str]] = None,
        model_preferences: Optional[dict] = None,
        metadata: Optional[dict] = None,
        timeout: float = 120.0,
    ) -> dict:
        """L1 stateless completion (mirrors anna-app SDK ``llm.complete``).

        Returns the MCP-shaped completion dict, e.g.::

            {"role": "assistant", "content": {"type": "text", "text": "..."},
             "model": "gpt-4o-mini", "stopReason": "endTurn",
             "usage": {"inputTokens": ..., "outputTokens": ...}}
        """
        body: Dict[str, Any] = {"messages": messages}
        if max_tokens is not None:
            body["maxTokens"] = max_tokens
        if system_prompt is not None:
            body["systemPrompt"] = system_prompt
        if temperature is not None:
            body["temperature"] = temperature
        if stop_sequences:
            body["stopSequences"] = stop_sequences
        if model_preferences:
            body["modelPreferences"] = model_preferences
        if metadata:
            body["metadata"] = metadata
        return await self._call(METHOD_AGENT_COMPLETE, body, timeout=timeout)


__all__ = [
    "METHOD_AGENT_SESSION_CREATE",
    "METHOD_AGENT_SESSION_RUN",
    "METHOD_AGENT_SESSION_CANCEL",
    "METHOD_AGENT_SESSION_HISTORY",
    "METHOD_AGENT_SESSION_DELETE",
    "METHOD_AGENT_SESSION_LIST",
    "METHOD_AGENT_SESSION_REFRESH",
    "METHOD_AGENT_SESSION_RUN_STATUS",
    "METHOD_AGENT_SESSION_FRAMES",
    "METHOD_AGENT_SESSION_CATALOG",
    "METHOD_AGENT_SESSION_FRAME",
    "METHOD_AGENT_SESSION_TOOL_RESULT",
    "METHOD_AGENT_COMPLETE",
    "AGENT_ERR_NOT_GRANTED",
    "AGENT_ERR_SESSION_NOT_FOUND",
    "AGENT_ERR_INVALID_REQUEST",
    "AGENT_ERR_SUBMODE_MISMATCH",
    "AGENT_ERR_QUOTA_EXCEEDED",
    "AGENT_ERR_PROVIDER_ERROR",
    "AGENT_ERR_RATE_LIMITED",
    "AGENT_ERR_TOOL_NOT_GRANTED",
    "AGENT_ERR_TOOL_CALL_NOT_PENDING",
    "AgentError",
    "AgentSession",
    "AgentSessionClient",
    "ToolCall",
    "ToolHandler",
]
