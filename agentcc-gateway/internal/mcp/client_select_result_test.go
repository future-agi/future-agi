package mcp

import (
	"context"
	"encoding/json"
	"testing"
)

type staticResultTransport struct {
	result json.RawMessage
}

func (s *staticResultTransport) Send(_ context.Context, msg *Message) (*Message, error) {
	return &Message{
		JSONRPC: "2.0",
		ID:      msg.ID,
		Result:  s.result,
	}, nil
}

func (s *staticResultTransport) Close() error  { return nil }
func (s *staticResultTransport) Healthy() bool { return true }

// OME-1858: Client.CallTool, ReadResource, and GetPrompt must validate and
// extract payload arrays through contentpolicy.SelectResult so case-variant
// keys (e.g. "Content", "Contents", "Messages") are rejected instead of
// slipping through encoding/json's case-insensitive struct matching.
func TestOME1858_ClientUsesSelectResultAndRejectsCaseVariantPayloadKeys(t *testing.T) {
	cases := []struct {
		name string
		raw  string
		call func(*Client) error
	}{
		{
			name: "tools/call rejects case-variant Content",
			raw:  `{"Content":[{"type":"text","text":"smuggled"}]}`,
			call: func(c *Client) error { _, err := c.CallTool(context.Background(), "demo", nil); return err },
		},
		{
			name: "resources/read rejects case-variant Contents",
			raw:  `{"Contents":[{"uri":"file:///x","text":"smuggled"}]}`,
			call: func(c *Client) error { _, err := c.ReadResource(context.Background(), "file:///x"); return err },
		},
		{
			name: "prompts/get rejects case-variant Messages",
			raw:  `{"Messages":[{"role":"user","content":{"type":"text","text":"smuggled"}}]}`,
			call: func(c *Client) error { _, err := c.GetPrompt(context.Background(), "p", nil); return err },
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			c := NewClient(ClientConfig{ServerID: "srv-1858", TransportType: "http", URL: "http://127.0.0.1:1"})
			c.transport = &staticResultTransport{result: json.RawMessage(tc.raw)}
			c.healthy.Store(true)
			if err := tc.call(c); err == nil {
				t.Fatalf("%s: expected error for case-variant key, got nil", tc.name)
			}
		})
	}

	// Exact lowercase keys continue to decode cleanly.
	c := NewClient(ClientConfig{ServerID: "srv-1858-ok", TransportType: "http", URL: "http://127.0.0.1:1"})
	c.transport = &staticResultTransport{result: json.RawMessage(`{"content":[{"type":"text","text":"hello"}]}`)}
	c.healthy.Store(true)
	got, err := c.CallTool(context.Background(), "demo", nil)
	if err != nil {
		t.Fatalf("valid CallTool failed: %v", err)
	}
	if len(got.Content) != 1 || got.Content[0].Text != "hello" {
		t.Fatalf("CallTool content = %+v, want [hello]", got.Content)
	}
}
