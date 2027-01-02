package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// assistants.enabled and prometheus.path do what the
// config says.

const (
	r7SwAdmin = "r7-ops-switches-admin-token-0123456789abcdef0123456789ab"
	r7SwKey   = "sk-r7-ops-switches-internal"
)

// r7SwServer is a gateway whose openai provider is a counting upstream.
func r7SwServer(t *testing.T, reg *metrics.Registry, mutate func(*config.Config)) (*Server, *atomic.Int32) {
	t.Helper()
	var calls atomic.Int32
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		io.Copy(io.Discard, r.Body)
		// The registry's start-up connectivity check (GET /v1/models, with
		// the configured key) is not a call any switch lets through.
		if r.Method != http.MethodGet || r.URL.Path != "/v1/models" {
			calls.Add(1)
		}
		w.Header().Set("Content-Type", "application/json")
		io.WriteString(w, `{"id":"asst_1","object":"assistant","data":[]}`)
	}))
	t.Cleanup(up.Close)
	cfg := config.DefaultConfig()
	cfg.Admin.Token = r7SwAdmin
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "internal", Key: r7SwKey, Owner: "t", KeyType: "internal"}}
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "fake-operator-key", APIFormat: "openai", Models: []string{"gpt-4o"}}
	if mutate != nil {
		mutate(cfg)
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	keyStore := auth.NewKeyStore(cfg.Auth)
	srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keyStore, true)), keyStore, nil, nil, reg, testModelDBPtr(), tenant.NewStore(), nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv, &calls
}

func r7SwDo(srv *Server, method, path, body, key string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(method, path, strings.NewReader(body))
	if body != "" {
		req.Header.Set("Content-Type", "application/json")
	}
	if key != "" {
		req.Header.Set("Authorization", "Bearer "+key)
	}
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	return w
}

// r7AssistantRoutes is one request per registered assistants, threads and
// vector stores route.
var r7AssistantRoutes = []struct{ method, path, body string }{
	{"POST", "/v1/assistants", `{"model":"gpt-4o"}`},
	{"GET", "/v1/assistants", ""},
	{"GET", "/v1/assistants/asst_1", ""},
	{"POST", "/v1/assistants/asst_1", `{"name":"x"}`},
	{"DELETE", "/v1/assistants/asst_1", ""},
	{"POST", "/v1/threads", `{}`},
	{"POST", "/v1/threads/runs", `{"assistant_id":"asst_1"}`},
	{"GET", "/v1/threads/thread_1", ""},
	{"POST", "/v1/threads/thread_1", `{}`},
	{"DELETE", "/v1/threads/thread_1", ""},
	{"POST", "/v1/threads/thread_1/messages", `{"role":"user","content":"hi"}`},
	{"GET", "/v1/threads/thread_1/messages", ""},
	{"GET", "/v1/threads/thread_1/messages/msg_1", ""},
	{"POST", "/v1/threads/thread_1/messages/msg_1", `{}`},
	{"DELETE", "/v1/threads/thread_1/messages/msg_1", ""},
	{"POST", "/v1/threads/thread_1/runs", `{"assistant_id":"asst_1"}`},
	{"GET", "/v1/threads/thread_1/runs", ""},
	{"POST", "/v1/threads/thread_1/runs/run_1/cancel", ""},
	{"POST", "/v1/threads/thread_1/runs/run_1/submit_tool_outputs", `{"tool_outputs":[]}`},
	{"GET", "/v1/threads/thread_1/runs/run_1", ""},
	{"POST", "/v1/threads/thread_1/runs/run_1", `{}`},
	{"GET", "/v1/threads/thread_1/runs/run_1/steps", ""},
	{"GET", "/v1/threads/thread_1/runs/run_1/steps/step_1", ""},
	{"POST", "/v1/vector_stores", `{"name":"vs"}`},
	{"GET", "/v1/vector_stores", ""},
	{"POST", "/v1/vector_stores/vs_1/search", `{"query":"q"}`},
	{"POST", "/v1/vector_stores/vs_1/files", `{"file_id":"file_1"}`},
	{"GET", "/v1/vector_stores/vs_1/files", ""},
	{"DELETE", "/v1/vector_stores/vs_1/files/file_1", ""},
	{"POST", "/v1/vector_stores/vs_1/file_batches", `{"file_ids":["file_1"]}`},
	{"GET", "/v1/vector_stores/vs_1", ""},
	{"POST", "/v1/vector_stores/vs_1", `{}`},
	{"DELETE", "/v1/vector_stores/vs_1", ""},
}

// TestR7AssistantsSwitch: with assistants.enabled false every assistants,
// threads and vector stores route answers 404 naming the switch and nothing
// reaches the provider; with it true (the default) they proxy as before.
func TestR7AssistantsSwitch(t *testing.T) {
	srv, calls := r7SwServer(t, nil, func(c *config.Config) { c.Assistants.Enabled = false })
	for _, rt := range r7AssistantRoutes {
		w := r7SwDo(srv, rt.method, rt.path, rt.body, r7SwKey)
		if w.Code != http.StatusNotFound || !strings.Contains(w.Body.String(), "assistants.enabled") {
			t.Errorf("assistants.enabled false: %s %s -> %d %s; want 404 naming assistants.enabled", rt.method, rt.path, w.Code, w.Body.String())
		}
	}
	if n := calls.Load(); n != 0 {
		t.Errorf("assistants.enabled false: %d upstream call(s), want 0", n)
	}

	srv, calls = r7SwServer(t, nil, nil)
	w := r7SwDo(srv, "POST", "/v1/assistants", `{"model":"gpt-4o"}`, r7SwKey)
	if w.Code != http.StatusOK || calls.Load() != 1 {
		t.Errorf("assistants.enabled true (default): POST /v1/assistants -> %d %s, %d upstream call(s); want 200 and 1", w.Code, w.Body.String(), calls.Load())
	}
}

