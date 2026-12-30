package server

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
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

type scriptedChatProvider struct {
	id       string
	delay    time.Duration
	failErr  error
	calls    atomic.Int32
	lastReqM atomic.Value
}

func (p *scriptedChatProvider) ID() string { return p.id }
func (p *scriptedChatProvider) ChatCompletion(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	p.calls.Add(1)
	p.lastReqM.Store(req.Model)
	if p.delay > 0 {
		select {
		case <-time.After(p.delay):
		case <-ctx.Done():
			return nil, ctx.Err()
		}
	}
	if p.failErr != nil {
		return nil, p.failErr
	}
	return &models.ChatCompletionResponse{
		ID:    "chatcmpl-" + p.id,
		Model: req.Model,
		Choices: []models.Choice{
			{Index: 0, Message: models.Message{Role: "assistant", Content: json.RawMessage(`"ok"`)}},
		},
	}, nil
}
func (p *scriptedChatProvider) StreamChatCompletion(context.Context, *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	return nil, nil
}
func (p *scriptedChatProvider) ListModels(context.Context) ([]models.ModelObject, error) {
	return nil, nil
}
func (p *scriptedChatProvider) HealthCheck(context.Context) error { return nil }
func (p *scriptedChatProvider) Close() error                      { return nil }

// Each model in the chain, the requested one and a fallback, is cut by its own
// timeout, and the next one serves.
func TestModelFallback_FiresOnPrimaryModelTimeout(t *testing.T) {
	t.Parallel()

	slowPrimary := &scriptedChatProvider{id: "slow-primary", delay: 250 * time.Millisecond}
	slowFallback := &scriptedChatProvider{id: "slow-fallback", delay: 250 * time.Millisecond}
	fastFallback := &scriptedChatProvider{id: "fast-fallback"}

	reg, err := providers.NewRegistry(config.DefaultConfig())
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	reg.RegisterProvider(slowPrimary.ID(), slowPrimary, []string{"primary-model"})
	reg.RegisterProvider(slowFallback.ID(), slowFallback, []string{"slow-fallback-model"})
	reg.RegisterProvider(fastFallback.ID(), fastFallback, []string{"fallback-model"})

	tenantStore := tenant.NewStore()
	tenantStore.Set("org-timeout", &tenant.OrgConfig{
		Routing: &tenant.RoutingConfig{
			FallbackEnabled: true,
			ModelFallbacks:  map[string][]string{"primary-model": {"slow-fallback-model", "fallback-model"}},
			ModelTimeouts:   map[string]string{"primary-model": "25ms", "slow-fallback-model": "25ms", "fallback-model": "2s"},
			Failover: &tenant.FailoverConfig{
				Enabled:       true,
				OnTimeout:     true,
				OnStatusCodes: []int{429, 500, 502, 503, 504},
			},
		},
	})

	keyStore := authpkg.NewKeyStore(config.AuthConfig{Enabled: true})
	k, rawKey := keyStore.Create("key-timeout", "owner", nil, nil, map[string]string{"org_id": "org-timeout"}, "off")
	k.KeyType = "internal"

	engine := pipeline.NewEngine(authplugin.New(keyStore, true))
	cbReg := routing.NewCircuitBreakerRegistry(config.CircuitBreakerConfig{}, nil)
	h := NewHandlers(
		reg,
		engine,
		1<<20,
		5*time.Second,
		10*time.Second,
		nil,
		nil,
		nil,
		routing.NewHealthMonitor(routing.NewLatencyTracker(0.2), cbReg),
		nil,
		nil,
		nil,
		nil,
		config.StreamingGuardrailConfig{},
		nil,
		tenantStore,
		nil,
		keyStore,
	)

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(`{"model":"primary-model","messages":[{"role":"user","content":"ping"}]}`))
	req.Header.Set("Authorization", "Bearer "+rawKey)
	rec := httptest.NewRecorder()
	h.ChatCompletion(rec, req)

	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200 via fallback after primary model timeout; body=%s", rec.Code, rec.Body.String())
	}
	if slowPrimary.calls.Load() != 1 {
		t.Errorf("slowPrimary calls = %d, want 1", slowPrimary.calls.Load())
	}
	if slowFallback.calls.Load() != 1 {
		t.Errorf("slowFallback calls = %d, want 1", slowFallback.calls.Load())
	}
	if fastFallback.calls.Load() != 1 {
		t.Errorf("fastFallback calls = %d, want 1", fastFallback.calls.Load())
	}
	if rec.Header().Get("x-agentcc-fallback-used") != "true" {
		t.Errorf("x-agentcc-fallback-used = %q, want true", rec.Header().Get("x-agentcc-fallback-used"))
	}
	if rec.Header().Get("x-agentcc-model-used") != "fallback-model" {
		t.Errorf("x-agentcc-model-used = %q, want fallback-model", rec.Header().Get("x-agentcc-model-used"))
	}
}

