package server

import (
	"bytes"
	"net/http"
	"net/http/httptest"
	"slices"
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

// A chain is saved under one name of a model, and a request may use the
// other: "writer" or "own/writer".
func TestFallbackChainCoversTheModelNamedWithItsProvider(t *testing.T) {
	registry, err := providers.NewRegistry(&config.Config{Providers: map[string]config.ProviderConfig{
		"platform": {BaseURL: "http://127.0.0.1:1", APIKey: "k", APIFormat: "openai", Models: []string{"gpt-4o"}},
		"deepseek": {BaseURL: "http://127.0.0.1:1", APIKey: "k", APIFormat: "openai", Models: []string{"writer"}},
		"own":      {BaseURL: "http://127.0.0.1:1", APIKey: "k", APIFormat: "openai", Models: []string{"other"}},
	}, Routing: config.RoutingConfig{Targets: map[string][]config.RoutingTargetConfig{
		"platform/pooled": {{Provider: "platform", ModelOverride: "gpt-4o"}, {Provider: "deepseek", ModelOverride: "writer"}},
	}}})
	if err != nil {
		t.Fatal(err)
	}
	store := tenant.NewStore()
	store.Set("org", &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"own":    {Enabled: true, APIKey: "k", Models: []string{"writer"}},
		"router": {Enabled: true, APIKey: "k", Models: []string{"deepseek/writer", "mistral/writer"}},
	}})
	h := &Handlers{registry: registry, tenantStore: store}

	for _, tt := range []struct {
		name, requested, hop string
		org, node            map[string][]string
		want                 []string
	}{
		{"the org's provider", "own/writer", "own/writer", map[string][]string{"writer": {"spare"}}, nil, []string{"spare"}},
		{"the org's provider in another case", "Own/writer", "Own/writer", map[string][]string{"writer": {"spare"}}, nil, []string{"spare"}},
		{"the gateway's provider", "platform/gpt-4o", "gpt-4o-2024", map[string][]string{"gpt-4o": {"spare"}}, nil, []string{"spare"}},
		{"a route that renamed the model", "fast", "own/writer", map[string][]string{"writer": {"spare"}}, nil, []string{"spare"}},
		{"the whole id wins", "own/writer", "own/writer", map[string][]string{"writer": {"spare"}, "own/writer": {"first"}}, nil, []string{"first"}},
		{"an empty chain under the whole id means none", "own/writer", "own/writer", map[string][]string{"writer": {"spare"}, "own/writer": nil}, nil, nil},
		{"with a routing suffix", "own/writer:nitro", "own/writer", map[string][]string{"writer": {"spare"}}, nil, []string{"spare"}},
		{"a chain that names the request's own model", "own/writer", "own/writer", map[string][]string{"writer": {"own/writer", "spare"}}, nil, []string{"spare"}},
		{"a model whose own name has a slash is another model", "mistral/writer", "mistral/writer", map[string][]string{"writer": {"spare"}}, nil, nil},
		{"also when the gateway has a provider of that name", "deepseek/writer", "deepseek/writer", map[string][]string{"writer": {"spare"}}, nil, nil},
		{"such a model named with its provider", "router/deepseek/writer", "router/deepseek/writer", map[string][]string{"deepseek/writer": {"spare"}}, nil, []string{"spare"}},
		{"a model the gateway routes under its whole name", "platform/pooled", "platform/pooled", map[string][]string{"pooled": {"spare"}}, nil, nil},
		{"another model's chain", "own/writer", "own/writer", map[string][]string{"reader": {"spare"}}, nil, nil},
		{"a chain saved with the provider in another case", "own/writer", "own/writer", map[string][]string{"Own/writer": {"spare"}}, nil, []string{"spare"}},
		{"a request with the provider in another case", "OWN/writer", "OWN/writer", map[string][]string{"own/writer": {"spare"}}, nil, []string{"spare"}},
		{"the case as written wins", "own/writer", "own/writer", map[string][]string{"OWN/writer": {"other"}, "own/writer": {"spare"}}, nil, []string{"spare"}},
		{"also as the first attempt is sent", "OWN/writer", "own/writer", map[string][]string{"Own/writer": {"other"}, "own/writer": {"spare"}}, nil, []string{"spare"}},
		{"in any case before the plain name", "own/writer", "own/writer", map[string][]string{"Own/writer": {"first"}, "writer": {"spare"}}, nil, []string{"first"}},
		{"an empty chain in another case means none", "own/writer", "own/writer", map[string][]string{"Own/writer": nil, "writer": {"spare"}}, nil, nil},
		{"the model in another case is another model", "own/writer", "own/writer", map[string][]string{"own/Writer": {"spare"}}, nil, nil},
		{"a model's own first part in another case is another model", "mistral/writer", "mistral/writer", map[string][]string{"Mistral/writer": {"spare"}}, nil, nil},
		{"config.yaml's chain with the provider in another case", "platform/gpt-4o", "platform/gpt-4o", nil, map[string][]string{"Platform/gpt-4o": {"spare"}}, []string{"spare"}},
		{"config.yaml's chain, when the org has none", "platform/gpt-4o", "platform/gpt-4o", nil, map[string][]string{"gpt-4o": {"spare"}}, []string{"spare"}},
		{"config.yaml's chain is not added to the org's", "own/writer", "own/writer", map[string][]string{"reader": {"spare"}}, map[string][]string{"writer": {"node"}}, nil},
	} {
		t.Run(tt.name, func(t *testing.T) {
			h.modelFallbacks.Store(nil)
			if tt.node != nil {
				h.modelFallbacks.Store(routing.NewModelFallbacks(tt.node))
			}
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Metadata["org_id"] = "org"
			rc.Model = tt.requested
			rc.Request = &models.ChatCompletionRequest{Model: tt.hop}
			rc.OrgModelFallbacks = tt.org
			h.fixFallbackRoute(rc)
			if got := h.effectiveFallbackPlan(rc, rc.FallbackRoute()); !slices.Equal(got, tt.want) {
				t.Errorf("plan = %v, want %v", got, tt.want)
			}
		})
	}
}

