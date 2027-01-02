package server

import (
	"bytes"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// A tool that makes a report needs more than the 30 seconds of a call that nobody set.
func TestAToolMayTakeLongerThanThirtySeconds(t *testing.T) {
	if testing.Short() {
		t.Skip("takes 31 seconds")
	}
	t.Parallel()
	tool := &toolUpstream{text: "the report"}
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		if bytes.Contains(body, []byte(`"tools/call"`)) {
			time.Sleep(31 * time.Second)
		}
		r.Body = io.NopCloser(bytes.NewReader(body))
		tool.ServeHTTP(w, r)
	}))
	t.Cleanup(upstream.Close)
	cfg := config.DefaultConfig()
	cfg.MCP.Enabled = true
	cfg.MCP.StateKeys = []string{mcpTestStateKey}
	cfg.MCP.Servers = map[string]config.MCPServerConfig{"up": {Transport: "http", URL: upstream.URL}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	t.Cleanup(srv.MCP().Close)

	for _, route := range toolRoutes {
		if route.name == "tools/call" {
			r, rr := route.request(t, srv, t.Context()), httptest.NewRecorder()
			handlerOf(srv, r).ServeHTTP(rr, r)
			checkToolAnswer(t, rr, "the report")
			return
		}
	}
	t.Fatal("no route tools/call")
}
