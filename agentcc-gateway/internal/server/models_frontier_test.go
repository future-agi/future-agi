package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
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

func TestListModelsFrontierGrok4DeprecatedAndOrgScopedBypass(t *testing.T) {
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
		t.Fatalf("decode: %v", err)
	}
	byID := make(map[string]models.EnrichedModelObject, len(resp.Data))
	for _, m := range resp.Data {
		byID[m.ID] = m
	}
	for _, depID := range []string{"grok-4", "gemini-2.5-pro", "gpt-5", "o3"} {
		m, ok := byID[depID]
		if !ok {
			t.Fatalf("missing %q in ?catalog=frontier", depID)
		}
		if !m.Deprecated {
			t.Errorf("?catalog=frontier model %q has deprecated=false, want true", depID)
		}
	}

	// Verify an org-scoped key cannot bypass org isolation via ?catalog=frontier
	// or ?catalog=canonical, while an internal key receives the full frontier catalog.
	registry, err := providers.NewRegistry(config.DefaultConfig())
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	t.Cleanup(func() { _ = registry.Close() })

	tenantStore := tenant.NewStore()
	tenantStore.Set("org-frontier-scope", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"openai": {
				Enabled:   true,
				APIKey:    "sk-openai-test-placeholder",
				BaseURL:   "https://api.openai.com/v1",
				APIFormat: "openai",
				Models:    []string{"gpt-4o"},
			},
		},
	})
	keyStore := authpkg.NewKeyStore(config.AuthConfig{Enabled: true})
	orgKey, orgRaw := keyStore.Create("org-frontier-key", "owner", nil, nil, map[string]string{"org_id": "org-frontier-scope"}, "off")
	orgKey.KeyType = "byok"
	internalKey, internalRaw := keyStore.Create("internal-frontier-key", "owner", nil, nil, nil, "off")
	internalKey.KeyType = "internal"

	scopedHandlers := NewHandlers(registry, nil, 1<<20, 0, 0, nil, nil, nil, nil, nil, nil, nil, nil, config.StreamingGuardrailConfig{}, nil, tenantStore, nil, keyStore)
	scopedHandlers.modelDB = &dbPtr

	for _, q := range []string{"/v1/models?catalog=frontier", "/v1/models?catalog=canonical"} {
		orgReq := httptest.NewRequest(http.MethodGet, q, nil)
		orgReq.Header.Set("Authorization", "Bearer "+orgRaw)
		orgRec := httptest.NewRecorder()
		scopedHandlers.ListModels(orgRec, orgReq)
		if orgRec.Code != http.StatusOK {
			t.Fatalf("org-scoped GET %s status = %d, want 200; body=%s", q, orgRec.Code, orgRec.Body.String())
		}
		var orgResp models.EnrichedModelListResponse
		if err := json.Unmarshal(orgRec.Body.Bytes(), &orgResp); err != nil {
			t.Fatalf("decode org-scoped %s: %v", q, err)
		}
		orgByID := make(map[string]models.EnrichedModelObject, len(orgResp.Data))
		for _, m := range orgResp.Data {
			orgByID[m.ID] = m
		}
		if _, ok := orgByID["gpt-4o"]; !ok {
			t.Errorf("org-scoped GET %s missing authorized org model gpt-4o: %+v", q, orgResp.Data)
		} else if orgByID["gpt-4o"].Pricing == nil || orgByID["gpt-4o"].Pricing.InputPerMTokens <= 0 {
			t.Errorf("org-scoped GET %s gpt-4o missing pricing: %+v", q, orgByID["gpt-4o"].Pricing)
		}
		for _, disallowed := range []string{"grok-4", "claude-opus-4-5"} {
			if _, leaked := orgByID[disallowed]; leaked {
				t.Errorf("org-scoped GET %s leaked unauthorized frontier model %q", q, disallowed)
			}
		}
	}

	intReq := httptest.NewRequest(http.MethodGet, "/v1/models?catalog=frontier", nil)
	intReq.Header.Set("Authorization", "Bearer "+internalRaw)
	intRec := httptest.NewRecorder()
	scopedHandlers.ListModels(intRec, intReq)
	if intRec.Code != http.StatusOK {
		t.Fatalf("internal GET /v1/models?catalog=frontier status = %d, want 200", intRec.Code)
	}
	var intResp models.EnrichedModelListResponse
	if err := json.Unmarshal(intRec.Body.Bytes(), &intResp); err != nil {
		t.Fatalf("decode internal response: %v", err)
	}
	if len(intResp.Data) != len(modeldb.FrontierCatalog()) {
		t.Fatalf("internal GET /v1/models?catalog=frontier len = %d, want %d", len(intResp.Data), len(modeldb.FrontierCatalog()))
	}
}
