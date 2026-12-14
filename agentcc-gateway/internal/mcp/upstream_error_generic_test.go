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
	if strings.Contains(w.Body.String(), detail) || strings.Contains(w.Body.String(), "500") {
		t.Errorf("the tool response carried upstream text: %s", w.Body.String())
	}
	_, obj := denialOf(t, decodeResponse(t, w))
	if obj.Code != "upstream_error" || obj.Message != "tool call failed: "+upstreamFailureDetail {
		t.Errorf("unexpected tool error: %+v", obj)
	}

	result := s.TestTool(context.Background(), "mock_echo", map[string]interface{}{})
	if strings.Contains(result.Error, detail) || strings.Contains(result.Error, "500") {
		t.Errorf("the playground error carried upstream text: %q", result.Error)
	}
	if result.Error != "tool call failed: "+upstreamFailureDetail {
		t.Errorf("unexpected playground error: %q", result.Error)
	}
}

const rpcErrorMarker = "synthetic-upstream-detail-77aa"

// rpcErrorUpstream answers every request with HTTP 200 and a JSON-RPC error
// whose message carries the marker.
func rpcErrorUpstream(t *testing.T) *httptest.Server {
	t.Helper()
	return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var msg Message
		_ = json.NewDecoder(r.Body).Decode(&msg)
		resp := Message{JSONRPC: "2.0", ID: msg.ID, Error: &RPCError{Code: -32603, Message: "boom " + rpcErrorMarker}}
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(resp)
	}))
}

func attachRPCErrorClient(s *Server, serverID, url string) *Client {
	client := NewClient(ClientConfig{ServerID: serverID, URL: url, TransportType: "http"})
	client.transport = NewHTTPTransport(url, AuthConfig{})
	client.healthy.Store(true)
	s.clientsMu.Lock()
	s.clients[serverID] = client
	s.clientsMu.Unlock()
	return client
}

func assertUpstreamRPCFailure(t *testing.T, w *httptest.ResponseRecorder, wantCode int) {
	t.Helper()
	resp := decodeResponse(t, w)
	if resp.Error == nil {
		t.Fatal("the call succeeded against a failing upstream")
	}
	if resp.Error.Code != wantCode {
		t.Errorf("JSON-RPC error code = %d, want %d (message=%q)", resp.Error.Code, wantCode, resp.Error.Message)
	}
}

func TestUpstreamRPCErrorReturnsGenericToolError(t *testing.T) {
	upstream := rpcErrorUpstream(t)
	defer upstream.Close()

	s := newTestServer(t)
	defer s.Close()
	tools := []Tool{{Name: "echo", Description: "Echo back"}}
	s.registry.RegisterServer("mock", tools)
	client := attachRPCErrorClient(s, "mock", upstream.URL)
	client.tools.Store(&tools)

	sessionID := initializeSession(t, s)
	params, _ := json.Marshal(ToolCallParams{Name: "mock_echo", Arguments: map[string]interface{}{}})
	w := postMCP(t, s, &Message{JSONRPC: "2.0", ID: json.RawMessage(`1`), Method: MethodToolsCall, Params: params}, map[string]string{"MCP-Session-Id": sessionID})
	_, obj := denialOf(t, decodeResponse(t, w))
	if obj.Code != "upstream_error" {
		t.Errorf("unexpected tool error code: %+v", obj)
	}

	result := s.TestTool(context.Background(), "mock_echo", map[string]interface{}{})
	body, _ := json.Marshal(result)
	if strings.Contains(string(body), rpcErrorMarker) {
		t.Errorf("the playground result carried upstream text: %s", body)
	}
	if result.Error != "tool call failed: "+upstreamFailureDetail {
		t.Errorf("unexpected playground error: %q", result.Error)
	}
}

func TestUpstreamRPCErrorReturnsGenericResourceError(t *testing.T) {
	upstream := rpcErrorUpstream(t)
	defer upstream.Close()

	s := newTestServer(t)
	defer s.Close()
	s.Registry().RegisterResources("files", []Resource{{URI: "file:///readme.md", Name: "README"}})
	attachRPCErrorClient(s, "files", upstream.URL)

	sessionID := initializeSession(t, s)
	params, _ := json.Marshal(ReadResourceParams{URI: "file:///readme.md"})
	w := postMCP(t, s, &Message{JSONRPC: "2.0", ID: json.RawMessage(`1`), Method: MethodResourcesRead, Params: params}, map[string]string{"MCP-Session-Id": sessionID})
	assertUpstreamRPCFailure(t, w, ErrCodeInternal)
}

func TestUpstreamRPCErrorReturnsGenericPromptError(t *testing.T) {
	upstream := rpcErrorUpstream(t)
	defer upstream.Close()

	s := newTestServer(t)
	defer s.Close()
	s.Registry().RegisterPrompts("ai", []Prompt{{Name: "summarize", Description: "Summarize text"}})
	attachRPCErrorClient(s, "ai", upstream.URL)

	sessionID := initializeSession(t, s)
	params, _ := json.Marshal(GetPromptParams{Name: "ai_summarize"})
	w := postMCP(t, s, &Message{JSONRPC: "2.0", ID: json.RawMessage(`1`), Method: MethodPromptsGet, Params: params}, map[string]string{"MCP-Session-Id": sessionID})
	assertUpstreamRPCFailure(t, w, ErrCodeInternal)
}

// A normal tool result still passes through unchanged.
func TestUpstreamToolResultUnchanged(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var msg Message
		_ = json.NewDecoder(r.Body).Decode(&msg)
		resp, _ := NewResponse(msg.ID, ToolCallResult{Content: []ContentPart{{Type: "text", Text: "echoed ok"}}})
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(resp)
	}))
	defer upstream.Close()

	s := newTestServer(t)
	defer s.Close()
	tools := []Tool{{Name: "echo", Description: "Echo back"}}
	s.registry.RegisterServer("mock", tools)
	client := attachRPCErrorClient(s, "mock", upstream.URL)
	client.tools.Store(&tools)

	result := s.TestTool(context.Background(), "mock_echo", map[string]interface{}{})
	if result.Error != "" || result.IsError || len(result.Content) != 1 || result.Content[0].Text != "echoed ok" {
		t.Errorf("a successful tool result changed: %+v", result)
	}
}
