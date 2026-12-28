package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestListModels_StatedFreeShowsZeroPricing(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	cfg := config.DefaultConfig()
	cfg.Providers["ollama"] = config.ProviderConfig{
		BaseURL:   mock.URL,
		APIFormat: "openai",
		Models:    []string{"llama3"},
	}
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL:   mock.URL,
		APIFormat: "openai",
		Models:    []string{"gpt-4o", "unpriced-custom-model"},
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	db := testModelDBPtr()
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, db, nil, nil)
	srv.ready.Store(true)

	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, httptest.NewRequest(http.MethodGet, "/v1/models", nil))
	if w.Code != http.StatusOK {
		t.Fatalf("GET /v1/models: status = %d, want 200", w.Code)
	}

	var typed models.EnrichedModelListResponse
	if err := json.Unmarshal(w.Body.Bytes(), &typed); err != nil {
		t.Fatalf("parsing typed response: %v", err)
	}
	byID := make(map[string]models.EnrichedModelObject, len(typed.Data))
	for _, m := range typed.Data {
		byID[m.ID] = m
	}

	freeModel, ok := byID["llama3"]
	if !ok {
		t.Fatalf("llama3 missing from /v1/models")
	}
	if freeModel.Pricing == nil {
		t.Fatalf("llama3 pricing = nil, want non-nil $0 pricing")
	}
	if freeModel.Pricing.InputPerMTokens != 0 || freeModel.Pricing.OutputPerMTokens != 0 {
		t.Fatalf("llama3 pricing = %+v, want 0/0", freeModel.Pricing)
	}
	if freeModel.Pricing.CachedInputPerMTokens != nil {
		t.Fatalf("llama3 cached_input_per_m_tokens = %v, want nil", *freeModel.Pricing.CachedInputPerMTokens)
	}

	unpriced, ok := byID["unpriced-custom-model"]
	if !ok {
		t.Fatalf("unpriced-custom-model missing from /v1/models")
	}
	if unpriced.Pricing != nil {
		t.Fatalf("unpriced-custom-model pricing = %+v, want nil", unpriced.Pricing)
	}

	wantPaid, _ := db.Load().GetPricing("gpt-4o")
	paid := byID["gpt-4o"]
	if paid.Pricing == nil || paid.Pricing.InputPerMTokens != wantPaid.InputPerMTok() || paid.Pricing.OutputPerMTokens != wantPaid.OutputPerMTok() {
		t.Fatalf("gpt-4o pricing = %+v, want %+v", paid.Pricing, wantPaid)
	}

	// Verify JSON serialization emits explicit 0 fields for stated-free and omits pricing for unpriced.
	var raw struct {
		Data []struct {
			ID      string                     `json:"id"`
			Pricing map[string]json.RawMessage `json:"pricing"`
		} `json:"data"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &raw); err != nil {
		t.Fatalf("parsing raw response: %v", err)
	}
	rawPricing := make(map[string]map[string]json.RawMessage, len(raw.Data))
	for _, item := range raw.Data {
		rawPricing[item.ID] = item.Pricing
	}
	if p := rawPricing["llama3"]; p == nil || string(p["input_per_m_tokens"]) != "0" || string(p["output_per_m_tokens"]) != "0" {
		t.Fatalf("raw llama3 pricing = %v, want explicit 0 rates", p)
	}
	if p := rawPricing["unpriced-custom-model"]; p != nil {
		t.Fatalf("raw unpriced-custom-model pricing = %v, want omitted", p)
	}

	// Single-model GET /v1/models/{id} matches /v1/models.
	var singleFree models.EnrichedModelObject
	getJSON(t, srv, "/v1/models/llama3", &singleFree)
	if singleFree.Pricing == nil || singleFree.Pricing.InputPerMTokens != 0 || singleFree.Pricing.OutputPerMTokens != 0 {
		t.Fatalf("GET /v1/models/llama3 pricing = %+v, want non-nil 0/0", singleFree.Pricing)
	}
	var singleUnpriced models.EnrichedModelObject
	getJSON(t, srv, "/v1/models/unpriced-custom-model", &singleUnpriced)
	if singleUnpriced.Pricing != nil {
		t.Fatalf("GET /v1/models/unpriced-custom-model pricing = %+v, want nil", singleUnpriced.Pricing)
	}
}

func TestListModels_OrgScopedStatedFreeShowsZeroPricing(t *testing.T) {
	const orgKey = "sk-agentcc-org-stated-free"
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name:     "org-user",
		Key:      orgKey,
		Owner:    "user",
		KeyType:  "byok",
		Metadata: map[string]string{"org_id": "org-1"},
	}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	store := tenant.NewStore()
	store.Set("org-1", &tenant.OrgConfig{
		Providers: map[string]*tenant.ProviderConfig{
			"ollama": {
				APIKey:    "org-ollama-key",
				Enabled:   true,
				BaseURL:   "https://8.8.8.8",
				APIFormat: "openai",
				Models:    []string{"llama3", "unpriced-org-model"},
			},
			"openai": {
				APIKey:    "org-openai-key",
				Enabled:   true,
				BaseURL:   "https://8.8.8.8",
				APIFormat: "openai",
				Models:    []string{"gpt-4o"},
			},
		},
	})
	db := testModelDBPtr()
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, db, store, nil)
	srv.ready.Store(true)

	req := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
	req.Header.Set("Authorization", "Bearer "+orgKey)
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("org GET /v1/models: status = %d: %s", w.Code, w.Body.String())
	}

	var resp models.EnrichedModelListResponse
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatalf("parsing org response: %v", err)
	}
	byID := make(map[string]models.EnrichedModelObject, len(resp.Data))
	for _, m := range resp.Data {
		byID[m.ID] = m
	}

	if p := byID["llama3"].Pricing; p == nil || p.InputPerMTokens != 0 || p.OutputPerMTokens != 0 {
		t.Fatalf("org llama3 pricing = %+v, want non-nil 0/0", p)
	}
	if p := byID["unpriced-org-model"].Pricing; p != nil {
		t.Fatalf("org unpriced-org-model pricing = %+v, want nil", p)
	}
	wantPaid, _ := db.Load().GetPricing("gpt-4o")
	if p := byID["gpt-4o"].Pricing; p == nil || p.InputPerMTokens != wantPaid.InputPerMTok() || p.OutputPerMTokens != wantPaid.OutputPerMTok() {
		t.Fatalf("org gpt-4o pricing = %+v, want %+v", p, wantPaid)
	}
}

func TestEnrichStatedFreePricing_RespectsExistingAndNilDB(t *testing.T) {
	db := testModelDBPtr().Load()

	existing := &models.ModelPricingAPI{InputPerMTokens: 2.5, OutputPerMTokens: 5.0}
	emPaid := models.EnrichedModelObject{ID: "llama3", OwnedBy: "ollama", Pricing: existing}
	enrichStatedFreePricing(&emPaid, db, "llama3", "ollama", "")
	if emPaid.Pricing != existing || emPaid.Pricing.InputPerMTokens != 2.5 {
		t.Fatalf("existing pricing overwritten: %+v", emPaid.Pricing)
	}

	emNilDB := models.EnrichedModelObject{ID: "llama3", OwnedBy: "ollama"}
	enrichStatedFreePricing(&emNilDB, nil, "llama3", "ollama", "")
	if emNilDB.Pricing != nil {
		t.Fatalf("nil db set pricing: %+v", emNilDB.Pricing)
	}
}
