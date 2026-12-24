package budget

import (
	"math"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// A block says whether the limit is reached or only the call's estimate would
// pass it, and what was left of it.
func TestBlockSaysWhetherTheEstimateOrTheSpendIsTheReason(t *testing.T) {
	level := func(limit float64, perModel map[string]float64) config.BudgetLevelConfig {
		return config.BudgetLevelConfig{Limit: limit, PerModel: perModel, Period: "monthly", Hard: boolPtr(true)}
	}
	for _, tc := range []struct {
		name       string
		level      config.BudgetLevelConfig
		spent      float64
		onEstimate bool
		left       float64
	}{
		{"estimate over the rest", level(1, nil), 0.6, true, 0.4},
		{"limit reached", level(1, nil), 1, false, 0},
		{"estimate over the rest of the model's limit", level(5, map[string]float64{"m": 1}), 0.6, true, 0.4},
		{"the model's limit reached", level(5, map[string]float64{"m": 1}), 1.2, false, 0},
	} {
		tr := NewTracker(config.BudgetsConfig{Enabled: true, Keys: map[string]config.BudgetLevelConfig{"ci": tc.level}})
		tr.RecordSpend("", "", "ci", "m", nil, tc.spent)
		res, hold := tr.ReserveBudget("", "", "ci", "m", nil, 0.5)
		if res.Allowed || hold != nil {
			t.Fatalf("%s: the call was admitted", tc.name)
		}
		if res.OnEstimate != tc.onEstimate || math.Abs(res.Left-tc.left) > 1e-9 {
			t.Errorf("%s: OnEstimate %t with $%g left, want %t with $%g", tc.name, res.OnEstimate, res.Left, tc.onEstimate, tc.left)
		}
	}
}

// Of two limits that refuse a call, the one that is reached is named: a smaller
// call does not fit it either.
func TestBlockByAReachedLimitWinsOverTheEstimate(t *testing.T) {
	hard := func(limit float64, perModel map[string]float64) config.BudgetLevelConfig {
		return config.BudgetLevelConfig{Limit: limit, PerModel: perModel, Period: "monthly", Hard: boolPtr(true)}
	}
	for _, tc := range []struct {
		name      string
		team, key config.BudgetLevelConfig
		blockedBy string
	}{
		{"reached first", hard(1, nil), hard(1.2, nil), "team:eng"},
		{"reached last", hard(1.2, nil), hard(1, nil), "key:ci"},
		{"reached before the model's", hard(1, nil), hard(5, map[string]float64{"m": 1.2}), "team:eng"},
	} {
		tr := NewTracker(config.BudgetsConfig{Enabled: true, Teams: map[string]config.BudgetLevelConfig{"eng": tc.team},
			Keys: map[string]config.BudgetLevelConfig{"ci": tc.key}})
		tr.RecordSpend("eng", "", "ci", "m", nil, 1)
		if res, _ := tr.ReserveBudget("eng", "", "ci", "m", nil, 0.5); res.Allowed || res.OnEstimate || res.BlockedBy != tc.blockedBy {
			t.Errorf("%s: %+v, want a block by the reached limit %s", tc.name, res, tc.blockedBy)
		}
	}
}

// The calls in flight on another replica fill the limit: what is left is not
// known here. The text names the limit unless the model has one too.
func TestBlockByAnotherReplicasHoldsNamesTheLimit(t *testing.T) {
	for want, level := range map[string]config.BudgetLevelConfig{
		"budget exceeded: key 'ci' concurrent multi-replica limit of $1.00 reached": {Limit: 1},
		"budget exceeded: key 'ci' concurrent multi-replica limit reached":          {Limit: 1, PerModel: map[string]float64{"m": 0.9}},
	} {
		level.Period, level.Hard = "monthly", boolPtr(true)
		shared := newSharedHoldLedger()
		replica := func() *Tracker {
			tr := NewTracker(config.BudgetsConfig{Enabled: true, Keys: map[string]config.BudgetLevelConfig{"ci": level}})
			tr.SetGlobalBudgetBackend(shared)
			return tr
		}
		if res, _ := replica().ReserveBudget("", "", "ci", "m", nil, 0.8); !res.Allowed {
			t.Fatalf("the first call was refused: %s", res.BlockMsg)
		}
		if res, _ := replica().ReserveBudget("", "", "ci", "m", nil, 0.8); res.Allowed || !res.OnEstimate || res.Left != -1 || res.BlockMsg != want {
			t.Errorf("%+v, want a block on the estimate with %q", res, want)
		}
	}
}
