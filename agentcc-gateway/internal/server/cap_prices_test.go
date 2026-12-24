package server

import (
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A strict cap refuses a card that prices web searches. Before the catalogue
// could read a one-hour cache write or audio, a listing with one had no card,
// and a call on an own key was quoted from the gateway's price table when that
// has the model. It still is. Every other listing, and credits, keep the
// strict check.
func TestStrictCapOnAnOwnKeyKeepsTheTextPrices(t *testing.T) {
	const sonnet, hour = "anthropic/claude-sonnet-4.5", `,"input_cache_write":"0.00000375","input_cache_write_1h":"0.000006"`
	for _, tc := range []struct {
		name, mode, model, lines string
		quoted                   bool
	}{
		{"hour write", models.BillingModeBYOK, sonnet, hour, true},
		{"audio", models.BillingModeBYOK, sonnet, `,"audio":"0.000009"`, true},
		{"unknown line", models.BillingModeBYOK, sonnet, `,"video":"0.1"`, true},
		{"web search only", models.BillingModeBYOK, sonnet, "", false},
		{"not in the table", models.BillingModeBYOK, "acme/m", hour, false},
		{"credits", models.BillingModeManaged, sonnet, hour, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			all, err := catalog.ParseOpenRouter([]byte(`{"data":[{"id":"` + tc.model + `","pricing":{"prompt":"0.000003","completion":"0.000015","web_search":"0.01"` + tc.lines + `}}]}`))
			if err != nil {
				t.Fatal(err)
			}
			observer := &walkMarkupQuoteObserver{t: t, mode: tc.mode}
			g := newManagedTestGatewayWith(t, managedOptIn(), managedGatewayOptions{
				extraPlugins: []pipeline.Plugin{observer}, configure: func(cfg *config.Config) { cfg.Managed.MarkupPercent = 0 }})
			installBillabilityModels(all)(t, g)
			observer.prices = func(string, string, string) (models.PriceCard, bool) {
				return models.PriceCard{Prompt: 3e-6, Completion: 15e-6}, true // the table's, and the quote's
			}
			limit, cfg := 1.0, managedOptIn()
			cfg.Meta = &tenant.ConfigMeta{Version: 1}
			cfg.Budgets = &tenant.BudgetsConfig{Enabled: true, AdmissionCapsEnabled: true, PolicyRevision: 1, NoMaxTokens: "clamp",
				KeyIDs: map[string]*tenant.AdmissionCapConfig{g.srv.keyStore.Authenticate(managedOrgKey).ID: {Limit: &limit, Period: "daily", ActivatedAt: "2026-10-27T00:00:00Z"}}}
			if tc.mode == models.BillingModeBYOK {
				cfg.Providers = map[string]*tenant.ProviderConfig{"openrouter": {APIKey: "synthetic-org-key", APIFormat: "openai", Models: []string{tc.model}, Enabled: true}}
			}
			g.tenants.Set("org-m", cfg)
			g.grant(t, "org-m", 10_000_000)
			w := g.chat(t, chatBody(tc.model), nil)
			if observer.seen != tc.quoted || !tc.quoted && (w.Code != http.StatusPaymentRequired || errorCode(t, w) != "call_cap_unenforceable") {
				t.Fatalf("quoted=%t, want %t: status %d, %s", observer.seen, tc.quoted, w.Code, w.Body)
			}
		})
	}
}
