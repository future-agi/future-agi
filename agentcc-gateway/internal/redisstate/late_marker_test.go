package redisstate

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
)

// The ledger says who ended a hold: a worker after a wait (Late), or the request.
func TestLedgerRemembersALateSettlement(t *testing.T) {
	stored, rdb, _ := managedTestStore(t)
	for name, l := range map[string]billing.Ledger{"redis": stored, "memory": billing.NewMemoryLedger()} {
		t.Run(name, func(t *testing.T) {
			if _, err := l.Grant(bg, "org-l", billing.GrantPush{GrantedTotalMicros: 1_000_000, Version: 1}); err != nil {
				t.Fatal(err)
			}
			for _, tc := range []struct {
				hold       string
				late, void bool
			}{{"late", true, false}, {"late-void", true, true}, {"request", false, false}, {"request-void", false, true}} {
				if _, err := l.Reserve(bg, "org-l", tc.hold, 100, time.Minute, billing.ReserveNew); err != nil {
					t.Fatal(err)
				}
				end := l.Settle
				if tc.void {
					end = l.Void
				}
				rec := spendRecord("org-l", tc.hold, 70)
				rec.Late = tc.late
				if res, err := end(bg, "org-l", tc.hold, rec); err != nil || !res.Applied || res.Late {
					t.Fatalf("%s: %+v, %v", tc.hold, res, err)
				}
				for _, again := range []bool{true, false} { // whoever asks
					rec.Late = again
					if res, err := l.Settle(bg, "org-l", tc.hold, rec); err != nil || res.Applied || res.Late != tc.late {
						t.Errorf("%s again: %+v, %v; want late %v", tc.hold, res, err, tc.late)
					}
				}
			}
			if a, err := l.Account(bg, "org-l"); err != nil || a.SpentMicros != 140 || a.HeldMicros != 0 {
				t.Errorf("account %+v, %v", a, err)
			}
		})
	}
	k := stored.keys("org-l")
	if late, plain := rdb.Get(bg, k.settled("late")).Val(), rdb.Get(bg, k.settled("request")).Val(); late != "late" || plain != "1" {
		t.Errorf("markers %q and %q", late, plain)
	}
}
