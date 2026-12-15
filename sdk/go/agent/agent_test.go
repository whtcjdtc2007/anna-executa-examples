package agent

// Same cases as the Python SDK's tests/test_agent_stream.py and the Node
// SDK's test/agent.test.js; names and codes must match the host (matrix
// src/executa/protocol.py, src/executa/agent.py).

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"
)

// host is a fake host on the other end of the plugin's stdio.
type host struct {
	t        *testing.T
	mu       sync.Mutex
	sent     []map[string]any
	warnings []string
	client   *Client
	session  *Session
}

func newHost(t *testing.T, handlers map[string]ToolHandler) *host {
	h := &host{t: t}
	h.client = New(func(msg map[string]any) error {
		// Round-trip through JSON so the test sees what is on the wire.
		buf, err := json.Marshal(msg)
		if err != nil {
			return err
		}
		var wire map[string]any
		_ = json.Unmarshal(buf, &wire)
		h.mu.Lock()
		h.sent = append(h.sent, wire)
		h.mu.Unlock()
		return nil
	})
	h.client.SetWarn(func(msg string) {
		h.mu.Lock()
		h.warnings = append(h.warnings, msg)
		h.mu.Unlock()
	})
	h.session = newSession(h.client, Result{"app_session_uuid": "aps_x"}, "", handlers)
	return h
}

func (h *host) of(method string) []map[string]any {
	h.mu.Lock()
	defer h.mu.Unlock()
	var out []map[string]any
	for _, env := range h.sent {
		if env["method"] == method {
			out = append(out, env)
		}
	}
	return out
}

func (h *host) warned() []string {
	h.mu.Lock()
	defer h.mu.Unlock()
	return append([]string(nil), h.warnings...)
}

// request waits for the plugin's n-th (1-based) request of `method`.
func (h *host) request(method string, n int) map[string]any {
	h.t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if envs := h.of(method); len(envs) >= n {
			return envs[n-1]
		}
		time.Sleep(time.Millisecond)
	}
	h.t.Fatalf("%s #%d was never sent", method, n)
	return nil
}

func (h *host) respond(env map[string]any, result any) {
	h.t.Helper()
	buf, _ := json.Marshal(map[string]any{"jsonrpc": "2.0", "id": env["id"], "result": result})
	if !h.client.DispatchResponse(buf) {
		h.t.Fatalf("response to %v was not claimed", env["method"])
	}
}

func (h *host) fail(env map[string]any, code int, message string) {
	h.t.Helper()
	buf, _ := json.Marshal(map[string]any{
		"jsonrpc": "2.0", "id": env["id"], "error": map[string]any{"code": code, "message": message},
	})
	if !h.client.DispatchResponse(buf) {
		h.t.Fatalf("error for %v was not claimed", env["method"])
	}
}

func (h *host) push(run map[string]any, seq int, frame Frame) {
	h.t.Helper()
	out := Frame{"seq": seq}
	for k, v := range frame {
		out[k] = v
	}
	buf, _ := json.Marshal(map[string]any{
		"jsonrpc": "2.0",
		"method":  MethodSessionFrame,
		"params":  map[string]any{"run_id": params(run)["run_id"], "seq": seq, "frame": out},
	})
	if !h.client.DispatchNotification(buf) {
		h.t.Fatal("frame notification was not claimed")
	}
}

// answer accepts the n-th tool result and returns its params.
func (h *host) answer(n int) map[string]any {
	h.t.Helper()
	env := h.request(MethodSessionToolResult, n)
	h.respond(env, map[string]any{"accepted": true, "truncated": false})
	return params(env)
}

type running struct {
	run  map[string]any
	done chan struct{}
	res  *RunResult
	err  error
	mu   sync.Mutex
	seen []Frame
}

func (r *running) frames() []Frame {
	r.mu.Lock()
	defer r.mu.Unlock()
	return append([]Frame(nil), r.seen...)
}

func (r *running) events() []string {
	var out []string
	for _, f := range r.frames() {
		out = append(out, fmt.Sprint(f["event"]))
	}
	return out
}

func (r *running) wait(t *testing.T) {
	t.Helper()
	select {
	case <-r.done:
	case <-time.After(2 * time.Second):
		t.Fatal("Run did not return")
	}
}

