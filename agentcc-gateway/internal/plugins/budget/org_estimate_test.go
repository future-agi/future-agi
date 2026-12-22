package budget

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func estimateStore(admission bool) *tenant.Store {
	return testTenantStore("org-1", &tenant.BudgetsConfig{
		Enabled:           true,
		DefaultPeriod:     "monthly",
		WarnThreshold:     0.8,
		OrgLimit:          100.0,
		HardLimit:         true,
		AdmissionEstimate: admission,
	})
}

func estimateSpend(t *testing.T, p *Plugin, cost string) {
	t.Helper()
	rc := makeRC("gpt-4o", "openai", map[string]string{"key_org_id": "org-1", "cost": cost})
	rc.Response = &models.ChatCompletionResponse{}
	p.ProcessResponse(context.Background(), rc)
}

func fixedEstimate(usd float64) func(*models.RequestContext) CallEstimate {
	return func(*models.RequestContext) CallEstimate { return CallEstimate{State: Estimated, USD: usd} }
}

// stateEstimate is an estimator that knows only whether the call has a price.
func stateEstimate(state EstimateState) func(*models.RequestContext) CallEstimate {
	return func(*models.RequestContext) CallEstimate { return CallEstimate{State: state} }
}

// TestPerOrg_AdmissionEstimateRefusesCrossingCall: with budgets.admission_estimate
// on, a call whose worst-case cost would carry the spend past the limit is
// refused before the provider call, though the spend so far is under the limit.
func TestPerOrg_AdmissionEstimateRefusesCrossingCall(t *testing.T) {
	p := New(nil, testPricing(), false, estimateStore(true))
	p.SetAdmissionEstimator(fixedEstimate(5.0))
	estimateSpend(t, p, "98.00")

	rc := makeRC("gpt-4o", "openai", map[string]string{"key_org_id": "org-1"})
	result := p.ProcessRequest(context.Background(), rc)
	if result.Error == nil {
		t.Fatal("a call whose worst case crosses the limit must be refused")
	}
	if result.Error.Code != "org_budget_exceeded" {
		t.Errorf("code = %q, want org_budget_exceeded", result.Error.Code)
	}

	// A call whose worst case fits in what is left is admitted.
	p.SetAdmissionEstimator(fixedEstimate(1.5))
	rc2 := makeRC("gpt-4o", "openai", map[string]string{"key_org_id": "org-1"})
	if r := p.ProcessRequest(context.Background(), rc2); r.Error != nil {
		t.Errorf("a call that fits was refused: %s %s", r.Error.Code, r.Error.Message)
	}
}

// TestPerOrg_AdmissionEstimateOffAdmitsCrossingCall pins the default: without
// the opt-in the crossing call is still served.
func TestPerOrg_AdmissionEstimateOffAdmitsCrossingCall(t *testing.T) {
	p := New(nil, testPricing(), false, estimateStore(false))
	p.SetAdmissionEstimator(fixedEstimate(5.0))
	estimateSpend(t, p, "98.00")

	rc := makeRC("gpt-4o", "openai", map[string]string{"key_org_id": "org-1"})
	if r := p.ProcessRequest(context.Background(), rc); r.Error != nil {
		t.Errorf("default must admit the crossing call: %s %s", r.Error.Code, r.Error.Message)
	}
}

// TestPerOrg_AdmissionEstimateUnpricedIsUnenforceable: under the opt-in a call
// that cannot be priced is refused 400 budget_unenforceable, not admitted free.
func TestPerOrg_AdmissionEstimateUnpricedIsUnenforceable(t *testing.T) {
	for name, est := range map[string]func(*models.RequestContext) CallEstimate{
		"nil estimator": nil,
		"unpriced":      stateEstimate(Unpriced),
	} {
		t.Run(name, func(t *testing.T) {
			p := New(nil, testPricing(), false, estimateStore(true))
			if est != nil {
				p.SetAdmissionEstimator(est)
			}
			rc := makeRC("gpt-4o", "openai", map[string]string{"key_org_id": "org-1"})
			r := p.ProcessRequest(context.Background(), rc)
			if r.Error == nil || r.Error.Status != 400 || r.Error.Code != "budget_unenforceable" {
				t.Fatalf("got %+v, want 400 budget_unenforceable", r.Error)
			}
		})
	}
}

// TestPerOrg_AdmissionEstimateLedgerUnreadableRefuses: under the opt-in a
// shared ledger that cannot be read refuses the org's call with 503
// budget_state_unavailable; without it the local counter is used as before.
func TestPerOrg_AdmissionEstimateLedgerUnreadableRefuses(t *testing.T) {
	for _, tc := range []struct {
		name              string
		available, readOK bool
	}{{"breaker open", false, false}, {"read fails", true, false}} {
		t.Run(tc.name, func(t *testing.T) {
			p := New(nil, testPricing(), false, estimateStore(true))
			p.SetAdmissionEstimator(fixedEstimate(0.01))
			p.SetRedisBudget(&outageLedger{available: tc.available, readOK: tc.readOK})
			rc := makeRC("gpt-4o", "openai", map[string]string{"key_org_id": "org-1"})
			r := p.ProcessRequest(context.Background(), rc)
			if r.Error == nil || r.Error.Status != 503 || r.Error.Code != "budget_state_unavailable" {
				t.Fatalf("got %+v, want 503 budget_state_unavailable", r.Error)
			}
		})
	}

	p := New(nil, testPricing(), false, estimateStore(false))
	p.SetRedisBudget(&outageLedger{available: true, readOK: false})
	rc := makeRC("gpt-4o", "openai", map[string]string{"key_org_id": "org-1"})
	if r := p.ProcessRequest(context.Background(), rc); r.Error != nil {
		t.Errorf("default must keep using the local counter: %s", r.Error.Code)
	}
}

// TestPerOrg_AdmissionEstimateNeverRefusesThrottleOrWarn: the estimate refuses
// only a block level.
func TestPerOrg_AdmissionEstimateNeverRefusesThrottleOrWarn(t *testing.T) {
	for _, action := range []string{tenant.BudgetActionWarn, tenant.BudgetActionThrottle} {
		store := testTenantStore("org-1", &tenant.BudgetsConfig{
			Enabled: true, DefaultPeriod: "monthly", OrgLimit: 100, Action: action, ThrottleRPM: 1000, AdmissionEstimate: true,
		})
		p := New(nil, testPricing(), false, store)
		p.SetAdmissionEstimator(fixedEstimate(5.0))
		estimateSpend(t, p, "98.00")
		rc := makeRC("gpt-4o", "openai", map[string]string{"key_org_id": "org-1"})
		if r := p.ProcessRequest(context.Background(), rc); r.Error != nil {
			t.Errorf("%s level refused on the estimate: %s", action, r.Error.Code)
		}
	}
}
