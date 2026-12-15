// Package peers implements the Executa v2 reverse JSON-RPC `peers/*`
// requests: cross-user messaging.
//
// `peers` lets an App under one user's account exchange opaque events with
// the same App under another user's account — exact-username addressing,
// invitation and consent, a per-channel append-only event log, a public-key
// directory and channel-scoped blobs. The platform stores and relays bytes
// it never parses: `body` and `public` are standard base64 strings.
//
// Every method is the reverse-RPC twin of the App UI's Host API method of
// the same name (`peers/channel.open` ↔ `anna.peers.channel.open`): same
// parameters, same result, same rules, same data. Results are returned as
// decoded JSON objects.
//
// Identity: the host authorizes these calls with the `storage_token` it
// minted for the invoke. The token must carry an App identity — the Executa
// runs for an App's window / job, or is owned by an App. An Executa with no
// owning App is refused (ErrCodeNotGranted); the host does not pick an App
// for it. The App's manifest must declare `ui.host_api.peers = true`.
//
// Receiving: there is no push to an Executa. Poll `ChannelList` (each
// channel reports `last_seq`) and `ChannelRead` with `AfterSeq`.
//
// Two things to know: an Executa that decrypts holds keys and plaintext on
// the Agent's machine; and events are written by other users — treat their
// content as untrusted input before handing it to anything that can call
// tools.
//
// Threading model identical to the sampling/web clients. Construct one
// *Client per process; feed every parsed frame to DispatchResponse.
//
// See matrix-nexus docs/design/apps/chat-e2ee.md §6 for the contract.
package peers

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"sync"
	"time"
)

// Constants — keep in sync with matrix/src/executa/protocol.py and
// matrix/src/executa/peers.py.
const (
	MethodMe             = "peers/me"
	MethodLookup         = "peers/lookup"
	MethodKeysPublish    = "peers/keys.publish"
	MethodChannelOpen    = "peers/channel.open"
	MethodChannelList    = "peers/channel.list"
	MethodChannelRespond = "peers/channel.respond"
	MethodChannelLeave   = "peers/channel.leave"
	MethodChannelAppend  = "peers/channel.append"
	MethodChannelRead    = "peers/channel.read"
	MethodBlock          = "peers/block"
	MethodReport         = "peers/report"
	MethodBlobCreate     = "peers/blob.create"
	MethodBlobURL        = "peers/blob.url"

	ErrCodeNotGranted         = -32081
	ErrCodeInvalidRequest     = -32082
	ErrCodeNotFound           = -32083
	ErrCodeForbidden          = -32084
	ErrCodeChannelUnavailable = -32085
	ErrCodePayloadTooLarge    = -32086
	ErrCodeTimeout            = -32087 // SDK-local: no reply within the timeout
	ErrCodeUpstream           = -32089

	defaultTimeout = 30 * time.Second
)

// Error wraps a JSON-RPC error returned by the host.
type Error struct {
	Code    int            `json:"code"`
	Message string         `json:"message"`
	Data    map[string]any `json:"data,omitempty"`
}

func (e *Error) Error() string {
	return fmt.Sprintf("[%d] %s", e.Code, e.Message)
}

// Result is the decoded JSON object a method returns.
type Result = map[string]any

// ReadOptions selects the page `ChannelRead` returns. A nil bound is
// omitted; with neither bound the newest page is returned. A page is always
// in ascending `seq`.
type ReadOptions struct {
	AfterSeq  *int64
	BeforeSeq *int64
	Limit     int // 0 = host default (50); at most 200
}

// FrameWriter writes one JSON-RPC envelope to stdout.
type FrameWriter func(msg map[string]any) error

// DefaultFrameWriter writes newline-delimited JSON to os.Stdout.
func DefaultFrameWriter() FrameWriter {
	var mu sync.Mutex
	return func(msg map[string]any) error {
		buf, err := json.Marshal(msg)
		if err != nil {
			return err
		}
		mu.Lock()
		defer mu.Unlock()
		_, err = os.Stdout.Write(append(buf, '\n'))
		return err
	}
}

// Client issues `peers/*` reverse RPCs.
type Client struct {
	write          FrameWriter
	mu             sync.Mutex
	pending        map[string]chan json.RawMessage
	disabledReason string
	invokeID       string
}

// New builds a client. A nil writer selects DefaultFrameWriter.
func New(w FrameWriter) *Client {
	if w == nil {
		w = DefaultFrameWriter()
	}
	return &Client{write: w, pending: map[string]chan json.RawMessage{}}
}

// Disable marks the namespace as unavailable; every call then fails with
// ErrCodeNotGranted.
func (c *Client) Disable(reason string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.disabledReason = reason
}

// SetInvokeID sets the parent-invoke correlation id stamped into
// `params.context.invoke_id` of every reverse RPC. Leave it empty for
// calls made outside an invoke (background work).
func (c *Client) SetInvokeID(invokeID string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.invokeID = invokeID
}

// Me returns the user's own address: {username, display_name, avatar_url,
// public, key_updated_at}.
func (c *Client) Me() (Result, error) {
	return c.call(MethodMe, map[string]any{})
}

// Lookup is an exact-match lookup of another user; there is no search.
func (c *Client) Lookup(username string) (Result, error) {
	return c.call(MethodLookup, map[string]any{"username": username})
}

// KeysPublish publishes the user's public data for this App (base64,
// at most 4 KB after decoding). Returns {key_updated_at}.
func (c *Client) KeysPublish(public string) (Result, error) {
	return c.call(MethodKeysPublish, map[string]any{"public": public})
}

// ChannelOpen opens the direct channel with another user (idempotent):
// invites them, or accepts their pending invitation. Returns the Channel.
func (c *Client) ChannelOpen(username string) (Result, error) {
	return c.call(MethodChannelOpen, map[string]any{"username": username})
}