// start runs one turn in the background and returns once its request is out.
func (h *host) start(ctx context.Context, opts RunOptions) *running {
	h.t.Helper()
	r := &running{done: make(chan struct{})}
	opts.Content = "hi"
	userOnFrame := opts.OnFrame
	opts.OnFrame = func(f Frame) {
		r.mu.Lock()
		r.seen = append(r.seen, f)
		r.mu.Unlock()
		if userOnFrame != nil {
			userOnFrame(f)
		}
	}
	before := len(h.of(MethodSessionRun))
	go func() {
		defer close(r.done)
		r.res, r.err = h.session.Run(ctx, opts)
	}()
	r.run = h.request(MethodSessionRun, before+1)
	return r
}

func (h *host) finish(r *running, frames []Frame) {
	h.respond(r.run, map[string]any{"run_id": params(r.run)["run_id"], "frames": frames})
}

func params(env map[string]any) map[string]any {
	p, _ := env["params"].(map[string]any)
	return p
}

func eventually(t *testing.T, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(2 * time.Second)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(time.Millisecond)
	}
	t.Fatalf("timed out waiting for %s", what)
}

func deltas() []Frame {
	var out []Frame
	for i, text := range []string{"a", "b", "c", "d"} {
		out = append(out, Frame{"event": "delta", "text": text, "seq": float64(i)})
	}
	return out
}

func toolCall(callID, name string, args map[string]any) Frame {
	if args == nil {
		args = map[string]any{}
	}
	return Frame{"event": "tool_call", "call_id": callID, "name": name, "arguments": args, "timeout_ms": 120000}
}

func textHandler(text string) ToolHandler {
	return func(context.Context, map[string]any, ToolCall) (any, error) { return text, nil }
}

var tools = []map[string]any{{
	"name": "read_document", "description": "Read the document.", "inputSchema": map[string]any{"type": "object"},
}}

// ─── method table ─────────────────────────────────────────────────────

func TestEveryMethodSendsItsWireNameAndParams(t *testing.T) {
	aps := func(extra map[string]any) map[string]any {
		out := map[string]any{"app_session_uuid": "aps_x"}
		for k, v := range extra {
			out[k] = v
		}
		return out
	}
	temp := 0.2
	image := []map[string]any{{"type": "image/png", "data": "aGk="}}
	cases := []struct {
		method string
		params map[string]any
		call   func(c *Client, s *Session) error
	}{
		{MethodSessionCatalog, map[string]any{}, func(c *Client, s *Session) error { _, err := c.Catalog(); return err }},
		{MethodSessionList, map[string]any{"include_expired": false, "limit": float64(50)},
			func(c *Client, s *Session) error { _, err := c.List(ListOptions{}); return err }},
		{MethodSessionRefresh, aps(map[string]any{"ttl_seconds": float64(120)}),
			func(c *Client, s *Session) error { _, err := c.Refresh("aps_x", 120); return err }},
		{MethodSessionRunStatus, aps(map[string]any{"run_id": "r1"}),
			func(c *Client, s *Session) error { _, err := c.RunStatus("aps_x", "r1"); return err }},
		// after_seq = 0 is a value and is sent.
		{MethodSessionFrames, map[string]any{"stream_id": "s1", "after_seq": float64(0), "limit": float64(500)},
			func(c *Client, s *Session) error { _, err := c.Frames("s1", FramesOptions{}); return err }},
		{MethodComplete, map[string]any{
			"messages": []any{map[string]any{"role": "user", "content": "hi"}}, "maxTokens": float64(64), "temperature": 0.2,
		}, func(c *Client, s *Session) error {
			_, err := c.Complete(CompleteOptions{
				Messages: []map[string]any{{"role": "user", "content": "hi"}}, MaxTokens: 64, Temperature: &temp,
			})
			return err
		}},
		{MethodSessionCancel, aps(map[string]any{"run_id": "r1"}),
			func(c *Client, s *Session) error { _, err := s.Cancel("r1"); return err }},
		{MethodSessionRunStatus, aps(map[string]any{"run_id": "r2"}),
			func(c *Client, s *Session) error { _, err := s.RunStatus("r2"); return err }},
		{MethodSessionHistory, aps(nil), func(c *Client, s *Session) error { _, err := s.History(); return err }},
		{MethodSessionRefresh, aps(map[string]any{"ttl_seconds": float64(600)}),
			func(c *Client, s *Session) error { _, err := s.Refresh(0); return err }},
		{MethodSessionDelete, aps(nil), func(c *Client, s *Session) error { _, err := s.Delete(); return err }},
		{MethodSessionToolResult, aps(map[string]any{
			"call_id": "c1", "content": "manual", "attachments": []any{map[string]any{"type": "image/png", "data": "aGk="}}, "is_error": true,
		}), func(c *Client, s *Session) error {
			_, err := s.SubmitToolResult("c1", ToolResult{Content: "manual", Attachments: image}, true)
			return err
		}},
	}
	for _, tc := range cases {
		h := newHost(t, nil)
		errc := make(chan error, 1)
		go func() { errc <- tc.call(h.client, h.session) }()
		env := h.request(tc.method, 1)
		if !reflect.DeepEqual(params(env), tc.params) {
			t.Errorf("%s: sent params=%v, want %v", tc.method, params(env), tc.params)
		}
		h.respond(env, map[string]any{"sessions": []any{}, "expires_in": 42})
		if err := <-errc; err != nil {
			t.Errorf("%s: %v", tc.method, err)
		}
	}
}

