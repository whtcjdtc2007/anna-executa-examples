// Package agent implements the Executa v2 reverse JSON-RPC `agent/*`
// requests: the same agent sessions an App page uses through
// `anna.agent.session`, from a stdio plugin. Mirrors the Python
// (`executa_sdk.agent`) and Node (`agent.js`) clients — keep the three in
// sync.
//
//	c := agent.New(nil)
//	s, err := c.Create(agent.CreateOptions{Submode: "auto"})
//	res, err := s.Run(ctx, agent.RunOptions{
//	    Content: "…",
//	    OnFrame: func(f agent.Frame) { /* each frame, in order, once */ },
//	})
//
// Auth: the plugin never sees a session token — the host keeps it, keyed by
// `app_session_uuid`.
//
// Frames: the host pushes each frame of a run as an `agent/session.frame`
// notification while the run is in flight and still answers with the
// complete list, which stays authoritative. `OnFrame` receives every frame
// exactly once, in `seq` order — live as far as they form a contiguous
// prefix, the rest when the response arrives.
//
// A response carries at most 4096 frames. A longer run is delivered through
// live frames only — its RunResult has no Frames and FramesOmitted set — so
// it needs the stdin loop wired to DispatchNotification; unwired, only the
// final text is recovered (and a warning is logged).
//
// Session tools: pass `Tools` (definitions) and `ToolHandlers` (local
// functions) to Create. The model picks a tool, the host pushes a
// `tool_call` frame, the SDK runs your handler in this process and submits
// what it returns — the whole tool-calling loop happens inside one Run:
//
//	s, err := c.Create(agent.CreateOptions{
//	    Tools: []map[string]any{{
//	        "name": "read_document", "description": "Read the document.",
//	        "inputSchema": map[string]any{"type": "object", "properties": map[string]any{}},
//	    }},
//	    ToolHandlers: map[string]agent.ToolHandler{
//	        "read_document": func(ctx context.Context, args map[string]any, call agent.ToolCall) (any, error) {
//	            return document, nil
//	        },
//	    },
//	})
//
// Handlers fire when the `tool_call` frame arrives, so the stdin loop must
// route notifications as well as responses:
//
//	if c.DispatchResponse(raw) || c.DispatchNotification(raw) {
//	    continue
//	}
//
// Without that wiring every tool call ends by timeout. The loop must keep
// reading while Run is blocked: call Run from another goroutine.
//
// See matrix-nexus docs/design/anna-app-agent-session-custom-tools.md §12
// and docs/design/executa-agent-run-live-frames.md for the contract.
package agent

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"sort"
	"sync"
	"time"
)

