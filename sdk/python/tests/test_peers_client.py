"""executa_sdk.peers — envelope shape, method names and error mapping.

The wire names and codes must match the host (matrix
``src/executa/protocol.py`` / ``src/executa/peers.py``); a fake host replies
through the same dispatcher. No real stdin/stdout.
"""

from __future__ import annotations

import asyncio

import pytest

from executa_sdk import peers as sdk
from executa_sdk.peers import PeersClient, PeersError
from executa_sdk.storage import StorageClient, make_response_router

# (client call, wire method, wire params)
CALLS = [
    (lambda p: p.me(), "peers/me", {}),
    (lambda p: p.lookup(username="bob"), "peers/lookup", {"username": "bob"}),
    (lambda p: p.keys_publish(public="AA=="), "peers/keys.publish", {"public": "AA=="}),
    (lambda p: p.channel_open(username="bob"), "peers/channel.open", {"username": "bob"}),
    (lambda p: p.channel_list(), "peers/channel.list", {}),
    (
        lambda p: p.channel_respond(channel_uuid="c", accept=True),
        "peers/channel.respond",
        {"channel_uuid": "c", "accept": True},
    ),
    (lambda p: p.channel_leave(channel_uuid="c"), "peers/channel.leave", {"channel_uuid": "c"}),
    (
        lambda p: p.channel_append(channel_uuid="c", client_msg_id="m-12345678", body="AA=="),
        "peers/channel.append",
        {"channel_uuid": "c", "client_msg_id": "m-12345678", "body": "AA=="},
    ),
    (
        lambda p: p.channel_read(channel_uuid="c", after_seq=0),
        "peers/channel.read",
        {"channel_uuid": "c", "after_seq": 0},  # 0 is a value, None is omitted
    ),
    (
        lambda p: p.block(username="bob", blocked=False),
        "peers/block",
        {"username": "bob", "blocked": False},
    ),
    (
        lambda p: p.report(channel_uuid="c", reason="spam"),
        "peers/report",
        {"channel_uuid": "c", "reason": "spam"},
    ),
    (
        lambda p: p.blob_create(channel_uuid="c", size=16),
        "peers/blob.create",
        {"channel_uuid": "c", "size": 16},
    ),
    (
        lambda p: p.blob_url(channel_uuid="c", blob_id="0" * 32),
        "peers/blob.url",
        {"channel_uuid": "c", "blob_id": "0" * 32},
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("call, method, params", CALLS, ids=[c[1] for c in CALLS])
async def test_each_method_sends_its_wire_name_and_params(call, method, params):
    frames: list[dict] = []
    client = PeersClient(write_frame=frames.append)
    task = asyncio.create_task(call(client))
    await asyncio.sleep(0)

    env = frames[0]
    assert (env["jsonrpc"], env["method"], env["params"]) == ("2.0", method, params)
    assert client.dispatch_response({"jsonrpc": "2.0", "id": env["id"], "result": {"ok": 1}})
    assert await task == {"ok": 1}


def test_the_client_covers_every_method_constant():
    constants = {v for k, v in vars(sdk).items() if k.startswith("METHOD_PEERS_")}
    assert constants == {method for _, method, _ in CALLS} and len(constants) == 13


@pytest.mark.asyncio
async def test_host_errors_surface_with_their_code():
    frames: list[dict] = []
    client = PeersClient(write_frame=frames.append)
    task = asyncio.create_task(client.channel_read(channel_uuid="c"))
    await asyncio.sleep(0)
    client.dispatch_response(
        {
            "jsonrpc": "2.0",
            "id": frames[0]["id"],
            "error": {"code": -32084, "message": "join first", "data": {"nexus_code": "forbidden"}},
        }
    )
    with pytest.raises(PeersError) as exc:
        await task
    assert exc.value.code == sdk.PEERS_ERR_FORBIDDEN
    assert exc.value.data == {"nexus_code": "forbidden"}


@pytest.mark.asyncio
async def test_timeout_and_disable_are_local_errors():
    client = PeersClient(write_frame=lambda _msg: None)
    with pytest.raises(PeersError) as exc:
        await client.me(timeout=0.01)
    assert exc.value.code == sdk.PEERS_ERR_TIMEOUT

    client.disable("host does not support peers")
    with pytest.raises(PeersError) as exc:
        await client.me()
    assert exc.value.code == sdk.PEERS_ERR_NOT_GRANTED


@pytest.mark.asyncio
async def test_router_delivers_only_to_the_client_that_asked():
    frames: list[dict] = []
    peers, storage = PeersClient(write_frame=frames.append), StorageClient(write_frame=frames.append)
    route = make_response_router(storage, peers)
    task = asyncio.create_task(peers.me())
    await asyncio.sleep(0)
    assert route({"jsonrpc": "2.0", "id": frames[0]["id"], "result": {"username": "alice"}})
    assert await task == {"username": "alice"}
    assert not route({"jsonrpc": "2.0", "id": "someone-else", "result": {}})
