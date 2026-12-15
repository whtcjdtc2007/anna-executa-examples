"""PeersClient — cross-user messaging over reverse JSON-RPC.

``peers`` lets an App under one user's account exchange opaque events with
the same App under another user's account: exact-username addressing,
invitation and consent, a per-channel append-only event log, a public-key
directory and channel-scoped blobs. The platform stores and relays bytes it
never parses — ``body`` and ``public`` are standard base64 strings.

Every method here is the reverse-RPC twin of the App UI's Host API method of
the same name (``peers/channel.open`` ↔ ``anna.peers.channel.open``): same
parameters, same result, same rules. Both channels read and write the same
data, so a conversation opened in the App's window is visible to the App's
Executa and vice versa.

Identity
--------
The host authorizes these calls with the ``storage_token`` it minted for the
invoke; you never touch it. The token must carry an **App identity**: the
Executa is running for an App's window / job, or it is owned by an App. An
Executa with no owning App is refused (``PEERS_ERR_NOT_GRANTED``) — the host
does not pick an App for it. The App's manifest must declare
``ui.host_api.peers = true``.

Receiving
---------
There is no push to an Executa. Poll: ``channel_list()`` reports each
channel's ``last_seq``; ``channel_read(after_seq=...)`` returns what is new.

Two things to know
------------------
* An Executa that decrypts holds keys and plaintext on the Agent's machine.
* Events are written by other users. Treat their content as untrusted input
  before handing it to anything that can call tools.

Typical usage::

    from executa_sdk.peers import PeersClient

    peers = PeersClient()
    channel = await peers.channel_open(username="bob")
    await peers.channel_append(
        channel_uuid=channel["channel_uuid"],
        client_msg_id=uuid.uuid4().hex,
        body=base64.b64encode(ciphertext).decode(),
    )
    page = await peers.channel_read(channel_uuid=channel["channel_uuid"], after_seq=0)

Error codes — keep in sync with matrix/src/executa/peers.py::

    PEERS_ERR_NOT_GRANTED         = -32081
    PEERS_ERR_INVALID_REQUEST     = -32082
    PEERS_ERR_NOT_FOUND           = -32083
    PEERS_ERR_FORBIDDEN           = -32084
    PEERS_ERR_CHANNEL_UNAVAILABLE = -32085
    PEERS_ERR_PAYLOAD_TOO_LARGE   = -32086
    PEERS_ERR_UPSTREAM            = -32089

See matrix-nexus ``docs/design/apps/chat-e2ee.md`` §6 for the contract.
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from typing import Any, Callable, Dict, Optional

from .context import attach_invoke_context
from .sampling import _write_frame

# ─── Method names — keep in sync with matrix/src/executa/protocol.py ──

METHOD_PEERS_ME = "peers/me"
METHOD_PEERS_LOOKUP = "peers/lookup"
METHOD_PEERS_KEYS_PUBLISH = "peers/keys.publish"
METHOD_PEERS_CHANNEL_OPEN = "peers/channel.open"
METHOD_PEERS_CHANNEL_LIST = "peers/channel.list"
METHOD_PEERS_CHANNEL_RESPOND = "peers/channel.respond"
METHOD_PEERS_CHANNEL_LEAVE = "peers/channel.leave"
METHOD_PEERS_CHANNEL_APPEND = "peers/channel.append"
METHOD_PEERS_CHANNEL_READ = "peers/channel.read"
METHOD_PEERS_BLOCK = "peers/block"
METHOD_PEERS_REPORT = "peers/report"
METHOD_PEERS_BLOB_CREATE = "peers/blob.create"
METHOD_PEERS_BLOB_URL = "peers/blob.url"

# ─── Error codes ──────────────────────────────────────────────────────

PEERS_ERR_NOT_GRANTED = -32081
PEERS_ERR_INVALID_REQUEST = -32082
PEERS_ERR_NOT_FOUND = -32083
PEERS_ERR_FORBIDDEN = -32084
PEERS_ERR_CHANNEL_UNAVAILABLE = -32085
PEERS_ERR_PAYLOAD_TOO_LARGE = -32086
PEERS_ERR_TIMEOUT = -32087  # SDK-local: generated when await times out
PEERS_ERR_UPSTREAM = -32089


class PeersError(Exception):
    """Wraps a JSON-RPC error returned by the host for ``peers/*``."""

    def __init__(self, code: int, message: str, data: Optional[dict] = None):
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.data = data or {}


def _without_none(**params: Any) -> Dict[str, Any]:
    return {k: v for k, v in params.items() if v is not None}


class PeersClient:
    """Reverse-RPC client for cross-user messaging.

    Like the other clients, you must register a stdin reader that calls
    :meth:`dispatch_response` (or use :func:`make_response_router`).
    """

    DEFAULT_TIMEOUT = 30.0

    def __init__(
        self,
        *,
        write_frame: Callable[[dict], None] | None = None,
    ) -> None:
        self._write_frame = write_frame or _write_frame
        self._pending: Dict[str, "asyncio.Future[dict]"] = {}
        self._lock = threading.Lock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._disabled_reason: Optional[str] = None

    # — public wiring —

    def disable(self, reason: str) -> None:
        """Mark the peers namespace as unavailable."""
        self._disabled_reason = reason

    def dispatch_response(self, msg: dict) -> bool:
        if not isinstance(msg, dict) or "method" in msg:
            return False
        req_id = msg.get("id")
        if req_id is None:
            return False
        with self._lock:
            future = self._pending.pop(req_id, None)
        if future is None:
            return False
        loop = self._loop
        if loop is None or future.done():
            return True

        def _resolve():
            if future.done():
                return
            err = msg.get("error")
            if err:
                future.set_exception(
                    PeersError(
                        code=int(err.get("code", -32603)),
                        message=str(err.get("message", "unknown error")),
                        data=err.get("data"),
                    )
                )
            else:
                future.set_result(msg.get("result") or {})

        try:
            loop.call_soon_threadsafe(_resolve)
        except RuntimeError:
            _resolve()
        return True

    # — identity and keys —

    async def me(self, *, timeout: float = DEFAULT_TIMEOUT) -> dict:
        """The user's own address: ``{username, display_name, avatar_url,
        public, key_updated_at}``. ``public`` is null until published."""
        return await self._call(METHOD_PEERS_ME, {}, timeout)

    async def lookup(self, *, username: str, timeout: float = DEFAULT_TIMEOUT) -> dict:
        """Exact-match lookup of another user (there is no search). An unknown
        user, a deactivated account and a user who blocked the caller all
        raise ``PEERS_ERR_NOT_FOUND``."""
        return await self._call(METHOD_PEERS_LOOKUP, {"username": username}, timeout)

    async def keys_publish(
        self, *, public: str, timeout: float = DEFAULT_TIMEOUT
    ) -> dict:
        """Publish the user's public data for this App (base64, ≤ 4 KB after
        decoding; replaces the previous value). Returns ``{key_updated_at}``."""
        return await self._call(METHOD_PEERS_KEYS_PUBLISH, {"public": public}, timeout)

    # — channels —

    async def channel_open(
        self, *, username: str, timeout: float = DEFAULT_TIMEOUT
    ) -> dict:
        """Open the direct channel with another user (idempotent). Invites
        them, or accepts their pending invitation. Returns the Channel."""
        return await self._call(
            METHOD_PEERS_CHANNEL_OPEN, {"username": username}, timeout
        )

    async def channel_list(self, *, timeout: float = DEFAULT_TIMEOUT) -> dict:
        """Channels where the user is invited or joined: ``{channels}``."""
        return await self._call(METHOD_PEERS_CHANNEL_LIST, {}, timeout)

    async def channel_respond(
        self, *, channel_uuid: str, accept: bool, timeout: float = DEFAULT_TIMEOUT
    ) -> dict:
        """Answer a pending invitation. Returns the Channel."""
        return await self._call(
            METHOD_PEERS_CHANNEL_RESPOND,
            {"channel_uuid": channel_uuid, "accept": accept},
            timeout,
        )

    async def channel_leave(
        self, *, channel_uuid: str, timeout: float = DEFAULT_TIMEOUT
    ) -> dict:
        """Leave a channel. It is deleted, with its events and blobs, once no
        member remains. Returns ``{left: True}``."""
        return await self._call(
            METHOD_PEERS_CHANNEL_LEAVE, {"channel_uuid": channel_uuid}, timeout
        )

    async def channel_append(
        self,
        *,
        channel_uuid: str,
        client_msg_id: str,
        body: str,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> dict:
        """Append one event (base64, ≤ 64 KB after decoding). ``client_msg_id``
        (8–36 chars of ``[A-Za-z0-9_-]``) makes a retry safe: the same id
        returns the first result. Returns ``{seq, created_at}``."""
        return await self._call(
            METHOD_PEERS_CHANNEL_APPEND,
            {"channel_uuid": channel_uuid, "client_msg_id": client_msg_id, "body": body},
            timeout,
        )

    async def channel_read(
        self,
        *,
        channel_uuid: str,
        after_seq: Optional[int] = None,
        before_seq: Optional[int] = None,
        limit: Optional[int] = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> dict:
        """Read events, always in ascending ``seq``: after ``after_seq``, the
        page below ``before_seq``, or the newest page. ``limit`` ≤ 200.
        Returns ``{events, last_seq}``."""
        return await self._call(
            METHOD_PEERS_CHANNEL_READ,
            _without_none(
                channel_uuid=channel_uuid,
                after_seq=after_seq,
                before_seq=before_seq,
                limit=limit,
            ),
            timeout,
        )

    # — safety —

    async def block(
        self, *, username: str, blocked: bool, timeout: float = DEFAULT_TIMEOUT
    ) -> dict:
        """Block or unblock a user within this App. Returns ``{blocked}``."""
        return await self._call(
            METHOD_PEERS_BLOCK, {"username": username, "blocked": blocked}, timeout
        )

    async def report(
        self,
        *,
        channel_uuid: str,
        reason: str,
        evidence: Optional[str] = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> dict:
        """Report the other member of a channel. ``evidence`` is plaintext the
        user chooses to hand to the platform. Returns ``{reported: True}``."""
        return await self._call(
            METHOD_PEERS_REPORT,
            _without_none(channel_uuid=channel_uuid, reason=reason, evidence=evidence),
            timeout,
        )

    # — blobs —

    async def blob_create(
        self, *, channel_uuid: str, size: int, timeout: float = DEFAULT_TIMEOUT
    ) -> dict:
        """Reserve one opaque blob (≤ 20 MiB) for payloads too large for an
        event. Returns ``{blob_id, put_url, headers, expires_at}``: HTTP PUT
        exactly ``size`` bytes to ``put_url`` with ``headers`` within 10
        minutes, then tell the other member the ``blob_id`` in an event."""
        return await self._call(
            METHOD_PEERS_BLOB_CREATE, {"channel_uuid": channel_uuid, "size": size}, timeout
        )

    async def blob_url(
        self, *, channel_uuid: str, blob_id: str, timeout: float = DEFAULT_TIMEOUT
    ) -> dict:
        """A download URL for a blob, valid for 5 minutes:
        ``{get_url, expires_at}``."""
        return await self._call(
            METHOD_PEERS_BLOB_URL,
            {"channel_uuid": channel_uuid, "blob_id": blob_id},
            timeout,
        )

    # — internal —

    async def _call(self, method: str, params: dict, timeout: float) -> dict:
        if self._disabled_reason:
            raise PeersError(PEERS_ERR_NOT_GRANTED, self._disabled_reason)
        loop = asyncio.get_running_loop()
        self._loop = loop
        req_id = uuid.uuid4().hex
        future: asyncio.Future[dict] = loop.create_future()
        with self._lock:
            self._pending[req_id] = future

        envelope = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": attach_invoke_context(params),
        }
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
            raise PeersError(PEERS_ERR_TIMEOUT, f"{method} timed out after {timeout}s")


__all__ = [
    "PeersClient",
    "PeersError",
    "METHOD_PEERS_ME",
    "METHOD_PEERS_LOOKUP",
    "METHOD_PEERS_KEYS_PUBLISH",
    "METHOD_PEERS_CHANNEL_OPEN",
    "METHOD_PEERS_CHANNEL_LIST",
    "METHOD_PEERS_CHANNEL_RESPOND",
    "METHOD_PEERS_CHANNEL_LEAVE",
    "METHOD_PEERS_CHANNEL_APPEND",
    "METHOD_PEERS_CHANNEL_READ",
    "METHOD_PEERS_BLOCK",
    "METHOD_PEERS_REPORT",
    "METHOD_PEERS_BLOB_CREATE",
    "METHOD_PEERS_BLOB_URL",
    "PEERS_ERR_NOT_GRANTED",
    "PEERS_ERR_INVALID_REQUEST",
    "PEERS_ERR_NOT_FOUND",
    "PEERS_ERR_FORBIDDEN",
    "PEERS_ERR_CHANNEL_UNAVAILABLE",
    "PEERS_ERR_PAYLOAD_TOO_LARGE",
    "PEERS_ERR_TIMEOUT",
    "PEERS_ERR_UPSTREAM",
]
