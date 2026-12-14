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

// toolCallFailureMessage is the caller-visible message of a failed tools/call:
// the in-band isError result's error object (a tool call fails in band), or a
// JSON-RPC error.
func toolCallFailureMessage(t *testing.T, resp *Message) string {
	t.Helper()
	if resp.Error != nil {
		return resp.Error.Message
	}
	_, obj := denialOf(t, resp)
	return obj.Message
}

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
	if strings.Contains(w.Body.String(), detail) {
		t.Errorf("the response carried upstream text: %s", w.Body.String())
	}
	msg := toolCallFailureMessage(t, decodeResponse(t, w))
	if strings.Contains(msg, detail) || strings.Contains(msg, "500") {
		t.Errorf("the tool call error carried upstream text: %q", msg)
	}
	if msg != "tool call failed: "+upstreamFailureDetail {
		t.Errorf("unexpected tool call error: %q", msg)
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

func assertFixedFailure(t *testing.T, w *httptest.ResponseRecorder, want string) {
	t.Helper()
	if strings.Contains(w.Body.String(), rpcErrorMarker) {
		t.Errorf("the response carried upstream text: %s", w.Body.String())
	}
	resp := decodeResponse(t, w)
	if resp.Error == nil {
		t.Fatal("the call succeeded against a failing upstream")
	}
	if resp.Error.Message != want {
		t.Errorf("unexpected JSON-RPC error: %q", resp.Error.Message)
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
	if strings.Contains(w.Body.String(), rpcErrorMarker) {
		t.Errorf("the response carried upstream text: %s", w.Body.String())
	}
	if msg := toolCallFailureMessage(t, decodeResponse(t, w)); msg != "tool call failed: "+upstreamFailureDetail {
		t.Errorf("unexpected tool call error: %q", msg)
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
	assertFixedFailure(t, w, "resources/read failed: "+upstreamFailureDetail)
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
	assertFixedFailure(t, w, "prompts/get failed: "+upstreamFailureDetail)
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
