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

// statedCostGateway is a node-wide budget of $900 and a budget of $900 for
// org-1, over the operator's own prices. call sends one org's own-key request
// for a model no price list has, answered with 1,000 tokens in and the cost
// stated, and returns the refusal, if any.
func statedCostGateway(prices map[string]config.CustomPricing) (tracker *budgetpkg.Tracker, call func(t *testing.T, org string, cost float64) error) {
	hard := true
	tracker = budgetpkg.NewTracker(config.BudgetsConfig{Enabled: true, DefaultPeriod: "total",
		Org: &config.BudgetLevelConfig{Limit: 900, Hard: &hard}})
	store := testTenantStore("org-1", &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "total", OrgLimit: 900, HardLimit: true})
	budget := New(tracker, NewPricingLookup(prices), true, store)
	db := modeldb.New(modeldb.BundledModels, nil)
	cost := costplugin.New(true, func() *modeldb.ModelDB { return db }, nil, nil)
	cost.SetStatedCostProviders(func(*models.RequestContext) bool { return true })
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
