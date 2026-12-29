package keyscope

// GWD2: a full store (Redis at maxmemory, noeviction) refuses every write
// with an OOM reply but still answers reads, and stays Available(). A
// resetting (daily/weekly/monthly) key budget then read the shared counter
// frozen at its last accepted charge, while the refused charges lived only
// in this replica's own count: the key spent past its cap. Spent now reads
// the larger of the shared counter and this replica's own count of the
// period.

import (
	"testing"
	"time"
)

// RED at base: three $0.40 charges against a $1 daily cap on a full store
// (the shared counter frozen at $0.30) are admitted past the cap.
func TestGWD2DailyKeyBudgetRefusesAtItsCapOnAFullStore(t *testing.T) {
	daily, _ := ParseBudget(map[string]string{MetaBudgetLimitUSD: "1", MetaBudgetPeriod: "daily"})
	full := &recordingShared{up: true, recordDown: true, usd: 0.3} // writes refused (OOM), reads answer
	s := NewSpend(full)
	now := time.Date(2026, 11, 29, 12, 0, 0, 0, time.UTC)
	for i := 0; i < 3; i++ {
		s.Record("org", "key_1", daily, 400_000, now)
	}
	if !full.Available() {
		t.Fatal("the fake full store must stay available, as the breaker keeps it")
	}
	if spent := s.Spent("org", "key_1", daily, now); !daily.Exhausted(spent) || spent != 1_200_000 {
		t.Fatalf("a daily key budget on a full store reads spent %d after $1.20 of charges: admitted past its $1 cap (want 1200000, exhausted)", spent)
	}
	// The next day starts from the shared counter again (this replica's
	// count of the old day no longer applies).
	if spent := s.Spent("org", "key_1", daily, now.AddDate(0, 0, 1)); spent != 300_000 {
		t.Fatalf("the next day reads %d, want the shared counter's 300000", spent)
	}
}

// GUARD: with a healthy store the shared counter (every replica's spend)
// still wins over this replica's own smaller count.
func TestGWD2HealthyStoreSharedTotalStillWins(t *testing.T) {
	monthly, _ := ParseBudget(map[string]string{MetaBudgetLimitUSD: "5", MetaBudgetPeriod: "monthly"})
	shared := &recordingShared{up: true, usd: 2} // $2 another replica spent
	s := NewSpend(shared)
	now := time.Date(2026, 11, 29, 12, 0, 0, 0, time.UTC)
	s.Record("org", "key_1", monthly, 500_000, now)
	if spent := s.Spent("org", "key_1", monthly, now); spent != 2_500_000 {
		t.Fatalf("healthy store: spent %d, want the shared 2500000", spent)
	}
}

// GUARD: a grant (non-resetting) is unchanged: the shared counter plus the
// charges it missed, and SpentUnreadable when it cannot be read.
func TestGWD2GrantBudgetUnchanged(t *testing.T) {
	grant, _ := ParseBudget(map[string]string{MetaBudgetLimitUSD: "1", MetaBudgetPeriod: "grant"})
	full := &recordingShared{up: true, recordDown: true, usd: 0.3}
	s := NewSpend(full)
	now := time.Date(2026, 11, 29, 12, 0, 0, 0, time.UTC)
	s.Record("org", "key_1", grant, 400_000, now)
	if spent := s.Spent("org", "key_1", grant, now); spent != 700_000 {
		t.Fatalf("grant on a full store: spent %d, want shared 300000 + unsent 400000", spent)
	}
	full.up = false
	if spent := s.Spent("org", "key_1", grant, now); spent != SpentUnreadable {
		t.Fatalf("grant with the store down: spent %d, want SpentUnreadable", spent)
	}
}
