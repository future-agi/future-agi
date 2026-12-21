package server

import (
	"encoding/json"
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

func TestAdminOrgModelsRequiresAdminAuth(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.Admin.Token = "admin-secret"
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)

	req := httptest.NewRequest(http.MethodGet, "/-/orgs/org-a/models", nil)
	w := httptest.NewRecorder()
	srv.adminRouter.ServeHTTP(w, req)
	if w.Code != http.StatusUnauthorized {
		t.Fatalf("unauthenticated status = %d, want %d", w.Code, http.StatusUnauthorized)
	}
}

func TestAdminOrgModelsReturnsEnrichedPricingForTenantAndUnscoped(t *testing.T) {
	db := modeldb.New(map[string]*modeldb.ModelInfo{
		"openrouter/anthropic/claude-haiku-4.5": {
			ID:              "anthropic/claude-haiku-4.5",
			Provider:        "openrouter",
			MaxInputTokens:  200000,
			MaxOutputTokens: 8192,
			Pricing: modeldb.PricingInfo{
				InputPerToken:  0.000001,
				OutputPerToken: 0.000005,
			},
		},
	}, nil)
	var dbPtr atomic.Pointer[modeldb.ModelDB]
	dbPtr.Store(db)

	store := tenant.NewStore()
	store.Set("org-a", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"openrouter": {
				BaseURL: "https://openrouter.example/api/v1",
				APIKey:  "sk-or-a",
				Enabled: true,
				Models:  []string{"anthropic/claude-haiku-4.5"},
			},
		},
	})
	store.Set("org-b", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"openai": {
				BaseURL: "https://openai.example/v1",
				APIKey:  "sk-oa-b",
				Enabled: true,
				Models:  []string{"gpt-4o-mini"},
			},
		},
	})

	cfg := config.DefaultConfig()
	cfg.Admin.Token = "admin-secret"
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, &dbPtr, store, nil)

	req := httptest.NewRequest(http.MethodGet, "/-/orgs/org-a/models", nil)
	req.Header.Set("Authorization", "Bearer admin-secret")
	w := httptest.NewRecorder()
	srv.adminRouter.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("status = %d body=%s, want 200", w.Code, w.Body.String())
	}
	var payload struct {
		Data []models.EnrichedModelObject `json:"data"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &payload); err != nil {
		t.Fatalf("decode response: %v", err)
	}
	var haiku *models.EnrichedModelObject
	for i := range payload.Data {
		if payload.Data[i].ID == "anthropic/claude-haiku-4.5" {
			haiku = &payload.Data[i]
		}
		if payload.Data[i].ID == "gpt-4o-mini" {
			t.Fatalf("tenant leak: org-a received org-b model %q", payload.Data[i].ID)
		}
	}
	if haiku == nil || haiku.Pricing == nil {
		t.Fatalf("missing haiku pricing in payload: %+v", payload.Data)
	}
	if haiku.Pricing.InputPerMTokens != 1 || haiku.Pricing.OutputPerMTokens != 5 {
		t.Fatalf("pricing = %+v, want input=1 output=5", haiku.Pricing)
	}

	up := startModelRecorder(t)
	singleCfg := config.DefaultConfig()
	singleCfg.Admin.Token = "admin-secret"
	singleCfg.Providers["openrouter"] = config.ProviderConfig{
		BaseURL:   up.URL,
		APIKey:    "sk-single",
		APIFormat: "openai",
		Models:    []string{"anthropic/claude-haiku-4.5"},
	}
	singleReg, err := providers.NewRegistry(singleCfg)
	if err != nil {
		t.Fatalf("creating single registry: %v", err)
	}
	singleSrv := New(singleCfg, "", singleReg, pipeline.NewEngine(), nil, nil, nil, nil, &dbPtr, nil, nil)

	req2 := httptest.NewRequest(http.MethodGet, "/-/orgs/org-single/models", nil)
	req2.Header.Set("Authorization", "Bearer admin-secret")
	w2 := httptest.NewRecorder()
	singleSrv.adminRouter.ServeHTTP(w2, req2)
	if w2.Code != http.StatusOK {
		t.Fatalf("single-tenant status = %d body=%s, want 200", w2.Code, w2.Body.String())
	}
	var singlePayload struct {
		Data []models.EnrichedModelObject `json:"data"`
	}
	if err := json.Unmarshal(w2.Body.Bytes(), &singlePayload); err != nil {
		t.Fatalf("decode single payload: %v", err)
	}
	foundSingle := false
	for _, item := range singlePayload.Data {
		if item.ID == "anthropic/claude-haiku-4.5" && item.Pricing != nil && item.Pricing.InputPerMTokens == 1 && item.Pricing.OutputPerMTokens == 5 {
			foundSingle = true
		}
	}
	if !foundSingle {
		t.Fatalf("single-tenant payload missing priced haiku: %+v", singlePayload.Data)
	}
}
