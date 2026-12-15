"""Tests for executa_sdk.agent — live frames on ``run``, ``attach`` and ``catalog``."""

from __future__ import annotations

import asyncio

import pytest

from executa_sdk.agent import (
    METHOD_AGENT_SESSION_CANCEL,
    METHOD_AGENT_SESSION_CATALOG,
    METHOD_AGENT_SESSION_FRAME,
    METHOD_AGENT_SESSION_REFRESH,
    METHOD_AGENT_SESSION_RUN,
    AgentError,
    AgentSession,
    AgentSessionClient,
)

FRAMES = [{"event": "delta", "text": t, "seq": i} for i, t in enumerate("abcd")]


class _Host:
    """A fake host on the other end of the plugin's stdio."""

    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.client = AgentSessionClient(write_frame=self.sent.append)
        self.session = AgentSession(
            uuid="aps_x",
            expires_in=600,
            kind="agent",
            agent_submode="auto",
            fixed_client_id=None,
            granted_tools=[],
        )
        self.session._client = self.client

    async def request(self, method: str) -> dict:
        """Wait for the plugin's next request of ``method``."""
        while True:
            for env in self.sent:
                if env["method"] == method:
                    return env
            await asyncio.sleep(0)

    def push(self, run: dict, *seqs: int) -> None:
        for seq in seqs:
            assert self.client.dispatch_notification(
                {
                    "jsonrpc": "2.0",
                    "method": METHOD_AGENT_SESSION_FRAME,
                    "params": {
                        "run_id": run["params"]["run_id"],
                        "seq": seq,
                        "frame": FRAMES[seq],
                    },
                }
            )

    def respond(self, env: dict, *, result: dict | None = None, error: dict | None = None):
        msg = {"jsonrpc": "2.0", "id": env["id"]}
        msg.update({"error": error} if error else {"result": result or {}})
        assert self.client.dispatch_response(msg)

    def finish(self, run: dict) -> None:
        self.respond(run, result={"run_id": run["params"]["run_id"], "frames": FRAMES})


async def _collect(host: _Host, seen: list[dict]) -> None:
    async for frame in host.session.run("hi"):
        seen.append(frame)


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_frames_are_yielded_before_the_response():
    host, seen = _Host(), []
    consumer = asyncio.create_task(_collect(host, seen))
    run = await host.request(METHOD_AGENT_SESSION_RUN)
    assert run["params"]["stream"] is True
    assert run["params"]["run_id"].startswith("run_")

    host.push(run, 0, 1)
    await _settle()
    assert seen == FRAMES[:2] and not consumer.done()

    host.finish(run)
    await consumer
    assert seen == FRAMES
    assert host.client._streams == {}


@pytest.mark.asyncio
async def test_host_that_never_pushes_delivers_everything_with_the_response():
    host, seen = _Host(), []
    consumer = asyncio.create_task(_collect(host, seen))
    host.finish(await host.request(METHOD_AGENT_SESSION_RUN))
    await consumer
    assert seen == FRAMES


# forum #642 — a run too long for its response is delivered live only.
FINAL = {"event": "final", "text": "abcd", "seq": len(FRAMES), "synthesized": True}


def _finish_omitted(host: _Host, run: dict) -> None:
    host.respond(
        run,
        result={
            "run_id": run["params"]["run_id"],
            "frames": [],
            "frames_omitted": True,
            "final": FINAL,
            "frame_count": len(FRAMES) + 1,
        },
    )


@pytest.mark.asyncio
async def test_a_run_without_response_frames_is_exactly_its_live_frames(caplog):
    host, seen = _Host(), []
    consumer = asyncio.create_task(_collect(host, seen))
    run = await host.request(METHOD_AGENT_SESSION_RUN)

    host.push(run, 0, 1, 2, 3)
    assert host.client.dispatch_notification(
        {
            "jsonrpc": "2.0",
            "method": METHOD_AGENT_SESSION_FRAME,
            "params": {"run_id": run["params"]["run_id"], "seq": FINAL["seq"], "frame": FINAL},
        }
    )
    _finish_omitted(host, run)
    await consumer
    # ``final`` arrived live as the last frame: it is not yielded twice.
    assert seen == [*FRAMES, FINAL]
    assert caplog.records == []


