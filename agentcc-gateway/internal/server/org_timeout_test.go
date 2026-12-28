package server

import (
	"bytes"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	orgTimeoutOrgID = "org-timeouts"
	orgTimeoutKey   = "sk-agentcc-org-timeout-test"
)

// orgTimeoutKeys is one API key that belongs to orgTimeoutOrgID.
func orgTimeoutKeys() []config.AuthKeyConfig {
	return []config.AuthKeyConfig{{
		Name:     "org-user",
		Key:      orgTimeoutKey,
		Owner:    "user",
		KeyType:  "byok",
		Metadata: map[string]string{"org_id": orgTimeoutOrgID},
	}}
}

func TestResolveTimeout_OrgModelTimeout(t *testing.T) {
	const bearer = "Bearer " + orgTimeoutKey
	// config.yaml gives gpt-4o 120s and the server default is 60s.
	const fromConfigFile = 120 * time.Second

	tests := []struct {
		name        string
		orgTimeouts map[string]string // nil: the org has no routing config
		authHeader  string
		headers     map[string]string
		want        time.Duration
	}{
		{"the org's timeout for the model beats config.yaml", map[string]string{"gpt-4o": "45s"}, bearer, nil, 45 * time.Second},
		{"a request header beats the org's timeout", map[string]string{"gpt-4o": "45s"}, bearer, map[string]string{"x-agentcc-timeout": "30s"}, 30 * time.Second},
		{"the milliseconds header is honoured on this path", map[string]string{"gpt-4o": "45s"}, bearer, map[string]string{"x-agentcc-request-timeout": "5000"}, 5 * time.Second},
		{"a header that does not parse leaves the org's timeout", map[string]string{"gpt-4o": "45s"}, bearer, map[string]string{"x-agentcc-timeout": "30"}, 45 * time.Second},
		{"an org timeout for another model does not apply", map[string]string{"o1": "300s"}, bearer, nil, fromConfigFile},
		{"an org timeout that is not a duration is ignored", map[string]string{"gpt-4o": "soon"}, bearer, nil, fromConfigFile},
		{"a zero org timeout is ignored", map[string]string{"gpt-4o": "0s"}, bearer, nil, fromConfigFile},
		{"an org with no routing config falls through", nil, bearer, nil, fromConfigFile},
		{"a key that is not in the store gets no org timeout", map[string]string{"gpt-4o": "45s"}, "Bearer sk-agentcc-unknown", nil, fromConfigFile},
		{"a request with no key gets no org timeout", map[string]string{"gpt-4o": "45s"}, "", nil, fromConfigFile},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			orgCfg := &tenant.OrgConfig{}
			if tt.orgTimeouts != nil {
				orgCfg.Routing = &tenant.RoutingConfig{ModelTimeouts: tt.orgTimeouts}
			}
			tenantStore := tenant.NewStore()
			tenantStore.Set(orgTimeoutOrgID, orgCfg)

			h := &Handlers{
				defaultTimeout: 60 * time.Second,
				keyStore:       authpkg.NewKeyStore(config.AuthConfig{Enabled: true, Keys: orgTimeoutKeys()}),
				tenantStore:    tenantStore,
			}
			mt := map[string]time.Duration{"gpt-4o": fromConfigFile}
			h.modelTimeouts.Store(&mt)

			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Model = "gpt-4o"
			if tt.authHeader != "" {
				rc.Metadata["authorization"] = tt.authHeader
			}
			r := httptest.NewRequest("POST", "/v1/chat/completions", nil)
			for k, v := range tt.headers {
				r.Header.Set(k, v)
			}

			if got := h.resolveTimeout(rc, r); got != tt.want {
				t.Errorf("resolveTimeout = %v, want %v", got, tt.want)
			}
			// The handler applies org overrides after this call; resolving
			// the timeout must not do that work early.
			if _, wrote := rc.Metadata[tenant.MetadataKeyOrgID]; wrote {
				t.Error("resolveTimeout wrote the org id to the request context")
			}
		})
	}
}

