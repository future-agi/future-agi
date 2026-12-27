package server

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const vendorNamedKey = "sk-agentcc-vendor-named-provider"

// vendorNamed is a gateway where an organization has its own provider with this name, at an
// address that answers each chat call with 1,000 and 500 tokens. The organization has one
// price of its own and a budget.
func vendorNamed(t *testing.T, name, format string, budget float64, key config.AuthKeyConfig) (*Server, *auth.KeyStore) {
	t.Helper()
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"id":"x","object":"chat.completion","created":1,"model":"m","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1000,"completion_tokens":500,"total_tokens":1500}}`)
	}))
	t.Cleanup(upstream.Close)
	served := []string{"gpt-4o", "claude-opus-4-5", "claude-sonnet-4.5", "anthropic/claude-sonnet-4-5", "grok-4.7", "gemini-2.5-pro", "nobody-knows-it"}
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	key.Name, key.Key, key.Owner, key.Metadata = "own", vendorNamedKey, "user", map[string]string{"org_id": "org-1"}
	cfg.Auth.Keys = []config.AuthKeyConfig{key}
	cfg.Providers[name] = config.ProviderConfig{BaseURL: upstream.URL, APIKey: "k", APIFormat: format, Models: served}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	tenants := tenant.NewStore()
	tenants.Set("org-1", &tenant.OrgConfig{
		Providers:    map[string]*tenant.ProviderConfig{name: {Enabled: true, APIKey: "org-key", Models: served}},
		CostTracking: &tenant.CostTrackingConfig{Enabled: true, CustomPricing: map[string]*tenant.CustomPricing{"gemini-2.5-pro": {InputPerMTok: 7, OutputPerMTok: 8}}},
		Budgets:      &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly", OrgLimit: budget, HardLimit: true},
	})
	db, keys := testModelDBPtr(), auth.NewKeyStore(cfg.Auth)
	cost := costplugin.New(true, db.Load, tenants, nil)
	tracker := budgetpkg.NewTracker(config.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly"})
	srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keys, true), cost, creditsplugin.New(true, keys), budgetplugin.New(tracker, budgetplugin.NewPricingLookup(nil), true, tenants)), keys, nil, nil, nil, db, tenants, nil)
	t.Cleanup(func() { _ = srv.Shutdown(context.Background()) })
	cost.SetPriceTables(srv.PriceTableName)
	srv.ready.Store(true)
	return srv, keys
}

func vendorNamedChat(srv *Server, model string) *httptest.ResponseRecorder {
	return dxRequest(srv, http.MethodPost, "/v1/chat/completions", fmt.Sprintf(`{"model":%q,"max_tokens":500,"messages":[{"role":"user","content":"hi"}]}`, model), map[string]string{"Authorization": "Bearer " + vendorNamedKey})
}

// An organization can give its own provider, a proxy for example, the name of a vendor. The
// models of other vendors have their list price there, as under any other name, and the
// organization's own price comes first. The answer says where the price came from.
func TestAnOwnProviderWithAVendorsNameHasPrices(t *testing.T) {
	db := testModelDBPtr().Load()
	price := func(model string) string {
		usd, ok := db.CalculateCost(model, 1000, 500, modeldb.CostOptions{})
		if !ok {
			t.Fatalf("%s has no price in the list", model)
		}
		return fmt.Sprintf("%.6f", usd)
	}
	for _, format := range []string{"openai", "azure"} {
		for _, name := range []string{"openai", "azure", "openrouter", "our-proxy"} {
			srv, _ := vendorNamed(t, name, format, 1000, config.AuthKeyConfig{KeyType: "byok"})
			for model, want := range map[string]struct {
				cost   string
				source models.CostSource
			}{
				"gpt-4o":                      {price("gpt-4o"), models.CostSourceModelDB},
				"claude-opus-4-5":             {price("claude-opus-4-5"), models.CostSourceModelDB},
				"claude-sonnet-4.5":           {price("claude-sonnet-4-5"), models.CostSourceModelDB},
				"anthropic/claude-sonnet-4-5": {price("claude-sonnet-4-5"), models.CostSourceModelDB},
				"grok-4.7":                    {price("grok-4.7"), models.CostSourceModelDB},
				"gemini-2.5-pro":              {"0.011000", models.CostSourceOrgCustom},
				"nobody-knows-it":             {"", models.CostSourceUnpriced},
			} {
				w := vendorNamedChat(srv, model)
				got, source := w.Header(), string(models.PublicCostSource(want.source))
				if w.Code != http.StatusOK || got.Get("x-agentcc-cost") != want.cost || got.Get("x-agentcc-cost-source") != source {
					t.Errorf("%s in the form of %s, %s: status %d, cost %q from %q, want %q from %q", name, format, model, w.Code, got.Get("x-agentcc-cost"), got.Get("x-agentcc-cost-source"), want.cost, source)
				}
			}
		}
	}
}

func TestABudgetHoldsForAnOwnProviderWithAVendorsName(t *testing.T) {
	for _, name := range []string{"openai", "azure", "openrouter", "our-proxy"} {
		srv, _ := vendorNamed(t, name, "openai", 0.015, config.AuthKeyConfig{KeyType: "byok"}) // the first call costs 0.0175
		for i, want := range []int{http.StatusOK, http.StatusTooManyRequests} {
			if w := vendorNamedChat(srv, "claude-opus-4-5"); w.Code != want {
				t.Errorf("%s, call %d: status %d, want %d: %s", name, i+1, w.Code, want, w.Body)
			}
		}
	}
}

// A key with a prepaid balance is debited what its call is recorded at, on an own provider
// as well: the list price, as v1.68 debited it.
func TestAPrepaidKeyIsDebitedTheListPrice(t *testing.T) {
	for _, name := range []string{"openai", "azure", "our-proxy"} {
		srv, keys := vendorNamed(t, name, "openai", 1000, config.AuthKeyConfig{KeyType: "managed", CreditBalance: 10})
		if w := vendorNamedChat(srv, "claude-opus-4-5"); w.Code != http.StatusOK || w.Header().Get("x-agentcc-cost") != "0.017500" {
			t.Errorf("%s: status %d, cost %q: %s", name, w.Code, w.Header().Get("x-agentcc-cost"), w.Body)
		}
		if left := keys.List()[0].BalanceMicros(); left != 10_000_000-17_500 {
			t.Errorf("%s: %d micros are left", name, left)
		}
	}
}
