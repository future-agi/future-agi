package credits

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A credit refusal keeps its message under an enforced guardrail.
func TestCreditRefusalsAreReleased(t *testing.T) {
	for name, err := range map[string]*models.APIError{
		"key balance":  errKeyCreditsExhausted(0),
		"exhausted":    refusal(billing.ReserveExhausted, 10, billing.Account{}, false),
		"in flight":    refusal(billing.ReserveInFlight, 10, billing.Account{}, false),
		"insufficient": refusal(billing.ReserveInsufficient, 10, billing.Account{}, false),
	} {
		got := err.InspectedLimitRefusal()
		if got == nil || got.Status != 402 || got.Code != err.Code || got.Message != err.Message || got.RetryAfterSec != err.RetryAfterSec {
			t.Errorf("%s: released %+v, want %+v", name, got, err)
		} else if (got.RetryAfterSec > 0) != (name == "in flight") {
			t.Errorf("%s: Retry-After is %d", name, got.RetryAfterSec)
		}
	}
}
