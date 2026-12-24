package keyscope

import (
	"testing"
	"time"
)

// A key's spent budget keeps its message under an enforced guardrail. A route
// outside the key's scope does not: that message quotes the request's path.
func TestKeyBudgetRefusalIsReleased(t *testing.T) {
	err := ErrBudgetExhausted("key_1", Budget{}, 0, time.Now())
	if got := err.InspectedLimitRefusal(); got == nil || got.Status != 402 || got.Code != CodeBudgetExhausted || got.Message != err.Message {
		t.Errorf("released %+v, want %+v", got, err)
	}
	if got := ErrScopeDenied(Scope{}, "POST", "/v1/text-from-the-request").InspectedLimitRefusal(); got != nil {
		t.Errorf("released a scope refusal: %+v", got)
	}
}
