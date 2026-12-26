package budget

import (
	"context"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestRoutedLongPathServingLimitFillsWhenBothCapped(t *testing.T) {
	hard := true
	for _, limitKey := range []string{"x", "openai/x", "openrouter/openai/x"} {
		t.Run(limitKey, func(t *testing.T) {
			tr := NewTracker(config.BudgetsConfig{
				Enabled:       true,
				DefaultPeriod: "total",
				Keys: map[string]config.BudgetLevelConfig{
					"my-key": {
						Limit: 1000,
						Hard:  &hard,
						PerModel: map[string]float64{
							"public": 50,
							limitKey: 5,
						},
					},
				},
			})

			first, hold := tr.ReserveBudgetUsersRouted(
				context.Background(), "", nil, "my-key", "public", "openrouter/openai/x", nil, 3,
			)
			if !first.Allowed {
				t.Fatalf("first call refused: %s", first.BlockMsg)
			}
			// While the $3 hold is active, a second $3 call must be refused by x's $5 cap.
			if second, _ := tr.ReserveBudgetUsersRouted(
				context.Background(), "", nil, "my-key", "public", "openrouter/openai/x", nil, 3,
			); second.Allowed {
				t.Fatalf("second concurrent call allowed despite $5 serving-model limit")
			}
			hold.Release()

			tr.RecordSpendUsersRouted("", nil, "my-key", "public", "openrouter/openai/x", nil, 3)
			if next, _ := tr.ReserveBudgetUsersRouted(
				context.Background(), "", nil, "my-key", "public", "openrouter/openai/x", nil, 3,
			); next.Allowed {
				t.Fatalf("second sequential call allowed after $3 spend on $5 serving-model limit")
			}
		})
	}
}
