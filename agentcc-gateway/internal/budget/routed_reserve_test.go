package budget

import (
	"context"
	"math"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func perModelKey(perModel map[string]float64) *Tracker {
	return NewTracker(config.BudgetsConfig{Enabled: true, Keys: map[string]config.BudgetLevelConfig{
		"ci": {Limit: 100, PerModel: perModel, Period: "monthly", Hard: boolPtr(true)}}})
}

// A call is held under the name its cost will be booked under, so a call that
// runs counts against the same limit as one that has ended.
func TestRoutedCallIsHeldUnderTheModelItIsBookedUnder(t *testing.T) {
	reserve := func(tr *Tracker) (CheckResult, *Reservation) {
		return tr.ReserveBudgetUsersRouted(context.Background(), "", nil, "ci", "asked", "sent", nil, 3)
	}
	for _, tc := range []struct {
		name     string
		perModel map[string]float64
		second   bool
	}{
		{"both limited: the sent one fills", map[string]float64{"asked": 100, "sent": 5}, false},
		{"both limited: the asked one does not", map[string]float64{"asked": 5, "sent": 100}, true},
		{"only the asked one limited", map[string]float64{"asked": 5}, false},
		{"only the sent one limited", map[string]float64{"sent": 5}, false},
	} {
		running := perModelKey(tc.perModel)
		if first, _ := reserve(running); !first.Allowed {
			t.Fatalf("%s: the first call was refused: %s", tc.name, first.BlockMsg)
		}
		ended := perModelKey(tc.perModel)
		ended.RecordSpendUsersRouted("", nil, "ci", "asked", "sent", nil, 3)
		for state, tr := range map[string]*Tracker{"running": running, "ended": ended} {
			if res, _ := reserve(tr); res.Allowed != tc.second {
				t.Errorf("%s, first call %s: second admitted = %t, want %t", tc.name, state, res.Allowed, tc.second)
			}
		}
	}
}

// A name with its provider in front is the same model: it is held once and
// against that model's limit.
func TestNameWithProviderIsHeldAgainstTheModelsLimit(t *testing.T) {
	for _, routed := range []string{"", "m"} {
		tr := perModelKey(map[string]float64{"m": 5})
		first, hold := tr.ReserveBudgetUsersRouted(context.Background(), "", nil, "ci", "openai/m", routed, nil, 3)
		if !first.Allowed {
			t.Fatalf("routed %q: the first call was refused: %s", routed, first.BlockMsg)
		}
		if second, _ := tr.ReserveBudgetUsersRouted(context.Background(), "", nil, "ci", "openai/m", routed, nil, 3); second.Allowed {
			t.Errorf("routed %q: $3 + $3 admitted at once under the model's $5 limit", routed)
		}
		hold.Release()
		if third, _ := tr.ReserveBudgetUsersRouted(context.Background(), "", nil, "ci", "openai/m", routed, nil, 3); !third.Allowed {
			t.Errorf("routed %q: refused after the first call ended: %s", routed, third.BlockMsg)
		}
	}
}

func TestRoutedCallWithAnInvalidEstimateIsRefusedByEitherLimit(t *testing.T) {
	for _, limited := range []string{"asked", "sent"} {
		tr := NewTracker(config.BudgetsConfig{Enabled: true, Keys: map[string]config.BudgetLevelConfig{
			"ci": {PerModel: map[string]float64{limited: 5}, Period: "monthly", Hard: boolPtr(true)}}})
		if res, _ := tr.ReserveBudgetUsersRouted(context.Background(), "", nil, "ci", "asked", "sent", nil, math.NaN()); res.Allowed {
			t.Errorf("limit on %q: a call with no valid estimate was admitted", limited)
		}
	}
}

// The limit, the hold and the cost of a model use one name, whether the limit
// and the call give its provider or not.
func TestLimitHoldAndCostUseOneName(t *testing.T) {
	for _, names := range [][]string{
		{"gpt-4o", "openai/gpt-4o", "azure/gpt-4o"},
		{"llama-3", "meta-llama/llama-3"},
		{"bedrock/arn:aws:bedrock:us-east-1::inference-profile/m"},
	} {
		for _, limit := range names {
			for _, first := range names {
				for _, second := range names {
					tr := perModelKey(map[string]float64{limit: 5})
					_, hold := tr.ReserveBudget("", "", "ci", first, nil, 3)
					if hold == nil {
						t.Fatalf("limit %s: the first call of %s was refused", limit, first)
					}
					if res, _ := tr.ReserveBudget("", "", "ci", second, nil, 3); res.Allowed {
						t.Errorf("limit %s: %s admitted beside a running %s", limit, second, first)
					}
					hold.Release()
					tr.RecordSpend("", "", "ci", first, nil, 3)
					if res, _ := tr.ReserveBudget("", "", "ci", second, nil, 3); res.Allowed {
						t.Errorf("limit %s: %s admitted after the cost of %s", limit, second, first)
					}
					if res, _ := tr.ReserveBudget("", "", "ci", second, nil, 2); !res.Allowed {
						t.Errorf("limit %s: %s refused though it fits beside the cost of %s: %s", limit, second, first, res.BlockMsg)
					}
				}
			}
		}
	}
}