func TestHostErrorsKeepTheirCodeAndDisableFailsFast(t *testing.T) {
	h := newHost(t, nil)
	errc := make(chan error, 1)
	go func() { _, err := h.client.Catalog(); errc <- err }()
	h.fail(h.request(MethodSessionCatalog, 1), ErrCodeSessionNotFound, "unknown session")
	var rpcErr *Error
	if err := <-errc; !errors.As(err, &rpcErr) || rpcErr.Code != -32042 {
		t.Fatalf("err=%v", err)
	}

	h.client.Disable("host did not negotiate v2")
	if _, err := h.client.Catalog(); !errors.As(err, &rpcErr) || rpcErr.Code != ErrCodeNotNegotiated {
		t.Fatalf("disabled: err=%v", err)
	}
	if len(h.sent) != 1 {
		t.Fatalf("a disabled client must not write, sent=%d", len(h.sent))
	}
}

func TestAttachRefreshesFirst(t *testing.T) {
	h := newHost(t, nil)
	type out struct {
		s   *Session
		err error
	}
	outc := make(chan out, 1)
	go func() {
		s, err := h.client.Attach("aps_shared", AttachOptions{ToolHandlers: map[string]ToolHandler{"read_document": textHandler("x")}})
		outc <- out{s, err}
	}()
	env := h.request(MethodSessionRefresh, 1)
	if !reflect.DeepEqual(params(env), map[string]any{"app_session_uuid": "aps_shared", "ttl_seconds": float64(600)}) {
		t.Fatalf("params=%v", params(env))
	}
	h.respond(env, map[string]any{"expires_in": 300, "agent_submode": "auto"})
	got := <-outc
	if got.err != nil || got.s.UUID != "aps_shared" || got.s.ExpiresIn != 300 || got.s.AgentSubmode != "auto" {
		t.Fatalf("session=%+v err=%v", got.s, got.err)
	}
	if got.s.handlers["read_document"] == nil {
		t.Fatal("attach dropped the handlers")
	}
}

// ─── frame delivery ───────────────────────────────────────────────────

func TestFramesAreDeliveredBeforeTheResponse(t *testing.T) {
	h := newHost(t, nil)
	r := h.start(context.Background(), RunOptions{})
	p := params(r.run)
	if p["stream"] != true || !strings.HasPrefix(p["run_id"].(string), "run_") {
		t.Fatalf("run params=%v", p)
	}
	if _, sent := p["recursion_limit"]; sent { // the host's default applies
		t.Fatalf("run params=%v", p)
	}
	all := deltas()
	h.push(r.run, 0, all[0])
	h.push(r.run, 1, all[1])
	eventually(t, "two live frames", func() bool { return len(r.frames()) == 2 })

	h.finish(r, all)
	r.wait(t)
	if r.err != nil || !reflect.DeepEqual(r.frames(), all) || len(r.res.Frames) != 4 {
		t.Fatalf("frames=%v err=%v", r.frames(), r.err)
	}
	if len(h.client.streams) != 0 {
		t.Fatal("run registration leaked")
	}
}

func TestAHostThatNeverPushesDeliversEverythingWithTheResponse(t *testing.T) {
	h := newHost(t, nil)
	r := h.start(context.Background(), RunOptions{})
	h.finish(r, deltas())
	r.wait(t)
	if !reflect.DeepEqual(r.frames(), deltas()) {
		t.Fatalf("frames=%v", r.frames())
	}
}

// forum #642 — a run too long for its response is delivered live only.
func finalFrame() Frame {
	return Frame{"event": "final", "text": "abcd", "seq": float64(4), "synthesized": true}
}

func (h *host) finishOmitted(r *running) {
	h.respond(r.run, map[string]any{
		"run_id": params(r.run)["run_id"], "frames": []Frame{}, "frames_omitted": true,
		"final": finalFrame(), "frame_count": 5,
	})
}