// TestR7PrometheusPath: prometheus.path moves the metrics endpoint (admin
// token as before); unset keeps /-/metrics.
func TestR7PrometheusPath(t *testing.T) {
	srv, _ := r7SwServer(t, metrics.NewRegistry(), func(c *config.Config) {
		c.Prometheus.Enabled = true
		c.Prometheus.Path = "/metrics-custom"
	})
	if w := r7SwDo(srv, "GET", "/metrics-custom", "", r7SwAdmin); w.Code != http.StatusOK {
		t.Errorf("prometheus.path /metrics-custom: GET /metrics-custom -> %d %s; want 200", w.Code, w.Body.String())
	}
	if w := r7SwDo(srv, "GET", "/metrics-custom", "", ""); w.Code != http.StatusUnauthorized {
		t.Errorf("prometheus.path /metrics-custom without the admin token -> %d; want 401", w.Code)
	}
	if w := r7SwDo(srv, "GET", "/-/metrics", "", r7SwAdmin); w.Code != http.StatusNotFound {
		t.Errorf("prometheus.path /metrics-custom: GET /-/metrics -> %d; want 404", w.Code)
	}

	srv, _ = r7SwServer(t, metrics.NewRegistry(), func(c *config.Config) {
		c.Prometheus.Enabled = true
		c.Prometheus.Path = "metrics-no-slash"
	})
	if w := r7SwDo(srv, "GET", "/metrics-no-slash", "", r7SwAdmin); w.Code != http.StatusOK {
		t.Errorf("prometheus.path without a leading slash: GET /metrics-no-slash -> %d; want 200", w.Code)
	}

	srv, _ = r7SwServer(t, metrics.NewRegistry(), func(c *config.Config) { c.Prometheus.Enabled = true })
	if w := r7SwDo(srv, "GET", "/-/metrics", "", r7SwAdmin); w.Code != http.StatusOK {
		t.Errorf("prometheus.path unset: GET /-/metrics -> %d; want 200", w.Code)
	}
}

func TestMetricsTokenScope(t *testing.T) {
	const scrape = "synthetic-scraper-token-0123456789abcdef"
	const previous = "previous-admin-for-rotation-0123456789abcdef"
	t.Setenv("AGENTCC_METRICS_TOKEN", scrape)
	cfg, err := config.Load("")
	if err != nil {
		t.Fatal(err)
	}
	srv, calls := r7SwServer(t, metrics.NewRegistry(), func(c *config.Config) {
		c.Prometheus = cfg.Prometheus
		c.Prometheus.Enabled = true
		c.Admin.PreviousToken = previous
	})
	for _, tc := range []struct {
		name, path, token string
		want              int
	}{
		{"scraper", "/-/metrics", scrape, http.StatusOK},
		{"admin", "/-/metrics", r7SwAdmin, http.StatusOK},
		{"previous admin", "/-/metrics", previous, http.StatusOK},
		{"missing", "/-/metrics", "", http.StatusUnauthorized},
		{"wrong", "/-/metrics", scrape + "x", http.StatusUnauthorized},
		{"API key", "/-/metrics", r7SwKey, http.StatusUnauthorized},
		{"config", "/-/config", scrape, http.StatusUnauthorized},
		{"keys", "/-/keys", scrape, http.StatusUnauthorized},
		{"telemetry", "/-/telemetry-drops", scrape, http.StatusUnauthorized},
		{"data plane", "/v1/models", scrape, http.StatusUnauthorized},
		{"admin config", "/-/config", r7SwAdmin, http.StatusOK},
	} {
		t.Run(tc.name, func(t *testing.T) {
			w := r7SwDo(srv, http.MethodGet, tc.path, "", tc.token)
			if w.Code != tc.want {
				t.Errorf("GET %s = %d, want %d", tc.path, w.Code, tc.want)
			}
			if tc.path == "/-/metrics" && tc.want == http.StatusOK && !strings.Contains(w.Body.String(), "agentcc_uptime_seconds ") {
				t.Error("missing Prometheus uptime metric")
			}
			if strings.Contains(w.Body.String(), scrape) {
				t.Error("response disclosed the metrics token")
			}
		})
	}
	if calls.Load() != 0 {
		t.Error("unexpected provider call")
	}

	// Retiring the scraper and previous admin must take effect on reload.
	base := srv.currentConfig()
	next := *base
	next.Prometheus.Token = ""
	next.Admin.PreviousToken = ""
	if err := srv.applyReload(base, &next); err != nil {
		t.Fatal(err)
	}
	for _, token := range []string{scrape, previous, ""} {
		if w := r7SwDo(srv, "GET", "/-/metrics", "", token); w.Code != http.StatusUnauthorized {
			t.Errorf("retired or missing bearer after reload = %d, want 401", w.Code)
		}
	}
	if w := r7SwDo(srv, "GET", "/-/metrics", "", r7SwAdmin); w.Code != http.StatusOK {
		t.Errorf("current admin after reload = %d, want 200", w.Code)
	}
}