@pytest.mark.asyncio
async def test_an_unwired_plugin_recovers_the_final_text_of_a_long_run(caplog):
    host, seen = _Host(), []
    consumer = asyncio.create_task(_collect(host, seen))
    _finish_omitted(host, await host.request(METHOD_AGENT_SESSION_RUN))
    await consumer
    assert seen == [FINAL]
    assert len(caplog.records) == 1
    assert "dispatch_notification" in caplog.records[0].getMessage()


@pytest.mark.asyncio
async def test_out_of_order_frames_are_yielded_by_seq_without_duplicates():
    host, seen = _Host(), []
    consumer = asyncio.create_task(_collect(host, seen))
    run = await host.request(METHOD_AGENT_SESSION_RUN)

    host.push(run, 1)  # a gap: nothing may be yielded yet
    await _settle()
    assert seen == []
    host.push(run, 0, 0, 3)  # fills the gap; a repeat and a frame past a new gap
    await _settle()
    assert seen == FRAMES[:2]

    host.finish(run)
    await consumer
    assert seen == FRAMES


@pytest.mark.asyncio
async def test_leaving_the_loop_early_cancels_the_upstream_run():
    host = _Host()

    async def first_frame() -> dict:
        async for frame in host.session.run("hi", run_id="run_mine"):
            return frame

    consumer = asyncio.create_task(first_frame())
    run = await host.request(METHOD_AGENT_SESSION_RUN)
    host.push(run, 0)

    cancel = await host.request(METHOD_AGENT_SESSION_CANCEL)
    assert cancel["params"]["run_id"] == "run_mine"
    assert cancel["params"]["app_session_uuid"] == "aps_x"
    host.respond(cancel)
    assert await consumer == FRAMES[0]
    assert host.client._streams == {}


@pytest.mark.asyncio
async def test_error_after_partial_frames_raises_after_yielding_them():
    host, seen = _Host(), []
    consumer = asyncio.create_task(_collect(host, seen))
    run = await host.request(METHOD_AGENT_SESSION_RUN)
    host.push(run, 0)
    await _settle()
    host.respond(run, error={"code": -32046, "message": "upstream failed"})

    with pytest.raises(AgentError) as exc:
        await consumer
    assert exc.value.code == -32046
    assert seen == FRAMES[:1]
    assert all(env["method"] != METHOD_AGENT_SESSION_CANCEL for env in host.sent)


@pytest.mark.asyncio
async def test_attach_refreshes_first_and_catalog_is_routed():
    host = _Host()

    attaching = asyncio.create_task(host.client.attach("aps_other"))
    refresh = await host.request(METHOD_AGENT_SESSION_REFRESH)
    assert refresh["params"]["app_session_uuid"] == "aps_other"
    host.respond(
        refresh,
        result={"app_session_uuid": "aps_other", "expires_in": 300, "kind": "agent"},
    )
    session = await attaching
    assert (session.uuid, session.expires_in) == ("aps_other", 300)
    assert session._client is host.client

    reading = asyncio.create_task(host.client.catalog())
    host.respond(
        await host.request(METHOD_AGENT_SESSION_CATALOG),
        result={"platform_tools": []},
    )
    assert await reading == {"platform_tools": []}


# ─── Session tools ────────────────────────────────────────────────────
# matrix-nexus docs/design/anna-app-agent-session-custom-tools.md §12.7

import logging
import threading

from executa_sdk import bind_invoke
from executa_sdk.agent import (
    AGENT_ERR_TOOL_CALL_NOT_PENDING,
    METHOD_AGENT_SESSION_CREATE,
    METHOD_AGENT_SESSION_DELETE,
    METHOD_AGENT_SESSION_TOOL_RESULT,
    ToolCall,
)

TOOLS = [{"name": "read_document", "description": "Read the document.", "inputSchema": {"type": "object"}}]


def _tool_call(call_id: str = "call-1", name: str = "read_document", **arguments) -> dict:
    return {"event": "tool_call", "call_id": call_id, "name": name, "arguments": arguments, "timeout_ms": 120000}