func TestARunWithoutResponseFramesIsExactlyItsLiveFrames(t *testing.T) {
	h := newHost(t, nil)
	r := h.start(context.Background(), RunOptions{})
	want := append(deltas(), finalFrame())
	for seq, frame := range want {
		h.push(r.run, seq, frame)
	}
	eventually(t, "five live frames", func() bool { return len(r.frames()) == 5 })
	h.finishOmitted(r)
	r.wait(t)
	// `final` arrived live as the last frame: it is not delivered twice.
	if r.err != nil || !reflect.DeepEqual(r.frames(), want) {
		t.Fatalf("frames=%v err=%v", r.frames(), r.err)
	}
	if !r.res.FramesOmitted || len(r.res.Frames) != 0 || r.res.FrameCount != 5 {
		t.Fatalf("result=%+v", r.res)
	}
	if w := h.warned(); len(w) != 0 {
		t.Fatalf("warnings=%v", w)
	}
}

func TestAnUnwiredPluginRecoversTheFinalTextOfALongRun(t *testing.T) {
	h := newHost(t, nil)
	r := h.start(context.Background(), RunOptions{})
	h.finishOmitted(r)
	r.wait(t)
	if r.err != nil || !reflect.DeepEqual(r.frames(), []Frame{finalFrame()}) {
		t.Fatalf("frames=%v err=%v", r.frames(), r.err)
	}
	if w := h.warned(); len(w) != 1 || !strings.Contains(w[0], "DispatchNotification") {
		t.Fatalf("warnings=%v", w)
	}
}

func TestOutOfOrderFramesAreDeliveredBySeqWithoutDuplicates(t *testing.T) {
	h := newHost(t, nil)
	r := h.start(context.Background(), RunOptions{})
	all := deltas()
	h.push(r.run, 1, all[1]) // a gap: nothing may be delivered yet
	time.Sleep(20 * time.Millisecond)
	if len(r.frames()) != 0 {
		t.Fatalf("delivered past a gap: %v", r.frames())
	}
	h.push(r.run, 0, all[0])
	h.push(r.run, 0, all[0])
	h.push(r.run, 3, all[3]) // fills the gap; a repeat and a frame past a new gap
	eventually(t, "the contiguous prefix", func() bool { return len(r.frames()) == 2 })
	time.Sleep(20 * time.Millisecond)
	if !reflect.DeepEqual(r.frames(), all[:2]) {
		t.Fatalf("frames=%v", r.frames())
	}
	h.finish(r, all)
	r.wait(t)
	if !reflect.DeepEqual(r.frames(), all) {
		t.Fatalf("frames=%v", r.frames())
	}
}

func TestCancellingTheContextCancelsTheUpstreamRun(t *testing.T) {
	h := newHost(t, nil)
	ctx, cancel := context.WithCancel(context.Background())
	r := h.start(ctx, RunOptions{RunID: "run_mine"})
	h.push(r.run, 0, deltas()[0])
	eventually(t, "one live frame", func() bool { return len(r.frames()) == 1 })
	cancel()
	r.wait(t)
	if !errors.Is(r.err, context.Canceled) {
		t.Fatalf("err=%v", r.err)
	}
	env := h.request(MethodSessionCancel, 1)
	if !reflect.DeepEqual(params(env), map[string]any{"app_session_uuid": "aps_x", "run_id": "run_mine"}) {
		t.Fatalf("cancel params=%v", params(env))
	}
	h.respond(env, map[string]any{})
}

func TestAnErrorAfterPartialFramesIsReturnedAfterDeliveringThem(t *testing.T) {
	h := newHost(t, nil)
	r := h.start(context.Background(), RunOptions{})
	h.push(r.run, 0, deltas()[0])
	h.fail(r.run, ErrCodeProviderError, "upstream error")
	r.wait(t)
	var rpcErr *Error
	if !errors.As(r.err, &rpcErr) || rpcErr.Code != -32046 {
		t.Fatalf("err=%v", r.err)
	}
	if !reflect.DeepEqual(r.frames(), deltas()[:1]) {
		t.Fatalf("frames=%v", r.frames())
	}
}

// ─── session tools ────────────────────────────────────────────────────

