package redisstate

import (
	"testing"
	"time"
)

func TestReserveKeyHoldMissingKeyReturnsAbsentSentinel(t *testing.T) {
	cs, _, _ := lostBalance(t)

	// Balance key was deleted after the earlier hold: both a new hold and a
	// retry of the existing hold ID must return KeyHoldBalanceAbsent (-2),
	// distinct from -1 (insufficient funds).
	if bal, ok := cs.ReserveKeyHold("key1", "new-hold", 100_000, 5*time.Minute); !ok || bal != KeyHoldBalanceAbsent {
		t.Fatalf("ReserveKeyHold(new-hold) on absent key = (%d, %v), want (%d, true)", bal, ok, KeyHoldBalanceAbsent)
	}
	if bal, ok := cs.ReserveKeyHold("key1", "call", 400_000, 5*time.Minute); !ok || bal != KeyHoldBalanceAbsent {
		t.Fatalf("ReserveKeyHold(retry) on absent key = (%d, %v), want (%d, true)", bal, ok, KeyHoldBalanceAbsent)
	}

	// An explicit zero balance still returns -1 (insufficient funds), not -2.
	if seeded, answered := cs.SeedBalance("key1", 0); !seeded || !answered {
		t.Fatalf("SeedBalance(0) = (%v, %v), want (true, true)", seeded, answered)
	}
	if bal, ok := cs.ReserveKeyHold("key1", "zero-hold", 100_000, 5*time.Minute); !ok || bal != -1 {
		t.Fatalf("ReserveKeyHold on explicit zero balance = (%d, %v), want (-1, true)", bal, ok)
	}
}
