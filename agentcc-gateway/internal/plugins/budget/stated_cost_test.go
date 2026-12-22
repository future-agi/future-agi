package budget

import (
	"context"
	"encoding/json"
	"fmt"
	"strings"
	"testing"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// statedCostPlugins are a node-wide budget of $900 and a budget of $900 for
// org-1, over the operator's own prices, and the cost plugin, which takes the
// cost any provider states.
func statedCostPlugins(prices map[string]config.CustomPricing) (*budgetpkg.Tracker, *Plugin, *costplugin.Plugin) {
	hard := true
	tracker := budgetpkg.NewTracker(config.BudgetsConfig{Enabled: true, DefaultPeriod: "total",
		Org: &config.BudgetLevelConfig{Limit: 900, Hard: &hard}})
	store := testTenantStore("org-1", &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "total", OrgLimit: 900, HardLimit: true})
	db := modeldb.New(modeldb.BundledModels, nil)
	cost := costplugin.New(true, func() *modeldb.ModelDB { return db }, nil, nil)
	cost.SetStatedCostProviders(func(*models.RequestContext) bool { return true })
	return tracker, New(tracker, NewPricingLookup(prices), true, store), cost
}

// statedCostGateway's call sends one org's own-key request for a model no
// price list has, answered with 1,000 tokens in and the cost stated, and
// returns the refusal, if any.
func statedCostGateway(prices map[string]config.CustomPricing) (tracker *budgetpkg.Tracker, call func(t *testing.T, org string, cost float64) error) {
	tracker, budget, cost := statedCostPlugins(prices)
	return tracker, func(t *testing.T, org string, stated float64) error {
		t.Helper()
		rc := makeRC("nobody-lists-this", "acme", map[string]string{tenant.MetadataKeyOrgID: org})
		if res := budget.ProcessRequest(context.Background(), rc); res.Error != nil {
			return res.Error
		}
		var usage models.Usage
		if err := json.Unmarshal(fmt.Appendf(nil, `{"prompt_tokens":1000,"completion_tokens":0,"cost":%v}`, stated), &usage); err != nil {
			t.Fatal(err)
		}
		rc.Response = &models.ChatCompletionResponse{Usage: &usage}
		cost.ProcessResponse(context.Background(), rc)
		if rc.Metadata["cost_fallback"] != costplugin.FallbackResponse {
			t.Fatalf("metadata = %v, want a cost from the response", rc.Metadata)
		}
		budget.ProcessResponse(context.Background(), rc)
		return nil
	}
}

// A cost only the response states counts against the org's own budget, never
// against the node-wide one every org shares.
func TestStatedCostSpendsTheOrgsBudgetNotTheNodes(t *testing.T) {
	tracker, call := statedCostGateway(nil)
	if err := call(t, "org-1", 1000); err != nil {
		t.Fatal(err)
	}
	if err := call(t, "org-2", 0); err != nil {
		t.Errorf("org-2 is refused for what org-1's provider stated: %v", err)
	}
	if err := call(t, "org-1", 0); err == nil {
		t.Error("org-1 is admitted over its own budget")
	}
	if got, _ := tracker.GetSpend("org", ""); got != 0 {
		t.Errorf("node-wide spend = %v, want 0", got)
	}
}

// The operator's own price for the model comes before a cost the response
// states, for both budgets: $1 per 1,000 tokens here.
func TestOperatorPriceComesBeforeAStatedCost(t *testing.T) {
	for _, stated := range []float64{0, 1000} {
		tracker, call := statedCostGateway(map[string]config.CustomPricing{"nobody-lists-this": {InputPerMTok: 1000}})
		if err := call(t, "org-1", stated); err != nil {
			t.Fatal(err)
		}
		if got, _ := tracker.GetSpend("org", ""); got != 1 {
			t.Errorf("stated %v: node-wide spend = %v, want 1", stated, got)
		}
		if err := call(t, "org-1", stated); err != nil {
			t.Errorf("stated %v: org-1 is refused after spending $1 of $900: %v", stated, err)
		}
	}
}