// The two ways a provider fails before it answers: its host does not resolve,
// so it cannot be built, and it answers with an error.
func TestModelFallbackServesTheModelNamedWithItsProvider(t *testing.T) {
	broken := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		http.Error(w, `{"error":{"message":"down"}}`, http.StatusBadGateway)
	}))
	defer broken.Close()
	healthy := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body bytes.Buffer
		_, _ = body.ReadFrom(r.Body)
		if strings.Contains(body.String(), `"stream":true`) {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = w.Write([]byte("data: {\"id\":\"c\",\"object\":\"chat.completion.chunk\",\"model\":\"spare-mini\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"ok\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n"))
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"id":"c","object":"chat.completion","model":"spare-mini","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}`))
	}))
	defer healthy.Close()

	store := tenant.NewStore()
	store.Set("org", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"gone":   {Enabled: true, APIKey: "k", BaseURL: "https://nonexistent.invalid/v1", APIFormat: "openai", Models: []string{"gone-mini"}},
			"broken": {Enabled: true, APIKey: "k", APIFormat: "openai", Models: []string{"broken-mini"}},
			"spare":  {Enabled: true, APIKey: "k", APIFormat: "openai", Models: []string{"spare-mini"}},
		},
		Routing: &tenant.RoutingConfig{
			FallbackEnabled: true,
			ModelFallbacks:  map[string][]string{"gone-mini": {"spare-mini"}, "broken-mini": {"spare-mini"}},
		},
	})
	cache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"broken": {BaseURL: broken.URL + "/v1", APIFormat: "openai"},
		"spare":  {BaseURL: healthy.URL + "/v1", APIFormat: "openai"},
	}, false)
	keys := authpkg.NewKeyStore(config.AuthConfig{Enabled: true})
	key, raw := keys.Create("key", "owner", nil, nil, map[string]string{"org_id": "org"}, "off")
	key.KeyType = "byok"
	registry, err := providers.NewRegistry(config.DefaultConfig())
	if err != nil {
		t.Fatal(err)
	}
	h := NewHandlers(registry, pipeline.NewEngine(authplugin.New(keys, true)), 1<<20, 5*time.Second, 10*time.Second,
		nil, nil, nil,
		routing.NewHealthMonitor(routing.NewLatencyTracker(0.2), routing.NewCircuitBreakerRegistry(config.CircuitBreakerConfig{}, nil)),
		nil, nil, nil, nil, config.StreamingGuardrailConfig{}, nil, store, cache, keys)

	for _, model := range []string{"gone-mini", "gone/gone-mini", "broken-mini", "broken/broken-mini"} {
		for _, stream := range []string{"false", "true"} {
			t.Run(model+" stream="+stream, func(t *testing.T) {
				req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions",
					strings.NewReader(`{"model":"`+model+`","stream":`+stream+`,"messages":[{"role":"user","content":"hi"}]}`))
				req.Header.Set("Authorization", "Bearer "+raw)
				rec := httptest.NewRecorder()
				h.ChatCompletion(rec, req)
				if rec.Code != http.StatusOK {
					t.Fatalf("status = %d, want 200 from the fallback; body=%s", rec.Code, rec.Body.String())
				}
				if got := rec.Header().Get("x-agentcc-fallback-used"); got != "true" {
					t.Errorf("x-agentcc-fallback-used = %q, want true", got)
				}
				if got := rec.Header().Get("x-agentcc-provider"); got != "spare" {
					t.Errorf("x-agentcc-provider = %q, want spare", got)
				}
			})
		}
	}
}

