"""``MediaClient.music_edit`` / ``music_edit_await`` (``music/edit`` reverse RPC)."""

from __future__ import annotations

import asyncio

import pytest

from executa_sdk.media import (
    METHOD_MUSIC_EDIT,
    METHOD_MUSIC_GENERATE,
    METHOD_MUSIC_GET_JOB,
    MediaClient,
    MediaError,
)


class _Host:
    """Answers every request from ``replies`` (method → list of results)."""

    def __init__(self, replies: dict) -> None:
        self.frames: list[dict] = []
        self.replies = replies
        self.client = MediaClient(write_frame=self.write)

    def write(self, msg: dict) -> None:
        self.frames.append(msg)
        result = self.replies[msg["method"]].pop(0)
        asyncio.get_running_loop().call_soon(
            self.client.dispatch_response,
            {"jsonrpc": "2.0", "id": msg["id"], "result": result},
        )


@pytest.mark.asyncio
async def test_edit_await_sends_only_given_fields_and_returns_the_result():
    done = {"jobId": "mjob_1", "state": "succeeded", "result": {"url": "u"}}
    host = _Host(
        {
            METHOD_MUSIC_EDIT: [{"jobId": "mjob_1", "state": "queued"}],
            METHOD_MUSIC_GET_JOB: [{"jobId": "mjob_1", "state": "running"}, done],
        }
    )
    out = await host.client.music_edit_await(
        operation="replace",
        audio_url="https://r2/a.wav",
        prompt="p",
        lyrics="la",
        start_sec=0,
        end_sec=4.5,
        idempotency_key="k",
        poll_interval_s=0.001,
    )
    assert out == done
    params = {k: v for k, v in host.frames[0]["params"].items() if k != "context"}
    assert params == {
        "operation": "replace",
        "audioUrl": "https://r2/a.wav",
        "prompt": "p",
        "lyrics": "la",
        "startSec": 0,
        "endSec": 4.5,
        "idempotencyKey": "k",
    }


@pytest.mark.asyncio
async def test_generate_await_still_polls_and_raises_on_failure():
    host = _Host(
        {
            METHOD_MUSIC_GENERATE: [{"jobId": "mjob_2", "state": "queued"}],
            METHOD_MUSIC_GET_JOB: [
                {"jobId": "mjob_2", "state": "failed", "error": {"message": "boom"}}
            ],
        }
    )
    with pytest.raises(MediaError, match="boom"):
        await host.client.music_generate_await(prompt="p", poll_interval_s=0.001)