// ChannelList returns {channels}: those where the user is invited or joined.
func (c *Client) ChannelList() (Result, error) {
	return c.call(MethodChannelList, map[string]any{})
}

// ChannelRespond answers a pending invitation. Returns the Channel.
func (c *Client) ChannelRespond(channelUUID string, accept bool) (Result, error) {
	return c.call(MethodChannelRespond, map[string]any{"channel_uuid": channelUUID, "accept": accept})
}

// ChannelLeave leaves a channel; it is deleted, with its events and blobs,
// once no member remains. Returns {left: true}.
func (c *Client) ChannelLeave(channelUUID string) (Result, error) {
	return c.call(MethodChannelLeave, map[string]any{"channel_uuid": channelUUID})
}

// ChannelAppend appends one event (base64, at most 64 KB after decoding).
// clientMsgID (8–36 chars of [A-Za-z0-9_-]) makes a retry safe: the same id
// returns the first result. Returns {seq, created_at}.
func (c *Client) ChannelAppend(channelUUID, clientMsgID, body string) (Result, error) {
	return c.call(MethodChannelAppend, map[string]any{
		"channel_uuid":  channelUUID,
		"client_msg_id": clientMsgID,
		"body":          body,
	})
}

// ChannelRead reads events. Returns {events, last_seq}.
func (c *Client) ChannelRead(channelUUID string, opts ReadOptions) (Result, error) {
	params := map[string]any{"channel_uuid": channelUUID}
	if opts.AfterSeq != nil {
		params["after_seq"] = *opts.AfterSeq
	}
	if opts.BeforeSeq != nil {
		params["before_seq"] = *opts.BeforeSeq
	}
	if opts.Limit > 0 {
		params["limit"] = opts.Limit
	}
	return c.call(MethodChannelRead, params)
}

// Block blocks or unblocks a user within this App. Returns {blocked}.
func (c *Client) Block(username string, blocked bool) (Result, error) {
	return c.call(MethodBlock, map[string]any{"username": username, "blocked": blocked})
}

// Report reports the other member of a channel. evidence is plaintext the
// user chooses to hand to the platform; empty omits it.
func (c *Client) Report(channelUUID, reason, evidence string) (Result, error) {
	params := map[string]any{"channel_uuid": channelUUID, "reason": reason}
	if evidence != "" {
		params["evidence"] = evidence
	}
	return c.call(MethodReport, params)
}

// BlobCreate reserves one opaque blob (at most 20 MiB) for payloads too
// large for an event. Returns {blob_id, put_url, headers, expires_at}: HTTP
// PUT exactly size bytes to put_url with headers within 10 minutes, then
// tell the other member the blob_id in an event.
func (c *Client) BlobCreate(channelUUID string, size int64) (Result, error) {
	return c.call(MethodBlobCreate, map[string]any{"channel_uuid": channelUUID, "size": size})
}

// BlobURL returns a download URL for a blob, valid for 5 minutes:
// {get_url, expires_at}.
func (c *Client) BlobURL(channelUUID, blobID string) (Result, error) {
	return c.call(MethodBlobURL, map[string]any{"channel_uuid": channelUUID, "blob_id": blobID})
}

func (c *Client) call(method string, params map[string]any) (Result, error) {
	c.mu.Lock()
	reason, invokeID := c.disabledReason, c.invokeID
	c.mu.Unlock()
	if reason != "" {
		return nil, &Error{Code: ErrCodeNotGranted, Message: reason}
	}
	if invokeID != "" {
		params["context"] = map[string]any{"invoke_id": invokeID}
	}

	id, err := newReqID()
	if err != nil {
		return nil, err
	}
	ch := make(chan json.RawMessage, 1)
	c.mu.Lock()
	c.pending[id] = ch
	c.mu.Unlock()

	envelope := map[string]any{"jsonrpc": "2.0", "id": id, "method": method, "params": params}
	if err := c.write(envelope); err != nil {
		c.mu.Lock()
		delete(c.pending, id)
		c.mu.Unlock()
		return nil, err
	}

	select {
	case raw := <-ch:
		var resp struct {
			Result Result `json:"result"`
			Error  *Error `json:"error"`
		}
		if err := json.Unmarshal(raw, &resp); err != nil {
			return nil, fmt.Errorf("decode %s response: %w", method, err)
		}
		if resp.Error != nil {
			return nil, resp.Error
		}
		if resp.Result == nil {
			return nil, errors.New("empty peers result")
		}
		return resp.Result, nil
	case <-time.After(defaultTimeout):
		c.mu.Lock()
		delete(c.pending, id)
		c.mu.Unlock()
		return nil, &Error{
			Code:    ErrCodeTimeout,
			Message: fmt.Sprintf("%s timed out after %s", method, defaultTimeout),
		}
	}
}

// DispatchResponse resolves a pending request from a parsed JSON-RPC
// frame. Returns true if `frame` was a response we owned.
func (c *Client) DispatchResponse(frame json.RawMessage) bool {
	var head struct {
		ID     any  `json:"id"`
		Method *any `json:"method"`
	}
	if err := json.Unmarshal(frame, &head); err != nil || head.Method != nil {
		return false
	}
	id, ok := head.ID.(string)
	if !ok {
		return false
	}
	c.mu.Lock()
	ch := c.pending[id]
	delete(c.pending, id)
	c.mu.Unlock()
	if ch == nil {
		return false
	}
	ch <- frame
	return true
}

func newReqID() (string, error) {
	buf := make([]byte, 16)
	if _, err := rand.Read(buf); err != nil {
		return "", err
	}
	return hex.EncodeToString(buf), nil
}
