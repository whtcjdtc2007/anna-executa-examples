package peers

import (
	"encoding/json"
	"errors"
	"reflect"
	"sync"
	"testing"
	"time"
)

// fakeHost records envelopes and answers each one from `reply`.
type fakeHost struct {
	mu     sync.Mutex
	frames []map[string]any
	client *Client
	reply  func(id string) string
}

func (h *fakeHost) write(msg map[string]any) error {
	// Round-trip through JSON so the test sees what is on the wire.
	buf, _ := json.Marshal(msg)
	var wire map[string]any
	_ = json.Unmarshal(buf, &wire)
	h.mu.Lock()
	h.frames = append(h.frames, wire)
	h.mu.Unlock()
	if h.reply != nil {
		go h.client.DispatchResponse(json.RawMessage(h.reply(wire["id"].(string))))
	}
	return nil
}

func newHost(reply func(id string) string) (*fakeHost, *Client) {
	h := &fakeHost{reply: reply}
	h.client = New(h.write)
	return h, h.client
}

func ok(id string) string {
	return `{"jsonrpc":"2.0","id":"` + id + `","result":{"ok":true}}`
}

func TestEveryMethodSendsItsWireNameAndParams(t *testing.T) {
	after := int64(0)
	cases := []struct {
		method string
		params map[string]any
		call   func(c *Client) (Result, error)
	}{
		{MethodMe, map[string]any{}, func(c *Client) (Result, error) { return c.Me() }},
		{MethodLookup, map[string]any{"username": "bob"}, func(c *Client) (Result, error) { return c.Lookup("bob") }},
		{MethodKeysPublish, map[string]any{"public": "AA=="}, func(c *Client) (Result, error) { return c.KeysPublish("AA==") }},
		{MethodChannelOpen, map[string]any{"username": "bob"}, func(c *Client) (Result, error) { return c.ChannelOpen("bob") }},
		{MethodChannelList, map[string]any{}, func(c *Client) (Result, error) { return c.ChannelList() }},
		{MethodChannelRespond, map[string]any{"channel_uuid": "c", "accept": true}, func(c *Client) (Result, error) { return c.ChannelRespond("c", true) }},
		{MethodChannelLeave, map[string]any{"channel_uuid": "c"}, func(c *Client) (Result, error) { return c.ChannelLeave("c") }},
		{MethodChannelAppend, map[string]any{"channel_uuid": "c", "client_msg_id": "m-12345678", "body": "AA=="}, func(c *Client) (Result, error) { return c.ChannelAppend("c", "m-12345678", "AA==") }},
		// after_seq = 0 is a value and must be sent; an unset bound is omitted.
		{MethodChannelRead, map[string]any{"channel_uuid": "c", "after_seq": float64(0)}, func(c *Client) (Result, error) { return c.ChannelRead("c", ReadOptions{AfterSeq: &after}) }},
		{MethodBlock, map[string]any{"username": "bob", "blocked": false}, func(c *Client) (Result, error) { return c.Block("bob", false) }},
		{MethodReport, map[string]any{"channel_uuid": "c", "reason": "spam"}, func(c *Client) (Result, error) { return c.Report("c", "spam", "") }},
		{MethodBlobCreate, map[string]any{"channel_uuid": "c", "size": float64(16)}, func(c *Client) (Result, error) { return c.BlobCreate("c", 16) }},
		{MethodBlobURL, map[string]any{"channel_uuid": "c", "blob_id": "abc"}, func(c *Client) (Result, error) { return c.BlobURL("c", "abc") }},
	}
	if len(cases) != 13 {
		t.Fatalf("expected the 13 peers methods, got %d", len(cases))
	}
	for _, tc := range cases {
		h, c := newHost(ok)
		res, err := tc.call(c)
		if err != nil || res["ok"] != true {
			t.Fatalf("%s: res=%v err=%v", tc.method, res, err)
		}
		frame := h.frames[0]
		if frame["method"] != tc.method || !reflect.DeepEqual(frame["params"], tc.params) {
			t.Errorf("%s: sent method=%v params=%v", tc.method, frame["method"], frame["params"])
		}
	}
}

func TestInvokeIDIsStampedOnlyWhenSet(t *testing.T) {
	h, c := newHost(ok)
	c.SetInvokeID("inv-1")
	if _, err := c.Me(); err != nil {
		t.Fatal(err)
	}
	want := map[string]any{"context": map[string]any{"invoke_id": "inv-1"}}
	if !reflect.DeepEqual(h.frames[0]["params"], want) {
		t.Errorf("params = %v", h.frames[0]["params"])
	}
}

func TestHostErrorKeepsItsCode(t *testing.T) {
	_, c := newHost(func(id string) string {
		return `{"jsonrpc":"2.0","id":"` + id + `","error":{"code":-32084,"message":"join first","data":{"nexus_code":"forbidden"}}}`
	})
	_, err := c.ChannelRead("c", ReadOptions{})
	var pe *Error
	if !errors.As(err, &pe) || pe.Code != ErrCodeForbidden || pe.Data["nexus_code"] != "forbidden" {
		t.Fatalf("err = %v", err)
	}
}

func TestDisabledClientAndForeignFrames(t *testing.T) {
	h, c := newHost(nil)
	if c.DispatchResponse(json.RawMessage(`{"jsonrpc":"2.0","id":"someone-else","result":{}}`)) {
		t.Error("claimed a response it did not ask for")
	}
	if c.DispatchResponse(json.RawMessage(`{"jsonrpc":"2.0","id":"x","method":"invoke"}`)) {
		t.Error("claimed a host request")
	}
	c.Disable("host does not support peers")
	_, err := c.Me()
	var pe *Error
	if !errors.As(err, &pe) || pe.Code != ErrCodeNotGranted {
		t.Fatalf("err = %v", err)
	}
	time.Sleep(time.Millisecond)
	if len(h.frames) != 0 {
		t.Error("a disabled client must not write")
	}
}