// The org's model timeout must reach a real request: a key that belongs to the
// org, through the whole handler, with config.yaml saying something else.
func TestChatCompletion_OrgModelTimeoutApplies(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = orgTimeoutKeys()
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL:   mock.URL,
		APIKey:    "platform-openai-key",
		APIFormat: "openai",
		Models:    []string{"gpt-4o"},
	}
	cfg.Routing.ModelTimeouts = map[string]time.Duration{"gpt-4o": 90 * time.Second}

	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	tenantStore := tenant.NewStore()
	tenantStore.Set(orgTimeoutOrgID, &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"openai": {Enabled: true, APIKey: "org-openai-key", Models: []string{"gpt-4o"}},
		},
		Routing: &tenant.RoutingConfig{ModelTimeouts: map[string]string{"gpt-4o": "45s"}},
	})
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), tenantStore, nil)
	srv.ready.Store(true)

	appliedTimeoutMs := func(t *testing.T, model string, headers map[string]string) string {
		t.Helper()
		body := `{"model":"` + model + `","messages":[{"role":"user","content":"Hello"}]}`
		req := httptest.NewRequest("POST", "/v1/chat/completions", bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer "+orgTimeoutKey)
		for k, v := range headers {
			req.Header.Set(k, v)
		}
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		if w.Code != 200 {
			t.Fatalf("status = %d, want 200. Body: %s", w.Code, w.Body.String())
		}
		return w.Header().Get("x-agentcc-timeout-ms")
	}

	if got := appliedTimeoutMs(t, "gpt-4o", nil); got != "45000" {
		t.Errorf("x-agentcc-timeout-ms = %q, want 45000 (the org's timeout, not config.yaml's 90s)", got)
	}
	if got := appliedTimeoutMs(t, "gpt-4o", map[string]string{"x-agentcc-request-timeout": "5000"}); got != "5000" {
		t.Errorf("x-agentcc-timeout-ms = %q, want 5000 (the milliseconds header)", got)
	}
	if got := appliedTimeoutMs(t, "gpt-4o", map[string]string{"x-agentcc-timeout": "20s"}); got != "20000" {
		t.Errorf("x-agentcc-timeout-ms = %q, want 20000 (the duration header)", got)
	}
	if got := appliedTimeoutMs(t, "openai/gpt-4o", nil); got != "45000" {
		t.Errorf("x-agentcc-timeout-ms = %q for the model named with its provider, want 45000 as for its plain name", got)
	}
}

// A timeout is saved under one name of a model, and a request may use the
// other: "gpt-4o" or "openai/gpt-4o".
func TestModelTimeoutCoversTheModelNamedWithItsProvider(t *testing.T) {
	registry, err := providers.NewRegistry(&config.Config{Providers: map[string]config.ProviderConfig{
		"platform": {BaseURL: "http://127.0.0.1:1", APIKey: "k", APIFormat: "openai", Models: []string{"gpt-4o"}},
		"deepseek": {BaseURL: "http://127.0.0.1:1", APIKey: "k", APIFormat: "openai", Models: []string{"writer"}},
		"hub":      {BaseURL: "http://127.0.0.1:1", APIKey: "k", APIFormat: "openai", Models: []string{"platform/special"}},
	}})
	if err != nil {
		t.Fatal(err)
	}
	h := &Handlers{registry: registry, defaultTimeout: time.Minute}
	node := map[string]time.Duration{"gpt-4o": 2 * time.Minute, "reader": 3 * time.Minute}
	h.modelTimeouts.Store(&node)
	org := func(timeouts map[string]string) *tenant.OrgConfig {
		return &tenant.OrgConfig{
			Providers: map[string]*tenant.ProviderConfig{
				"own":    {Enabled: true, APIKey: "k", Models: []string{"writer", "gpt-4o", "reader"}},
				"router": {Enabled: true, APIKey: "k", Models: []string{"deepseek/writer", "deepseek/reader", "mistral/writer"}},
			},
			Routing: &tenant.RoutingConfig{ModelTimeouts: timeouts},
		}
	}

	for _, tt := range []struct {
		name, model string
		timeouts    map[string]string
		want        time.Duration
	}{
		{"the org's provider", "own/writer", map[string]string{"writer": "15m"}, 15 * time.Minute},
		{"the org's provider in another case", "Own/writer", map[string]string{"writer": "15m"}, 15 * time.Minute},
		{"the gateway's provider", "platform/gpt-4o", map[string]string{"gpt-4o": "15m"}, 15 * time.Minute},
		{"the whole id wins", "own/writer", map[string]string{"writer": "15m", "own/writer": "5m"}, 5 * time.Minute},
		{"a bad value under the whole id leaves the plain name's", "own/writer", map[string]string{"writer": "15m", "own/writer": "soon"}, 15 * time.Minute},
		{"a model whose own name has a slash is another model", "mistral/writer", map[string]string{"writer": "15m"}, time.Minute},
		{"also when the gateway has a provider of that name", "deepseek/writer", map[string]string{"writer": "15m"}, time.Minute},
		{"also for config.yaml's timeout", "deepseek/reader", nil, time.Minute},
		{"also when another provider of the gateway lists the whole name", "platform/special", map[string]string{"special": "15m"}, time.Minute},
		{"such a model named with its provider", "router/deepseek/writer", map[string]string{"deepseek/writer": "15m"}, 15 * time.Minute},
		{"config.yaml's timeout, when the org has none", "platform/gpt-4o", nil, 2 * time.Minute},
		{"config.yaml's timeout for the org's provider", "own/reader", nil, 3 * time.Minute},
	} {
		t.Run(tt.name, func(t *testing.T) {
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Model = tt.model
			orgCfg := org(tt.timeouts)
			r := httptest.NewRequest("POST", "/v1/chat/completions", nil)
			if got := h.requestTimeoutFor(rc, r, orgCfg); got != tt.want {
				t.Errorf("the request's timeout = %v, want %v", got, tt.want)
			}
			got, configured := h.resolveModelTimeoutFor(orgCfg, tt.model, 0)
			if configured != (tt.want != time.Minute) || (configured && got != tt.want) {
				t.Errorf("one attempt's timeout = %v (configured %v), want %v", got, configured, tt.want)
			}
		})
	}
}

