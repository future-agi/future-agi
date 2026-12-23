package alerting

import (
	"net/http"
	"testing"

	alertpkg "github.com/futureagi/agentcc-gateway/internal/alerting"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

func TestStatusClassBudgetHopRefusalIsClient4xx(t *testing.T) {
	refusal := &models.APIError{
		Status:        http.StatusTooManyRequests,
		Type:          models.ErrTypeRateLimit,
		Code:          "budget_throttled",
		Message:       "the requests in flight hold what is left",
		RetryAfterSec: 1,
	}

	for _, reason := range []string{models.ReasonSkippedBudget, models.ReasonPolicy} {
		for _, stream := range []bool{false, true} {
			for _, cred := range []string{"gateway", "org_key"} {
				rc := newTestRC()
				rc.IsStream = stream
				rc.Metadata["credential_source"] = cred
				rc.BudgetHopRefusal = refusal
				rc.Response = nil
				rc.AddError(routing.SkipHop(nil, reason))

				got := statusClass(rc)
				if got != alertpkg.StatusClassClient {
					t.Fatalf("reason=%s stream=%t cred=%s: statusClass=%q, want %q", reason, stream, cred, got, alertpkg.StatusClassClient)
				}
			}
		}
	}
}
