package server

import (
	"encoding/json"
	"math"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestListModelsFrontierCatalogEndpoint(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	var dbPtr atomic.Pointer[modeldb.ModelDB]
	dbPtr.Store(db)
	h := &Handlers{modelDB: &dbPtr}

	for _, q := range []string{"/v1/models?catalog=frontier", "/v1/models?catalog=canonical"} {
		req := httptest.NewRequest(http.MethodGet, q, nil)
		rec := httptest.NewRecorder()
		h.ListModels(rec, req)

		if rec.Code != http.StatusOK {
			t.Fatalf("GET %s status = %d, want 200", q, rec.Code)
		}

		var resp models.EnrichedModelListResponse
		if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
			t.Fatalf("decode %s response: %v", q, err)
		}
		if resp.Object != "list" {
			t.Fatalf("GET %s object = %q, want list", q, resp.Object)
		}
		if len(resp.Data) != len(modeldb.FrontierCatalog()) {
			t.Fatalf("GET %s len(data) = %d, want exact %d canonical models", q, len(resp.Data), len(modeldb.FrontierCatalog()))
		}
		byID := make(map[string]models.EnrichedModelObject, len(resp.Data))
		for _, m := range resp.Data {
			byID[m.ID] = m
		}

		expected := []string{
			"gpt-5", "gpt-5-mini", "gpt-5-nano", "gpt-4.1", "gpt-4.1-mini", "gpt-4.1-nano", "gpt-4o", "gpt-4o-mini", "o3", "o3-mini", "o4-mini",
			"claude-opus-4-5", "claude-sonnet-4-5", "claude-haiku-4-5", "claude-3-7-sonnet", "claude-3-5-sonnet", "claude-3-5-haiku",
			"gemini-3-pro", "gemini-3-flash", "gemini-2.5-pro", "gemini-2.5-flash", "gemini-2.5-flash-lite",
			"deepseek-v4.1-flash-1017", "deepseek-v3", "deepseek-chat", "deepseek-reasoner",
			"grok-4", "grok-3", "grok-3-mini",
			"llama-4-maverick", "llama-4-scout", "llama-3.3-70b", "mistral-large", "codestral",
			"qwen3-235b", "qwen3-coder", "command-a", "sonar-pro", "sonar-reasoning-pro",
		}
		for _, id := range expected {
			m, ok := byID[id]
			if !ok {
				t.Errorf("GET %s missing %q", q, id)
				continue
			}
			if m.Pricing == nil || m.Pricing.InputPerMTokens <= 0 || m.Pricing.OutputPerMTokens <= 0 {
				t.Errorf("model %q missing valid pricing: %+v", id, m.Pricing)
			}
			if m.MaxInputTokens <= 0 || m.MaxOutputTokens <= 0 {
				t.Errorf("model %q missing limits: in=%d out=%d", id, m.MaxInputTokens, m.MaxOutputTokens)
			}
			if m.Capabilities == nil {
				t.Errorf("model %q missing capabilities", id)
			}
			if len(m.FallbackProviders) == 0 {
				t.Errorf("model %q missing fallback_providers", id)
			}
		}
	}
}

// A retirement the vendored table records only under the vendor's prefix
// ("xai/grok-4") must still mark the frontier entry deprecated.
func TestListModelsFrontierCatalogMarksPrefixedRetirements(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	var dbPtr atomic.Pointer[modeldb.ModelDB]
	dbPtr.Store(db)
	h := &Handlers{modelDB: &dbPtr}

	req := httptest.NewRequest(http.MethodGet, "/v1/models?catalog=frontier", nil)
	rec := httptest.NewRecorder()
	h.ListModels(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var resp models.EnrichedModelListResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
		t.Fatalf("decode response: %v", err)
	}
	for _, m := range resp.Data {
		if m.ID == "grok-4" {
			if !m.Deprecated {
				t.Fatalf("grok-4 deprecated = false, want true (xai/grok-4 retires 2026-05-15)")
			}
			return
		}
	}
	t.Fatal("grok-4 missing from the frontier catalog")
}