class _ToolHost(_Host):
    """A host whose session answers its own tool calls."""

    def __init__(self, handlers: dict | None) -> None:
        super().__init__()
        self.session._tool_handlers = handlers

    def push_frame(self, run: dict, seq: int, frame: dict) -> None:
        assert self.client.dispatch_notification(
            {
                "jsonrpc": "2.0",
                "method": METHOD_AGENT_SESSION_FRAME,
                "params": {"run_id": run["params"]["run_id"], "seq": seq, "frame": {**frame, "seq": seq}},
            }
        )

    def results(self) -> list[dict]:
        return [env for env in self.sent if env["method"] == METHOD_AGENT_SESSION_TOOL_RESULT]

    async def next_result(self, count: int = 1) -> dict:
        """Wait for the ``count``-th ``tool_result`` and accept it."""
        for _ in range(2000):
            if len(self.results()) >= count:
                env = self.results()[count - 1]
                self.respond(env, result={"accepted": True, "truncated": False})
                return env["params"]
            await asyncio.sleep(0.001)
        raise AssertionError(f"tool_result #{count} never arrived")

    async def start_run(self, **kwargs) -> tuple[asyncio.Task, dict, list[dict]]:
        seen: list[dict] = []

        async def consume() -> None:
            async for frame in self.session.run("hi", **kwargs):
                seen.append(frame)

        task = asyncio.create_task(consume())
        return task, await self.request(METHOD_AGENT_SESSION_RUN), seen

    def finish_with(self, run: dict, frames: list[dict]) -> None:
        self.respond(run, result={"run_id": run["params"]["run_id"], "frames": frames})


@pytest.mark.asyncio
async def test_create_sends_tools_but_never_the_handlers():
    host = _Host()

    async def create():
        return await host.client.create(tools=TOOLS, tool_handlers={"read_document": lambda a, c: "x"})

    task = asyncio.create_task(create())
    env = await host.request(METHOD_AGENT_SESSION_CREATE)
    assert env["params"]["tools"] == TOOLS
    assert "tool_handlers" not in env["params"] and "toolHandlers" not in env["params"]
    host.respond(env, result={"app_session_uuid": "aps_new", "granted_tools": ["*", "read_document"]})
    session = await task
    assert session.granted_tools == ["*", "read_document"] and session.inherit_host_tools
    assert "read_document" in session._tool_handlers

    # A plugin that does not use session tools sends no ``tools`` key at all.
    host.sent.clear()
    task = asyncio.create_task(host.client.create())
    env = await host.request(METHOD_AGENT_SESSION_CREATE)
    assert "tools" not in env["params"]
    host.respond(env, result={"app_session_uuid": "aps_plain"})
    assert (await task)._tool_handlers is None


@pytest.mark.asyncio
async def test_a_host_that_drops_tools_is_refused_and_the_session_deleted():
    host = _Host()
    task = asyncio.create_task(host.client.create(tools=TOOLS))
    env = await host.request(METHOD_AGENT_SESSION_CREATE)
    # An older host forwards nothing: the session exists but has no such tool.
    host.respond(env, result={"app_session_uuid": "aps_old", "granted_tools": ["*"]})
    delete = await host.request(METHOD_AGENT_SESSION_DELETE)
    assert delete["params"]["app_session_uuid"] == "aps_old"
    host.respond(delete, error={"code": -32046, "message": "delete failed"})  # best effort

    with pytest.raises(AgentError) as ei:
        await task
    assert ei.value.code == -32008 and "read_document" in str(ei.value)


@pytest.mark.asyncio
async def test_a_live_tool_call_runs_its_handler_once_and_the_frame_is_still_yielded():
    calls: list[tuple[dict, ToolCall]] = []

    async def read_document(arguments: dict, call: ToolCall) -> str:
        calls.append((arguments, call))
        return "1: Hello"

    host = _ToolHost({"read_document": read_document})
    consumer, run, seen = await host.start_run(run_id="run_tools")
    frame = _tool_call(page=2)
    host.push_frame(run, 0, frame)
    host.push_frame(run, 0, frame)  # delivered twice: still one handler call

    answer = await host.next_result()
    assert answer == {"app_session_uuid": "aps_x", "call_id": "call-1", "content": "1: Hello"}
    assert calls == [({"page": 2}, ToolCall(call_id="call-1", name="read_document", run_id="run_tools"))]

    host.finish_with(run, [{**frame, "seq": 0}])
    await consumer
    assert [f["event"] for f in seen] == ["tool_call"]
    await _settle()
    assert len(host.results()) == 1
    assert host.client._tool_runs == {} and host.client._tool_tasks == set()


