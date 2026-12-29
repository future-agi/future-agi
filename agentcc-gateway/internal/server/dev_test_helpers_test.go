package server

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func boolPtr(v bool) *bool { return &v }

const (
	responsesDiagnosticMarker    = "provider diagnostic text"
	responsesRateLimitDiagnostic = `{"code":"rate_limit_exceeded","message":"` + responsesDiagnosticMarker + `"}`
)

func testAdminBearerCheck(token string) adminBearerCheck {
	s := &Server{cfg: &config.Config{Admin: config.AdminConfig{Token: token}}}
	return s.matchAdminBearer
}

type chargeCapture struct {
	capturePlugin
	charge atomic.Value
}

func (p *chargeCapture) PostPriority() int { return 501 }
func (p *chargeCapture) ProcessResponse(ctx context.Context, rc *models.RequestContext) pipeline.PluginResult {
	p.charge.Store(rc.Metadata["cost"])
	return p.capturePlugin.ProcessResponse(ctx, rc)
}

func creditedAdaptiveServer(t *testing.T, cfg *config.Config) (*Server, *httptest.Server) {
	t.Helper()
	keys := auth.NewKeyStore(cfg.Auth)
	srv, gateway := adaptiveServer(t, cfg, authplugin.New(keys, true), credits.New(true, keys))
	srv.handlers.keyStore = keys
	return srv, gateway
}

type lockedFallbackWitness struct {
	mu    sync.Mutex
	calls []string
}

func (w *lockedFallbackWitness) snapshot() []string {
	w.mu.Lock()
	defer w.mu.Unlock()
	return append([]string(nil), w.calls...)
}

func lockedFallbackUpstream(t *testing.T, id string, witness *lockedFallbackWitness) *httptest.Server {
	t.Helper()
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1/chat/completions" || r.Method != http.MethodPost {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		var req struct {
			Model  string `json:"model"`
			Stream bool   `json:"stream"`
		}
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			t.Error(err)
			w.WriteHeader(400)
			return
		}
		witness.mu.Lock()
		witness.calls = append(witness.calls, fmt.Sprintf("%s:%s:%s", id, req.Model, r.Header.Get("Authorization")))
		witness.mu.Unlock()
		w.Header().Set("x-agentcc-provider-locked", "b")
		w.Header().Set("x-agentcc-provider", "b")
		w.Header().Set("Content-Type", "application/json")
		if req.Model == "primary-model" {
			w.WriteHeader(http.StatusServiceUnavailable)
			io.WriteString(w, `{"error":{"message":"synthetic primary unavailable","type":"server_error"}}`)
			return
		}
		if req.Stream {
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprintf(w, "data: {\"id\":\"synthetic\",\"model\":%q,\"choices\":[{\"index\":0,\"delta\":{\"content\":\"synthetic locked backup\"}}]}\n\ndata: [DONE]\n\n", req.Model)
			return
		}
		fmt.Fprintf(w, `{"id":"synthetic","object":"chat.completion","model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":"synthetic locked backup"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`, req.Model)
	}))
	t.Cleanup(s.Close)
	return s
}

const (
	lockedFallbackInternalKey     = "synthetic-internal-probe"
	lockedFallbackManagedKey      = "synthetic-managed-probe"
	lockedFallbackEmptyManagedKey = "synthetic-managed-empty-probe"
)

func lockedFallbackConfig(a, b string, breaker bool) *config.Config {
	cfg := config.DefaultConfig()
	cfg.Providers = map[string]config.ProviderConfig{
		"a": {BaseURL: a, APIFormat: "openai", APIKey: "synthetic-operator-a", Models: []string{"primary-model"}},
		"b": {BaseURL: b, APIFormat: "openai", APIKey: "synthetic-operator-b", Models: []string{"backup-model"}},
	}
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Name: "synthetic-org", Key: "synthetic-org-probe", KeyType: "byok", Metadata: map[string]string{"org_id": "synthetic-org"}},
		{Name: "synthetic-internal", Key: lockedFallbackInternalKey, KeyType: "internal"},
		{Name: "synthetic-managed", Key: lockedFallbackManagedKey, KeyType: "managed", CreditBalance: 5, Metadata: map[string]string{"org_id": "synthetic-org"}},
		{Name: "synthetic-managed-empty", Key: lockedFallbackEmptyManagedKey, KeyType: "managed", Metadata: map[string]string{"org_id": "synthetic-org"}},
	}
	cfg.Routing = config.RoutingConfig{
		DefaultStrategy: "least-latency",
		Targets:         map[string][]config.RoutingTargetConfig{"primary-model": {{Provider: "a"}}},
		ModelFallbacks:  map[string][]string{"primary-model": {"backup-model"}},
		ProviderLock:    config.ProviderLockConfig{Enabled: true, AllowedProviders: []string{"a"}},
		Failover:        config.FailoverConfig{Enabled: true, MaxAttempts: 1},
		CircuitBreaker:  config.CircuitBreakerConfig{Enabled: breaker, FailureThreshold: 3, SuccessThreshold: 1, HalfOpenMaxProbes: 1, GateDirectCalls: true, Cooldown: time.Hour},
	}
	return cfg
}

func lockedFallbackServer(t *testing.T, cfg *config.Config, orgCfg *tenant.OrgConfig, orgBases map[string]config.ProviderConfig) (*Server, *httptest.Server) {
	t.Helper()
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	store := tenant.NewStore()
	store.Set("synthetic-org", orgCfg)
	keys := auth.NewKeyStore(cfg.Auth)
	engine := pipeline.NewEngine(authplugin.New(keys, true), credits.New(true, keys))
	srv := New(cfg, "", registry, engine, keys, nil, nil, nil, testModelDBPtr(), store, nil)
	if orgBases != nil {
		cache := providers.NewOrgProviderCache(orgBases, false)
		t.Cleanup(cache.EvictAll)
		srv.handlers.orgProviderCache = cache
	}
	srv.ready.Store(true)
	t.Cleanup(func() { srv.Shutdown(context.Background()) })
	gateway := httptest.NewServer(srv.httpServer.Handler)
	t.Cleanup(gateway.Close)
	return srv, gateway
}

func lockedFallbackRequest(t *testing.T, gateway *httptest.Server, stream bool, lock, spoof string, keys ...string) (int, string, http.Header) {
	t.Helper()
	body := map[string]any{"model": "primary-model", "stream": stream, "messages": []map[string]string{{"role": "user", "content": "synthetic probe"}}}
	metadata := map[string]string{"provider_locked": "true", "provider_lock_target": "b"}
	if spoof == "body" {
		body["metadata"] = metadata
	}
	encoded, err := json.Marshal(body)
	if err != nil {
		t.Fatal(err)
	}
	req, err := http.NewRequest(http.MethodPost, gateway.URL+"/v1/chat/completions", bytes.NewReader(encoded))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", "application/json")
	key := "synthetic-org-probe"
	if len(keys) > 0 {
		key = keys[0]
	}
	req.Header.Set("Authorization", "Bearer "+key)
	if lock != "" {
		req.Header.Set("x-agentcc-provider-lock", lock)
	}
	if spoof == "header" {
		req.Header.Set("x-agentcc-metadata", `{"provider_locked":"true","provider_lock_target":"b"}`)
	}
	client := gateway.Client()
	client.Timeout = 5 * time.Second
	resp, err := client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatal(err)
	}
	return resp.StatusCode, string(data), resp.Header
}