// A stated cost of 0 is a price: the org is not debited its reservation as
// for an unpriced call, even when an earlier attempt that failed has no price.
func TestStatedZeroIsNotAnUnpricedCall(t *testing.T) {
	for _, failedFirst := range []bool{false, true} {
		store := testTenantStore("org-1", &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "total", OrgLimit: 1, HardLimit: true})
		budget := New(nil, NewPricingLookup(nil), true, store)
		budget.SetAdmissionEstimator(fixedEstimate(0.6)) // a debited reservation leaves no room for a second call
		db := modeldb.New(modeldb.BundledModels, nil)
		cost := costplugin.New(true, func() *modeldb.ModelDB { return db }, nil, nil)
		cost.SetStatedCostProviders(func(*models.RequestContext) bool { return true })
		for call := range 2 {
			rc := makeRC("nobody-lists-this", "acme", map[string]string{tenant.MetadataKeyOrgID: "org-1"})
			if res := budget.ProcessRequest(context.Background(), rc); res.Error != nil {
				t.Fatalf("failed attempt first %t: call %d is refused: %v", failedFirst, call, res.Error)
			}
			if failedFirst {
				rc.AddAttempt(models.Attempt{Model: rc.Model, Provider: "acme", CredentialType: models.CredentialBYOK, Kind: models.AttemptPrimary, Outcome: models.OutcomeError, PromptTokens: 1000})
				rc.AddAttempt(models.Attempt{Model: rc.Model, Provider: "acme", CredentialType: models.CredentialBYOK, Kind: models.AttemptRetry, Outcome: models.OutcomeSuccess})
			}
			var usage models.Usage
			if err := json.Unmarshal([]byte(`{"prompt_tokens":1000,"completion_tokens":0,"cost":0}`), &usage); err != nil {
				t.Fatal(err)
			}
			rc.Response = &models.ChatCompletionResponse{Usage: &usage}
			cost.ProcessResponse(context.Background(), rc)
			budget.ProcessResponse(context.Background(), rc)
			if rc.Metadata["budget_unpriced_warning"] != "" {
				t.Errorf("failed attempt first %t: call %d is taken for unpriced: %v", failedFirst, call, rc.Metadata)
			}
		}
	}
}

// The operator is told, once per model, that the node-wide budgets do not
// count such a cost and how to have them count it, and is told nothing once
// the model has an operator price.
func TestNodeBudgetWarnsOnceOfAStatedCost(t *testing.T) {
	for _, tc := range []struct {
		prices map[string]config.CustomPricing
		want   int
	}{
		{nil, 1},
		{map[string]config.CustomPricing{"nobody-lists-this": {InputPerMTok: 1}}, 0},
	} {
		log := captureSlog(t)
		_, call := statedCostGateway(tc.prices)
		for range 3 {
			if err := call(t, "org-1", 0.5); err != nil {
				t.Fatal(err)
			}
		}
		for _, text := range []string{"only from the provider's response", "not counted against the node-wide budgets", "cost_tracking.custom_pricing", "nobody-lists-this"} {
			if got := strings.Count(log.String(), text); (got > 0) != (tc.want > 0) {
				t.Errorf("operator price %t: %q is in the log %d times: %s", tc.prices != nil, text, got, log)
			}
		}
		if got := strings.Count(log.String(), "budget_cost_only_from_response"); got != tc.want {
			t.Errorf("operator price %t: warned %d times, want %d", tc.prices != nil, got, tc.want)
		}
	}
}

// Both budgets are charged for the model that served, on the usage it had,
// and only an entry the operator wrote is the operator's price. Each response
// states $5 for 1,000 tokens in.
func TestStatedCostIsJudgedOnWhatServed(t *testing.T) {
	const unlisted = "nobody-lists-this"
	fellBack := func(rc *models.RequestContext) { // gpt-4o, asked for, failed
		rc.Metadata["fallback_model"] = rc.Model
		rc.Model = "gpt-4o"
		rc.AddAttempt(models.Attempt{Model: rc.Model, Provider: "openai", CredentialType: models.CredentialBYOK, Kind: models.AttemptPrimary, Outcome: models.OutcomeError})
		rc.AddAttempt(models.Attempt{Model: unlisted, Provider: "acme", CredentialType: models.CredentialBYOK, Kind: models.AttemptRequestFallback, Outcome: models.OutcomeSuccess})
	}
	withheld := func(rc *models.RequestContext) { rc.WithheldUsage, rc.Response = rc.Response.Usage, nil }
	removed := func(rc *models.RequestContext) { rc.CaptureProviderUsage(); rc.Response = nil } // by a post-stage policy
	perThousand := func(model string, usd float64) map[string]config.CustomPricing {
		return map[string]config.CustomPricing{model: {InputPerMTok: 1000 * usd}}
	}
	for _, tc := range []struct {
		name, model   string
		prices        map[string]config.CustomPricing
		change        func(*models.RequestContext)
		org, nodeWide float64
	}{
		{"the operator prices the model that failed", unlisted, perThousand("gpt-4o", 2), fellBack, 5, 0},
		{"the operator prices the model that served after it", unlisted, perThousand(unlisted, 1), fellBack, 1, 1},
		{"a routing override sent another model", unlisted, perThousand("asked-for", 2), func(rc *models.RequestContext) { rc.Model, rc.RoutedModel = "asked-for", rc.Model }, 5, 0},
		{"a withheld answer, with an operator price", unlisted, perThousand(unlisted, 1), withheld, 1, 1},
		{"a withheld answer, with none", unlisted, nil, withheld, 5, 0},
		{"a removed answer, with an operator price", unlisted, perThousand(unlisted, 1), removed, 1, 1},
		{"a removed answer, with none", unlisted, nil, removed, 5, 0},
		{"a built-in price is not the operator's", "claude-3-opus", nil, nil, 5, 0},
		{"the operator's entry replaces a built-in price", "claude-3-opus", perThousand("claude-3-opus", 1), nil, 1, 1},
		{"the response names another model the operator prices", unlisted,
			map[string]config.CustomPricing{unlisted: {InputPerMTok: 1000}, "cheap": {InputPerMTok: 1}},
			func(rc *models.RequestContext) { rc.ResolvedModel = "cheap" }, 1, 1},
		{"an operator price of 0", unlisted, perThousand(unlisted, 0), nil, 0, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			log := captureSlog(t)
			tracker, budget, cost := statedCostPlugins(tc.prices)
			rc := makeRC(tc.model, "acme", map[string]string{tenant.MetadataKeyOrgID: "org-1"})
			var usage models.Usage
			if err := json.Unmarshal([]byte(`{"prompt_tokens":1000,"completion_tokens":0,"cost":5}`), &usage); err != nil {
				t.Fatal(err)
			}
			rc.Response = &models.ChatCompletionResponse{Usage: &usage}
			if tc.change != nil {
				tc.change(rc)
			}
			cost.ProcessResponse(context.Background(), rc)
			if rc.Metadata["cost"] != "5.000000" || rc.Metadata["cost_fallback"] != costplugin.FallbackResponse {
				t.Fatalf("metadata = %v, want $5 from the response", rc.Metadata)
			}
			budget.ProcessResponse(context.Background(), rc)
			org, _ := budget.getCounterSpend(budget.getOrgHierarchy("org-1").getOrCreateCounter("org", ""), "total", budget.clock())
			nodeWide, _ := tracker.GetSpend("org", "")
			if org != tc.org || nodeWide != tc.nodeWide {
				t.Errorf("org is charged %v and the node-wide budget %v, want %v and %v", org, nodeWide, tc.org, tc.nodeWide)
			}
			warned := strings.Contains(log.String(), "budget_cost_only_from_response")
			if want := tc.org == 5; warned != want {
				t.Errorf("warned %t, want %t: %s", warned, want, log)
			}
			if warned && !strings.Contains(log.String(), "model="+tc.model+" ") {
				t.Errorf("the warning does not name %s: %s", tc.model, log)
			}
		})
	}
}