@pytest.mark.asyncio
async def test_handlers_fire_on_arrival_not_on_iteration_or_seq_order():
    host = _ToolHost({"read_document": lambda arguments, call: "sync result"})

    # The caller starts the run but is stuck on its first frame.
    gate = asyncio.Event()

    async def slow_consumer() -> None:
        async for _frame in host.session.run("hi"):
            await gate.wait()

    consumer = asyncio.create_task(slow_consumer())
    run = await host.request(METHOD_AGENT_SESSION_RUN)
    host.push_frame(run, 0, {"event": "delta", "text": "a"})
    # seq 1 is missing — the tool_call at seq 2 cannot be yielded yet.
    host.push_frame(run, 2, _tool_call())

    assert (await host.next_result())["content"] == "sync result"
    gate.set()
    host.finish_with(run, [{"event": "delta", "seq": 0}, {"event": "delta", "seq": 1}, {**_tool_call(), "seq": 2}])
    await consumer


@pytest.mark.asyncio
async def test_a_tool_call_that_only_arrives_with_the_response_is_not_run(caplog):
    ran: list[str] = []
    host = _ToolHost({"read_document": lambda a, c: ran.append("x")})
    consumer, run, seen = await host.start_run()
    with caplog.at_level(logging.WARNING, logger="executa_sdk.agent"):
        host.finish_with(run, [{**_tool_call(), "seq": 0}])
        await consumer
    await _settle()
    assert [f["event"] for f in seen] == ["tool_call"]
    assert ran == [] and host.results() == []
    # The usual cause: the stdin loop does not route notifications.
    assert "dispatch_notification" in caplog.text and "read_document" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "returned, sent",
    [
        ("text", {"content": "text"}),
        ({"content": "with image", "attachments": [{"type": "image/png", "data": "aGk="}]},
         {"content": "with image", "attachments": [{"type": "image/png", "data": "aGk="}]}),
        ({"content": {"rows": 2}, "attachments": []}, {"content": '{"rows": 2}'}),
        (None, {"content": ""}),
        ({"lines": ["a", "b"], "n": 2}, {"content": '{"lines": ["a", "b"], "n": 2}'}),
        ([1, "二"], {"content": '[1, "二"]'}),
    ],
)
async def test_handler_return_values_are_normalized(returned, sent):
    host = _ToolHost({"read_document": lambda a, c: returned})
    consumer, run, _ = await host.start_run()
    host.push_frame(run, 0, _tool_call())
    answer = await host.next_result()
    assert answer == {"app_session_uuid": "aps_x", "call_id": "call-1", **sent}
    host.finish_with(run, [])
    await consumer


@pytest.mark.asyncio
async def test_a_raising_handler_and_a_missing_handler_answer_with_an_error():
    def explode(arguments, call):
        raise ValueError("substring not found")

    host = _ToolHost({"replace_text": explode})
    consumer, run, _ = await host.start_run()
    host.push_frame(run, 0, _tool_call("call-1", "replace_text"))
    assert (await host.next_result(1)) == {
        "app_session_uuid": "aps_x", "call_id": "call-1", "content": "substring not found", "is_error": True,
    }
    host.push_frame(run, 1, _tool_call("call-2", "read_document"))
    assert (await host.next_result(2)) == {
        "app_session_uuid": "aps_x",
        "call_id": "call-2",
        "content": 'no handler registered for tool "read_document"',
        "is_error": True,
    }
    host.finish_with(run, [])
    await consumer


@pytest.mark.asyncio
async def test_parallel_calls_each_get_their_own_task():
    release = asyncio.Event()
    started: list[str] = []

    async def slow(arguments, call: ToolCall) -> str:
        started.append(call.call_id)
        await release.wait()
        return call.call_id

    host = _ToolHost({"read_document": slow})
    consumer, run, _ = await host.start_run()
    host.push_frame(run, 0, _tool_call("call-1"))
    host.push_frame(run, 1, _tool_call("call-2"))
    for _ in range(50):
        await asyncio.sleep(0)
    assert sorted(started) == ["call-1", "call-2"] and host.results() == []
    release.set()
    answers = [await host.next_result(1), await host.next_result(2)]
    assert sorted(a["content"] for a in answers) == ["call-1", "call-2"]
    host.finish_with(run, [])
    await consumer