func TestListModelsFrontierRetiresOpenAIModelsAndIncludesReplacements(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	var dbPtr atomic.Pointer[modeldb.ModelDB]
	dbPtr.Store(db)
	h := &Handlers{modelDB: &dbPtr}

	req := httptest.NewRequest(http.MethodGet, "/v1/models?catalog=frontier", nil)
	rec := httptest.NewRecorder()
	h.ListModels(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var resp models.EnrichedModelListResponse
	if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
		t.Fatalf("decode response: %v", err)
	}
	byID := make(map[string]models.EnrichedModelObject, len(resp.Data))
	for _, m := range resp.Data {
		byID[m.ID] = m
	}
	for _, retired := range []string{"gpt-5", "gpt-5-mini", "gpt-5-nano", "o3", "o3-mini", "grok-4"} {
		if m, ok := byID[retired]; !ok || !m.Deprecated {
			t.Errorf("frontier catalog %q = %+v (ok=%t), want deprecated=true", retired, m, ok)
		}
	}
	for _, active := range []string{"gpt-6-luna", "gpt-6.1-terra", "gpt-5.4", "gpt-5.4-mini", "gpt-6.2-sol", "grok-4.7"} {
		if m, ok := byID[active]; !ok || m.Deprecated || m.Pricing == nil || m.Pricing.InputPerMTokens <= 0 {
			t.Errorf("frontier catalog %q = %+v (ok=%t), want non-deprecated with pricing", active, m, ok)
		}
	}
}

func TestListModelsOrgScopedNoUnsourcedCrossVendorFallbackPricing(t *testing.T) {
	for _, tc := range []struct {
		name      string
		providers map[string]*tenant.ProviderConfig
		wantIn    map[string][2]float64
		wantNil   []string
		wantDep   map[string]bool
	}{
		{
			name: "azure-unsourced-grok4-stays-unpriced",
			providers: map[string]*tenant.ProviderConfig{
				"azure": {APIKey: "org-key", Enabled: true, BaseURL: "https://8.8.4.4", APIFormat: "openai", Models: []string{"grok-4"}},
			},
			wantNil: []string{"grok-4"},
		},
		{
			name: "openrouter-unsourced-grok4-unpriced-reseller-sourced-priced",
			providers: map[string]*tenant.ProviderConfig{
				"openrouter": {APIKey: "org-key", Enabled: true, BaseURL: "https://8.8.8.8", APIFormat: "openai", Models: []string{"grok-4", "x-ai/grok-4"}},
			},
			wantNil: []string{"grok-4"},
			wantIn:  map[string][2]float64{"x-ai/grok-4": {3.0, 15.0}},
		},
		{
			name: "xai-direct-grok4-priced-and-deprecated",
			providers: map[string]*tenant.ProviderConfig{
				"xai": {APIKey: "org-key", Enabled: true, BaseURL: "https://8.8.4.5", APIFormat: "openai", Models: []string{"grok-4"}},
			},
			wantIn:  map[string][2]float64{"grok-4": {1.25, 2.5}},
			wantDep: map[string]bool{"grok-4": true},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			const orgKey = "sk-agentcc-org-unsourced-pricing"
			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "org-user", Key: orgKey, Owner: "user", KeyType: "byok", Metadata: map[string]string{"org_id": "org-1"}}}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatalf("creating registry: %v", err)
			}
			store := tenant.NewStore()
			store.Set("org-1", &tenant.OrgConfig{Providers: tc.providers})
			srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), store, nil)
			srv.ready.Store(true)

			req := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
			req.Header.Set("Authorization", "Bearer "+orgKey)
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)
			if w.Code != http.StatusOK {
				t.Fatalf("/v1/models status %d: %s", w.Code, w.Body.String())
			}
			var resp models.EnrichedModelListResponse
			if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
				t.Fatalf("decode response: %v", err)
			}
			byID := make(map[string]models.EnrichedModelObject, len(resp.Data))
			for _, m := range resp.Data {
				byID[m.ID] = m
			}
			for _, id := range tc.wantNil {
				m, ok := byID[id]
				if !ok {
					t.Fatalf("missing %q in %v", id, byID)
				}
				if m.Pricing != nil {
					t.Errorf("%s leaked unsourced pricing %+v, want nil", id, m.Pricing)
				}
			}
			for id, rates := range tc.wantIn {
				m, ok := byID[id]
				if !ok || m.Pricing == nil || math.Abs(m.Pricing.InputPerMTokens-rates[0]) > 1e-6 || math.Abs(m.Pricing.OutputPerMTokens-rates[1]) > 1e-6 {
					t.Errorf("%s = %+v (ok=%t), want %v", id, m.Pricing, ok, rates)
				}
			}
			for id, dep := range tc.wantDep {
				if m, ok := byID[id]; !ok || m.Deprecated != dep {
					t.Errorf("%s deprecated = %t (ok=%t), want %t", id, m.Deprecated, ok, dep)
				}
			}
		})
	}
}
