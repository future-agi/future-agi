package server

import (
	"context"
	"encoding/json"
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
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestTelemetryDropsHandlerRequiresAdminAuthAndReportsDrops(t *testing.T) {
	t.Setenv("AGENTCC_ADMIN_TOKEN", "test-admin-token")
	s := &Server{
		cfg: &config.Config{
			Admin: config.AdminConfig{Token: "test-admin-token"},
		},
	}
	s.SetTelemetryDropSources(func() int64 { return 17 }, nil)

	// Unauthenticated request must be refused.
	reqNoAuth := httptest.NewRequest(http.MethodGet, "/-/telemetry-drops", nil)
	recNoAuth := httptest.NewRecorder()
	s.telemetryDropsHandler(recNoAuth, reqNoAuth)
	if recNoAuth.Code != http.StatusUnauthorized && recNoAuth.Code != http.StatusForbidden {
		t.Fatalf("unauthenticated status = %d, want 401/403", recNoAuth.Code)
	}

	// Admin token returns dropped counter.
	reqAuth := httptest.NewRequest(http.MethodGet, "/-/telemetry-drops", nil)
	reqAuth.Header.Set("Authorization", "Bearer test-admin-token")
	recAuth := httptest.NewRecorder()
	s.telemetryDropsHandler(recAuth, reqAuth)
	if recAuth.Code != http.StatusOK {
		t.Fatalf("authenticated status = %d, want 200", recAuth.Code)
	}
	var body map[string]int64
	if err := json.NewDecoder(recAuth.Body).Decode(&body); err != nil {
		t.Fatalf("decode body: %v", err)
	}
	if got := body["log_flusher_dropped_records"]; got != 17 {
		t.Fatalf("log_flusher_dropped_records = %d, want 17", got)
	}
}

func TestTelemetryDropsMountedOnAdminRouter(t *testing.T) {
	const adminToken = "synthetic-telemetry-drops-admin-token-0123"
	const customerKey = "sk-agentcc-customer-non-admin-0123456789"

	startServer := func(t *testing.T, adminListenAddr string) (*Server, string, string) {
		t.Helper()
		cfg := config.DefaultConfig()
		cfg.Server.Host = "127.0.0.1"
		cfg.Server.Port = freePort(t)
		cfg.Admin.Token = adminToken
		cfg.Admin.ListenAddr = adminListenAddr
		cfg.Auth.Enabled = true
		cfg.Auth.Keys = []config.AuthKeyConfig{
			{Name: "customer", Key: customerKey, KeyType: "byok", Metadata: map[string]string{"org_id": "org-a"}},
		}
		if err := cfg.Validate(); err != nil {
			t.Fatalf("config.Validate: %v", err)
		}
		registry, err := providers.NewRegistry(cfg)
		if err != nil {
			t.Fatalf("NewRegistry: %v", err)
		}
		srv := New(cfg, "", registry, pipeline.NewEngine(), auth.NewKeyStore(cfg.Auth), nil, nil, metrics.NewRegistry(), testModelDBPtr(), tenant.NewStore(), nil)
		srv.SetTelemetryDropSources(func() int64 { return 23 }, nil)

		started := make(chan error, 1)
		go func() { started <- srv.Start() }()
		deadline := time.Now().Add(10 * time.Second)
		var publicAddr, adminAddr string
		for {
			srv.lifecycle.Lock()
			publicAddr = srv.listenAddrs["http"]
			adminAddr = srv.listenAddrs["admin"]
			srv.lifecycle.Unlock()
			if srv.ready.Load() && publicAddr != "" && (adminListenAddr == "" || adminAddr != "") {
				break
			}
			select {
			case err := <-started:
				t.Fatalf("Start returned before ready: %v", err)
			default:
			}
			if time.Now().After(deadline) {
				t.Fatal("gateway not ready before deadline")
			}
			time.Sleep(5 * time.Millisecond)
		}
		t.Cleanup(func() {
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			if err := srv.Shutdown(ctx); err != nil {
				t.Errorf("Shutdown: %v", err)
			}
			<-started
		})
		adminURL := ""
		if adminAddr != "" {
			adminURL = "http://" + adminAddr
		}
		return srv, "http://" + publicAddr, adminURL
	}

	t.Run("dedicated admin listener separates route from public router", func(t *testing.T) {
		srv, publicURL, adminURL := startServer(t, "127.0.0.1:0")

		for _, rt := range srv.router.Routes() {
			if rt.Pattern == "/-/telemetry-drops" {
				t.Fatalf("public router must not mount /-/telemetry-drops when admin.listen_addr is set")
			}
		}
		foundOnAdmin := false
		for _, rt := range srv.adminRouter.Routes() {
			if rt.Method == http.MethodGet && rt.Pattern == "/-/telemetry-drops" {
				foundOnAdmin = true
				break
			}
		}
		if !foundOnAdmin {
			t.Fatalf("adminRouter did not mount GET /-/telemetry-drops")
		}

		// Public listener rejects unauthenticated, customer key, and even admin token requests.
		for _, bearer := range []string{"", customerKey, adminToken} {
			code, _ := doAdminTestRequest(t, http.MethodGet, publicURL+"/-/telemetry-drops", bearer)
			if code != http.StatusNotFound && code != http.StatusForbidden && code != http.StatusUnauthorized {
				t.Fatalf("public GET /-/telemetry-drops (bearer=%t) = %d, want rejection (404/403/401)", bearer != "", code)
			}
		}

		// Admin listener rejects unauthenticated and non-admin requests, allows valid admin token.
		for _, bearer := range []string{"", customerKey} {
			code, _ := doAdminTestRequest(t, http.MethodGet, adminURL+"/-/telemetry-drops", bearer)
			if code != http.StatusUnauthorized && code != http.StatusForbidden {
				t.Fatalf("admin GET /-/telemetry-drops (non-admin) = %d, want 401/403", code)
			}
		}
		code, body := doAdminTestRequest(t, http.MethodGet, adminURL+"/-/telemetry-drops", adminToken)
		if code != http.StatusOK {
			t.Fatalf("admin GET /-/telemetry-drops = %d (body=%s), want 200", code, string(body))
		}
		var payload map[string]int64
		if err := json.Unmarshal(body, &payload); err != nil {
			t.Fatalf("decode admin response: %v", err)
		}
		if payload["log_flusher_dropped_records"] != 23 {
			t.Fatalf("log_flusher_dropped_records = %d, want 23", payload["log_flusher_dropped_records"])
		}
	})

	t.Run("shared listener still enforces admin auth", func(t *testing.T) {
		_, publicURL, _ := startServer(t, "")
		for _, bearer := range []string{"", customerKey} {
			code, _ := doAdminTestRequest(t, http.MethodGet, publicURL+"/-/telemetry-drops", bearer)
			if code != http.StatusUnauthorized && code != http.StatusForbidden {
				t.Fatalf("GET /-/telemetry-drops (non-admin) = %d, want 401/403", code)
			}
		}
		code, body := doAdminTestRequest(t, http.MethodGet, publicURL+"/-/telemetry-drops", adminToken)
		if code != http.StatusOK {
			t.Fatalf("GET /-/telemetry-drops (admin) = %d (body=%s), want 200", code, string(body))
		}
		var payload map[string]int64
		if err := json.Unmarshal(body, &payload); err != nil {
			t.Fatalf("decode response: %v", err)
		}
		if payload["log_flusher_dropped_records"] != 23 {
			t.Fatalf("log_flusher_dropped_records = %d, want 23", payload["log_flusher_dropped_records"])
		}
	})
}

func TestTelemetryDropsEndpointRequiresAdminAuthAndReportsCounters(t *testing.T) {
	srv := newKeyAuthRouteServer(t)
	srv.SetTelemetryDropSources(
		func() int64 { return 7 },
		func() int64 { return 19 },
	)

	unauth := serveRouteTest(srv, http.MethodGet, "/-/telemetry-drops", "")
	if unauth.Code != http.StatusUnauthorized {
		t.Fatalf("unauth GET /-/telemetry-drops = %d, want 401", unauth.Code)
	}

	cust := serveRouteTest(srv, http.MethodGet, "/-/telemetry-drops", routeTestKey)
	if cust.Code != http.StatusUnauthorized {
		t.Fatalf("customer-key GET /-/telemetry-drops = %d, want 401", cust.Code)
	}

	ok := serveRouteTest(srv, http.MethodGet, "/-/telemetry-drops", routeTestAdminToken)
	if ok.Code != http.StatusOK {
		t.Fatalf("admin GET /-/telemetry-drops = %d, want 200; body=%s", ok.Code, ok.Body.String())
	}
	var payload map[string]int64
	if err := json.Unmarshal(ok.Body.Bytes(), &payload); err != nil {
		t.Fatalf("decode /-/telemetry-drops response: %v", err)
	}
	if payload["log_flusher_dropped_records"] != 7 || payload["otel_spans_dropped"] != 19 {
		t.Fatalf("unexpected drop counters: %+v", payload)
	}

	reg := metrics.NewRegistry()
	reg.SetCollector("telemetry_drops", srv.TelemetryDropFamilies)
	rendered := reg.Render()
	for _, want := range []string{
		"agentcc_log_flusher_dropped_records_total 7\n",
		"agentcc_otel_spans_dropped_total 19\n",
	} {
		if !strings.Contains(rendered, want) {
			t.Errorf("metrics Render() missing %q:\n%s", want, rendered)
		}
	}
}