@pytest.mark.asyncio
async def test_results_carry_the_invoke_the_run_was_started_from():
    """Frames come in on the stdin reader, which has no invoke bound; with two
    invokes in flight the host would refuse a result it cannot attribute."""
    inner: list[dict] = []

    async def read_document(arguments, call):
        # A reverse RPC issued by the handler itself is attributed the same way.
        task = asyncio.ensure_future(host.session.history())
        env = await host.request("agent/session.history")
        inner.append(env["params"])
        host.respond(env, result={})
        await task
        return "ok"

    host = _ToolHost({"read_document": read_document, "sync_tool": lambda a, c: "sync"})
    with bind_invoke("invoke-A"):
        consumer, run, _ = await host.start_run()
    assert run["params"]["context"] == {"invoke_id": "invoke-A"}

    # Deliver the frames from another thread, as a thread-pool stdin reader does.
    def reader() -> None:
        with bind_invoke("invoke-B"):  # whatever is bound there must not leak in
            host.push_frame(run, 0, _tool_call("call-1"))
            host.push_frame(run, 1, _tool_call("call-2", "sync_tool"))

    thread = threading.Thread(target=reader)
    thread.start()
    thread.join()

    answers = [await host.next_result(1), await host.next_result(2)]
    assert [a["context"] for a in answers] == [{"invoke_id": "invoke-A"}] * 2
    assert inner == [{"app_session_uuid": "aps_x", "context": {"invoke_id": "invoke-A"}}]
    host.finish_with(run, [])
    await consumer


@pytest.mark.asyncio
async def test_a_late_result_is_dropped_silently_other_rejections_are_logged(caplog):
    host = _ToolHost({"read_document": lambda a, c: "late"})
    consumer, run, _ = await host.start_run()
    with caplog.at_level(logging.WARNING, logger="executa_sdk.agent"):
        host.push_frame(run, 0, _tool_call("call-1"))
        for _ in range(2000):
            if host.results():
                break
            await asyncio.sleep(0.001)
        host.respond(host.results()[0], error={"code": AGENT_ERR_TOOL_CALL_NOT_PENDING, "message": "not pending"})
        await _settle()
        assert caplog.text == ""

        host.push_frame(run, 1, _tool_call("call-2"))
        for _ in range(2000):
            if len(host.results()) == 2:
                break
            await asyncio.sleep(0.001)
        host.respond(host.results()[1], error={"code": -32004, "message": "attachment rejected"})
        await _settle()
        assert "attachment rejected" in caplog.text

    # Neither outcome reaches the code iterating the run.
    host.finish_with(run, [])
    await consumer


@pytest.mark.asyncio
async def test_without_handlers_the_caller_answers_tool_calls_itself():
    host = _ToolHost(None)
    consumer, run, seen = await host.start_run()
    host.push_frame(run, 0, _tool_call())
    await _settle()
    assert host.results() == [] and [f["event"] for f in seen] == ["tool_call"]

    task = asyncio.create_task(
        host.session.tool_result("call-1", "manual", attachments=[{"type": "image/png", "data": "aGk="}], is_error=True)
    )
    env = await host.request(METHOD_AGENT_SESSION_TOOL_RESULT)
    assert env["params"] == {
        "app_session_uuid": "aps_x",
        "call_id": "call-1",
        "content": "manual",
        "attachments": [{"type": "image/png", "data": "aGk="}],
        "is_error": True,
    }
    host.respond(env, result={"accepted": True, "truncated": False})
    assert await task == {"accepted": True, "truncated": False}
    host.finish_with(run, [])
    await consumer


@pytest.mark.asyncio
async def test_attach_takes_handlers_for_a_session_defined_elsewhere():
    host = _Host()
    task = asyncio.create_task(host.client.attach("aps_shared", tool_handlers={"read_document": lambda a, c: "x"}))
    env = await host.request(METHOD_AGENT_SESSION_REFRESH)
    assert "tool_handlers" not in env["params"]
    host.respond(env, result={"app_session_uuid": "aps_shared", "expires_in": 600})
    session = await task
    assert list(session._tool_handlers) == ["read_document"]


