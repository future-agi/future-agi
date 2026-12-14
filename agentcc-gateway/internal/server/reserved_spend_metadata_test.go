package server

import (
	"math"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"

	budgettracker "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// A key with no team is charged to no team's budget. With RBAC off nothing
// resolves a team for the key, and a team the caller names in either metadata
// channel is not charged.
func TestCallerRBACTeamDoesNotChargeAnotherTeamsBudget(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	for _, tc := range []struct {
		name, header, bodyMetadata string
	}{
		{name: "header", header: `{"rbac_team":"finance","rbac_role":"admin"}`},
		{name: "body metadata field", bodyMetadata: `{"rbac_team":"finance","rbac_role":"admin"}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			// The fixture's key, sk-test-key-001, names no team.
			srv := createAuthRequiredTestServer(t, mock.URL)
			tracker := budgettracker.NewTracker(config.BudgetsConfig{
				Enabled:       true,
				DefaultPeriod: "monthly",
				Org:           &config.BudgetLevelConfig{Limit: 1000},
				Teams:         map[string]config.BudgetLevelConfig{"finance": {Limit: 1000}},
			})
			// One dollar per prompt token; the mock upstream reports ten.
			pricing := budgetplugin.NewPricingLookup(map[string]config.CustomPricing{
				"gpt-4o": {InputPerMTok: 1_000_000},
			})
			// The key and budget checks, without the RBAC plugin.
			srv.handlers.engine = pipeline.NewEngine(authplugin.New(srv.keyStore, true), budgetplugin.New(tracker, pricing, true, nil))

			body := `{"model":"gpt-4o","messages":[{"role":"user","content":"Hello"}]`
			if tc.bodyMetadata != "" {
				body += `,"metadata":` + tc.bodyMetadata
			}
			body += `}`
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
			req.Header.Set("Authorization", "Bearer sk-test-key-001")
			if tc.header != "" {
				req.Header.Set("x-agentcc-metadata", tc.header)
			}
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, req)

			if w.Code != http.StatusOK {
				t.Fatalf("status = %d, want 200. Body: %s", w.Code, w.Body.String())
			}
			if spent, _ := tracker.GetSpend("org", ""); spent <= 0 {
				t.Fatalf("org spend = %v after a priced request, want the request's spend recorded", spent)
			}
			if spent, _ := tracker.GetSpend("team", "finance"); spent != 0 {
				t.Errorf("team finance spend = %v, want 0: the calling key belongs to no team", spent)
			}
		})
	}
}

// An alias's cost factor applies to a request that named the alias, which
// the server resolved, and to no other: a caller that names the model itself
// and claims the alias in either metadata channel pays the full price.
func TestModelAliasCostFactorAppliesOnlyToAResolvedAlias(t *testing.T) {
	mock := startMockOpenAI(t)
	defer mock.Close()

	cfg := routingFixtureConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name:     "alias-pricing",
		Key:      "sk-alias-pricing",
		Owner:    "test-org",
		KeyType:  "internal",
		Metadata: map[string]string{"access_groups": "discounted"},
	}}
	cfg.Routing.AccessGroups = config.AccessGroupsConfig{
		"discounted": {
			Models:  []string{"gpt-4o"},
			Aliases: map[string]string{"discount-gpt-4o": "gpt-4o"},
		},
	}
	cfg.Providers["openai"] = config.ProviderConfig{
		BaseURL:   mock.URL,
		APIFormat: "openai",
		Models:    []string{"gpt-4o"},
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	db := testModelDBPtr()
	cost := costplugin.New(true, db.Load, nil, map[string]float64{"discount-": 0.5})
	srv := New(cfg, "", registry, pipeline.NewEngine(cost), nil, nil, nil, nil, db, nil, nil)
	srv.ready.Store(true)

	// chatCost returns the cost the gateway reports for one chat request.
	chatCost := func(t *testing.T, model, header, bodyMetadata string) float64 {
		t.Helper()
		body := `{"model":"` + model + `","messages":[{"role":"user","content":"Hello"}]`
		if bodyMetadata != "" {
			body += `,"metadata":` + bodyMetadata
		}
		body += `}`
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer sk-alias-pricing")
		req.Header.Set("Content-Type", "application/json")
		if header != "" {
			req.Header.Set("x-agentcc-metadata", header)
		}
		w := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(w, req)
		if w.Code != http.StatusOK {
			t.Fatalf("status = %d, want 200. Body: %s", w.Code, w.Body.String())
		}
		got, err := strconv.ParseFloat(strings.TrimSpace(w.Header().Get("x-agentcc-cost")), 64)
		if err != nil {
			t.Fatalf("x-agentcc-cost = %q, want a cost: %v", w.Header().Get("x-agentcc-cost"), err)
		}
		return got
	}

	full := chatCost(t, "gpt-4o", "", "")
	if full <= 0 {
		t.Fatalf("cost = %v for a priced model, want a price above 0", full)
	}

	const claimed = `{"model_alias":"discount-gpt-4o"}`
	t.Run("alias claimed in the header", func(t *testing.T) {
		if got := chatCost(t, "gpt-4o", claimed, ""); math.Abs(got-full) > 1e-9 {
			t.Errorf("cost = %v, want the full price %v", got, full)
		}
	})
	t.Run("alias claimed in the body metadata field", func(t *testing.T) {
		if got := chatCost(t, "gpt-4o", "", claimed); math.Abs(got-full) > 1e-9 {
			t.Errorf("cost = %v, want the full price %v", got, full)
		}
	})
	t.Run("alias named as the model", func(t *testing.T) {
		if got, want := chatCost(t, "discount-gpt-4o", "", ""), full*0.5; math.Abs(got-want) > 1e-6 {
			t.Errorf("cost = %v, want the alias's factor applied: %v", got, want)
		}
	})
}
