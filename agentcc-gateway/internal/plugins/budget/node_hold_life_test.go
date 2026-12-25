package budget

import (
	"context"
	"testing"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// The shared hold of a budget in the config file lives as long as its own call may
// run, and never less than the time in which a waiting charge is sent again.
func TestAConfigBudgetsHoldLastsAsLongAsItsCall(t *testing.T) {
	for name, tc := range map[string]struct {
		deadline, longest, want time.Duration
	}{
		"a long call":                      {20 * time.Minute, time.Hour, 20*time.Minute + budgetpkg.HoldGrace},
		"a short call beside longer ones":  {10 * time.Second, time.Hour, budgetpkg.MinHoldTTL},
		"no deadline":                      {0, time.Hour, time.Hour + budgetpkg.HoldGrace},
		"no deadline, and no longer calls": {0, time.Minute, budgetpkg.MinHoldTTL},
		"nothing is set":                   {0, 0, budgetpkg.MinHoldTTL},
	} {
		t.Run(name, func(t *testing.T) {
			tracker := budgetpkg.NewTracker(config.BudgetsConfig{Enabled: true, DefaultPeriod: "daily", Org: &config.BudgetLevelConfig{Limit: 5}})
			tracker.SetMaxCallTime(tc.longest)
			shared := &recordingHolds{fakeSharedHoldBackend: newFakeSharedHoldBackend()}
			tracker.SetGlobalBudgetBackend(shared)
			p := New(tracker, testPricing(), true, nil)
			p.SetAdmissionEstimator(fixedEstimate(0.5))
			ctx := context.Background()
			if tc.deadline > 0 {
				var cancel context.CancelFunc
				ctx, cancel = context.WithTimeout(ctx, tc.deadline)
				defer cancel()
			}
			rc := makeRC("gpt-4o", "acme", nil)
			rc.Request = &models.ChatCompletionRequest{Model: "gpt-4o"}
			if res := p.ProcessRequest(ctx, rc); res.Error != nil {
				t.Fatal(res.Error)
			}
			if len(shared.ttls) != 1 {
				t.Fatalf("%d holds, want one", len(shared.ttls))
			}
			if got := shared.ttls[0]; got > tc.want || got < tc.want-time.Second {
				t.Errorf("held for %v, want %v", got, tc.want)
			}
		})
	}
}