// Constants — keep in sync with matrix/src/executa/protocol.py.
const (
	MethodSessionCreate     = "agent/session.create"
	MethodSessionRun        = "agent/session.run"
	MethodSessionCancel     = "agent/session.cancel"
	MethodSessionHistory    = "agent/session.history"
	MethodSessionDelete     = "agent/session.delete"
	MethodSessionList       = "agent/session.list"
	MethodSessionRefresh    = "agent/session.refresh"
	MethodSessionRunStatus  = "agent/session.run.status"
	MethodSessionFrames     = "agent/session.frames"
	MethodSessionCatalog    = "agent/session.catalog"
	MethodSessionToolResult = "agent/session.tool_result"
	MethodComplete          = "agent/complete"
	// Host → plugin notification (no `id`): one live frame of an in-flight run.
	MethodSessionFrame = "agent/session.frame"

	ErrCodeNotGranted      = -32041
	ErrCodeSessionNotFound = -32042
	ErrCodeInvalidRequest  = -32043
	ErrCodeSubmodeMismatch = -32044
	ErrCodeQuotaExceeded   = -32045
	ErrCodeProviderError   = -32046
	ErrCodeRateLimited     = -32047
	ErrCodeToolNotGranted  = -32048
	// A tool result for a call that is no longer waiting (already answered /
	// timed out / cancelled / unknown). Safe to ignore.
	ErrCodeToolCallNotPending = -32049
	// Shared with the sampling surface (same auth plumbing).
	ErrCodeTimeout       = -32005 // SDK-local: no reply within the timeout
	ErrCodeNotNegotiated = -32008

	defaultTimeout = 60 * time.Second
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

// Frame is one frame of a run, e.g. {"event": "delta", "text": "…", "seq": 3}.
type Frame = map[string]any

// ToolCall identifies the tool call a handler is answering.
type ToolCall struct {
	CallID string
	Name   string
	RunID  string
}

// ToolResult is what a tool returns to the model: text, plus optional images
// for a vision model (`{"type": "image/png", "data": "<base64>"}`).
type ToolResult struct {
	Content     string
	Attachments []map[string]any
}

// ToolHandler runs one call of a session tool. Several calls can be in
// flight at once (the model may issue them in parallel), each on its own
// goroutine. `ctx` is cancelled when the run that issued the call ends.
//
// The returned value becomes what the model sees:
//
//	string                          that text
//	ToolResult                      its Content (+ Attachments)
//	map with a "content" key        "content" (+ "attachments")
//	nil                             an empty result
//	anything else                   its JSON serialization
//	a non-nil error                 the error message, flagged as a failure
type ToolHandler func(ctx context.Context, args map[string]any, call ToolCall) (any, error)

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

// Client issues `agent/*` reverse RPCs. One per process is enough.
type Client struct {
	write          FrameWriter
	mu             sync.Mutex
	pending        map[string]chan json.RawMessage
	disabledReason string
	invokeID       string
	warn           func(string)
	// In-flight runs awaiting live frames, keyed by run_id.
	streams map[string]*runStream
	// In-flight runs whose session answers its own tool calls.
	toolRuns map[string]*toolRun
}

// New builds a client. A nil writer selects DefaultFrameWriter.
func New(w FrameWriter) *Client {
	if w == nil {
		w = DefaultFrameWriter()
	}
	return &Client{
		write:    w,
		pending:  map[string]chan json.RawMessage{},
		streams:  map[string]*runStream{},
		toolRuns: map[string]*toolRun{},
		// stderr: stdout is the protocol channel.
		warn: func(msg string) { fmt.Fprintln(os.Stderr, "[executa-sdk] "+msg) },
	}
}

// Disable marks the namespace as unavailable (e.g. the host did not
// negotiate v2); every call then fails with ErrCodeNotNegotiated.
func (c *Client) Disable(reason string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.disabledReason = reason
}

// SetInvokeID sets the parent-invoke correlation id stamped into
// `params.context.invoke_id` of every reverse RPC. Leave it empty for calls
// made outside an invoke (background work).
//
// A Run remembers the id in effect when it started and uses it for the tool
// results of that run, so changing it mid-run does not misattribute them.
func (c *Client) SetInvokeID(invokeID string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.invokeID = invokeID
}

// SetWarn replaces the sink for SDK warnings (default: one line on stderr).
func (c *Client) SetWarn(fn func(message string)) {
	if fn == nil {
		return
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	c.warn = fn
}

func (c *Client) warnf(format string, args ...any) {
	c.mu.Lock()
	warn := c.warn
	c.mu.Unlock()
	warn(fmt.Sprintf(format, args...))
}

func (c *Client) currentInvokeID() string {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.invokeID
}

// ─── Session ──────────────────────────────────────────────────────────

// Session is a handle for one agent session. Get one from Create or Attach.
type Session struct {
	UUID          string
	ExpiresIn     int
	Kind          string
	AgentSubmode  string
	FixedClientID string
	GrantedTools  []string
	// True when the session inherits the user's conversation toolkit —
	// GrantedTools then starts with the "*" sentinel. False with an empty
	// GrantedTools means a text-only session.
	InheritHostTools bool
	ThreadID         string
	SystemPrompt     string
	// Long-lived session: expires after 30 idle days, no absolute lifetime.
	Persistent bool

	client *Client
	// Local handlers for this session's tools; never sent to the host.
	handlers map[string]ToolHandler
}

func newSession(c *Client, info Result, fallbackUUID string, handlers map[string]ToolHandler) *Session {
	s := &Session{client: c, handlers: handlers, UUID: fallbackUUID, ExpiresIn: 600, Kind: "agent"}
	if v, ok := info["app_session_uuid"].(string); ok && v != "" {
		s.UUID = v
	}
	if v, ok := info["expires_in"].(float64); ok && v > 0 {
		s.ExpiresIn = int(v)
	}
	if v, ok := info["kind"].(string); ok && v != "" {
		s.Kind = v
	}
	s.AgentSubmode, _ = info["agent_submode"].(string)
	s.FixedClientID, _ = info["fixed_client_id"].(string)
	s.ThreadID, _ = info["thread_id"].(string)
	s.SystemPrompt, _ = info["system_prompt"].(string)
	s.Persistent, _ = info["persistent"].(bool)
	s.GrantedTools = stringList(info["granted_tools"])
	if v, ok := info["inherit_host_tools"].(bool); ok {
		s.InheritHostTools = v
	} else {
		s.InheritHostTools = contains(s.GrantedTools, "*")
	}
	return s
}

// CreateOptions configures Create.
type CreateOptions struct {
	Kind          string // "agent" (default) or "complete"
	Submode       string // "auto" (default) or "fixed"; "fixed" needs FixedClientID
	FixedClientID string
	Label         string
	QuotaCaps     map[string]any
	SystemPrompt  string // session-level system prompt
	TTLSeconds    int    // default 600
	// Tools that exist only in this session: [{name, description,
	// inputSchema}]. They are executed by this plugin — the host only
	// forwards calls and results. Fixed for the session's lifetime;
	// RunOptions.AllowedTools can narrow them per turn.
	Tools []map[string]any
	// Local functions by tool name; they stay in this process. Without it,
	// handle `tool_call` frames in OnFrame and call SubmitToolResult.
	ToolHandlers map[string]ToolHandler
	// A long-lived session: it expires after 30 idle days and has no
	// absolute lifetime, where a regular session lasts 30 idle minutes and
	// at most 24 hours.
	Persistent bool
}

// Create creates a session.
//
// A host that predates session tools drops Tools silently and the model
// would then make results up. That is detected here (a requested name
// missing from the granted tools): the session is deleted and an *Error
// with ErrCodeNotNegotiated returned. The same goes for Persistent: a host
// that cannot honour it is never silently downgraded to a short-lived
// session.
func (c *Client) Create(opts CreateOptions) (*Session, error) {
	kind := orDefault(opts.Kind, "agent")
	ttl := opts.TTLSeconds
	if ttl <= 0 {
		ttl = 600
	}
	params := map[string]any{"kind": kind, "ttl_seconds": ttl}
	if kind == "agent" {
		params["agent_submode"] = orDefault(opts.Submode, "auto")
	}
	setIf(params, "fixed_client_id", opts.FixedClientID)
	setIf(params, "label", opts.Label)
	setIf(params, "system_prompt", opts.SystemPrompt)
	if opts.QuotaCaps != nil {
		params["quota_caps"] = opts.QuotaCaps
	}
	if len(opts.Tools) > 0 {
		params["tools"] = opts.Tools
	}
	if opts.Persistent {
		params["persistent"] = true
	}
	result, err := c.call(MethodSessionCreate, params, 30*time.Second)
	if err != nil {
		return nil, err
	}
	if _, ok := result["kind"]; !ok {
		result["kind"] = kind
	}
	s := newSession(c, result, "", opts.ToolHandlers)

	var missing []string
	for _, tool := range opts.Tools {
		if name, ok := tool["name"].(string); ok && !contains(s.GrantedTools, name) {
			missing = append(missing, name)
		}
	}
	unsupported := ""
	if len(missing) > 0 {
		unsupported = fmt.Sprintf("session tools (not granted: %v)", missing)
	} else if opts.Persistent && !s.Persistent {
		unsupported = "persistent sessions"
	}
	if unsupported != "" {
		// Best effort; the session expires anyway.
		_, _ = c.call(MethodSessionDelete, map[string]any{"app_session_uuid": s.UUID}, 10*time.Second)
		return nil, &Error{
			Code:    ErrCodeNotNegotiated,
			Message: "this host does not support " + unsupported,
		}
	}
	return s, nil
}

// AttachOptions configures Attach.
type AttachOptions struct {
	TTLSeconds int // default 600
	// The tool definitions live with the session, but handlers belong to
	// whoever starts a run — `tool_call` frames only go to that run's frame
	// stream. A plugin continuing a session created elsewhere brings its own.
	ToolHandlers map[string]ToolHandler
}

// Attach returns a usable handle for a session that already exists — one
// this plugin created earlier (found via List), or one created by the App's
// page or another Executa of the same App. It refreshes the session (sliding
// its idle window) to learn what the host knows about it, and binds
// ToolHandlers.
//
// Attaching is not a precondition: the host obtains and renews a session's
// ticket on its own, so Run / Cancel / History / Delete work on any session
// this plugin may access, for as long as a run takes. (Hosts older than
// matrix 1.1.0-beta.62 need the attach, and lose the ticket after ten
// minutes.)
func (c *Client) Attach(appSessionUUID string, opts AttachOptions) (*Session, error) {
	result, err := c.Refresh(appSessionUUID, opts.TTLSeconds)
	if err != nil {
		return nil, err
	}
	return newSession(c, result, appSessionUUID, opts.ToolHandlers), nil
}

// Catalog reports which platform tools a session created right now would
// resolve.
func (c *Client) Catalog() (Result, error) {
	return c.call(MethodSessionCatalog, map[string]any{}, 15*time.Second)
}

// ListOptions configures List.
type ListOptions struct {
	IncludeExpired bool
	Limit          int // default 50
}

// List returns the active sessions this plugin can reach for the current user.
func (c *Client) List(opts ListOptions) ([]Result, error) {
	limit := opts.Limit
	if limit <= 0 {
		limit = 50
	}
	result, err := c.call(
		MethodSessionList,
		map[string]any{"include_expired": opts.IncludeExpired, "limit": limit},
		15*time.Second,
	)
	if err != nil {
		return nil, err
	}
	raw, _ := result["sessions"].([]any)
	out := make([]Result, 0, len(raw))
	for _, item := range raw {
		if m, ok := item.(map[string]any); ok {
			out = append(out, m)
		}
	}
	return out, nil
}

// Refresh re-mints a session's token and slides its idle window. A
// ttlSeconds of 0 selects the default (600).
func (c *Client) Refresh(appSessionUUID string, ttlSeconds int) (Result, error) {
	if ttlSeconds <= 0 {
		ttlSeconds = 600
	}
	return c.call(
		MethodSessionRefresh,
		map[string]any{"app_session_uuid": appSessionUUID, "ttl_seconds": ttlSeconds},
		15*time.Second,
	)
}

// RunStatus returns the point-in-time status of one run. Check it before
// re-running after a broken Run: "completed" means the run executed and was
// billed.
func (c *Client) RunStatus(appSessionUUID, runID string) (Result, error) {
	return c.call(
		MethodSessionRunStatus,
		map[string]any{"app_session_uuid": appSessionUUID, "run_id": runID},
		15*time.Second,
	)
}

// FramesOptions pages Frames.
type FramesOptions struct {
	AfterSeq int
	Limit    int // default 500
}

// Frames replays a run's archived frames by seq. streamID must come from
// RunStatus — the id echoed by Run is host-local.
func (c *Client) Frames(streamID string, opts FramesOptions) (Result, error) {
	limit := opts.Limit
	if limit <= 0 {
		limit = 500
	}
	return c.call(
		MethodSessionFrames,
		map[string]any{"stream_id": streamID, "after_seq": opts.AfterSeq, "limit": limit},
		30*time.Second,
	)
}

// CompleteOptions configures Complete.
type CompleteOptions struct {
	Messages         []map[string]any
	MaxTokens        int
	SystemPrompt     string
	Temperature      *float64
	StopSequences    []string
	ModelPreferences map[string]any
	Metadata         map[string]any
}

// Complete is a stateless completion (the reverse-RPC twin of
// `anna.llm.complete`).
func (c *Client) Complete(opts CompleteOptions) (Result, error) {
	params := map[string]any{"messages": opts.Messages}
	if opts.MaxTokens > 0 {
		params["maxTokens"] = opts.MaxTokens
	}
	setIf(params, "systemPrompt", opts.SystemPrompt)
	if opts.Temperature != nil {
		params["temperature"] = *opts.Temperature
	}
	if len(opts.StopSequences) > 0 {
		params["stopSequences"] = opts.StopSequences
	}
	if opts.ModelPreferences != nil {
		params["modelPreferences"] = opts.ModelPreferences
	}
	if opts.Metadata != nil {
		params["metadata"] = opts.Metadata
	}
	return c.call(MethodComplete, params, 120*time.Second)
}

// ─── Run ──────────────────────────────────────────────────────────────

// RunOptions configures Run.
type RunOptions struct {
	Content     string
	Attachments []map[string]any
	// Raises the run's step limit above the user's own setting (clamped by
	// the platform). Zero: not sent, the user's setting applies.
	RecursionLimit int
	RunID          string // generated when empty
	// This turn only.
	SystemPrompt     string
	ModelPreferences map[string]any
	// Narrow this turn's tools by name.
	AllowedTools []string
	// Thinking / reasoning mode, this turn only: false turns it off, true
	// turns it on at the model's default level, and a map such as
	// {"enabled": true, "effort": "low"} or {"budgetTokens": 2048} selects a
	// depth — the same shape as sampling/createMessage. Nil: not sent, the
	// model's own default applies. The run_meta frame's "thinking" field
	// reports what took effect.
	Thinking any
	// Receives every frame exactly once, in seq order, on the goroutine
	// that called Run.
	OnFrame func(Frame)
	// How long to wait for the run's response; tool handlers count against
	// it. Zero: until the host answers or ctx is done — a run has no fixed
	// length, and the host fails it when the connection to the platform
	// goes silent.
	Timeout time.Duration
}

// RunResult is the host's answer for one run. Frames is the complete,
// authoritative list unless FramesOmitted is set.
type RunResult struct {
	RunID    string  `json:"run_id"`
	StreamID string  `json:"stream_id"`
	Frames   []Frame `json:"frames"`
	Final    Frame   `json:"final"`
	// Every frame of the run, whether or not the response carries it.
	FrameCount int `json:"frame_count"`
	// The run had more frames than a response carries: Frames is empty and
	// the live frames were the delivery.
	FramesOmitted bool `json:"frames_omitted"`
}

type liveFrame struct {
	seq   int
	frame Frame
}

// runStream collects the live frames of one run for its Run call.
type runStream struct {
	mu    sync.Mutex
	items []liveFrame
	wake  chan struct{}
}

func (s *runStream) push(item liveFrame) {
	s.mu.Lock()
	s.items = append(s.items, item)
	s.mu.Unlock()
	select {
	case s.wake <- struct{}{}:
	default:
	}
}

func (s *runStream) drain() []liveFrame {
	s.mu.Lock()
	defer s.mu.Unlock()
	items := s.items
	s.items = nil
	return items
}

// toolRun is one in-flight run of a session that answers its own tool calls.
type toolRun struct {
	session *Session
	// Cancelled when the run ends; handed to handlers.
	ctx context.Context
	// The invoke in effect when the run started.
	invokeID string
	// call_ids already handed to a handler (a frame delivered twice fires
	// once). Guarded by Client.mu.
	seen map[string]bool
}

// Run runs one agent turn and blocks until the host answers.
//
// A failed run returns the host's *Error after OnFrame received the frames
// that had already arrived. Cancelling ctx stops waiting and cancels the
// upstream run on a best-effort basis so it stops consuming quota.
//
// Session tools: when the session has ToolHandlers, each `tool_call` frame
// runs its handler the moment it arrives and the result is submitted for
// you. The frame still reaches OnFrame, for display.
//
// A run of more than 4096 frames does not fit in a response: the live
// frames — ending with the `final` frame — are then everything OnFrame
// receives. With an unwired stdin loop it receives the `final` frame only.
func (s *Session) Run(ctx context.Context, opts RunOptions) (*RunResult, error) {
	c := s.client
	runID := opts.RunID
	if runID == "" {
		suffix, err := randomHex(8)
		if err != nil {
			return nil, err
		}
		// `run_id` is the only key tying live frames to this run before the
		// response arrives, so it is always sent.
		runID = "run_" + suffix
	}
	params := map[string]any{
		"app_session_uuid": s.UUID,
		"content":          opts.Content,
		"run_id":           runID,
		"stream":           true,
	}
	if opts.RecursionLimit > 0 {
		params["recursion_limit"] = opts.RecursionLimit
	}
	if len(opts.Attachments) > 0 {
		params["attachments"] = opts.Attachments
	}
	setIf(params, "systemPrompt", opts.SystemPrompt)
	if opts.ModelPreferences != nil {
		params["modelPreferences"] = opts.ModelPreferences
	}
	if len(opts.AllowedTools) > 0 {
		params["allowed_tools"] = opts.AllowedTools
	}
	if opts.Thinking != nil {
		params["thinking"] = opts.Thinking
	}
	runCtx, endRun := context.WithCancel(ctx)
	defer endRun()
	stream := &runStream{wake: make(chan struct{}, 1)}
	var tools *toolRun
	c.mu.Lock()
	invokeID := c.invokeID
	c.streams[runID] = stream
	if s.handlers != nil {
		// Registered before the request goes out: the first `tool_call`
		// frame can arrive right behind it.
		tools = &toolRun{session: s, ctx: runCtx, invokeID: invokeID, seen: map[string]bool{}}
		c.toolRuns[runID] = tools
	}
	c.mu.Unlock()
	defer func() {
		c.mu.Lock()
		delete(c.streams, runID)
		delete(c.toolRuns, runID)
		c.mu.Unlock()
	}()

	id, response, err := c.send(invokeID, MethodSessionRun, params)
	if err != nil {
		return nil, err
	}

	nextSeq, live := 0, 0
	sawFinal := false // a `final` frame was delivered
	early := map[int]Frame{}
	emit := func(frame Frame) {
		sawFinal = sawFinal || frame["event"] == "final"
		if opts.OnFrame != nil {
			opts.OnFrame(frame)
		}
	}
	deliver := func() {
		for _, item := range stream.drain() {
			live++
			if item.seq >= nextSeq {
				early[item.seq] = item.frame
			}
			// Reorder by seq: a plugin may read stdin from several goroutines.
			for {
				frame, ok := early[nextSeq]
				if !ok {
					break
				}
				delete(early, nextSeq)
				nextSeq++
				emit(frame)
			}
		}
	}

	var deadline <-chan time.Time // nil (never fires) without a Timeout
	if opts.Timeout > 0 {
		timer := time.NewTimer(opts.Timeout)
		defer timer.Stop()
		deadline = timer.C
	}
	for {
		select {
		case <-stream.wake:
			deliver()
		case raw := <-response:
			deliver() // frames that arrived ahead of the response
			var result RunResult
			if err := decodeResponse(MethodSessionRun, raw, &result); err != nil {
				return nil, err
			}
			var rest []Frame
			if nextSeq < len(result.Frames) {
				rest = result.Frames[nextSeq:]
			}
			if tools != nil {
				c.warnUndeliveredToolCalls(rest, live, tools)
			}
			for _, frame := range rest {
				emit(frame)
			}
			if result.FramesOmitted {
				// Too long for a response: the live frames were the delivery.
				if live == 0 {
					c.warnf("agent run %s produced more frames than a response carries and no live frame "+
						"reached this SDK, so only its final text was recovered. Pass every stdin message "+
						"that has a `method` to Client.DispatchNotification().", runID)
				}
				if !sawFinal && result.Final["event"] == "final" {
					emit(result.Final)
				}
			}
			return &result, nil
		case <-ctx.Done():
			// The caller gave up: stop waiting, and stop the upstream run so
			// it does not keep burning quota.
			c.forget(id)
			go func() {
				_, _ = c.callAs(invokeID, MethodSessionCancel,
					map[string]any{"app_session_uuid": s.UUID, "run_id": runID}, 10*time.Second)
			}()
			return nil, ctx.Err()
		case <-deadline:
			c.forget(id)
			return nil, &Error{
				Code:    ErrCodeTimeout,
				Message: fmt.Sprintf("%s timed out after %s", MethodSessionRun, opts.Timeout),
			}
		}
	}
}

// `tool_call` frames that only arrived with the run's response were never
// answered by this SDK — by then the run is over. Say why.
func (c *Client) warnUndeliveredToolCalls(late []Frame, live int, tools *toolRun) {
	set := map[string]bool{}
	c.mu.Lock()
	for _, frame := range late {
		callID, _ := frame["call_id"].(string)
		if frame["event"] == "tool_call" && !tools.seen[callID] {
			name, _ := frame["name"].(string)
			set[name] = true
		}
	}
	c.mu.Unlock()
	if len(set) == 0 {
		return
	}
	names := make([]string, 0, len(set))
	for name := range set {
		names = append(names, name)
	}
	sort.Strings(names)
	if live == 0 {
		c.warnf("session tools %v were called but no live frame reached this SDK, so their handlers "+
			"never ran. Pass every stdin message that has a `method` to Client.DispatchNotification().", names)
	} else {
		c.warnf("session tools %v were called after the host stopped pushing live frames "+
			"(the plugin fell behind reading stdin); their handlers did not run.", names)
	}
}

// answer runs the handler for one `tool_call` frame and submits its result.
// Every outcome becomes a tool result, so the call ends now instead of at
// the host's tool timeout.
func (t *toolRun) answer(frame Frame, callID, runID string) {
	s := t.session
	name, _ := frame["name"].(string)
	var result ToolResult
	isError := false
	if handler := s.handlers[name]; handler == nil {
		result, isError = ToolResult{Content: `no handler registered for tool "` + name + `"`}, true
	} else {
		args, _ := frame["arguments"].(map[string]any)
		if args == nil {
			args = map[string]any{}
		}
		value, err := runHandler(t.ctx, handler, args, ToolCall{CallID: callID, Name: name, RunID: runID})
		if err != nil {
			result, isError = ToolResult{Content: err.Error()}, true
		} else {
			result = normalizeToolResult(value)
		}
	}
	if _, err := s.submitToolResult(t.invokeID, callID, result, isError); err != nil {
		// A late result (the call timed out or the run was cancelled
		// meanwhile) is expected; anything else is worth a line.
		var rpcErr *Error
		if errors.As(err, &rpcErr) && rpcErr.Code == ErrCodeToolCallNotPending {
			return
		}
		s.client.warnf("tool result for %s (%s) was rejected: %v", name, callID, err)
	}
}

// runHandler turns a panicking handler into a failed tool call instead of
// a dead plugin.
func runHandler(ctx context.Context, h ToolHandler, args map[string]any, call ToolCall) (value any, err error) {
	defer func() {
		if r := recover(); r != nil {
			err = fmt.Errorf("tool handler panicked: %v", r)
		}
	}()
	return h(ctx, args, call)
}

func toText(value any) string {
	switch v := value.(type) {
	case nil:
		return ""
	case string:
		return v
	}
	buf, err := json.Marshal(value)
	if err != nil {
		return fmt.Sprint(value)
	}
	return string(buf)
}

func normalizeToolResult(value any) ToolResult {
	switch v := value.(type) {
	case ToolResult:
		return v
	case *ToolResult:
		if v == nil {
			return ToolResult{}
		}
		return *v
	case map[string]any:
		content, ok := v["content"]
		if !ok {
			break
		}
		out := ToolResult{Content: toText(content)}
		switch list := v["attachments"].(type) {
		case []map[string]any:
			out.Attachments = list
		case []any:
			for _, item := range list {
				if m, ok := item.(map[string]any); ok {
					out.Attachments = append(out.Attachments, m)
				}
			}
		}
		return out
	}
	return ToolResult{Content: toText(value)}
}

// SubmitToolResult answers a `tool_call` frame yourself. Only needed for a
// session created with Tools but without ToolHandlers.
//
// Returns {accepted, truncated}. A call that is no longer waiting fails
// with ErrCodeToolCallNotPending — safe to ignore.
func (s *Session) SubmitToolResult(callID string, result ToolResult, isError bool) (Result, error) {
	return s.submitToolResult(s.client.currentInvokeID(), callID, result, isError)
}

func (s *Session) submitToolResult(invokeID, callID string, result ToolResult, isError bool) (Result, error) {
	params := map[string]any{
		"app_session_uuid": s.UUID,
		"call_id":          callID,
		"content":          result.Content,
	}
	if len(result.Attachments) > 0 {
		params["attachments"] = result.Attachments
	}
	if isError {
		params["is_error"] = true
	}
	return s.client.callAs(invokeID, MethodSessionToolResult, params, 30*time.Second)
}

// Cancel cancels an in-flight run.
func (s *Session) Cancel(runID string) (Result, error) {
	return s.client.call(
		MethodSessionCancel,
		map[string]any{"app_session_uuid": s.UUID, "run_id": runID},
		defaultTimeout,
	)
}

// RunStatus is Client.RunStatus for this session.
func (s *Session) RunStatus(runID string) (Result, error) {
	return s.client.RunStatus(s.UUID, runID)
}

// History returns the persisted transcript.
func (s *Session) History() (Result, error) {
	return s.client.call(MethodSessionHistory, map[string]any{"app_session_uuid": s.UUID}, defaultTimeout)
}

// Delete revokes the session.
func (s *Session) Delete() (Result, error) {
	return s.client.call(MethodSessionDelete, map[string]any{"app_session_uuid": s.UUID}, defaultTimeout)
}

// Refresh re-mints this session's token and slides its idle window.
func (s *Session) Refresh(ttlSeconds int) (Result, error) {
	result, err := s.client.Refresh(s.UUID, ttlSeconds)
	if err != nil {
		return nil, err
	}
	if v, ok := result["expires_in"].(float64); ok && v > 0 {
		s.ExpiresIn = int(v)
	}
	return result, nil
}

// ─── Dispatch ─────────────────────────────────────────────────────────

// DispatchResponse resolves a pending request from a parsed JSON-RPC frame.
// Returns true if `frame` was a response we owned.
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

// DispatchNotification routes a host → plugin notification (a live
// `agent/session.frame`). Call it from the stdin loop for every message
// that carries a `method`. Returns true when the message was an agent frame
// — even if no run is waiting for it any more.
//
// It never blocks: a tool handler runs on its own goroutine. (It could not
// run here — submitting its result waits for a response that only this
// same stdin loop can deliver.)
func (c *Client) DispatchNotification(frame json.RawMessage) bool {
	var head struct {
		Method string          `json:"method"`
		Params json.RawMessage `json:"params"`
	}
	if err := json.Unmarshal(frame, &head); err != nil || head.Method != MethodSessionFrame {
		return false
	}
	var p struct {
		RunID string `json:"run_id"`
		Seq   *int   `json:"seq"`
		Frame Frame  `json:"frame"`
	}
	if err := json.Unmarshal(head.Params, &p); err != nil {
		return true
	}
	var tools *toolRun
	callID, _ := p.Frame["call_id"].(string)
	c.mu.Lock()
	stream := c.streams[p.RunID]
	if p.Frame["event"] == "tool_call" && callID != "" {
		if candidate := c.toolRuns[p.RunID]; candidate != nil && !candidate.seen[callID] {
			candidate.seen[callID] = true
			tools = candidate
		}
	}
	c.mu.Unlock()
	if tools != nil {
		// Before the frame is queued, and regardless of seq order: the call
		// must be answered even if an earlier frame is still missing.
		go tools.answer(p.Frame, callID, p.RunID)
	}
	if stream != nil && p.Seq != nil {
		stream.push(liveFrame{seq: *p.Seq, frame: p.Frame})
	}
	return true
}

// ─── Wire ─────────────────────────────────────────────────────────────

func (c *Client) call(method string, params map[string]any, timeout time.Duration) (Result, error) {
	return c.callAs(c.currentInvokeID(), method, params, timeout)
}

func (c *Client) callAs(invokeID, method string, params map[string]any, timeout time.Duration) (Result, error) {
	id, ch, err := c.send(invokeID, method, params)
	if err != nil {
		return nil, err
	}
	select {
	case raw := <-ch:
		result := Result{}
		if err := decodeResponse(method, raw, &result); err != nil {
			return nil, err
		}
		return result, nil
	case <-time.After(timeout):
		c.forget(id)
		return nil, &Error{Code: ErrCodeTimeout, Message: fmt.Sprintf("%s timed out after %s", method, timeout)}
	}
}

// send writes one request and returns the channel its response arrives on.
func (c *Client) send(invokeID, method string, params map[string]any) (string, chan json.RawMessage, error) {
	c.mu.Lock()
	reason := c.disabledReason
	c.mu.Unlock()
	if reason != "" {
		return "", nil, &Error{Code: ErrCodeNotNegotiated, Message: reason}
	}
	if invokeID != "" {
		params["context"] = map[string]any{"invoke_id": invokeID}
	}
	id, err := randomHex(16)
	if err != nil {
		return "", nil, err
	}
	ch := make(chan json.RawMessage, 1)
	c.mu.Lock()
	c.pending[id] = ch
	c.mu.Unlock()
	envelope := map[string]any{"jsonrpc": "2.0", "id": id, "method": method, "params": params}
	if err := c.write(envelope); err != nil {
		c.forget(id)
		return "", nil, err
	}
	return id, ch, nil
}

// forget stops waiting for a response (its eventual arrival is ignored).
func (c *Client) forget(id string) {
	c.mu.Lock()
	delete(c.pending, id)
	c.mu.Unlock()
}

func decodeResponse(method string, raw json.RawMessage, into any) error {
	var resp struct {
		Result json.RawMessage `json:"result"`
		Error  *Error          `json:"error"`
	}
	if err := json.Unmarshal(raw, &resp); err != nil {
		return fmt.Errorf("decode %s response: %w", method, err)
	}
	if resp.Error != nil {
		return resp.Error
	}
	if len(resp.Result) == 0 || string(resp.Result) == "null" {
		return nil
	}
	if err := json.Unmarshal(resp.Result, into); err != nil {
		return fmt.Errorf("decode %s result: %w", method, err)
	}
	return nil
}

func randomHex(n int) (string, error) {
	buf := make([]byte, n)
	if _, err := rand.Read(buf); err != nil {
		return "", err
	}
	return hex.EncodeToString(buf), nil
}

func setIf(params map[string]any, key, value string) {
	if value != "" {
		params[key] = value
	}
}

func orDefault(value, fallback string) string {
	if value == "" {
		return fallback
	}
	return value
}

func contains(list []string, want string) bool {
	for _, item := range list {
		if item == want {
			return true
		}
	}
	return false
}

func stringList(value any) []string {
	raw, _ := value.([]any)
	out := make([]string, 0, len(raw))
	for _, item := range raw {
		if s, ok := item.(string); ok {
			out = append(out, s)
		}
	}
	return out
}
