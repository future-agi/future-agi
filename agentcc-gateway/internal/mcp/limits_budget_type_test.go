package mcp

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A run's tool-call count has no window to wait out and no spend behind it,
// so its refusal is the run guard's type, payment_required, answered in band
// with no status and no Retry-After.
func TestToolCallCountExhaustedAnswersAsRunGuardRefusal(t *testing.T) {
	d := toolBudgetExhausted("run-1")
	if d.Code != "tool_budget_exhausted" {
		t.Fatalf("code = %q", d.Code)
	}
	if d.Type != models.ErrTypePaymentRequired {
		t.Errorf("type = %q, want %q", d.Type, models.ErrTypePaymentRequired)
	}
	if !d.InBand() || d.HTTPStatus != 0 || d.RetryAfterSec != 0 || d.Header.Get("Retry-After") != "" {
		t.Errorf("answer = rpc %d, status %d, retry-after %d; want the in-band answer", d.RPCCode, d.HTTPStatus, d.RetryAfterSec)
	}
	if m, _ := d.Metadata.(map[string]any); m == nil || m["resets_at"] != nil || m["retry_after_s"] != nil {
		t.Errorf("metadata = %v, want no reset time and no retry_after_s", d.Metadata)
	}
}
