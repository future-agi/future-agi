package keyscope

// GWD2: with the shared store full (writes refused with an OOM reply, reads
// still answered, the breaker closed), a key with a daily USD cap is refused
// once this replica's charges reach the cap, though the shared counter froze
// below it.

import (
	"testing"
	"time"

	ks "github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// fullStore answers reads with the counter frozen at usd and refuses every
// write, staying available: Redis at maxmemory under noeviction.
type fullStore struct{ usd float64 }

func (f *fullStore) RecordSpendOnce(_, _, _, _, _, _ string, _ float64) (float64, bool) {
	return -1, false
}
func (f *fullStore) GetSpend(_, _, _, _ string) (float64, map[string]float64, bool) {
	return f.usd, nil, true
}
func (f *fullStore) Available() bool { return true }

// RED at base: the key is admitted past its $1 daily cap on every call.
func TestGWD2DailyKeyCapRefusesAtItsCapOnAFullStore(t *testing.T) {
	store, keys := newStore(t, "1.00", "daily")
	p := New(store, ks.NewSpend(&fullStore{usd: 0.10}))
	now := time.Date(2026, 11, 29, 12, 0, 0, 0, time.UTC)
	p.now = func() time.Time { return now }
	ctx := admitted(t, store, rawBudgeted)
	call := func(cost string) *models.APIError {
		rc := rcFor(keys[rawBudgeted])
		if res := p.ProcessRequest(ctx, rc); res.Error != nil {
			return res.Error
		}
		rc.Metadata["cost"] = cost
		p.ProcessResponse(ctx, rc)
		return nil
	}
	for i, cost := range []string{"0.40", "0.40", "0.40"} {
		if err := call(cost); err != nil {
			t.Fatalf("call %d refused before the cap ($%.2f of $1.00 spent): %v", i+1, 0.40*float64(i), err)
		}
	}
	err := call("0.01")
	if err == nil {
		t.Fatal("a daily-capped key was admitted after $1.20 of charges on a full store: it spends past its cap while the shared counter is frozen")
	}
	if status, code, _ := refusal(t, err); code != ks.CodeBudgetExhausted {
		t.Fatalf("refusal %d %s, want %s", status, code, ks.CodeBudgetExhausted)
	}
}

func (f *fullStore) RecordLateSpend(id, org, level, key, period, model string, cost float64) bool {
	_, ok := f.RecordSpendOnce(id, org, level, key, period, model, cost)
	return ok
}
