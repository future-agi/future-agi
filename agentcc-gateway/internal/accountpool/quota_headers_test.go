package accountpool

import (
	"net/http"
	"testing"
)

func TestQuotaHeaderPercentScalesAnthropicFractionOnly(t *testing.T) {
	q := NewQuotaTracker()
	a := &Account{ID: "acct"}
	q.ObserveResponse(a.ID, "", http.StatusOK, http.Header{
		"Anthropic-Ratelimit-Unified-5h-Utilization": {"0.33"},
		"X-Codex-Primary-Used-Percent":               {"1"},
	})
	got := q.Snapshot(a)
	var five, primary *QuotaWindow
	for i := range got.Windows {
		w := &got.Windows[i]
		if w.Name == "5h" {
			five = w
		}
		if w.Name == "primary" {
			primary = w
		}
	}
	if five == nil || five.UsedPct != 33 {
		t.Fatalf("anthropic 5h used=%v, want 33", five)
	}
	if primary == nil || primary.UsedPct != 1 {
		t.Fatalf("codex primary used=%v, want 1", primary)
	}
}
