package server

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	promplugin "github.com/futureagi/agentcc-gateway/internal/plugins/prometheus"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// metricsGateway serves the full handler chain with the auth and prometheus
// plugins, the key gate on, one key limited to the "mini" access group and
// one unrestricted key. The provider answers 200 for gpt-4o and 500 for
// gpt-4o-broken.
func metricsGateway(t *testing.T) (string, *Server, *metrics.Registry) {
	t.Helper()
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		w.Header().Set("Content-Type", "application/json")
		if strings.Contains(string(body), "gpt-4o-broken") {
			w.WriteHeader(http.StatusInternalServerError)
			io.WriteString(w, `{"error":{"message":"upstream exploded","type":"server_error"}}`)
			return
		}
		io.WriteString(w, `{"id":"c1","object":"chat.completion","model":"gpt-4o","choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`)
	}))
	t.Cleanup(upstream.Close)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{KeyType: "internal", Name: "open", Key: "sk-open"},
		{KeyType: "internal", Name: "grouped", Key: "sk-grouped", Metadata: map[string]string{"access_groups": "mini"}},
	}
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL: upstream.URL, APIKey: "test-key", APIFormat: "openai",
		Models: []string{"gpt-4o", "gpt-4o-mini", "gpt-4o-broken"},
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	ks := auth.NewKeyStore(cfg.Auth)
	reg := metrics.NewRegistry()
	engine := pipeline.NewEngine(authplugin.New(ks, true), promplugin.New(reg, true))
	srv := New(cfg, "", registry, engine, ks, nil, nil, reg, testModelDBPtr(), nil, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	srv.handlers.accessGroupChecker = routing.NewAccessGroupChecker(config.AccessGroupsConfig{
		"mini": {Models: []string{"gpt-4o-mini"}},
	})
	ts := httptest.NewServer(srv.httpServer.Handler)
	t.Cleanup(ts.Close)
	return ts.URL, srv, reg
}

