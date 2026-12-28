package budget

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func wantSpend(t *testing.T, p *Plugin, want float64) {
	t.Helper()
	if got := keySpend(p); got != want {
		t.Errorf("booked $%v, want $%v", got, want)
	}
}

// A call with a price before it is sent and none after it is booked at its
// estimate, so such calls close a hard budget.
func TestUnpricedAnswerIsBookedAtItsEstimate(t *testing.T) {
	onEachLedger(t, func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin) {
		p := build(keyBudget(&tenant.BudgetLevelConfig{Limit: 2}), fixedEstimate(1))
		for range 2 {
			rc := admit(t, p, holdRulesRC("listed"))
			settle(p, rc, "")
			if rc.Metadata["budget_unpriced_warning"] != "true" {
				t.Error("the call is not marked as unpriced")
			}
		}
		wantSpend(t, p, 2)
		wantHeld(t, p, 0, nil)
		if err := refuse(t, p, holdRulesRC("listed")); err.Code == "budget_throttled" {
			t.Errorf("refused with %s: %s, want the refusal of a spent budget", err.Code, err.Message)
		}
	})
}

// The estimate booked is that of the attempt that answered, not the most that
// an attempt was held for.
func TestUnpricedAnswerIsBookedAtTheEstimateOfItsAttempt(t *testing.T) {
	prices := map[string]float64{"dear": 3, "cheap": 1}
	for _, tc := range []struct {
		name  string
		tried []string
		want  float64
	}{
		{"a cheaper fallback", []string{"dear", "cheap"}, 1},
		{"a dearer fallback", []string{"cheap", "dear"}, 3},
		{"a fallback with no price", []string{"dear", "in-house"}, 3}, // what the call was held at before
		{"a fallback with no price after a cheap one", []string{"dear", "cheap", "in-house"}, 3},
		{"a fallback from a model with no price", []string{"in-house", "cheap"}, 1},
		{"a third target", []string{"dear", "in-house", "cheap"}, 1},
		{"a retry", []string{"dear", "cheap", "cheap"}, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			onEachLedger(t, func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin) {
				p := build(keyBudget(&tenant.BudgetLevelConfig{Limit: 10}), priceList(prices))
				rc := admit(t, p, holdRulesRC(tc.tried[0]))
				for _, model := range tc.tried[1:] {
					if err := moveTo(p, rc, model); err != nil {
						t.Fatalf("move to %s refused: %s", model, err.Message)
					}
				}
				settle(p, rc, "")
				wantSpend(t, p, tc.want)
			})
		})
	}
}

// A fallback that had no room was not called: the answer is of the target
// before it.
func TestUnpricedAnswerAfterASkippedFallback(t *testing.T) {
	onEachLedger(t, func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin) {
		p := build(keyBudget(&tenant.BudgetLevelConfig{Limit: 3}), priceList(map[string]float64{"dear": 3, "cheap": 1}))
		admit(t, p, holdRulesRC("cheap"))
		rc := admit(t, p, holdRulesRC("cheap"))
		if err := moveTo(p, rc, "dear"); err == nil {
			t.Fatal("the dear fallback had room")
		}
		settle(p, rc, "")
		wantSpend(t, p, 1)
	})
}

// The default hold is a guess and is never booked, and nothing is booked for a
// call that cost nothing or was not served.
func TestWhatAnUnpricedCallIsNotBookedAt(t *testing.T) {
	answered := func(p *Plugin, rc *models.RequestContext) { settle(p, rc, "") }
	for _, tc := range []struct {
		name     string
		estimate Estimator
		end      func(p *Plugin, rc *models.RequestContext)
		want     float64
	}{
		{"the default hold", stateEstimate(Unestimated), answered, 5}, // as with no price at all
		{"no price at all", stateEstimate(Unpriced), answered, 5},
		{"a free model", fixedEstimate(0), answered, 0},
		{"a cost that the answer states", fixedEstimate(1), func(p *Plugin, rc *models.RequestContext) { settle(p, rc, "0.25") }, 0.25},
		{"a cache hit", fixedEstimate(1), func(p *Plugin, rc *models.RequestContext) {
			rc.Flags.CacheHit = true
			settle(p, rc, "")
		}, 0},
		{"a failed call", fixedEstimate(1), func(p *Plugin, rc *models.RequestContext) {
			// Unpriced for an earlier attempt that used tokens.
			rc.Metadata["cost_source"] = string(models.CostSourceUnpriced)
			rc.AddError(models.ErrInternal("the provider failed"))
			p.ProcessResponse(context.Background(), rc)
			rc.RunFinalizers()
		}, 0},
		{"an answer without usage", fixedEstimate(1), func(p *Plugin, rc *models.RequestContext) {
			rc.Metadata["cost_source"] = string(models.CostSourceUnpriced)
			rc.Response = &models.ChatCompletionResponse{}
			p.ProcessResponse(context.Background(), rc)
			rc.RunFinalizers()
		}, 0},
	} {
		t.Run(tc.name, func(t *testing.T) {
			onEachLedger(t, func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin) {
				p := build(keyBudget(&tenant.BudgetLevelConfig{Limit: 5}), tc.estimate)
				p.SetDefaultHold(0.1)
				tc.end(p, admit(t, p, holdRulesRC("some-model")))
				wantSpend(t, p, tc.want)
				wantHeld(t, p, 0, nil)
			})
		})
	}
}

