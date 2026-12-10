package mcp

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

// When an upstream MCP server fails, the caller gets a generic message and
// none of the upstream's own text.
func TestUpstreamFailureReturnsGenericError(t *testing.T) {
	const detail = "upstream-stack-trace-marker"
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusInternalServerError)
		fmt.Fprint(w, "boom "+detail)
	}))
	defer upstream.Close()

	s := newTestServer(t)
	defer s.Close()
	tools := []Tool{{Name: "echo", Description: "Echo back"}}
	s.registry.RegisterServer("mock", tools)
	client := NewClient(ClientConfig{ServerID: "mock", URL: upstream.URL, TransportType: "http"})
	client.transport = NewHTTPTransport(upstream.URL, AuthConfig{})
	client.healthy.Store(true)
	client.tools.Store(&tools)
	s.clientsMu.Lock()
	s.clients["mock"] = client
	s.clientsMu.Unlock()

	sessionID := initializeSession(t, s)
	params, _ := json.Marshal(ToolCallParams{Name: "mock_echo", Arguments: map[string]interface{}{}})
	w := postMCP(t, s, &Message{JSONRPC: "2.0", ID: json.RawMessage(`1`), Method: MethodToolsCall, Params: params}, map[string]string{"MCP-Session-Id": sessionID})
	resp := decodeResponse(t, w)
	if resp.Error == nil {
		t.Fatal("the tool call succeeded against a failing upstream")
	}
	if strings.Contains(resp.Error.Message, detail) || strings.Contains(resp.Error.Message, "500") {
		t.Errorf("the JSON-RPC error carried upstream text: %q", resp.Error.Message)
	}
	if resp.Error.Message != "tool call failed: "+upstreamFailureDetail {
		t.Errorf("unexpected JSON-RPC error: %q", resp.Error.Message)
	}

	result := s.TestTool(context.Background(), "mock_echo", map[string]interface{}{})
	if strings.Contains(result.Error, detail) || strings.Contains(result.Error, "500") {
		t.Errorf("the playground error carried upstream text: %q", result.Error)
	}
	if result.Error != "tool call failed: "+upstreamFailureDetail {
		t.Errorf("unexpected playground error: %q", result.Error)
	}
}
