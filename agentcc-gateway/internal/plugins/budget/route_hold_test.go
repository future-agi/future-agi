package budget

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// passThroughRoutes answer with a model's text on a route other than chat.
var passThroughRoutes = []string{"responses", "anthropic_messages", "genai_generate", "completion"}

func onRoute(endpoint, model string) *models.RequestContext {
	rc := holdRulesRC(model)
	rc.EndpointType = endpoint
	return rc
}

// Parallel calls on the other routes share a small budget: each holds what a call
// of the level usually costs, and not the most that it can cost.
func TestParallelCallsOnOtherRoutesShareASmallBudget(t *testing.T) {
	const worst = 0.04 // of one call, on a limit of 0.05
	for _, tc := range []struct {
		name, model string
		before      string // the cost of a call that ended before, "" for none
	}{
		{"the budget has its own price for the model", "gpt-4o", ""},
		{"a call has ended before", "listed", "0.001"},
	} {
		for _, endpoint := range passThroughRoutes {
			t.Run(tc.name+"/"+endpoint, func(t *testing.T) {
				onEachLedger(t, func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin) {
					p := build(keyBudget(&tenant.BudgetLevelConfig{Limit: 0.05}), priceList(map[string]float64{tc.model: worst}))
					if tc.before != "" {
						settle(p, admit(t, p, onRoute(endpoint, tc.model)), tc.before)
					}
					for range 8 {
						admit(t, p, onRoute(endpoint, tc.model))
					}
				})
			})
		}
	}
}

// The dearest call of the level counts for the next ones, up to what they can cost.
func TestACallOnAnotherRouteHoldsTheDearestCallBeforeIt(t *testing.T) {
	onEachLedger(t, func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin) {
		p := build(keyBudget(&tenant.BudgetLevelConfig{Limit: 1}), priceList(map[string]float64{"listed": 0.6, "small": 0.1}))
		settle(p, admit(t, p, onRoute("responses", "listed")), "0.3")
		settle(p, admit(t, p, onRoute("responses", "listed")), "0.01")
		admit(t, p, onRoute("responses", "listed"))
		wantHeld(t, p, 0.3, nil)
		admit(t, p, onRoute("responses", "small"))
		wantHeld(t, p, 0.4, nil)
		wantRetry(t, refuse(t, p, onRoute("responses", "listed")))
	})
}

// A call that nothing is known of before it is sent, such as a transcription, holds
// budgets.default_hold_usd until the budget has recorded a cost, and then the dearest
// call when that is less. A chat call always holds the default.
func TestACallWithoutAnEstimateHoldsAtMostTheDefault(t *testing.T) {
	onEachLedger(t, func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin) {
		p := build(keyBudget(&tenant.BudgetLevelConfig{Limit: 1}), stateEstimate(Unestimated))
		p.SetDefaultHold(0.4)
		for _, tc := range []struct {
			endpoint string
			want     float64
			cost     string // of the call, which the next one knows
		}{
			{"transcription", 0.4, "0.01"},
			{"transcription", 0.01, "0.02"},
			{"ocr", 0.02, "0.5"},
			{"transcription", 0.4, "0.01"},
			{"chat", 0.4, "0.01"},
		} {
			rc := admit(t, p, onRoute(tc.endpoint, "listed"))
			wantHeld(t, p, tc.want, nil)
			settle(p, rc, tc.cost)
		}
	})
}

// Before the first call nothing is known of a model that the budget has no price of
// its own for: a call holds the most that it can cost. A chat call always does, and so
// does every call under budgets.admission_estimate.
func TestWhatHoldsTheMostThatItCanCost(t *testing.T) {
	onEachLedger(t, func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin) {
		prices := priceList(map[string]float64{"listed": 0.6, "gpt-4o": 0.6})
		p := build(keyBudget(&tenant.BudgetLevelConfig{Limit: 1}), prices)
		first := admit(t, p, onRoute("responses", "listed"))
		wantHeld(t, p, 0.6, nil)
		settle(p, first, "0.01")
		admit(t, p, onRoute("chat", "gpt-4o"))
		wantHeld(t, p, 0.6, nil)

		strict := keyBudget(&tenant.BudgetLevelConfig{Limit: 1})
		strict.AdmissionEstimate = true
		p = build(strict, prices)
		settle(p, admit(t, p, onRoute("responses", "gpt-4o")), "0.01")
		admit(t, p, onRoute("responses", "gpt-4o"))
		wantHeld(t, p, 0.6, nil)
	})
}

// A fallback on such a route is held as its first target was.
func TestAFallbackOnAnotherRouteHoldsWhatACallUsuallyCosts(t *testing.T) {
	onEachLedger(t, func(t *testing.T, build func(*tenant.BudgetsConfig, Estimator) *Plugin) {
		p := build(keyBudget(&tenant.BudgetLevelConfig{Limit: 1}), priceList(map[string]float64{"listed": 0.6, "dear": 5}))
		settle(p, admit(t, p, onRoute("responses", "listed")), "0.1")
		for range 4 {
			if err := moveTo(p, admit(t, p, onRoute("responses", "listed")), "dear"); err != nil {
				t.Fatalf("refused: %s", err.Message)
			}
		}
		wantHeld(t, p, 0.4, nil)
	})
}
