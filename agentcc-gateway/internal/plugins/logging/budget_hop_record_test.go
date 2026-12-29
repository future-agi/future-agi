package logging

import (
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

func TestBuildRecordBudgetHopRefusalCategoryAndCode(t *testing.T) {
	refusal := &models.APIError{
		Status:        http.StatusTooManyRequests,
		Type:          models.ErrTypeRateLimit,
		Code:          "budget_throttled",
		Message:       "the requests in flight hold what is left",
		RetryAfterSec: 1,
	}

	for _, stream := range []bool{false, true} {
		rc := &models.RequestContext{
			RequestID: "req-budget-hop",
			Model:     "gpt-4o",
			IsStream:  stream,
			Metadata:  map[string]string{},
		}
		rc.BudgetHopRefusal = refusal
		rc.AddError(routing.BudgetHopError(rc, routing.SkipHop(nil, models.ReasonSkippedBudget)))

		rec := buildRecord(rc, config.RequestLoggingConfig{})
		if rec.StatusCode != http.StatusTooManyRequests {
			t.Fatalf("stream=%t: StatusCode=%d, want 429", stream, rec.StatusCode)
		}
		if rec.ErrorCategory != "budget" {
			t.Fatalf("stream=%t: ErrorCategory=%q, want budget", stream, rec.ErrorCategory)
		}
		if rec.ErrorCode != "budget_throttled" {
			t.Fatalf("stream=%t: ErrorCode=%q, want budget_throttled", stream, rec.ErrorCode)
		}
		if rec.ErrorSource != errorSourceGateway {
			t.Fatalf("stream=%t: ErrorSource=%q, want %q", stream, rec.ErrorSource, errorSourceGateway)
		}
	}
}
