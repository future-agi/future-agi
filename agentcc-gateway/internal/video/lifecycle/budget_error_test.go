package lifecycle

import (
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/video"
)

// A video budget refusal is the same budget block as a chat one: 429 of type
// insufficient_quota with a message that says it is a budget, and no
// Retry-After. A video concurrency limit stays a rate limit.
func TestVideoBudgetExceededIsInsufficientQuota(t *testing.T) {
	e := APIError(video.ErrBudgetExceeded)
	if e.Status != 429 || e.Type != "insufficient_quota" || e.Code != "budget_exceeded" || e.RetryAfterSec != 0 || e.RetryAfter != "" {
		t.Errorf("budget block = %+v, want 429 insufficient_quota budget_exceeded, no Retry-After", e)
	}
	if !strings.HasPrefix(e.Message, "Budget exceeded for ") || !strings.Contains(e.Message, "Gateway > Budgets") {
		t.Errorf("budget block message = %q", e.Message)
	}
	if l := APIError(video.ErrActiveLimit); l.Status != 429 || l.Type != models.ErrTypeRateLimit || l.Code != "rate_limit_exceeded" {
		t.Errorf("active limit = %+v, want it unchanged", l)
	}
}