func TestCreateSendsToolsAndKeepsHandlersLocal(t *testing.T) {
	h := newHost(t, nil)
	type out struct {
		s   *Session
		err error
	}
	outc := make(chan out, 1)
	go func() {
		s, err := h.client.Create(CreateOptions{
			Submode: "auto", Tools: tools, ToolHandlers: map[string]ToolHandler{"read_document": textHandler("x")},
		})
		outc <- out{s, err}
	}()
	env := h.request(MethodSessionCreate, 1)
	want := map[string]any{
		"kind": "agent", "agent_submode": "auto", "ttl_seconds": float64(600),
		"tools": []any{map[string]any{
			"name": "read_document", "description": "Read the document.", "inputSchema": map[string]any{"type": "object"},
		}},
	}
	if !reflect.DeepEqual(params(env), want) {
		t.Fatalf("create params=%v", params(env))
	}
	h.respond(env, map[string]any{"app_session_uuid": "aps_new", "granted_tools": []string{"*", "read_document"}})
	got := <-outc
	if got.err != nil || !got.s.InheritHostTools || !reflect.DeepEqual(got.s.GrantedTools, []string{"*", "read_document"}) {
		t.Fatalf("session=%+v err=%v", got.s, got.err)
	}

	// A plugin that does not use session tools sends no `tools` key at all.
	go func() { s, err := h.client.Create(CreateOptions{}); outc <- out{s, err} }()
	second := h.request(MethodSessionCreate, 2)
	if _, has := params(second)["tools"]; has {
		t.Fatalf("plain create sent tools: %v", params(second))
	}
	h.respond(second, map[string]any{"app_session_uuid": "aps_plain"})
	if got := <-outc; got.err != nil || got.s.handlers != nil {
		t.Fatalf("plain session=%+v err=%v", got.s, got.err)
	}
}

func TestAHostThatDropsToolsIsRefusedAndTheSessionDeleted(t *testing.T) {
	h := newHost(t, nil)
	errc := make(chan error, 1)
	go func() { _, err := h.client.Create(CreateOptions{Tools: tools}); errc <- err }()
	// An older host forwards nothing: the session exists but has no such tool.
	h.respond(h.request(MethodSessionCreate, 1), map[string]any{"app_session_uuid": "aps_old", "granted_tools": []string{"*"}})
	del := h.request(MethodSessionDelete, 1)
	if params(del)["app_session_uuid"] != "aps_old" {
		t.Fatalf("delete params=%v", params(del))
	}
	h.fail(del, ErrCodeProviderError, "delete failed") // best effort
	var rpcErr *Error
	if err := <-errc; !errors.As(err, &rpcErr) || rpcErr.Code != -32008 || !strings.Contains(err.Error(), "read_document") {
		t.Fatalf("err=%v", err)
	}
}

// ─── long-running sessions (matrix-nexus docs/design/apps/code/code.md §4.8) ───

func TestPersistentIsSentOnlyWhenAskedFor(t *testing.T) {
	h := newHost(t, nil)
	type out struct {
		s   *Session
		err error
	}
	outc := make(chan out, 1)
	go func() { s, err := h.client.Create(CreateOptions{Persistent: true}); outc <- out{s, err} }()
	first := h.request(MethodSessionCreate, 1)
	if params(first)["persistent"] != true {
		t.Fatalf("create params=%v", params(first))
	}
	h.respond(first, map[string]any{"app_session_uuid": "aps_long", "persistent": true})
	if got := <-outc; got.err != nil || !got.s.Persistent {
		t.Fatalf("session=%+v err=%v", got.s, got.err)
	}

	go func() { s, err := h.client.Create(CreateOptions{}); outc <- out{s, err} }()
	second := h.request(MethodSessionCreate, 2)
	if _, sent := params(second)["persistent"]; sent {
		t.Fatalf("create params=%v", params(second))
	}
	h.respond(second, map[string]any{"app_session_uuid": "aps_plain"})
	if got := <-outc; got.err != nil || got.s.Persistent {
		t.Fatalf("plain session=%+v err=%v", got.s, got.err)
	}
}

func TestAHostThatDropsPersistentIsRefusedAndTheSessionDeleted(t *testing.T) {
	h := newHost(t, nil)
	errc := make(chan error, 1)
	go func() { _, err := h.client.Create(CreateOptions{Persistent: true}); errc <- err }()
	// An older host does not forward the flag: the answer does not confirm it.
	h.respond(h.request(MethodSessionCreate, 1), map[string]any{"app_session_uuid": "aps_short"})
	del := h.request(MethodSessionDelete, 1)
	if params(del)["app_session_uuid"] != "aps_short" {
		t.Fatalf("delete params=%v", params(del))
	}
	h.respond(del, map[string]any{"deleted": true})
	var rpcErr *Error
	if err := <-errc; !errors.As(err, &rpcErr) || rpcErr.Code != -32008 || !strings.Contains(err.Error(), "persistent") {
		t.Fatalf("err=%v", err)
	}
}

