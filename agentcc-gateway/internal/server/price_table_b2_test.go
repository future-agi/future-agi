package server

import (
	"bytes"
	"math"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The name comes from the provider that served the request, whatever its ID:
// the org's own instance first, else the config.yaml provider.
func TestPriceTableNameComesFromTheProviderB2(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.Providers["vertex_ai_global"] = config.ProviderConfig{BaseURL: "https://aiplatform.googleapis.com/v1/projects/p/locations/global", APIFormat: "gemini"}
	cfg.Providers["google"] = config.ProviderConfig{BaseURL: "https://generativelanguage.googleapis.com", APIFormat: "gemini"}
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: "https://api.openai.com/v1", APIFormat: "openai"}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), tenant.NewStore(), nil)
	// An org provider with an ID config.yaml does not have. The IP literal
	// passes the base URL check without a lookup; nothing is sent to it.
	orgCfg := &tenant.ProviderConfig{APIKey: "org-key", Enabled: true, BaseURL: "https://8.8.8.8", APIFormat: "gemini"}
	if _, err := srv.OrgProviderCache.GetOrCreateWithTenantConfig("org-1", "team-gemini", orgCfg.APIKey, orgCfg); err != nil {
		t.Fatalf("creating org provider: %v", err)
	}

	for _, tc := range []struct{ orgID, providerID, want string }{
		{"", "vertex_ai_global", "vertex_ai"},
		{"", "google", "gemini"},
		{"", "openai", ""},
		{"org-1", "team-gemini", "gemini"},
		{"org-1", "google", "gemini"},
		{"org-2", "team-gemini", ""},
		{"", "missing", ""},
	} {
		if got := srv.PriceTableName(tc.orgID, tc.providerID); got != tc.want {
			t.Errorf("PriceTableName(%q, %q) = %q, want %q", tc.orgID, tc.providerID, got, tc.want)
		}
	}
}

// The table lists deep-research-max-preview-04-2026 only as "gemini/…" and "vertex_ai/…". A
// Gemini provider named "google" prices it, through the whole handler chain.
//
// Here "google" is also a console preset ID the model database maps to
// "gemini" (modeldb.DBPrefix), so it is priced even without the name the
// provider states; "gemini_direct" maps to nothing, so it is priced only by
// that name (cost.Plugin.SetPriceTables).
func TestChatCostOnAGeminiProviderOfAnyNameB2(t *testing.T) {
	for _, providerID := range []string{"google", "gemini_direct"} {
		t.Run(providerID, func(t *testing.T) { chatCostOnAGeminiProviderNamedB2(t, providerID) })
	}
}

func chatCostOnAGeminiProviderNamedB2(t *testing.T, providerID string) {
	db := testModelDBPtr()
	if _, ok := db.Load().Get("deep-research-max-preview-04-2026"); ok {
		t.Fatal("the table now lists deep-research-max-preview-04-2026 bare; pick a model it lists only under a provider")
	}
	entry, ok := db.Load().Get("gemini/deep-research-max-preview-04-2026")
	if !ok {
		t.Fatal("the table no longer lists gemini/deep-research-max-preview-04-2026")
	}
	want := 1000*entry.Pricing.InputPerToken + 100*entry.Pricing.OutputPerToken

	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/v1beta/models/deep-research-max-preview-04-2026:generateContent" {
			http.Error(w, "unexpected path "+r.URL.Path, http.StatusNotFound)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"candidates":[{"content":{"role":"model","parts":[{"text":"hi"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":1000,"candidatesTokenCount":100,"totalTokenCount":1100}}`))
	}))
	defer upstream.Close()

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "price-table", Key: "sk-agentcc-price-table", Owner: "test-org", KeyType: "internal"}}
	cfg.Providers[providerID] = config.ProviderConfig{BaseURL: upstream.URL, APIKey: "test-key", APIFormat: "gemini", Models: []string{"deep-research-max-preview-04-2026"}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	cost := costplugin.New(true, db.Load, nil, nil)
	srv := New(cfg, "", registry, pipeline.NewEngine(cost), nil, nil, nil, nil, db, nil, nil)
	cost.SetPriceTables(srv.PriceTableName)
	srv.ready.Store(true)

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(`{"model":"deep-research-max-preview-04-2026","messages":[{"role":"user","content":"hi"}]}`))
	req.Header.Set("Authorization", "Bearer sk-agentcc-price-table")
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("status %d: %s", w.Code, w.Body.String())
	}
	got, err := strconv.ParseFloat(strings.TrimSpace(w.Header().Get("x-agentcc-cost")), 64)
	if err != nil || math.Abs(got-want) > 1e-6 {
		t.Fatalf("x-agentcc-cost = %q, want %.6f", w.Header().Get("x-agentcc-cost"), want)
	}
}