func TestModelFallback_FiresOnUnreachableOrgProvider(t *testing.T) {
	t.Parallel()

	// Healthy fallback upstream on localhost (allowed via AllowPrivateURLs for test).
	healthyUpstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		_, _ = w.Write([]byte(`{"id":"chatcmpl-healthy","object":"chat.completion","model":"openai/gpt-4o-mini","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}`))
	}))
	defer healthyUpstream.Close()

	tenantStore := tenant.NewStore()
	tenantStore.Set("org-unreach", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"deadprov": {
				Enabled:   true,
				APIKey:    "sk-dead-placeholder",
				BaseURL:   "https://nonexistent.invalid/v1",
				APIFormat: "openai",
				Models:    []string{"openai/gpt-4o-mini"},
			},
			"healthy": {
				Enabled:   true,
				APIKey:    "sk-healthy-placeholder",
				APIFormat: "openai",
				Models:    []string{"openai/gpt-4o-mini"},
			},
		},
		Routing: &tenant.RoutingConfig{
			FallbackEnabled: true,
			ModelFallbacks: map[string][]string{
				"deadprov/openai/gpt-4o-mini": {"healthy/openai/gpt-4o-mini"},
			},
		},
	})

	orgCache := providers.NewOrgProviderCache(map[string]config.ProviderConfig{
		"healthy": {
			BaseURL:   healthyUpstream.URL + "/v1",
			APIFormat: "openai",
		},
	}, false)
	keyStore := authpkg.NewKeyStore(config.AuthConfig{Enabled: true})
	k, rawKey := keyStore.Create("key-unreach", "owner", nil, nil, map[string]string{"org_id": "org-unreach"}, "off")
	k.KeyType = "byok"

	reg, err := providers.NewRegistry(config.DefaultConfig())
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	engine := pipeline.NewEngine(authplugin.New(keyStore, true))
	cbReg := routing.NewCircuitBreakerRegistry(config.CircuitBreakerConfig{}, nil)
	h := NewHandlers(
		reg,
		engine,
		1<<20,
		5*time.Second,
		10*time.Second,
		nil,
		nil,
		nil,
		routing.NewHealthMonitor(routing.NewLatencyTracker(0.2), cbReg),
		nil,
		nil,
		nil,
		nil,
		config.StreamingGuardrailConfig{},
		nil,
		tenantStore,
		orgCache,
		keyStore,
	)

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(`{"model":"deadprov/openai/gpt-4o-mini","messages":[{"role":"user","content":"hi"}]}`))
	req.Header.Set("Authorization", "Bearer "+rawKey)
	rec := httptest.NewRecorder()
	h.ChatCompletion(rec, req)

	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200 via fallback when primary org provider host does not resolve; body=%s", rec.Code, rec.Body.String())
	}
	if rec.Header().Get("x-agentcc-fallback-used") != "true" {
		t.Errorf("x-agentcc-fallback-used = %q, want true", rec.Header().Get("x-agentcc-fallback-used"))
	}
	if rec.Header().Get("x-agentcc-provider") != "healthy" {
		t.Errorf("x-agentcc-provider = %q, want healthy", rec.Header().Get("x-agentcc-provider"))
	}
}

