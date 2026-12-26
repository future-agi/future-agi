package redisstate

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
)

// The ledger says who ended a hold: a worker after a wait (LateID), or the request. A
// worker's settlement that is sent again gets its first answer and changes nothing.
func TestLedgerRemembersALateSettlement(t *testing.T) {
	stored, rdb, _ := managedTestStore(t)
	memory := billing.NewMemoryLedger()
	k := stored.keys("org-l")
	for name, tc := range map[string]struct {
		ledger      billing.Ledger
		dropAccount func()
	}{
		"redis":  {stored, func() { rdb.Del(bg, k.acct) }},
		"memory": {memory, func() { memory.DropAccount("org-l") }},
	} {
		t.Run(name, func(t *testing.T) {
			l := tc.ledger
			if _, err := l.Grant(bg, "org-l", billing.GrantPush{GrantedTotalMicros: 1_000_000, Version: 1}); err != nil {
				t.Fatal(err)
			}
			settle := func(hold, lateID string, void bool) billing.SettleResult {
				t.Helper()
				rec := spendRecord("org-l", hold, 70)
				rec.LateID = lateID
				end := l.Settle
				if void {
					end = l.Void
				}
				res, err := end(bg, "org-l", hold, rec)
				if err != nil {
					t.Fatal(err)
				}
				return res
			}
			for _, tc := range []struct {
				hold, lateID string
				void         bool
			}{{"late", "one", false}, {"late-void", "one", true}, {"request", "", false}, {"request-void", "", true}, {"mark", billing.MarkLateID + "one", false}} {
				if _, err := l.Reserve(bg, "org-l", tc.hold, 100, time.Minute, billing.ReserveNew); err != nil {
					t.Fatal(err)
				}
				first := settle(tc.hold, tc.lateID, tc.void)
				if !first.Applied || first.Late {
					t.Fatalf("%s: %+v", tc.hold, first)
				}
				late := tc.lateID != ""
				if again := settle(tc.hold, tc.lateID, tc.void); (late && again != first) || (!late && (again.Applied || again.Late)) {
					t.Errorf("%s sent again: %+v, the first time %+v", tc.hold, again, first)
				}
				for _, other := range []string{"two", "", billing.MarkLateID + "two"} { // another worker, the request, and the mark
					if other == tc.lateID {
						continue
					}
					want := late && (other != billing.MarkLateID+"two" || tc.hold == "mark")
					if res := settle(tc.hold, other, false); res.Applied || res.Late != want {
						t.Errorf("%s settled by %q too: %+v, want late %v", tc.hold, other, res, want)
					}
				}
			}
			if a, err := l.Account(bg, "org-l"); err != nil || a.SpentMicros != 210 || a.HeldMicros != 0 {
				t.Errorf("account %+v, %v", a, err)
			}
			if n, err := l.OutboxPending(bg, "org-l"); err != nil || n != 5 {
				t.Errorf("%d records, %v; want one for each hold", n, err)
			}
			tc.dropAccount()
			first := settle("no-account", "one", false)
			if again := settle("no-account", "one", false); !first.Applied || !first.AccountMissing || again != first {
				t.Errorf("without an account %+v, sent again %+v", first, again)
			}
		})
	}
	if late, plain := rdb.Get(bg, k.settled("late")).Val(), rdb.Get(bg, k.settled("request")).Val(); late != "late:one" || plain != "1" {
		t.Errorf("markers %q and %q", late, plain)
	}
}

// A marker without an id is somebody else's late settlement.
func TestLateMarkerWithoutAnID(t *testing.T) {
	l, rdb, _ := managedTestStore(t)
	rdb.Set(bg, l.keys("org-l").settled("old"), "late", time.Minute)
	for _, id := range []string{"one", ""} {
		rec := spendRecord("org-l", "old", 70)
		rec.LateID = id
		if res, err := l.Settle(bg, "org-l", "old", rec); err != nil || res.Applied || !res.Late {
			t.Errorf("settled as %q: %+v, %v; want late", id, res, err)
		}
	}
}
