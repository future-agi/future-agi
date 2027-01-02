package budget

import (
	"context"
	"fmt"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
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

func fixedEstimate(usd float64) Estimator {
	return func(context.Context, *models.RequestContext, Attempt) CallEstimate {
		return CallEstimate{State: Estimated, USD: usd}
	}
}

// stateEstimate is an estimator that knows only whether the call has a price.
func stateEstimate(state EstimateState) Estimator {
	return func(context.Context, *models.RequestContext, Attempt) CallEstimate { return CallEstimate{State: state} }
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
	for name, est := range map[string]Estimator{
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

// TestNodeBudgetRefusalLogsTheEstimate: the refusal of a budget in the config
// file states only what was spent, so the log says what the call would cost.
func TestNodeBudgetRefusalLogsTheEstimate(t *testing.T) {
	for _, tc := range []struct {
		name     string
		budgets  config.BudgetsConfig
		estimate float64
		budget   string // as the log names it, "" when the call is served
	}{
		{"organization", config.BudgetsConfig{Org: &config.BudgetLevelConfig{Limit: 10}}, 15.9, "org:org"},
		{"key", config.BudgetsConfig{Keys: map[string]config.BudgetLevelConfig{"ci": {Limit: 10}}}, 15.9, "key:ci"},
		{"user", config.BudgetsConfig{Users: map[string]config.BudgetLevelConfig{"ana@example.com": {Limit: 10}}}, 15.9, "user"},
		{"model of a user", config.BudgetsConfig{Users: map[string]config.BudgetLevelConfig{"ana@example.com": {PerModel: map[string]float64{"gpt-4o": 10}}}}, 15.9, "user"},
		{"under the limit", config.BudgetsConfig{Org: &config.BudgetLevelConfig{Limit: 10}}, 8, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			buf := captureSlog(t)
			tracker := budgetpkg.NewTracker(tc.budgets)
			p := New(tracker, testPricing(), true, nil)
			p.SetAdmissionEstimator(fixedEstimate(tc.estimate))
			rc := makeRC("gpt-4o", "openai", map[string]string{"auth_key_name": "ci", "auth_key_owner": "ana@example.com"})
			rc.Request = &models.ChatCompletionRequest{Model: "gpt-4o", Messages: []models.Message{
				{Role: "user", Content: []byte(`"` + strings.Repeat("word ", 4000) + `"`)},
			}}
			res := p.ProcessRequest(context.Background(), rc)
			if (res.Error != nil) != (tc.budget != "") {
				t.Fatalf("error = %v, want a refusal by %q", res.Error, tc.budget)
			}
			line := buf.String()
			if strings.Contains(line, "ana@") {
				t.Errorf("the log names the user: %s", line)
			}
			for _, want := range []string{"budget: call refused", "budget=" + tc.budget + " ", "model=gpt-4o", "estimate_usd=15.9", fmt.Sprintf("prompt_tokens=%d", billing.EstimateInputTokens(rc.Request))} {
				if refused := tc.budget != ""; strings.Contains(line, want) != refused {
					t.Errorf("log has %q = %v, want %v: %s", want, !refused, refused, line)
				}
			}
		})
	}
}

// failingHoldLedger answers the first okCalls holds and none after them.
type failingHoldLedger struct {
	outageLedger
	reserveCalls int
	okCalls      int
}

func (l *failingHoldLedger) ReserveHold(string, string, string, string, string, string, float64, float64, float64, time.Duration, bool, ...string) (float64, bool, bool) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.reserveCalls++
	if l.reserveCalls <= l.okCalls {
		return 0, true, true
	}
	return -1, false, false
}

func (l *failingHoldLedger) ExtendHold(string, string, string, string, string, time.Duration) (bool, bool) {
	return false, false
}

func (l *failingHoldLedger) ReleaseHold(string, string, string, string, string, string) bool {
	return false
}

// TestPerOrg_AdmissionEstimateSharedHoldFailureFailsClosed verifies that strict
// admission_estimate fails closed with 503 when the shared Redis hold script
// fails (!ok), while non-strict mode preserves local-hold fallback behavior.
func TestPerOrg_AdmissionEstimateSharedHoldFailureFailsClosed(t *testing.T) {
	t.Run("strict admission refuses on shared hold failure", func(t *testing.T) {
		p := New(nil, testPricing(), false, estimateStore(true))
		p.SetAdmissionEstimator(fixedEstimate(1.0))
		ledger := &failingHoldLedger{outageLedger: outageLedger{available: true, readOK: true}}
		p.SetRedisBudget(ledger)

		rc := makeRC("gpt-4o", "openai", map[string]string{"key_org_id": "org-1"})
		r := p.ProcessRequest(context.Background(), rc)
		if r.Error == nil || r.Error.Status != 503 || r.Error.Code != "budget_state_unavailable" {
			t.Fatalf("got %+v, want 503 budget_state_unavailable", r.Error)
		}
		if ledger.reserveCalls == 0 {
			t.Fatal("expected ReserveHold to be attempted")
		}
	})

	t.Run("non-strict admission keeps existing fallback on shared hold failure", func(t *testing.T) {
		p := New(nil, testPricing(), false, estimateStore(false))
		p.SetAdmissionEstimator(fixedEstimate(1.0))
		ledger := &failingHoldLedger{outageLedger: outageLedger{available: true, readOK: true}}
		p.SetRedisBudget(ledger)

		rc := makeRC("gpt-4o", "openai", map[string]string{"key_org_id": "org-1"})
		r := p.ProcessRequest(context.Background(), rc)
		if r.Error != nil {
			t.Fatalf("non-strict mode should keep allowing on shared hold failure, got %+v", r.Error)
		}
		if ledger.reserveCalls == 0 {
			t.Fatal("expected ReserveHold to be attempted")
		}
	})
}