// Resolution asks for "main/writer:nitro" first and for "main/writer" next. The
// chain of "writer" must not answer in between: the provider may be healthy.
func TestARoutingSuffixKeepsTheProviderTheRequestNames(t *testing.T) {
	var calls []string
	serve := func(name string) config.ProviderConfig {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Method != http.MethodPost {
				return // the gateway warms the connection
			}
			calls = append(calls, name)
			var body bytes.Buffer
			_, _ = body.ReadFrom(r.Body)
			if strings.Contains(body.String(), `"stream":true`) {
				w.Header().Set("Content-Type", "text/event-stream")
				_, _ = w.Write([]byte("data: {\"id\":\"c\",\"object\":\"chat.completion.chunk\",\"model\":\"m\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"ok\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n"))
				return
			}
			w.Header().Set("Content-Type", "application/json")
			_, _ = w.Write([]byte(`{"id":"c","object":"chat.completion","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}`))
		}))
		t.Cleanup(srv.Close)
		return config.ProviderConfig{BaseURL: srv.URL + "/v1", APIKey: "k", APIFormat: "openai"}
	}
	cfg := config.DefaultConfig()
	mainProvider, spare := serve("main"), serve("spare")
	mainProvider.Models, spare.Models = []string{"writer"}, []string{"spare-mini"}
	cfg.Providers = map[string]config.ProviderConfig{"main": mainProvider, "spare": spare}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	keys := authpkg.NewKeyStore(config.AuthConfig{Enabled: true})
	key, raw := keys.Create("key", "owner", nil, nil, map[string]string{"org_id": "org"}, "off")
	key.KeyType = "internal"
	h := NewHandlers(registry, pipeline.NewEngine(authplugin.New(keys, true)), 1<<20, 5*time.Second, 10*time.Second,
		nil, nil, nil,
		routing.NewHealthMonitor(routing.NewLatencyTracker(0.2), routing.NewCircuitBreakerRegistry(config.CircuitBreakerConfig{}, nil)),
		nil, nil, nil, nil, config.StreamingGuardrailConfig{}, nil, tenant.NewStore(), providers.NewOrgProviderCache(cfg.Providers, false), keys)
	h.setNodeFallbackPlans(routing.NewModelFallbacks(map[string][]string{"writer": {"spare-mini"}}))

	for _, model := range []string{"main/writer:nitro", "main/writer:floor"} {
		for path, handle := range map[string]http.HandlerFunc{"/v1/chat/completions": h.ChatCompletion, "/v1/messages": h.AnthropicMessages} {
			for _, stream := range []string{"false", "true"} {
				t.Run(path+" "+model+" stream="+stream, func(t *testing.T) {
					calls = nil
					req := httptest.NewRequest(http.MethodPost, path,
						strings.NewReader(`{"model":"`+model+`","max_tokens":8,"stream":`+stream+`,"messages":[{"role":"user","content":"hi"}]}`))
					req.Header.Set("Authorization", "Bearer "+raw)
					rec := httptest.NewRecorder()
					handle(rec, req)
					if rec.Code != http.StatusOK || !slices.Equal(calls, []string{"main"}) {
						t.Fatalf("status = %d, calls = %v, want 200 from main; %s", rec.Code, calls, rec.Body)
					}
				})
			}
		}
	}
}
