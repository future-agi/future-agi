package spendguard

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// A spend-guard refusal keeps its message under an enforced guardrail.
func TestSpendGuardRefusalsAreReleased(t *testing.T) {
	now := time.Now()
	for name, err := range map[string]*models.APIError{
		"minute cap":  errRequestExceedsMinuteCap(),
		"hour cap":    errRequestExceedsHourCap(),
		"new org":     errNewOrgDailyCap(),
		"velocity":    errVelocity(redisstate.SpendGuardVerdict{Window: "minute", ResetsAt: now.Add(30 * time.Second)}, "key_1", now),
		"budget":      errPaused(pausedByBudget),
		"auto-paused": errPaused(pausedByAnomaly),
	} {
		got := err.InspectedLimitRefusal()
		if got == nil || got.Status != err.Status || got.Code != err.Code || got.Message != err.Message || got.RetryAfterSec != err.RetryAfterSec {
			t.Errorf("%s: released %+v, want %+v", name, got, err)
		} else if (got.RetryAfterSec > 0) != (name == "velocity") {
			t.Errorf("%s: Retry-After is %d", name, got.RetryAfterSec)
		}
	}
}