func TestRunSendsThinkingAsGivenAndNotAtAllByDefault(t *testing.T) {
	h := newHost(t, nil)
	plain := h.start(context.Background(), RunOptions{})
	if _, sent := params(plain.run)["thinking"]; sent { // the model's own default applies
		t.Fatalf("run params=%v", params(plain.run))
	}
	h.finish(plain, deltas())
	plain.wait(t)

	// false is a setting of its own, not "left out".
	off := h.start(context.Background(), RunOptions{Thinking: false})
	if got, sent := params(off.run)["thinking"]; !sent || got != false {
		t.Fatalf("run params=%v", params(off.run))
	}
	h.finish(off, deltas())
	off.wait(t)

	low := h.start(context.Background(), RunOptions{Thinking: map[string]any{"enabled": true, "effort": "low"}})
	got, _ := params(low.run)["thinking"].(map[string]any)
	if got["enabled"] != true || got["effort"] != "low" {
		t.Fatalf("run params=%v", params(low.run))
	}
	h.finish(low, deltas())
	low.wait(t)
}

func TestRunForwardsRecursionLimitAndHasNoDeadlineOfItsOwn(t *testing.T) {
	h := newHost(t, nil)
	r := h.start(context.Background(), RunOptions{RecursionLimit: 5000})
	if params(r.run)["recursion_limit"] != float64(5000) {
		t.Fatalf("run params=%v", params(r.run))
	}
	h.finish(r, deltas())
	r.wait(t)
	if r.err != nil {
		t.Fatalf("err=%v", r.err)
	}

	// An explicit timeout still applies.
	bounded := h.start(context.Background(), RunOptions{Timeout: 10 * time.Millisecond})
	bounded.wait(t)
	var rpcErr *Error
	if !errors.As(bounded.err, &rpcErr) || rpcErr.Code != ErrCodeTimeout {
		t.Fatalf("err=%v", bounded.err)
	}
}

func TestALiveToolCallRunsItsHandlerOnceAndTheFrameIsStillDelivered(t *testing.T) {
	type seen struct {
		args map[string]any
		call ToolCall
	}
	calls := make(chan seen, 4)
	h := newHost(t, map[string]ToolHandler{
		"read_document": func(_ context.Context, args map[string]any, call ToolCall) (any, error) {
			calls <- seen{args, call}
			return "1: Hello", nil
		},
	})
	r := h.start(context.Background(), RunOptions{RunID: "run_tools"})
	frame := toolCall("call-1", "read_document", map[string]any{"page": float64(2)})
	h.push(r.run, 0, frame)
	h.push(r.run, 0, frame) // delivered twice: still one handler call

	if got := h.answer(1); !reflect.DeepEqual(got, map[string]any{"app_session_uuid": "aps_x", "call_id": "call-1", "content": "1: Hello"}) {
		t.Fatalf("tool result=%v", got)
	}
	got := <-calls
	if !reflect.DeepEqual(got.args, map[string]any{"page": float64(2)}) ||
		got.call != (ToolCall{CallID: "call-1", Name: "read_document", RunID: "run_tools"}) {
		t.Fatalf("handler saw %+v", got)
	}

	h.finish(r, []Frame{frame})
	r.wait(t)
	time.Sleep(20 * time.Millisecond)
	if !reflect.DeepEqual(r.events(), []string{"tool_call"}) || len(h.of(MethodSessionToolResult)) != 1 || len(calls) != 0 {
		t.Fatalf("events=%v results=%d", r.events(), len(h.of(MethodSessionToolResult)))
	}
	if len(h.client.toolRuns) != 0 || len(h.warned()) != 0 {
		t.Fatalf("toolRuns=%d warnings=%v", len(h.client.toolRuns), h.warned())
	}
}

func TestHandlersFireOnArrivalNotOnDeliveryOrSeqOrder(t *testing.T) {
	h := newHost(t, map[string]ToolHandler{"read_document": textHandler("result")})
	// The caller's OnFrame is stuck on the first frame.
	gate := make(chan struct{})
	r := h.start(context.Background(), RunOptions{OnFrame: func(Frame) { <-gate }})
	h.push(r.run, 0, Frame{"event": "delta", "text": "a"})
	// seq 1 is missing — the tool_call at seq 2 cannot be delivered yet.
	h.push(r.run, 2, toolCall("call-1", "read_document", nil))

	if got := h.answer(1); got["content"] != "result" {
		t.Fatalf("tool result=%v", got)
	}
	close(gate)
	h.finish(r, []Frame{{"event": "delta"}, {"event": "delta"}, toolCall("call-1", "read_document", nil)})
	r.wait(t)
	if len(h.warned()) != 0 {
		t.Fatalf("warnings=%v", h.warned())
	}
}