func rejectionMetricsChatCall(t *testing.T, gateway, key, model string) int {
	t.Helper()
	req, _ := http.NewRequest(http.MethodPost, gateway+"/v1/chat/completions",
		strings.NewReader(`{"model":"`+model+`","messages":[{"role":"user","content":"hi"}]}`))
	req.Header.Set("Content-Type", "application/json")
	if key != "" {
		req.Header.Set("Authorization", "Bearer "+key)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	io.Copy(io.Discard, resp.Body)
	resp.Body.Close()
	return resp.StatusCode
}

func requireMetric(t *testing.T, out, line string) {
	t.Helper()
	if !strings.Contains(out, line+"\n") {
		t.Fatalf("missing %s in:\n%s", line, grepMetrics(out))
	}
}

func grepMetrics(out string) string {
	var kept []string
	for _, l := range strings.Split(out, "\n") {
		if strings.HasPrefix(l, promplugin.MetricRequestsTotal) || strings.HasPrefix(l, promplugin.MetricErrorsTotal) ||
			strings.HasPrefix(l, promplugin.MetricRejectedTotal) {
			kept = append(kept, l)
		}
	}
	return strings.Join(kept, "\n")
}

// A success, a provider failure and a key-gate refusal each count under the
// status the client got. The key-gate refusal never reaches the pipeline,
// so it also counts as a rejection.
func TestRequestCountersCarryStatusIncludingKeyGateRefusals(t *testing.T) {
	gw, _, reg := metricsGateway(t)

	if got := rejectionMetricsChatCall(t, gw, "sk-open", "gpt-4o"); got != http.StatusOK {
		t.Fatalf("allowed call status = %d, want 200", got)
	}
	if got := rejectionMetricsChatCall(t, gw, "sk-open", "gpt-4o-broken"); got != http.StatusBadGateway {
		t.Fatalf("failing provider status = %d, want 502", got)
	}
	if got := rejectionMetricsChatCall(t, gw, "", "gpt-4o"); got != http.StatusUnauthorized {
		t.Fatalf("no-key status = %d, want 401", got)
	}

	out := reg.Render()
	requireMetric(t, out, `agentcc_requests_total{model="gpt-4o",provider="openai",status="ok",status_class="2xx",status_code="200"} 1`)
	requireMetric(t, out, `agentcc_requests_total{model="gpt-4o-broken",provider="openai",status="error",status_class="5xx",status_code="502"} 1`)
	requireMetric(t, out, `agentcc_errors_total{model="gpt-4o-broken",provider="openai",status_class="5xx",status_code="502"} 1`)
	requireMetric(t, out, `agentcc_rejected_requests_total{reason="key_gate",status_class="4xx",status_code="401"} 1`)
	requireMetric(t, out, `agentcc_requests_total{model="",provider="",status="error",status_class="4xx",status_code="401"} 1`)
	requireMetric(t, out, `agentcc_errors_total{model="",provider="",status_class="4xx",status_code="401"} 1`)
}

// The handler's own access-group refusals (enforceAccessGroups,
// enforceQualifiedModelAccess) answer before the pipeline runs; each counts
// as a rejection and as a failed request for its model.
func TestAccessGroupRefusalsBeforeThePipelineAreCounted(t *testing.T) {
	_, srv, reg := metricsGateway(t)
	h := srv.handlers

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "gpt-4o"
	rc.Metadata["key_access_groups"] = "mini"
	w := httptest.NewRecorder()
	if h.enforceAccessGroups(w, httptest.NewRequest(http.MethodPost, "/v1/embeddings", nil), rc) {
		t.Fatal("access groups allowed a model outside the key's group")
	}
	if w.Code != http.StatusForbidden {
		t.Fatalf("access-group refusal status = %d, want 403", w.Code)
	}

	// A provider-qualified name the key's groups do not list.
	qualified := models.AcquireRequestContext()
	defer qualified.Release()
	qualified.Model = "openai/gpt-4o-mini/extra"
	qualified.Provider = "openai"
	qualified.Metadata["key_access_groups"] = "mini"
	w = httptest.NewRecorder()
	if h.enforceQualifiedModelAccess(w, context.Background(), qualified, nil, "openai/gpt-4o-mini/extra") {
		t.Fatal("a qualified name the key's groups do not list was allowed")
	}

	// A dry run of admission answers no caller and is not counted.
	dry := models.AcquireRequestContext()
	defer dry.Release()
	dry.Model = "gpt-4o"
	dry.Metadata["key_access_groups"] = "mini"
	dry.Flags.AdmissionDryRun = &models.AdmissionDryRun{}
	h.enforceAccessGroups(httptest.NewRecorder(), httptest.NewRequest(http.MethodPost, "/v1/embeddings", nil), dry)

	out := reg.Render()
	requireMetric(t, out, `agentcc_rejected_requests_total{reason="access_group",status_class="4xx",status_code="403"} 2`)
	requireMetric(t, out, `agentcc_requests_total{model="gpt-4o",provider="",status="error",status_class="4xx",status_code="403"} 1`)
	requireMetric(t, out, `agentcc_errors_total{model="openai/gpt-4o-mini/extra",provider="openai",status_class="4xx",status_code="403"} 1`)
}

// A route refusal (RequestFlags.RouteRefused) counts as a rejection once the
// prometheus plugin runs on it, as the logging plugin does today.
func TestRouteRefusalCountedByThePrometheusPlugin(t *testing.T) {
	_, srv, reg := metricsGateway(t)

	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Model = "gpt-4o"
	rc.Flags.RouteRefused = true
	rc.AddError(errModelNotAvailable("gpt-4o"))
	srv.handlers.engine.RunResponsePlugins(context.Background(), rc, "prometheus")

	out := reg.Render()
	requireMetric(t, out, `agentcc_rejected_requests_total{reason="route",status_class="4xx",status_code="403"} 1`)
	requireMetric(t, out, `agentcc_requests_total{model="gpt-4o",provider="",status="error",status_class="4xx",status_code="403"} 1`)
}
