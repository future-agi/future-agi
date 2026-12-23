package redisstate

import (
	"testing"
	"time"
)

func TestBudgetStore_Redis_ReserveHold_AdmitsSingleCallAndBlocksConcurrent(t *testing.T) {
	client := skipIfNoRedis(t)
	defer client.Close()

	ts := time.Now().Format("150405.000")
	bs := NewBudgetStore(client, "test:budget:hold:"+ts+":")
	org := "test-org-hold-" + ts

	// Case 1: tiny recorded spend ($0.0001) against $100 limit, solitary call with
	// a full-limit hold must be admitted when nothing else is in flight.
	if _, ok := bs.RecordSpend(org, "org", "", "monthly", "gpt-4o", 0.0001); !ok {
		t.Fatal("RecordSpend failed")
	}

	_, allowed, ok := bs.ReserveHold(org, "org", "", "monthly", "text-embedding-3-small", "hold-1", 100.0, 100.0, 0, time.Minute)
	if !ok || !allowed {
		t.Fatalf("solitary hold after tiny spend: allowed=%v ok=%v, want true/true", allowed, ok)
	}

	// A second concurrent call while hold-1 is active must be refused.
	_, allowed2, ok2 := bs.ReserveHold(org, "org", "", "monthly", "text-embedding-3-small", "hold-2", 100.0, 100.0, 0, time.Minute)
	if !ok2 || allowed2 {
		t.Fatalf("concurrent hold-2: allowed=%v ok=%v, want false/true", allowed2, ok2)
	}

	// After releasing hold-1, the next solitary call is admitted again.
	if !bs.ReleaseHold(org, "org", "", "monthly", "text-embedding-3-small", "hold-1") {
		t.Fatal("ReleaseHold failed")
	}
	_, allowed3, ok3 := bs.ReserveHold(org, "org", "", "monthly", "text-embedding-3-small", "hold-3", 100.0, 100.0, 0, time.Minute)
	if !ok3 || !allowed3 {
		t.Fatalf("solitary hold after release: allowed=%v ok=%v, want true/true", allowed3, ok3)
	}
	bs.ReleaseHold(org, "org", "", "monthly", "text-embedding-3-small", "hold-3")

	// Case 2: small budget ($0.02, $0 spent) with estimate ($0.05) exceeding limit.
	orgSmall := "test-org-small-" + ts
	_, smallAllowed, smallOK := bs.ReserveHold(orgSmall, "org", "", "monthly", "gpt-4o", "small-1", 0.05, 0.02, 0, time.Minute)
	if !smallOK || !smallAllowed {
		t.Fatalf("solitary call on small budget: allowed=%v ok=%v, want true/true", smallAllowed, smallOK)
	}
	_, smallAllowed2, smallOK2 := bs.ReserveHold(orgSmall, "org", "", "monthly", "gpt-4o", "small-2", 0.05, 0.02, 0, time.Minute)
	if !smallOK2 || smallAllowed2 {
		t.Fatalf("concurrent call on small budget: allowed=%v ok=%v, want false/true", smallAllowed2, smallOK2)
	}
	bs.ReleaseHold(orgSmall, "org", "", "monthly", "gpt-4o", "small-1")

	// Case 3: actually exhausted budget (spent >= limit) is refused even with no holds.
	orgExhausted := "test-org-exhausted-" + ts
	if _, ok := bs.RecordSpend(orgExhausted, "org", "", "monthly", "gpt-4o", 10.0); !ok {
		t.Fatal("RecordSpend exhausted failed")
	}
	_, exAllowed, exOK := bs.ReserveHold(orgExhausted, "org", "", "monthly", "gpt-4o", "ex-1", 0.01, 10.0, 0, time.Minute)
	if !exOK || exAllowed {
		t.Fatalf("exhausted budget call: allowed=%v ok=%v, want false/true", exAllowed, exOK)
	}
}