func TestAToolCallThatOnlyArrivesWithTheResponseIsNotRun(t *testing.T) {
	ran := make(chan struct{}, 1)
	h := newHost(t, map[string]ToolHandler{
		"read_document": func(context.Context, map[string]any, ToolCall) (any, error) { ran <- struct{}{}; return "x", nil },
	})
	r := h.start(context.Background(), RunOptions{})
	h.finish(r, []Frame{toolCall("call-1", "read_document", nil)})
	r.wait(t)
	time.Sleep(20 * time.Millisecond)
	if !reflect.DeepEqual(r.events(), []string{"tool_call"}) || len(ran) != 0 || len(h.of(MethodSessionToolResult)) != 0 {
		t.Fatalf("events=%v ran=%d", r.events(), len(ran))
	}
	// The usual cause: the stdin loop does not route notifications.
	w := h.warned()
	if len(w) != 1 || !strings.Contains(w[0], "DispatchNotification") || !strings.Contains(w[0], "read_document") {
		t.Fatalf("warnings=%v", w)
	}
}

func TestHandlerReturnValuesAreNormalized(t *testing.T) {
	image := []map[string]any{{"type": "image/png", "data": "aGk="}}
	wireImage := []any{map[string]any{"type": "image/png", "data": "aGk="}}
	cases := []struct {
		returned any
		want     map[string]any
	}{
		{"text", map[string]any{"content": "text"}},
		{ToolResult{Content: "with image", Attachments: image}, map[string]any{"content": "with image", "attachments": wireImage}},
		{&ToolResult{Content: "pointer"}, map[string]any{"content": "pointer"}},
		{map[string]any{"content": "from map", "attachments": []any{image[0]}}, map[string]any{"content": "from map", "attachments": wireImage}},
		{map[string]any{"content": map[string]any{"rows": 2}, "attachments": []any{}}, map[string]any{"content": `{"rows":2}`}},
		{nil, map[string]any{"content": ""}},
		{map[string]any{"lines": []string{"a", "b"}}, map[string]any{"content": `{"lines":["a","b"]}`}},
		{[]any{1, "二"}, map[string]any{"content": `[1,"二"]`}},
	}
	for i, tc := range cases {
		returned := tc.returned
		h := newHost(t, map[string]ToolHandler{
			"read_document": func(context.Context, map[string]any, ToolCall) (any, error) { return returned, nil },
		})
		r := h.start(context.Background(), RunOptions{})
		h.push(r.run, 0, toolCall("call-1", "read_document", nil))
		want := map[string]any{"app_session_uuid": "aps_x", "call_id": "call-1"}
		for k, v := range tc.want {
			want[k] = v
		}
		if got := h.answer(1); !reflect.DeepEqual(got, want) {
			t.Errorf("case %d: sent %v, want %v", i, got, want)
		}
		h.finish(r, nil)
		r.wait(t)
	}
}

func TestAFailingHandlerAPanicAndAMissingHandlerAnswerWithAnError(t *testing.T) {
	h := newHost(t, map[string]ToolHandler{
		"replace_text": func(context.Context, map[string]any, ToolCall) (any, error) {
			return nil, errors.New("substring not found")
		},
		"explode": func(context.Context, map[string]any, ToolCall) (any, error) { panic("boom") },
	})
	r := h.start(context.Background(), RunOptions{})
	cases := []struct{ name, content string }{
		{"replace_text", "substring not found"},
		{"explode", "tool handler panicked: boom"},
		{"read_document", `no handler registered for tool "read_document"`},
	}
	for i, tc := range cases {
		callID := fmt.Sprintf("call-%d", i+1)
		h.push(r.run, i, toolCall(callID, tc.name, nil))
		want := map[string]any{"app_session_uuid": "aps_x", "call_id": callID, "content": tc.content, "is_error": true}
		if got := h.answer(i + 1); !reflect.DeepEqual(got, want) {
			t.Errorf("%s: sent %v, want %v", tc.name, got, want)
		}
	}
	h.finish(r, nil)
	r.wait(t)
}