// A level that only warns holds nothing, so there is no estimate to book.
func TestUnpricedAnswerUnderALevelThatOnlyWarns(t *testing.T) {
	hard := false
	cfg := keyBudget(&tenant.BudgetLevelConfig{Limit: 2, Hard: &hard})
	p := New(nil, testPricing(), false, testTenantStore(holdRulesOrg, cfg))
	p.SetAdmissionEstimator(fixedEstimate(1))
	settle(p, admit(t, p, holdRulesRC("listed")), "")
	wantSpend(t, p, 0)
}

// An internal key's call to a managed provider has no billing mode when no
// credits pay for it, so its estimate counts.
func TestUnpricedAnswerOfAnInternalKeyIsBookedAtItsEstimate(t *testing.T) {
	for mode, want := range map[string]float64{"": 1, models.BillingModeManaged: 0} {
		t.Run("mode="+mode, func(t *testing.T) {
			onEachLedger(t, func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin) {
				p := build(keyBudget(&tenant.BudgetLevelConfig{Limit: 5}), fixedEstimate(1))
				rc := admit(t, p, holdRulesRC("listed"))
				rc.Metadata["key_type"], rc.Metadata["billing_mode"] = "internal", mode
				rc.AddAttempt(models.Attempt{CredentialType: models.CredentialManaged, Outcome: models.OutcomeSuccess})
				settle(p, rc, "")
				wantSpend(t, p, want)
			})
		})
	}
}

// Future AGI credits charge nothing for a call with no price, so a budget books
// nothing for it. Who paid is read from the attempt that answered.
func TestUnpricedAnswerPaidWithCreditsIsBookedAtNothing(t *testing.T) {
	const managed, own, failed, ok = models.CredentialManaged, models.CredentialBYOK, models.OutcomeError, models.OutcomeSuccess
	for _, tc := range []struct {
		name     string
		mode     models.CredentialType
		attempts []models.Attempt
		want     float64
	}{
		{"credits", managed, []models.Attempt{{CredentialType: managed, Outcome: ok}}, 0},
		{"own key", own, []models.Attempt{{CredentialType: own, Outcome: ok}}, 1},
		{"credits with no attempt on record", managed, nil, 0},
		{"own key with no attempt on record", own, nil, 1},
		{"own key falls back to credits", managed, []models.Attempt{{CredentialType: own, Outcome: failed}, {CredentialType: managed, Outcome: ok}}, 0},
		{"credits fall back to an own key", own, []models.Attempt{{CredentialType: managed, Outcome: failed}, {CredentialType: own, Outcome: ok}}, 1},
		{"credits, the mode is of the target before", own, []models.Attempt{{CredentialType: own, Outcome: failed}, {CredentialType: managed, Outcome: ok}}, 0},
		{"own key, the mode is of the target before", managed, []models.Attempt{{CredentialType: managed, Outcome: failed}, {CredentialType: own, Outcome: ok}}, 1},
		{"credits after a target that was not called", managed, []models.Attempt{{CredentialType: managed, Outcome: ok}, {CredentialType: own, Outcome: models.OutcomeSkipped}}, 0},
		{"a stream on credits that was cut", managed, []models.Attempt{{CredentialType: own, Outcome: failed}, {CredentialType: managed, Outcome: models.OutcomeCancelled}}, 0},
		{"a stream on an own key that was cut", own, []models.Attempt{{CredentialType: managed, Outcome: failed}, {CredentialType: own, Outcome: models.OutcomeCancelled}}, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			onEachLedger(t, func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin) {
				p := build(keyBudget(&tenant.BudgetLevelConfig{Limit: 5}), fixedEstimate(1))
				rc := admit(t, p, holdRulesRC("listed"))
				rc.Metadata["billing_mode"] = string(tc.mode)
				for _, a := range tc.attempts {
					rc.AddAttempt(a)
				}
				settle(p, rc, "")
				wantSpend(t, p, tc.want)
				wantHeld(t, p, 0, nil)
			})
		})
	}
}
