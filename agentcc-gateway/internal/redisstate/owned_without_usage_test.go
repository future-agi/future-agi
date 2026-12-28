package redisstate

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
)

// An attempt that was sent and has no usage is charged at the amount stored
// when it was sent, in the recovery after a crash and in a live settlement. An
// entry of an older gateway has no such amount and is charged at its hold.
func TestOwnedAttemptWithoutUsageIsChargedAtTheStoredAmount(t *testing.T) {
	const model = "google/gemini-3.5-flash"
	owed := func(micros int64) map[string]int64 { return map[string]int64{"req.1": micros} }
	begin := func(t *testing.T, s *ManagedCreditStore, tokenPriced bool, stored map[string]int64) {
		t.Helper()
		mustGrant(t, s, "org-owned", 10000, 1, 0)
		rec := billing.Settlement{OrgID: "org-owned", RequestID: "req"}
		if _, err := s.ReserveOwned(bg, "org-owned", "req", "req.1", model, 100, time.Hour, billing.ReserveNew, tokenPriced, rec); err != nil {
			t.Fatal(err)
		}
		rec.UnansweredMicros = stored
		if err := s.BeginInclusiveWithRecord(bg, "org-owned", "req", "req.1", rec); err != nil {
			t.Fatal(err)
		}
	}
	for _, tc := range []struct {
		name        string
		tokenPriced bool
		stored      map[string]int64
		want        int64
	}{
		{"token price", true, owed(40), 40},
		{"inclusive price", false, owed(40), 40},
		{"token price, nothing owed", true, owed(0), 0},
		{"inclusive price, nothing owed", false, owed(0), 0},
		{"token price, older entry", true, nil, 100},
		{"inclusive price, older entry", false, nil, 100},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s, _, _ := managedTestStore(t)
			begin(t, s, tc.tokenPriced, tc.stored)
			restarted := NewManagedCreditStore(s.client, s.prefix)
			restarted.now = func() time.Time { return time.Now().Add(25 * time.Hour) }
			if _, err := restarted.RecoverInclusive(bg, "org-owned", "req"); err != nil {
				t.Fatal(err)
			}
			if a := mustAccount(t, s, "org-owned"); a.SpentMicros != tc.want || a.HeldMicros != 0 {
				t.Errorf("spent %d and held %d, want %d and 0", a.SpentMicros, a.HeldMicros, tc.want)
			}
		})
	}
	// A fallback: the entry of the second attempt repeats the first one without
	// its amount, and the stored one must stay.
	t.Run("two attempts", func(t *testing.T) {
		s, _, _ := managedTestStore(t)
		begin(t, s, true, owed(40))
		rec := billing.Settlement{OrgID: "org-owned", RequestID: "req", UnansweredMicros: map[string]int64{"req.2": 70},
			ManagedJournal: map[string]billing.OwnedAttempt{"req.1": {Model: model, Micros: 100, Dispatched: true, TokenPriced: true}}}
		if _, err := s.ReserveOwned(bg, "org-owned", "req", "req.2", model, 100, time.Hour, billing.ReserveAdd, false, rec); err != nil {
			t.Fatal(err)
		}
		if err := s.BeginInclusiveWithRecord(bg, "org-owned", "req", "req.2", rec); err != nil {
			t.Fatal(err)
		}
		restarted := NewManagedCreditStore(s.client, s.prefix)
		restarted.now = func() time.Time { return time.Now().Add(25 * time.Hour) }
		if _, err := restarted.RecoverInclusive(bg, "org-owned", "req"); err != nil {
			t.Fatal(err)
		}
		if a := mustAccount(t, s, "org-owned"); a.SpentMicros != 110 || a.HeldMicros != 0 {
			t.Errorf("spent %d and held %d, want 40 + 70 and 0", a.SpentMicros, a.HeldMicros)
		}
	})
	for billed, accepted := range map[int64]bool{40: true, 41: false, 100: false} {
		s, _, _ := managedTestStore(t)
		begin(t, s, false, owed(40))
		rec := ownedRecord("req", billed)
		rec.Dimensional.InclusiveAttempts[0].Estimated = true
		if _, err := s.Settle(bg, "org-owned", "req", rec); (err == nil) != accepted {
			t.Errorf("an estimate of %d: %v, want accepted = %t", billed, err, accepted)
		}
	}
}