// Which timeout really ends a call: the one of the model that the caller, or the
// fallback chain, asked for. The provider answers after 400 ms.
func TestAttemptRunsToTheTimeoutOfTheModelItWasAskedFor(t *testing.T) {
	slow := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body bytes.Buffer
		_, _ = body.ReadFrom(r.Body)
		if strings.Contains(body.String(), "broken") {
			http.Error(w, `{"error":{"message":"down"}}`, http.StatusBadGateway)
			return
		}
		select {
		case <-time.After(400 * time.Millisecond):
		case <-r.Context().Done():
			return
		}
		if strings.Contains(body.String(), `"stream":true`) {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = w.Write([]byte("data: {\"id\":\"c\",\"object\":\"chat.completion.chunk\",\"model\":\"m\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"ok\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n"))
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"c","object":"chat.completion","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}`))
	}))
	defer slow.Close()

	for _, tt := range []struct {
		name, model string
		timeouts    map[string]string
		failover    bool
		want        int
	}{
		{"the plain name's covers the whole id", "own/writer", map[string]string{"writer": "50ms"}, false, http.StatusGatewayTimeout},
		{"a longer one for the whole id wins", "own/writer", map[string]string{"writer": "50ms", "own/writer": "5s"}, false, http.StatusOK},
		{"also with failover on", "own/writer", map[string]string{"writer": "50ms", "own/writer": "5s"}, true, http.StatusOK},
		{"a shorter one for the whole id wins", "own/writer", map[string]string{"writer": "5s", "own/writer": "50ms"}, false, http.StatusGatewayTimeout},
		{"the plain name keeps its own", "writer", map[string]string{"writer": "50ms", "own/writer": "5s"}, false, http.StatusGatewayTimeout},
		{"a name on the org's router is not cut", "openai/writer", map[string]string{"writer": "50ms"}, false, http.StatusOK},
		{"a fallback asked for by its whole id", "broken", map[string]string{"writer": "50ms", "own/writer": "5s"}, false, http.StatusOK},
	} {
		for _, stream := range []string{"false", "true"} {
			t.Run(tt.name+" stream="+stream, func(t *testing.T) {
				store := tenant.NewStore()
				orgCfg := &tenant.OrgConfig{
					Providers: map[string]*tenant.ProviderConfig{
						"own":    {Enabled: true, APIKey: "k", APIFormat: "openai", Models: []string{"writer", "broken"}},
						"router": {Enabled: true, APIKey: "k", APIFormat: "openai", Models: []string{"openai/writer"}},
					},
					Routing: &tenant.RoutingConfig{
						ModelTimeouts:   tt.timeouts,
						FallbackEnabled: true,
						ModelFallbacks:  map[string][]string{"broken": {"own/writer"}},
					},
				}
				if tt.failover {
					orgCfg.Routing.Failover = &tenant.FailoverConfig{Enabled: true, MaxAttempts: 2}
				}
				store.Set(orgTimeoutOrgID, orgCfg)
				cache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
					"own":    {BaseURL: slow.URL + "/v1", APIFormat: "openai"},
					"router": {BaseURL: slow.URL + "/v1", APIFormat: "openai"},
				}, false)
				cfg := config.DefaultConfig()
				cfg.Providers["openai"] = config.ProviderConfig{BaseURL: "http://127.0.0.1:1", APIKey: "k", APIFormat: "openai", Models: []string{"writer"}}
				registry, err := providers.NewRegistry(cfg)
				if err != nil {
					t.Fatal(err)
				}
				keys := authpkg.NewKeyStore(config.AuthConfig{Enabled: true, Keys: orgTimeoutKeys()})
				h := NewHandlers(registry, pipeline.NewEngine(authplugin.New(keys, true)), 1<<20, 20*time.Second, 30*time.Second,
					nil, nil, nil,
					routing.NewHealthMonitor(routing.NewLatencyTracker(0.2), routing.NewCircuitBreakerRegistry(config.CircuitBreakerConfig{}, nil)),
					nil, nil, nil, nil, config.StreamingGuardrailConfig{}, nil, store, cache, keys)
				req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
					strings.NewReader(`{"model":"`+tt.model+`","stream":`+stream+`,"messages":[{"role":"user","content":"hi"}]}`))
				req.Header.Set("Authorization", "Bearer "+orgTimeoutKey)
				rec := httptest.NewRecorder()
				h.ChatCompletion(rec, req)
				if rec.Code != tt.want {
					t.Errorf("status = %d, want %d; body=%s", rec.Code, tt.want, rec.Body.String())
				}
			})
		}
	}
}
