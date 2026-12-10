package server

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A caller that sends the internal video settlement marker, through either
// metadata channel, still has its spend recorded against its organisation, so
// the organisation's hard limit refuses the next priced request. This runs
// through ServeHTTP with the real auth, cost and budget plugins.
func TestCallerVideoSettlementMarkerDoesNotSkipOrgHardLimitOverHTTP(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	const marker = `{"video_settlement":"direct","video_cost_usd":"0"}`

	for _, tc := range []struct {
		name, header, bodyMetadata string
	}{
		{name: "header", header: marker},
		{name: "body metadata field", bodyMetadata: marker},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := routingFixtureConfig()
			cfg.Auth.Enabled = true
			cfg.Auth.Keys = []config.AuthKeyConfig{{
				Name:     "org-budget-key",
				Key:      "sk-org-budget-001",
				Owner:    "test-org",
				KeyType:  "internal",
				Metadata: map[string]string{"org_id": "org-a"},
			}}
			cfg.Providers["openai"] = config.ProviderConfig{
				BaseURL:   mock.URL,
				APIFormat: "openai",
				Models:    []string{"gpt-4o", "gpt-4o-mini"},
			}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatalf("creating registry: %v", err)
			}

			// A limit far below the price of one request: the first request is
			// admitted, and any recorded spend exhausts it.
			tenants := tenant.NewStore()
			tenants.Set("org-a", &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{
				Enabled:       true,
				OrgLimit:      0.000001,
				HardLimit:     true,
				DefaultPeriod: "monthly",
			}})

			db := testModelDBPtr()
			// One dollar per prompt token as a fallback if the cost plugin
			// leaves no cost; the mock upstream reports ten.
			pricing := budgetplugin.NewPricingLookup(map[string]config.CustomPricing{
				"gpt-4o": {InputPerMTok: 1_000_000},
			})
			srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, db, tenants, nil)
			srv.ready.Store(true)
			srv.handlers.engine = pipeline.NewEngine(
				authplugin.New(srv.keyStore, true),
				costplugin.New(true, db.Load, nil, nil),
				budgetplugin.New(nil, pricing, true, tenants),
			)

			send := func() *httptest.ResponseRecorder {
				body := `{"model":"gpt-4o","messages":[{"role":"user","content":"Hello"}]`
				if tc.bodyMetadata != "" {
					body += `,"metadata":` + tc.bodyMetadata
				}
				body += `}`
				req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
				req.Header.Set("Authorization", "Bearer sk-org-budget-001")
				if tc.header != "" {
					req.Header.Set("x-agentcc-metadata", tc.header)
				}
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, req)
				return w
			}

			if w := send(); w.Code != http.StatusOK {
				t.Fatalf("first status = %d, want 200. Body: %s", w.Code, w.Body.String())
			}
			w := send()
			if w.Code != http.StatusTooManyRequests {
				t.Fatalf("second status = %d, want 429 from the org's hard limit. Body: %s", w.Code, w.Body.String())
			}
			if !strings.Contains(w.Body.String(), "org_budget_exceeded") {
				t.Errorf("second body = %s, want code org_budget_exceeded", w.Body.String())
			}
		})
	}
}
