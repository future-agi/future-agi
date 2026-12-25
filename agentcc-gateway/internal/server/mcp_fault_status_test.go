package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/upstream"
)

// changingMCPServer is an MCP server with one tool whose answers a test changes while
// the gateway is connected.
type changingMCPServer struct {
	*httptest.Server
	toolList atomic.Pointer[string] // the answer to tools/list: "", "401", "-32601"
	refuses  atomic.Bool            // everything is answered with 401
	drops    atomic.Bool            // every connection ends without an answer
}

func newChangingMCPServer(t *testing.T) *changingMCPServer {
	t.Helper()
	s := &changingMCPServer{}
	s.say("")
	s.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if s.drops.Load() {
			panic(http.ErrAbortHandler)
		}
		if s.refuses.Load() {
			http.Error(w, "SYNTHKEY is not known", http.StatusUnauthorized)
			return
		}
		var call struct {
			ID     json.RawMessage `json:"id"`
			Method string          `json:"method"`
		}
		_ = json.NewDecoder(r.Body).Decode(&call)
		if len(call.ID) == 0 {
			w.WriteHeader(http.StatusAccepted)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		result := `{}`
		switch call.Method {
		case "initialize":
			result = `{"protocolVersion":"2025-06-18","capabilities":{"tools":{}},"serverInfo":{"name":"s","version":"1"}}`
		case "tools/list":
			switch *s.toolList.Load() {
			case "401":
				http.Error(w, "SYNTHKEY is not known", http.StatusUnauthorized)
				return
			case "-32601":
				fmt.Fprintf(w, `{"jsonrpc":"2.0","id":%s,"error":{"code":-32601,"message":"no such method"}}`, call.ID)
				return
			}
			result = `{"tools":[{"name":"echo","inputSchema":{"type":"object"}}]}`
		case "resources/list":
			result = `{"resources":[]}`
		case "prompts/list":
			result = `{"prompts":[]}`
		}
		fmt.Fprintf(w, `{"jsonrpc":"2.0","id":%s,"result":%s}`, call.ID, result)
	}))
	t.Cleanup(s.Close)
	return s
}

func (s *changingMCPServer) say(answer string) { s.toolList.Store(&answer) }

type mcpServerRow struct {
	Healthy   bool   `json:"healthy"`
	ToolCount int    `json:"tool_count"`
	LastError string `json:"last_error"`
}

// waitMCPStatus waits until the status row of the one server is want.
func waitMCPStatus(t *testing.T, srv *Server, want mcpServerRow) {
	t.Helper()
	var body string
	for deadline := time.Now().Add(10 * time.Second); time.Now().Before(deadline); time.Sleep(10 * time.Millisecond) {
		w := serve(srv, "GET", "/-/mcp/status?org_id=org-fault", "", "Bearer mcp-admin")
		body = w.Body.String()
		var status struct {
			Servers []mcpServerRow `json:"servers"`
		}
		if err := json.Unmarshal(w.Body.Bytes(), &status); err != nil || len(status.Servers) != 1 {
			continue
		}
		if status.Servers[0] == want {
			return
		}
	}
	t.Fatalf("the status stayed %s, want %+v", body, want)
}

// The status says when a connected server stops to serve, and why, until it serves
// again.
func TestMCPStatusSaysWhyAConnectedServerDoesNotServe(t *testing.T) {
	works := mcpServerRow{Healthy: true, ToolCount: 1}
	// settings are the server's own: without a cache time the gateway lists the tools
	// again only because of its health check.
	start := func(t *testing.T, settings string, before func(*changingMCPServer)) (*changingMCPServer, *Server) {
		up := newChangingMCPServer(t)
		before(up)
		factory := upstream.NewFactory(upstream.Options{})
		srv := newTenancyServerWith(t, func(cfg mcp.ClientConfig) (mcp.UpstreamClient, error) {
			cfg.PingInterval = 15 * time.Millisecond
			return factory.Build(cfg)
		})
		putOrg(t, srv, "org-fault", orgWithGithub(up.URL, settings))
		return up, srv
	}
	t.Run("the credential is refused at the tool list", func(t *testing.T) {
		for settings, after := range map[string]mcpServerRow{
			"":                             {Healthy: true}, // its tools come with the next refresh
			`,"tools_cache_ttl_seconds":1`: works,
		} {
			up, srv := start(t, settings, func(up *changingMCPServer) { up.say("401") })
			waitMCPStatus(t, srv, mcpServerRow{LastError: "tools/list " + up.URL + ": http 401"})
			up.say("")
			waitMCPStatus(t, srv, after)
		}
	})
	t.Run("the credential is refused later", func(t *testing.T) {
		up, srv := start(t, "", func(*changingMCPServer) {})
		waitMCPStatus(t, srv, works)
		up.refuses.Store(true)
		waitMCPStatus(t, srv, mcpServerRow{ToolCount: 1, LastError: "tools/list " + up.URL + ": http 401"})
		up.refuses.Store(false)
		waitMCPStatus(t, srv, works)
	})
	t.Run("the server goes down", func(t *testing.T) {
		up, srv := start(t, "", func(*changingMCPServer) {})
		waitMCPStatus(t, srv, works)
		up.drops.Store(true)
		// First what ended the connection, then why there is no new one.
		waitMCPStatus(t, srv, mcpServerRow{ToolCount: 1, LastError: "connect " + up.URL + ": connection closed"})
		waitMCPStatus(t, srv, mcpServerRow{ToolCount: 1, LastError: "initialize " + up.URL + ": connection closed"})
		up.drops.Store(false)
		waitMCPStatus(t, srv, works)
	})
	t.Run("a server without the method has no tools", func(t *testing.T) {
		_, srv := start(t, "", func(up *changingMCPServer) { up.say("-32601") })
		waitMCPStatus(t, srv, mcpServerRow{Healthy: true})
	})
}