// A managed attempt that failed is the whole logged cost, so the node-wide
// budget counts it, and an own-key attempt's stated cost after it changes
// nothing, with or without an operator price.
func TestManagedSpendCountsNodeWideBesideAStatedCost(t *testing.T) {
	for _, prices := range []map[string]config.CustomPricing{nil, {"nobody-lists-this": {InputPerMTok: 1000}}} {
		tracker, budget, cost := statedCostPlugins(prices)
		rc := makeRC("gpt-4o", "acme", map[string]string{tenant.MetadataKeyOrgID: "org-1", "fallback_model": "nobody-lists-this"})
		rc.AddAttempt(models.Attempt{Model: "gpt-4o", Provider: "openai", CredentialType: models.CredentialManaged, Kind: models.AttemptPrimary, Outcome: models.OutcomeError, PromptTokens: 1_000_000})
		rc.AddAttempt(models.Attempt{Model: "nobody-lists-this", Provider: "acme", CredentialType: models.CredentialBYOK, Kind: models.AttemptModelFallback, Outcome: models.OutcomeSuccess})
		var usage models.Usage
		if err := json.Unmarshal([]byte(`{"prompt_tokens":1000,"completion_tokens":0,"cost":5}`), &usage); err != nil {
			t.Fatal(err)
		}
		rc.Response = &models.ChatCompletionResponse{Usage: &usage}
		cost.ProcessResponse(context.Background(), rc)
		budget.ProcessResponse(context.Background(), rc)
		org, _ := budget.getCounterSpend(budget.getOrgHierarchy("org-1").getOrCreateCounter("org", ""), "total", budget.clock())
		nodeWide, _ := tracker.GetSpend("org", "")
		if org != 2.5 || nodeWide != 2.5 {
			t.Errorf("operator price %t: org is charged %v and the node-wide budget %v, want 2.5 for both: %v", prices != nil, org, nodeWide, rc.Metadata)
		}
	}
}

// Many model names in one warning leave the other its own room.
func TestBudgetWarningsHaveTheirOwnLimits(t *testing.T) {
	log := captureSlog(t)
	p := New(testTracker(), NewPricingLookup(nil), true, nil)
	stated := func(model string) {
		rc := makeRC(model, "acme", map[string]string{"cost": "0.500000", "cost_fallback": "response"})
		p.ProcessResponse(context.Background(), rc)
	}
	unpriced := func(model string) {
		rc := rcWithUsage(model, 1, 1)
		rc.Metadata["cost_source"] = "unpriced"
		p.ProcessResponse(context.Background(), rc)
	}
	for i := range maxUnpricedWarnings + 1 {
		stated(fmt.Sprintf("stated-%d", i))
	}
	unpriced("no-price")
	if got := strings.Count(log.String(), "budget_cost_only_from_response"); got != maxUnpricedWarnings {
		t.Errorf("%d warnings of a stated cost, want %d", got, maxUnpricedWarnings)
	}
	if got := strings.Count(log.String(), "budget_cost_source_unpriced"); got != 1 {
		t.Errorf("%d warnings of no price after them, want 1", got)
	}
}
