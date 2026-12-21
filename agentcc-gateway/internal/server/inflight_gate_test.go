package server

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/speech"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const inFlightGateAdminToken = "synthetic-admin-listener-token-0123456789"

// saturatedInFlightGateway builds the gateway with a one-slot in-flight gate,
// no dedicated admin listener (the Helm default), metrics, MCP and MCP
// virtual servers on, and fills the slot with a request that stays open until
// the test ends. It returns the main handler, the key store and the MCP
// endpoint.
func saturatedInFlightGateway(t *testing.T) (http.Handler, *auth.KeyStore, string) {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Server.MaxInFlight = 1
	cfg.Admin.Token = inFlightGateAdminToken
	cfg.Admin.ListenAddr = ""
	cfg.MCP.Enabled = true
	cfg.MCP.StateKeys = []string{mcpTestStateKey}
	cfg.MCP.VirtualServersEnabled = true
	if err := cfg.Validate(); err != nil {
		t.Fatalf("config.Validate: %v", err)
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	ks := auth.NewKeyStore(cfg.Auth)
	srv := New(cfg, "", registry, pipeline.NewEngine(), ks, nil, nil, metrics.NewRegistry(), testModelDBPtr(), tenant.NewStore(), nil)
	releaseTestServer(t, srv, func() {
		if m := srv.MCP(); m != nil {
			m.Close()
		}
	})

	started := make(chan struct{})
	release := make(chan struct{})
	srv.router.Handle(http.MethodPost, "/v1/test/hold-slot", func(w http.ResponseWriter, r *http.Request) {
		close(started)
		<-release
		w.WriteHeader(http.StatusOK)
	})
	handler := srv.httpServer.Handler
	done := make(chan int, 1)
	go func() {
		rr := httptest.NewRecorder()
		handler.ServeHTTP(rr, httptest.NewRequest(http.MethodPost, "/v1/test/hold-slot", nil))
		done <- rr.Code
	}()
	select {
	case <-started:
	case code := <-done:
		t.Fatalf("slot holder finished with %d before taking the slot", code)
	case <-time.After(5 * time.Second):
		t.Fatal("slot holder never reached its handler")
	}
	t.Cleanup(func() {
		close(release)
		if code := <-done; code != http.StatusOK {
			t.Errorf("slot holder status = %d, want 200", code)
		}
	})
	return handler, ks, mcpEndpoint(cfg)
}

func serveGated(handler http.Handler, method, path string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(method, path, nil)
	if strings.HasPrefix(path, "/-/") {
		req.Header.Set("Authorization", "Bearer "+inFlightGateAdminToken)
	}
	rr := httptest.NewRecorder()
	handler.ServeHTTP(rr, req)
	return rr
}

func overloaded(rr *httptest.ResponseRecorder) bool {
	return rr.Code == http.StatusServiceUnavailable && strings.Contains(rr.Body.String(), "server_overloaded")
}

func TestSaturatedInFlightGateStillServesTheControlPlaneOnTheMainListener(t *testing.T) {
	handler, ks, _ := saturatedInFlightGateway(t)

	// The gate is full: an ordinary request is shed.
	if rr := serveGated(handler, http.MethodPost, "/v1/chat/completions"); !overloaded(rr) {
		t.Fatalf("POST /v1/chat/completions on a saturated gate = %d %s, want 503 server_overloaded", rr.Code, rr.Body.String())
	}

	// A key revocation still lands, so the revoked key stops authenticating
	// during the overload instead of waiting for the next sync.
	key, _ := ks.Create("revoke-me", "tester", nil, nil, nil)
	rr := serveGated(handler, http.MethodDelete, "/-/keys/"+key.ID)
	if rr.Code != http.StatusOK {
		t.Fatalf("DELETE /-/keys/{id} on a saturated gate = %d %s, want 200", rr.Code, rr.Body.String())
	}
	if got := ks.Get(key.ID); got == nil || got.IsActive() {
		t.Fatalf("key after DELETE on a saturated gate = %+v, want revoked", got)
	}

	for _, path := range []string{"/-/metrics", "/-/health"} {
		if rr := serveGated(handler, http.MethodGet, path); rr.Code != http.StatusOK {
			t.Errorf("GET %s on a saturated gate = %d %s, want 200", path, rr.Code, rr.Body.String())
		}
	}
	// The rest of the control plane reaches its handlers too, which answer
	// these bare requests on their own terms.
	for _, path := range []string{"/-/config", "/-/mcp/status"} {
		if rr := serveGated(handler, http.MethodGet, path); overloaded(rr) {
			t.Errorf("GET %s on a saturated gate was shed: %d %s", path, rr.Code, rr.Body.String())
		}
	}

	// A path that only spells its way through /-/ is the data-plane path it
	// names, and stays counted.
	if rr := serveGated(handler, http.MethodPost, "/-/../v1/chat/completions"); !overloaded(rr) {
		t.Errorf("POST /-/../v1/chat/completions on a saturated gate = %d %s, want 503 server_overloaded", rr.Code, rr.Body.String())
	}
}

func TestSaturatedInFlightGateDoesNotCountSessionStreams(t *testing.T) {
	handler, _, mcpPath := saturatedInFlightGateway(t)
	vsPath := mcpPath + "/v/vs-1"

	// Session streams are not counted: with the slot taken they still reach
	// their handlers (which refuse these bare requests on their own terms).
	streams := []string{mcpPath, vsPath}
	for _, ep := range speech.Endpoints() {
		streams = append(streams, "/"+ep.Vendor+ep.Path)
	}
	if len(streams) < 3 {
		t.Fatalf("no speech relay routes to check: %v", streams)
	}
	for _, path := range streams {
		if rr := serveGated(handler, http.MethodGet, path); overloaded(rr) {
			t.Errorf("GET %s on a saturated gate was shed: %d %s", path, rr.Code, rr.Body.String())
		}
	}

	// Ordinary requests on the same surfaces stay counted, as does a
	// non-canonical spelling of a stream, which the router refuses anyway.
	for _, tc := range []struct{ method, path string }{
		{http.MethodPost, mcpPath},
		{http.MethodDelete, mcpPath},
		{http.MethodPost, vsPath},
		{http.MethodGet, mcpPath + "/"},
		{http.MethodGet, vsPath + "/extra"},
		{http.MethodGet, "/v1/realtime"},
		{http.MethodPost, "/v1/chat/completions"},
	} {
		if rr := serveGated(handler, tc.method, tc.path); !overloaded(rr) {
			t.Errorf("%s %s on a saturated gate = %d %s, want 503 server_overloaded", tc.method, tc.path, rr.Code, rr.Body.String())
		}
	}
}
