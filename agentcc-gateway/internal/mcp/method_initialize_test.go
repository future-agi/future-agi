package mcp

import (
	"encoding/json"
	"strings"
	"testing"
)

// The gateway's own registry holds the operator's servers only; an
// organization's servers are in its pool. A count taken from the registry told
// a client "0 tools ... from 0 servers" and then listed its tools, so the
// answer to initialize gives no count.
func TestInitializeInstructionsGiveNoCount(t *testing.T) {
	s := newTestServer(t)
	t.Cleanup(s.Close)
	params, err := json.Marshal(InitializeParams{
		ProtocolVersion: ProtocolVersion,
		ClientInfo:      Implementation{Name: "test-agent", Version: "1.0"},
	})
	if err != nil {
		t.Fatal(err)
	}
	msg := &Message{JSONRPC: "2.0", ID: json.RawMessage(`1`), Method: MethodInitialize, Params: params}
	resp := decodeResponse(t, postMCP(t, s, msg, nil))
	if resp.Error != nil {
		t.Fatalf("initialize: %+v", resp.Error)
	}
	var result InitializeResult
	if err := json.Unmarshal(resp.Result, &result); err != nil {
		t.Fatal(err)
	}
	if result.Instructions == "" {
		t.Fatal("initialize sent no instructions")
	}
	if strings.ContainsAny(result.Instructions, "0123456789") {
		t.Fatalf("instructions give a count: %q", result.Instructions)
	}
}
