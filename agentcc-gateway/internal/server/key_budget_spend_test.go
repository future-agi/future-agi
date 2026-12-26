package server

import (
	"encoding/json"
	"math"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// keyBudgetGateway is a gateway with the real budget plugin and one upstream
// model that the plugin has a price for.
func keyBudgetGateway(t *testing.T) (*Server, *auth.KeyStore, *tenant.Store, *budgetplugin.Plugin) {
	t.Helper()
	return keyBudgetGatewayAt(t, startHookUpstream(t, 0).URL)
}

func keyBudgetGatewayAt(t *testing.T, upstream string) (*Server, *auth.KeyStore, *tenant.Store, *budgetplugin.Plugin) {
	t.Helper()
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL: upstream, APIKey: "upstream-test-key", APIFormat: "openai", Models: []string{"gpt-4o"},
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	keys, tenants := auth.NewKeyStore(cfg.Auth), tenant.NewStore()
	budget := budgetplugin.New(nil, budgetplugin.NewPricingLookup(map[string]config.CustomPricing{
		"gpt-4o": {InputPerMTok: 100_000, OutputPerMTok: 100_000},
	}), false, tenants)
	srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keys, true), budget), keys, nil, nil, nil, testModelDBPtr(), tenants, nil)
	releaseTestServer(t, srv)
	srv.SetBudgetLevelSpend(budget.LevelSpend)
	srv.SetTagBudgetSpend(budget.TagSpend)
	srv.ready.Store(true)
	return srv, keys, tenants, budget
}

// selfCheckBudget is the budget in the answer of GET /v1/key, as sent.
func selfCheckBudget(t *testing.T, srv *Server, rawKey string) map[string]any {
	t.Helper()
	w := callerAPIReq(t, srv, http.MethodGet, "/v1/key", rawKey, nil)
	if w.Code != http.StatusOK {
		t.Fatalf("GET /v1/key = %d: %s", w.Code, w.Body)
	}
	var body struct {
		Data struct {
			Budget map[string]any `json:"budget"`
		} `json:"data"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
		t.Fatal(err)
	}
	return body.Data.Budget
}

func TestKeySelfCheckSaysWhatItsBudgetHasSpent(t *testing.T) {
	chat := map[string]any{"model": "gpt-4o", "max_tokens": 4, "messages": []map[string]string{{"role": "user", "content": "hi"}}}
	// The two identifiers that the budget check finds a key's budget under.
	for name, stored := range map[string]func(*auth.APIKey) string{
		"key id":   func(k *auth.APIKey) string { return k.ID },
		"key name": func(k *auth.APIKey) string { return k.Name },
	} {
		t.Run(name, func(t *testing.T) {
			srv, keys, tenants, _ := keyBudgetGateway(t)
			key, raw := keys.Create("ward-a", "alice", nil, nil, map[string]string{"org_id": "org-a"})
			key.KeyType = "internal"
			_, rawOther := keys.Create("ward-b", "bob", nil, nil, map[string]string{"org_id": "org-a"})
			tenants.Set("org-a", &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{
				Enabled: true, DefaultPeriod: "daily",
				Keys: map[string]*tenant.BudgetLevelConfig{stored(key): {Limit: 0.5, Action: tenant.BudgetActionBlock}},
			}})

			if b := selfCheckBudget(t, srv, raw); b["spent_usd"] != 0.0 || b["remaining_usd"] != 0.5 {
				t.Fatalf("before the first call: %v, want spent 0 and the whole limit left", b)
			}
			if w := callerAPIReq(t, srv, http.MethodPost, "/v1/chat/completions", raw, chat); w.Code != http.StatusOK {
				t.Fatalf("chat = %d: %s", w.Code, w.Body)
			}
			b := selfCheckBudget(t, srv, raw)
			spent, _ := b["spent_usd"].(float64)
			left, _ := b["remaining_usd"].(float64)
			if spent <= 0 || spent >= 0.5 || math.Abs(spent+left-0.5) > 1e-9 {
				t.Fatalf("after one call: %v, want a part of the limit spent and the rest left", b)
			}

			// Used up: the answer says so, and never less than nothing left.
			for i := 0; i < 5; i++ {
				callerAPIReq(t, srv, http.MethodPost, "/v1/chat/completions", raw, chat)
			}
			if w := callerAPIReq(t, srv, http.MethodPost, "/v1/chat/completions", raw, chat); w.Code != http.StatusTooManyRequests {
				t.Fatalf("chat with a used-up budget = %d: %s", w.Code, w.Body)
			}
			if b = selfCheckBudget(t, srv, raw); b["spent_usd"].(float64) < 0.5 || b["remaining_usd"] != 0.0 {
				t.Fatalf("used up: %v, want at least the limit spent and nothing left", b)
			}
			if b = selfCheckBudget(t, srv, rawOther); b != nil {
				t.Fatalf("a key without a budget says %v", b)
			}
		})
	}
}

func TestKeySelfCheckLeavesOutAnUnknownSpend(t *testing.T) {
	srv, keys, tenants, budget := keyBudgetGateway(t)
	key, raw := keys.Create("ward-a", "alice", nil, nil, map[string]string{"org_id": "org-a"})
	tenants.Set("org-a", &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{
		Enabled: true, Keys: map[string]*tenant.BudgetLevelConfig{key.ID: {Limit: 0.5, Action: tenant.BudgetActionBlock}},
	}})
	budget.RequireSpendSeed()
	b := selfCheckBudget(t, srv, raw)
	if _, ok := b["spent_usd"]; ok || b["limit_usd"] != 0.5 {
		t.Fatalf("before the spend is read: %v, want the limit and no spend", b)
	}
	budget.MarkSpendSeeded()
	if b = selfCheckBudget(t, srv, raw); b["spent_usd"] != 0.0 {
		t.Fatalf("after the spend is read: %v, want a spend", b)
	}
	tenants.Set("org-a", &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{
		Enabled: true, Keys: map[string]*tenant.BudgetLevelConfig{key.KeyPrefix: {Limit: 0.5}},
	}})
	if b = selfCheckBudget(t, srv, raw); b["limit_usd"] != 0.5 || b["spent_usd"] != nil {
		t.Fatalf("a budget under the key prefix, which counts no call: %v, want the limit and no spend", b)
	}

	tenants.Set("org-a", &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{
		Enabled: true, Keys: map[string]*tenant.BudgetLevelConfig{key.ID: {Limit: 0.5}},
	}})
	srv.SetBudgetLevelSpend(nil)
	if _, ok := selfCheckBudget(t, srv, raw)["spent_usd"]; ok {
		t.Fatal("a gateway that does not count spend says one")
	}
}
