package server

import (
	"context"
	"encoding/json"
	"io"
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

func startGatewayWithAdminListener(t *testing.T, adminListenAddr string) (*Server, string, string) {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Server.Host = "127.0.0.1"
	cfg.Server.Port = freePort(t)
	cfg.Admin.Token = "synthetic-admin-listener-token-0123456789"
	cfg.Admin.ListenAddr = adminListenAddr
	if err := cfg.Validate(); err != nil {
		t.Fatalf("config.Validate: %v", err)
	}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	ks := auth.NewKeyStore(cfg.Auth)
	mr := metrics.NewRegistry()
	ts := tenant.NewStore()
	srv := New(cfg, "", registry, pipeline.NewEngine(), ks, nil, nil, mr, testModelDBPtr(), ts, nil)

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

	publicURL := "http://" + publicAddr
	adminURL := ""
	if adminAddr != "" {
		adminURL = "http://" + adminAddr
	}
	return srv, publicURL, adminURL
}

func doAdminTestRequest(t *testing.T, method, url, bearer string) (int, []byte) {
	t.Helper()
	req, err := http.NewRequest(method, url, nil)
	if err != nil {
		t.Fatalf("NewRequest(%s %s): %v", method, url, err)
	}
	if bearer != "" {
		req.Header.Set("Authorization", "Bearer "+bearer)
	}
	client := &http.Client{Timeout: 5 * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		t.Fatalf("%s %s: %v", method, url, err)
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatalf("read body %s %s: %v", method, url, err)
	}
	return resp.StatusCode, body
}

func TestDedicatedAdminListenerSeparatesAdminFromPublicPort(t *testing.T) {
	srv, publicURL, adminURL := startGatewayWithAdminListener(t, "127.0.0.1:0")
	if adminURL == "" {
		t.Fatalf("expected dedicated admin listener address, got listenAddrs=%v", srv.listenAddrs)
	}
	if publicURL == adminURL {
		t.Fatalf("admin listener %s must be distinct from public listener %s", adminURL, publicURL)
	}

	// Health probes remain reachable on the public listener.
	for _, path := range []string{"/healthz", "/livez"} {
		code, _ := doAdminTestRequest(t, http.MethodGet, publicURL+path, "")
		if code != http.StatusOK {
			t.Errorf("public GET %s = %d, want 200", path, code)
		}
	}
	if code, _ := doAdminTestRequest(t, http.MethodGet, publicURL+"/readyz", ""); code != http.StatusOK && code != http.StatusServiceUnavailable {
		t.Errorf("public GET /readyz = %d, want 200 or 503", code)
	}

	// Admin routes are not mounted on the public listener, even with a valid admin token.
	adminPaths := []struct {
		method string
		path   string
	}{
		{http.MethodGet, "/-/config"},
		{http.MethodGet, "/-/keys"},
		{http.MethodGet, "/-/orgs/configs"},
		{http.MethodGet, "/-/metrics"},
		{http.MethodGet, "/-/telemetry-drops"},
		{http.MethodGet, "/-/health/providers"},
		{http.MethodGet, "/-/model-catalogue/source"},
		{http.MethodGet, "/-/admin/video/capabilities"},
		{http.MethodGet, "/-/shadow/stats"},
		{http.MethodPost, "/-/reload"},
		{http.MethodPost, "/-/batches"},
	}
	for _, tc := range adminPaths {
		code, body := doAdminTestRequest(t, tc.method, publicURL+tc.path, srv.cfg.Admin.Token)
		if code != http.StatusNotFound {
			t.Errorf("public %s %s = %d (body=%s), want 404", tc.method, tc.path, code, string(body))
		}
	}

	// Admin listener rejects missing admin token with 401.
	code, _ := doAdminTestRequest(t, http.MethodGet, adminURL+"/-/config", "")
	if code != http.StatusUnauthorized {
		t.Errorf("admin GET /-/config without token = %d, want 401", code)
	}

	// Admin listener serves admin endpoints with valid admin token.
	code, body := doAdminTestRequest(t, http.MethodGet, adminURL+"/-/config", srv.cfg.Admin.Token)
	if code != http.StatusOK {
		t.Fatalf("admin GET /-/config = %d (body=%s), want 200", code, string(body))
	}
	var cfgPayload map[string]any
	if err := json.Unmarshal(body, &cfgPayload); err != nil {
		t.Fatalf("unmarshal /-/config: %v", err)
	}
	serverInfo, _ := cfgPayload["server"].(map[string]any)
	if serverInfo["admin_listen_addr"] != "127.0.0.1:0" {
		t.Errorf("server.admin_listen_addr = %v, want 127.0.0.1:0", serverInfo["admin_listen_addr"])
	}

	code, _ = doAdminTestRequest(t, http.MethodGet, adminURL+"/-/keys", srv.cfg.Admin.Token)
	if code != http.StatusOK {
		t.Errorf("admin GET /-/keys = %d, want 200", code)
	}
	code, _ = doAdminTestRequest(t, http.MethodGet, adminURL+"/-/orgs/configs", srv.cfg.Admin.Token)
	if code != http.StatusOK {
		t.Errorf("admin GET /-/orgs/configs = %d, want 200", code)
	}
	code, _ = doAdminTestRequest(t, http.MethodGet, adminURL+"/-/metrics", srv.cfg.Admin.Token)
	if code != http.StatusOK {
		t.Errorf("admin GET /-/metrics = %d, want 200", code)
	}
	code, _ = doAdminTestRequest(t, http.MethodGet, adminURL+"/-/telemetry-drops", srv.cfg.Admin.Token)
	if code != http.StatusOK {
		t.Errorf("admin GET /-/telemetry-drops = %d, want 200", code)
	}

	// Data-plane routes are not mounted on the dedicated admin listener.
	code, _ = doAdminTestRequest(t, http.MethodPost, adminURL+"/v1/chat/completions", srv.cfg.Admin.Token)
	if code != http.StatusNotFound {
		t.Errorf("admin POST /v1/chat/completions = %d, want 404", code)
	}
}

func TestEmptyAdminListenAddrKeepsAdminRoutesOnPublicPort(t *testing.T) {
	srv, publicURL, adminURL := startGatewayWithAdminListener(t, "")
	if adminURL != "" {
		t.Fatalf("expected no separate admin listener when listen_addr is empty, got %s", adminURL)
	}
	code, body := doAdminTestRequest(t, http.MethodGet, publicURL+"/-/config", srv.cfg.Admin.Token)
	if code != http.StatusOK {
		t.Fatalf("public GET /-/config with empty admin.listen_addr = %d (body=%s), want 200", code, string(body))
	}
}

func TestMetricsTokenDedicatedListenerWithoutAdmin(t *testing.T) {
	const scrape = "synthetic-dedicated-scraper-token-0123456789"
	srv, _ := r7SwServer(t, metrics.NewRegistry(), func(c *config.Config) {
		c.Prometheus = config.PrometheusConfig{Enabled: true, Path: "scrape", Token: scrape}
		c.Admin.ListenAddr = "127.0.0.1:0"
		c.Admin.Token = ""
		c.Admin.PreviousToken = r7SwAdmin
	})
	admin := httptest.NewServer(srv.AdminHandler())
	defer admin.Close()
	for _, tc := range []struct {
		path, token string
		want        int
	}{
		{"/scrape", scrape, http.StatusOK},
		{"/scrape", "", http.StatusUnauthorized},
		{"/scrape", r7SwAdmin, http.StatusUnauthorized},
		{"/-/metrics", scrape, http.StatusNotFound},
		{"/-/config", scrape, http.StatusUnauthorized},
	} {
		code, body := doAdminTestRequest(t, http.MethodGet, admin.URL+tc.path, tc.token)
		if code != tc.want {
			t.Errorf("admin GET %s = %d, want %d", tc.path, code, tc.want)
		}
		if strings.Contains(string(body), "agentcc_uptime_seconds ") != (tc.want == http.StatusOK) {
			t.Errorf("admin GET %s returned unexpected metrics content", tc.path)
		}
		if strings.Contains(string(body), scrape) {
			t.Error("response disclosed the metrics token")
		}
	}
	if w := r7SwDo(srv, "GET", "/scrape", "", scrape); w.Code != http.StatusNotFound {
		t.Errorf("public GET /scrape = %d, want 404", w.Code)
	}
}

func TestDedicatedAdminListenerServesRouteStubAdminRoutes(t *testing.T) {
	srv, publicURL, adminURL := startGatewayWithAdminListener(t, "127.0.0.1:0")

	// Managed stub routes register on adminRouter and return managed_models_disabled
	// (not not_found) with a valid admin token, and 401 without one.
	for _, tc := range []struct {
		method string
		path   string
	}{
		{http.MethodGet, "/-/orgs/org-1/credits"},
		{http.MethodGet, "/-/catalog"},
		{http.MethodDelete, "/-/orgs/org-1/credits/pause"},
	} {
		code, body := doAdminTestRequest(t, tc.method, adminURL+tc.path, srv.cfg.Admin.Token)
		if code != http.StatusNotFound || !strings.Contains(string(body), `"code":"managed_models_disabled"`) {
			t.Errorf("admin %s %s = %d (body=%s), want 404 managed_models_disabled", tc.method, tc.path, code, string(body))
		}

		unauthCode, _ := doAdminTestRequest(t, tc.method, adminURL+tc.path, "")
		if unauthCode != http.StatusUnauthorized {
			t.Errorf("admin %s %s without token = %d, want 401", tc.method, tc.path, unauthCode)
		}

		pubCode, pubBody := doAdminTestRequest(t, tc.method, publicURL+tc.path, srv.cfg.Admin.Token)
		if pubCode != http.StatusNotFound || !strings.Contains(string(pubBody), `"code":"not_found"`) {
			t.Errorf("public %s %s = %d (body=%s), want 404 not_found", tc.method, tc.path, pubCode, string(pubBody))
		}
	}

	// Non-managed admin stub routes are served on adminRouter and absent from publicURL.
	for _, tc := range []struct {
		method     string
		path       string
		wantStatus int
	}{
		{http.MethodGet, "/-/capabilities", http.StatusOK},
		{http.MethodGet, "/-/orgs/org-1/catalog/access", http.StatusOK},
		{http.MethodGet, "/-/orgs/org-1/caps/daily", http.StatusBadRequest},
		{http.MethodPost, "/-/orgs/org-1/alerting/channels/test", http.StatusBadRequest},
		{http.MethodDelete, "/-/orgs/org-1/stored-content", http.StatusOK},
		{http.MethodPost, "/-/orgs/org-1/stored-content/resume", http.StatusOK},
	} {
		code, body := doAdminTestRequest(t, tc.method, adminURL+tc.path, srv.cfg.Admin.Token)
		if code != tc.wantStatus {
			t.Errorf("admin %s %s = %d (body=%s), want %d", tc.method, tc.path, code, string(body), tc.wantStatus)
		}
		if strings.Contains(string(body), `"code":"not_found"`) {
			t.Errorf("admin %s %s returned not_found: %s", tc.method, tc.path, string(body))
		}

		pubCode, pubBody := doAdminTestRequest(t, tc.method, publicURL+tc.path, srv.cfg.Admin.Token)
		if pubCode != http.StatusNotFound || !strings.Contains(string(pubBody), `"code":"not_found"`) {
			t.Errorf("public %s %s = %d (body=%s), want 404 not_found", tc.method, tc.path, pubCode, string(pubBody))
		}
	}

	// Data-plane routes from mixed stubs stay on publicURL and are not mounted on adminURL.
	for _, path := range []string{"/v1/capabilities", "/v1/models"} {
		pubCode, pubBody := doAdminTestRequest(t, http.MethodGet, publicURL+path, "")
		if pubCode != http.StatusOK {
			t.Errorf("public GET %s = %d (body=%s), want 200", path, pubCode, string(pubBody))
		}
		adminCode, adminBody := doAdminTestRequest(t, http.MethodGet, adminURL+path, srv.cfg.Admin.Token)
		if adminCode != http.StatusNotFound || !strings.Contains(string(adminBody), `"code":"not_found"`) {
			t.Errorf("admin GET %s = %d (body=%s), want 404 not_found", path, adminCode, string(adminBody))
		}
	}
}