func TestOpenRouterRouting_ModelsFallbacksAndVariantSuffixes(t *testing.T) {
	t.Parallel()

	forbiddenPrimary := &scriptedChatProvider{
		id:      "prov-403",
		failErr: &models.APIError{Status: 403, ProviderStatus: 403, Code: "forbidden", Message: "upstream model forbidden"},
	}
	healthy := &scriptedChatProvider{id: "prov-healthy"}

	reg, err := providers.NewRegistry(config.DefaultConfig())
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	reg.RegisterProvider(forbiddenPrimary.ID(), forbiddenPrimary, []string{"blocked-model"})
	reg.RegisterProvider(healthy.ID(), healthy, []string{"openai/gpt-4o-mini", "meta-llama/llama-3.3-70b-instruct"})

	keyStore := authpkg.NewKeyStore(config.AuthConfig{Enabled: true})
	kOpen, rawKey := keyStore.Create("key-or-opts", "owner", nil, nil, map[string]string{"org_id": "org-or"}, "off")
	kOpen.KeyType = "internal"
	kScoped, scopedKey := keyStore.Create("key-or-scoped", "owner", []string{"blocked-model"}, nil, map[string]string{"org_id": "org-or"}, "off")
	kScoped.KeyType = "internal"

	engine := pipeline.NewEngine(authplugin.New(keyStore, true))
	cbReg := routing.NewCircuitBreakerRegistry(config.CircuitBreakerConfig{}, nil)
	h := NewHandlers(
		reg,
		engine,
		1<<20,
		5*time.Second,
		10*time.Second,
		nil,
		nil,
		nil,
		routing.NewHealthMonitor(routing.NewLatencyTracker(0.2), cbReg),
		nil,
		nil,
		nil,
		nil,
		config.StreamingGuardrailConfig{},
		nil,
		tenant.NewStore(),
		nil,
		keyStore,
	)

	t.Run("models[] falls through on 403 upstream error", func(t *testing.T) {
		body := `{"model":"blocked-model","models":["blocked-model","openai/gpt-4o-mini"],"messages":[{"role":"user","content":"hi"}]}`
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer "+rawKey)
		rec := httptest.NewRecorder()
		h.ChatCompletion(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("status = %d, want 200; body=%s", rec.Code, rec.Body.String())
		}
		if rec.Header().Get("x-agentcc-model-used") != "openai/gpt-4o-mini" {
			t.Errorf("model-used = %q, want openai/gpt-4o-mini", rec.Header().Get("x-agentcc-model-used"))
		}
	})

	t.Run("models[] works without top-level model field", func(t *testing.T) {
		body := `{"models":["missing-model","openai/gpt-4o-mini"],"messages":[{"role":"user","content":"hi"}]}`
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer "+rawKey)
		rec := httptest.NewRecorder()
		h.ChatCompletion(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("status = %d, want 200; body=%s", rec.Code, rec.Body.String())
		}
		if rec.Header().Get("x-agentcc-model-used") != "openai/gpt-4o-mini" {
			t.Errorf("model-used = %q, want openai/gpt-4o-mini", rec.Header().Get("x-agentcc-model-used"))
		}
	})

	t.Run("fallbacks:[{model}] is accepted and falls through", func(t *testing.T) {
		body := `{"model":"blocked-model","fallbacks":[{"model":"openai/gpt-4o-mini"}],"messages":[{"role":"user","content":"hi"}]}`
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer "+rawKey)
		rec := httptest.NewRecorder()
		h.ChatCompletion(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("status = %d, want 200; body=%s", rec.Code, rec.Body.String())
		}
		if rec.Header().Get("x-agentcc-model-used") != "openai/gpt-4o-mini" {
			t.Errorf("model-used = %q, want openai/gpt-4o-mini", rec.Header().Get("x-agentcc-model-used"))
		}
	})

	t.Run(":nitro variant suffix resolves base model without 404", func(t *testing.T) {
		body := `{"model":"meta-llama/llama-3.3-70b-instruct:nitro","messages":[{"role":"user","content":"hi"}]}`
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer "+rawKey)
		rec := httptest.NewRecorder()
		h.ChatCompletion(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("status = %d, want 200; body=%s", rec.Code, rec.Body.String())
		}
		if rec.Header().Get("x-agentcc-model-used") != "meta-llama/llama-3.3-70b-instruct" {
			t.Errorf("model-used = %q, want meta-llama/llama-3.3-70b-instruct", rec.Header().Get("x-agentcc-model-used"))
		}
	})

	t.Run("scoped key cannot bypass AllowedModels via models[]", func(t *testing.T) {
		body := `{"model":"blocked-model","models":["blocked-model","openai/gpt-4o-mini"],"messages":[{"role":"user","content":"hi"}]}`
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer "+scopedKey)
		rec := httptest.NewRecorder()
		h.ChatCompletion(rec, req)
		if rec.Code == http.StatusOK {
			t.Fatalf("scoped key bypassed AllowedModels via models[] and received 200")
		}
	})

	t.Run("models[] falls through on 404 model_not_found and provider 404 no endpoints", func(t *testing.T) {
		notFoundProv := &scriptedChatProvider{
			id:      "prov-404-model",
			failErr: &models.APIError{Status: 404, ProviderStatus: 404, Code: "model_not_found", Message: "model not found"},
		}
		noEndpointsProv := &scriptedChatProvider{
			id:      "prov-404-no-endpoints",
			failErr: &models.APIError{Status: 404, ProviderStatus: 404, Code: "provider_error", Message: "No endpoints found for requested model"},
		}
		reg.RegisterProvider(notFoundProv.ID(), notFoundProv, []string{"no-such/upstream-model"})
		reg.RegisterProvider(noEndpointsProv.ID(), noEndpointsProv, []string{"no-endpoints/model"})

		for _, tc := range []struct {
			name string
			body string
		}{
			{
				name: "unresolved missing model",
				body: `{"models":["no-such/model","openai/gpt-4o-mini"],"messages":[{"role":"user","content":"hi"}]}`,
			},
			{
				name: "upstream 404 model_not_found",
				body: `{"model":"no-such/upstream-model","models":["no-such/upstream-model","openai/gpt-4o-mini"],"messages":[{"role":"user","content":"hi"}]}`,
			},
			{
				name: "upstream 404 no endpoints",
				body: `{"model":"no-endpoints/model","models":["no-endpoints/model","openai/gpt-4o-mini"],"messages":[{"role":"user","content":"hi"}]}`,
			},
		} {
			t.Run(tc.name, func(t *testing.T) {
				req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(tc.body))
				req.Header.Set("Authorization", "Bearer "+rawKey)
				rec := httptest.NewRecorder()
				h.ChatCompletion(rec, req)
				if rec.Code != http.StatusOK {
					t.Fatalf("%s: status = %d, want 200; body=%s", tc.name, rec.Code, rec.Body.String())
				}
				if rec.Header().Get("x-agentcc-model-used") != "openai/gpt-4o-mini" {
					t.Errorf("%s: model-used = %q, want openai/gpt-4o-mini", tc.name, rec.Header().Get("x-agentcc-model-used"))
				}
			})
		}
	})
}