# ─── Long-running sessions ────────────────────────────────────────────
# matrix-nexus docs/design/apps/code/code.md §4.8


@pytest.mark.asyncio
async def test_persistent_is_sent_only_when_asked_for():
    host = _Host()
    task = asyncio.create_task(host.client.create(persistent=True))
    env = await host.request(METHOD_AGENT_SESSION_CREATE)
    assert env["params"]["persistent"] is True
    host.respond(env, result={"app_session_uuid": "aps_long", "persistent": True})
    assert (await task).persistent is True

    host.sent.clear()
    task = asyncio.create_task(host.client.create())
    env = await host.request(METHOD_AGENT_SESSION_CREATE)
    assert "persistent" not in env["params"]
    host.respond(env, result={"app_session_uuid": "aps_plain"})
    assert (await task).persistent is False


@pytest.mark.asyncio
async def test_a_host_that_drops_persistent_is_refused_and_the_session_deleted():
    """No silent downgrade to a session that dies within a day."""
    host = _Host()
    task = asyncio.create_task(host.client.create(persistent=True))
    env = await host.request(METHOD_AGENT_SESSION_CREATE)
    # An older host does not forward the flag: the answer does not confirm it.
    host.respond(env, result={"app_session_uuid": "aps_short"})
    delete = await host.request(METHOD_AGENT_SESSION_DELETE)
    assert delete["params"]["app_session_uuid"] == "aps_short"
    host.respond(delete, result={"deleted": True})

    with pytest.raises(AgentError) as ei:
        await task
    assert ei.value.code == -32008 and "persistent" in str(ei.value)


@pytest.mark.asyncio
async def test_run_sends_no_recursion_limit_unless_given():
    host = _Host()
    seen: list[dict] = []
    task = asyncio.create_task(_collect(host, seen))
    run = await host.request(METHOD_AGENT_SESSION_RUN)
    assert "recursion_limit" not in run["params"]
    host.finish(run)
    await task

    host.sent.clear()

    async def raised():
        async for _ in host.session.run("hi", recursion_limit=5000):
            pass

    task = asyncio.create_task(raised())
    run = await host.request(METHOD_AGENT_SESSION_RUN)
    assert run["params"]["recursion_limit"] == 5000
    host.finish(run)
    await task


@pytest.mark.asyncio
@pytest.mark.parametrize("thinking", [False, True, {"enabled": True, "effort": "low"}])
async def test_run_sends_thinking_as_given_and_not_at_all_by_default(thinking):
    host = _Host()
    seen: list[dict] = []
    task = asyncio.create_task(_collect(host, seen))
    run = await host.request(METHOD_AGENT_SESSION_RUN)
    assert "thinking" not in run["params"]  # the model's own default applies
    host.finish(run)
    await task

    host.sent.clear()

    async def with_thinking():
        async for _ in host.session.run("hi", thinking=thinking):
            pass

    task = asyncio.create_task(with_thinking())
    run = await host.request(METHOD_AGENT_SESSION_RUN)
    # ``False`` is a setting of its own, not "left out".
    assert run["params"]["thinking"] == thinking
    host.finish(run)
    await task


@pytest.mark.asyncio
async def test_run_waits_for_the_host_by_default(monkeypatch):
    """No built-in deadline: the SDK waits for as long as the run takes."""
    import inspect

    assert inspect.signature(AgentSession.run).parameters["timeout"].default is None

    waits: list = []
    wait_for = asyncio.wait_for

    async def recording_wait_for(awaitable, timeout=None):
        waits.append(timeout)
        return await wait_for(awaitable, timeout)

    monkeypatch.setattr(asyncio, "wait_for", recording_wait_for)
    host = _Host()
    seen: list[dict] = []
    task = asyncio.create_task(_collect(host, seen))
    host.finish(await host.request(METHOD_AGENT_SESSION_RUN))
    await task
    assert waits == [None]
    assert seen == FRAMES

    # An explicit timeout still applies.
    host.sent.clear()

    async def bounded():
        async for _ in host.session.run("hi", timeout=0.01):
            pass

    with pytest.raises(AgentError, match="timed out"):
        await bounded()
