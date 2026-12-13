package anthropicfmt

import (
	"encoding/json"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A budget block is HTTP 429 of type insufficient_quota on the Messages
// dialect too: the type is not derived from the status (rate_limit_error),
// there is no Retry-After, and the stream's error event says the same.

func budgetBlockError() *models.APIError {
	return &models.APIError{
		Status: 429, Type: "insufficient_quota", Code: "budget_exceeded",
		Message: "Budget exceeded for team 'eng'. Raise the limit in Gateway > Budgets or wait for the period to reset.",
	}
}

func TestWriteAPIErrorBudgetBlockIsInsufficientQuota(t *testing.T) {
	w := httptest.NewRecorder()
	WriteAPIError(w, budgetBlockError())
	var body struct {
		Type  string
		Error struct{ Type, Code, Message string }
	}
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
		t.Fatal(err)
	}
	if w.Code != 429 || body.Type != "error" || body.Error.Type != "insufficient_quota" || body.Error.Code != "budget_exceeded" {
		t.Fatalf("status %d body %s, want 429 error of type insufficient_quota, code budget_exceeded", w.Code, w.Body)
	}
	if !strings.HasPrefix(body.Error.Message, "Budget exceeded for ") {
		t.Errorf("message = %q", body.Error.Message)
	}
	if got := w.Header().Get("Retry-After"); got != "" {
		t.Errorf("Retry-After = %q, want none", got)
	}
}

func TestStreamErrorEventBudgetBlockIsInsufficientQuota(t *testing.T) {
	ev := string(StreamErrorEvent(budgetBlockError()))
	if !strings.HasPrefix(ev, "event: error\ndata: ") {
		t.Fatalf("event = %q", ev)
	}
	var body struct {
		Type  string
		Error struct{ Type, Code, Message string }
	}
	data := strings.TrimSuffix(strings.TrimPrefix(ev, "event: error\ndata: "), "\n\n")
	if err := json.Unmarshal([]byte(data), &body); err != nil {
		t.Fatal(err)
	}
	if body.Error.Type != "insufficient_quota" || body.Error.Code != "budget_exceeded" {
		t.Errorf("stream error = %s, want type insufficient_quota, code budget_exceeded", data)
	}
}

// A rate limit stays a rate limit, with its Retry-After.
func TestWriteAPIErrorRateLimitUnchanged(t *testing.T) {
	w := httptest.NewRecorder()
	WriteAPIError(w, &models.APIError{Status: 429, Type: models.ErrTypeRateLimit, Code: "rate_limit_exceeded", Message: "slow down", RetryAfterSec: 7})
	if w.Code != 429 || w.Header().Get("Retry-After") != "7" || !strings.Contains(w.Body.String(), `"rate_limit_error"`) {
		t.Fatalf("status %d Retry-After %q body %s", w.Code, w.Header().Get("Retry-After"), w.Body)
	}
	if ev := string(StreamErrorEvent(&models.APIError{Status: 429, Type: models.ErrTypeRateLimit, Code: "budget_throttled", Message: "throttled", RetryAfterSec: 3})); !strings.Contains(ev, `"rate_limit_error"`) {
		t.Errorf("a budget throttle's stream event = %q, want rate_limit_error", ev)
	}
}