func TestParallelCallsRunConcurrentlyAndSeeTheRunEnd(t *testing.T) {
	started := make(chan string, 2)
	release := make(chan struct{})
	ended := make(chan struct{}, 2)
	h := newHost(t, map[string]ToolHandler{
		"read_document": func(ctx context.Context, _ map[string]any, call ToolCall) (any, error) {
			started <- call.CallID
			<-release
			go func() { <-ctx.Done(); ended <- struct{}{} }()
			return call.CallID, nil
		},
	})
	r := h.start(context.Background(), RunOptions{})
	h.push(r.run, 0, toolCall("call-1", "read_document", nil))
	h.push(r.run, 1, toolCall("call-2", "read_document", nil))
	got := map[string]bool{<-started: true, <-started: true}
	if !got["call-1"] || !got["call-2"] || len(h.of(MethodSessionToolResult)) != 0 {
		t.Fatalf("started=%v", got)
	}
	close(release)
	contents := map[any]bool{h.answer(1)["content"]: true, h.answer(2)["content"]: true}
	if !contents["call-1"] || !contents["call-2"] {
		t.Fatalf("contents=%v", contents)
	}
	h.finish(r, nil)
	r.wait(t)
	// The handlers' context is cancelled once the run is over.
	for i := 0; i < 2; i++ {
		select {
		case <-ended:
		case <-time.After(2 * time.Second):
			t.Fatal("handler context was not cancelled when the run ended")
		}
	}
}

func TestResultsCarryTheInvokeTheRunWasStartedFrom(t *testing.T) {
	// The client has one invoke id at a time; a second invoke arriving while
	// a run is in flight must not take over that run's tool results.
	h := newHost(t, map[string]ToolHandler{"read_document": textHandler("ok")})
	h.client.SetInvokeID("invoke-A")
	r := h.start(context.Background(), RunOptions{})
	if !reflect.DeepEqual(params(r.run)["context"], map[string]any{"invoke_id": "invoke-A"}) {
		t.Fatalf("run context=%v", params(r.run)["context"])
	}
	h.client.SetInvokeID("invoke-B")
	h.push(r.run, 0, toolCall("call-1", "read_document", nil))
	if got := h.answer(1); !reflect.DeepEqual(got["context"], map[string]any{"invoke_id": "invoke-A"}) {
		t.Fatalf("tool result context=%v", got["context"])
	}
	h.finish(r, nil)
	r.wait(t)
}

func TestALateResultIsDroppedSilentlyOtherRejectionsAreLogged(t *testing.T) {
	h := newHost(t, map[string]ToolHandler{"read_document": textHandler("late")})
	r := h.start(context.Background(), RunOptions{})
	h.push(r.run, 0, toolCall("call-1", "read_document", nil))
	h.fail(h.request(MethodSessionToolResult, 1), ErrCodeToolCallNotPending, "not pending")
	time.Sleep(20 * time.Millisecond)
	if ErrCodeToolCallNotPending != -32049 || len(h.warned()) != 0 {
		t.Fatalf("warnings=%v", h.warned())
	}

	h.push(r.run, 1, toolCall("call-2", "read_document", nil))
	h.fail(h.request(MethodSessionToolResult, 2), -32004, "attachment rejected")
	eventually(t, "a warning", func() bool { return len(h.warned()) == 1 })
	if !strings.Contains(h.warned()[0], "attachment rejected") {
		t.Fatalf("warnings=%v", h.warned())
	}

	// Neither outcome reaches the code waiting on the run.
	h.finish(r, nil)
	r.wait(t)
	if r.err != nil {
		t.Fatalf("run err=%v", r.err)
	}
}

func TestWithoutHandlersTheCallerAnswersToolCallsItself(t *testing.T) {
	h := newHost(t, nil)
	r := h.start(context.Background(), RunOptions{})
	h.push(r.run, 0, toolCall("call-1", "read_document", nil))
	eventually(t, "the tool_call frame", func() bool { return len(r.frames()) == 1 })
	if len(h.of(MethodSessionToolResult)) != 0 {
		t.Fatal("the SDK answered a call of a session without handlers")
	}
	type out struct {
		res Result
		err error
	}
	outc := make(chan out, 1)
	go func() {
		res, err := h.session.SubmitToolResult("call-1", ToolResult{Content: "manual"}, false)
		outc <- out{res, err}
	}()
	if got := h.answer(1); !reflect.DeepEqual(got, map[string]any{"app_session_uuid": "aps_x", "call_id": "call-1", "content": "manual"}) {
		t.Fatalf("tool result=%v", got)
	}
	if got := <-outc; got.err != nil || got.res["accepted"] != true {
		t.Fatalf("res=%v err=%v", got.res, got.err)
	}
	h.finish(r, []Frame{toolCall("call-1", "read_document", nil)})
	r.wait(t)
	if len(h.warned()) != 0 {
		t.Fatalf("warnings=%v", h.warned())
	}
}
