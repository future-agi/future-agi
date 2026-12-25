package agentbudget

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestRunBudgetHonorsOrgCustomZeroPriceOnOwnKey(t *testing.T) {
	// Listed price would exceed a $0.02 run budget ($0.126 worst case at 4096 max_tokens),
	// while the org's own custom price makes the model free ($0).
	listedCard := models.PriceCard{Prompt: 1e-5, Completion: 3e-5}
	orgCfg := &tenant.OrgConfig{
		CostTracking: &tenant.CostTrackingConfig{
			Enabled: true,
			CustomPricing: map[string]*tenant.CustomPricing{
				"m": {InputPerMTok: 0, OutputPerMTok: 0},
			},
		},
	}

	p := testPlugin(nil, listedCard, orgCfg)
	const scope = "run-zero-custom-price"

	for i := range 2 {
		rc := inRun(call(t, 4096), scope, 0.02)
		if apiErr := admit(p, rc, orgCfg); apiErr != nil {
			t.Fatalf("call %d refused despite $0 org custom price: %v", i+1, apiErr)
		}
		rc.Billing.CostSource = models.CostSourceOrgCustom
		rc.Billing.UpstreamMicros = 0
		p.ProcessResponse(bg, rc)
		if rc.Billing.UsageEstimated {
			t.Fatalf("call %d marked UsageEstimated despite explicit $0 org custom price", i+1)
		}
		if got := header(rc, HeaderBudgetRemaining); got != "0.020000" {
			t.Fatalf("call %d remaining budget = %q, want 0.020000", i+1, got)
		}
	}
}

func TestRunBudgetStillRefusesUnpricedModelWithoutOrgCustomPrice(t *testing.T) {
	// A model with no listed price and no org custom price stays unpriced under a run cap.
	orgCfg := &tenant.OrgConfig{}
	p := testPlugin(nil, models.PriceCard{}, orgCfg)
	rc := inRun(call(t, 4096), "run-unpriced", 0.02)
	rc.Model = "unknown-model"
	rc.Request.Model = "unknown-model"

	apiErr := admit(p, rc, orgCfg)
	if apiErr == nil {
		t.Fatal("expected unpriced model under run budget to be refused")
	}
	if apiErr.Code != "call_cap_unenforceable" {
		t.Fatalf("error code = %q, want call_cap_unenforceable", apiErr.Code)
	}
}

func TestRunBudgetFailoverFromZeroCustomPrimaryToPaidFallback(t *testing.T) {
	// Primary model "m" is priced $0 by the org, while fallback "paid" on "p2"
	// has a listed price that exceeds the $0.01 per-call cap even at 256 tokens.
	paidCard := models.PriceCard{Prompt: 1e-4, Completion: 1e-4}
	limit := 0.01
	orgCfg := &tenant.OrgConfig{
		ManagedModels: &tenant.ManagedModelsConfig{MaxCallCostUSD: &limit},
		CostTracking: &tenant.CostTrackingConfig{
			Enabled: true,
			CustomPricing: map[string]*tenant.CustomPricing{
				"m": {InputPerMTok: 0, OutputPerMTok: 0},
			},
		},
	}

	p := New(Deps{
		Settings: Settings{MarkupPercent: 5, HoldTTL: time.Minute, ReserveDefaultOutputTokens: 4096},
		Prices: func(providerID, model, _ string) (models.PriceCard, bool) {
			if providerID == "p" && model == "m" {
				return models.PriceCard{Prompt: 1e-5, Completion: 3e-5}, true
			}
			if providerID == "p2" && model == "paid" {
				return paidCard, true
			}
			return models.PriceCard{}, false
		},
		Facts: func(*models.RequestContext, string, string) ModelFacts {
			return ModelFacts{ID: "openai/gpt-4o", Context: 128_000, KeepsLimit: true, RefusesLongPrompts: true}
		},
		OrgConfig: func(string) *tenant.OrgConfig { return orgCfg },
	})

	rc := call(t, 4096)
	if apiErr := admit(p, rc, orgCfg); apiErr != nil {
		t.Fatalf("primary $0 org custom model refused: %v", apiErr)
	}
	apiErr := p.HoldAttempt(bg, rc, models.AttemptModelFallback, "p2", "paid")
	if apiErr == nil {
		t.Fatal("expected paid fallback attempt to be refused by per-call cap, not inherit primary $0 custom price")
	}
	if apiErr.Code != "agent_call_cap_exceeded" {
		t.Fatalf("error code = %q, want agent_call_cap_exceeded", apiErr.Code)
	}
}
