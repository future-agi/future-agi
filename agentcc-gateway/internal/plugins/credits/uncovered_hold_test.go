package credits

import (
	"context"
	"fmt"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/inclusive"
)

// The rule for uncovered holds, on both ledgers. wantReserve asks for 10 of the
// 1,000 micros that newUncoveredOrg grants.
func newUncoveredOrg(l *OrgLedger, org string) string {
	l.SetMicros(org, 1_000)
	return org
}

func wantReserve(t *testing.T, l *OrgLedger, org, id string, mode billing.ReserveMode, want billing.ReserveStatus) {
	t.Helper()
	wantReserveFor(t, l, org, id, 10, time.Minute, mode, want)
}

func wantReserveFor(t *testing.T, l *OrgLedger, org, id string, micros int64, ttl time.Duration, mode billing.ReserveMode, want billing.ReserveStatus) {
	t.Helper()
	before, _ := l.Account(context.Background(), org)
	res, err := l.Reserve(context.Background(), org, id, micros, ttl, mode)
	if err != nil || res.Status != want {
		t.Fatalf("%s for %s: %q, %v; want %q", mode, id, res.Status, err, want)
	}
	if want != billing.ReserveOK && res.Account.HeldMicros != before.HeldMicros {
		t.Errorf("%s for %s was refused and changed what is held from %d to %d", mode, id, before.HeldMicros, res.Account.HeldMicros)
	}
}

func voidHold(t *testing.T, l *OrgLedger, org, id string) {
	t.Helper()
	if _, err := l.Void(context.Background(), org, id, billing.Settlement{OrgID: org, RequestID: id}); err != nil {
		t.Fatal(err)
	}
}

const (
	newHold, addHold           = billing.ReserveNew, billing.ReserveAdd
	newUncovered, addUncovered = billing.ReserveNewUncovered, billing.ReserveAddUncovered
	fits, waits                = billing.ReserveOK, billing.ReserveOneAtATime
)

func TestOneUncoveredHoldForEachOrg(t *testing.T) {
	for _, rig := range orgLedgerRigs(t) {
		t.Run(rig.name, func(t *testing.T) {
			l := rig.ledger
			org, another := newUncoveredOrg(l, "org-a"), newUncoveredOrg(l, "org-b")
			wantReserve(t, l, org, "first", newUncovered, fits)
			wantReserve(t, l, org, "second", newUncovered, waits)
			wantReserve(t, l, org, "second", addUncovered, waits)
			wantReserve(t, l, another, "third", newUncovered, fits)
			wantReserve(t, l, org, "covered", newHold, fits)
			wantReserve(t, l, org, "covered", addHold, fits)
			wantReserve(t, l, org, "covered", addUncovered, waits)
			// Its own holds do not stand in its way. A new one for the same id is a
			// repeat and holds nothing.
			wantReserve(t, l, org, "first", newUncovered, fits)
			wantReserve(t, l, org, "first", addUncovered, fits)
			wantReserve(t, l, org, "first", addHold, fits)
			if a, err := l.Account(context.Background(), org); err != nil || a.HeldMicros != 50 {
				t.Errorf("account %+v, %v; want 50 held for five holds", a, err)
			}
			wantReserve(t, l, org, "second", newUncovered, waits)
			voidHold(t, l, org, "first")
			wantReserve(t, l, org, "covered", addUncovered, fits)
			wantReserve(t, l, org, "second", newUncovered, waits)
		})
	}
}

// A hold that is refused does not take the place, also when its id holds
// something else at the same time.
func TestRefusedUncoveredHoldDoesNotTakeThePlace(t *testing.T) {
	for _, rig := range orgLedgerRigs(t) {
		l := rig.ledger
		for _, tc := range []struct {
			want           billing.ReserveStatus
			granted, other int64
		}{{billing.ReserveExhausted, 0, 0}, {billing.ReserveInsufficient, 9, 0}, {billing.ReserveInFlight, 1_000, 995}, {billing.ReserveNoAccount, -1, 0}, {waits, 1_000, 0}} {
			t.Run(fmt.Sprintf("%s/%s", rig.name, tc.want), func(t *testing.T) {
				org := "org-refused-" + string(tc.want)
				if tc.granted >= 0 {
					l.SetMicros(org, tc.granted)
				}
				if tc.other > 0 {
					wantReserveFor(t, l, org, "other", tc.other, time.Minute, newHold, fits)
				}
				if tc.want == waits {
					wantReserve(t, l, org, "other", newUncovered, fits)
				}
				wantReserve(t, l, org, "refused", newUncovered, tc.want)
				if tc.want == waits {
					voidHold(t, l, org, "other")
				}
				l.SetMicros(org, 1_000)
				wantReserve(t, l, org, "refused", newHold, fits)
				wantReserve(t, l, org, "next", newUncovered, fits)
			})
		}
	}
}

// What does not fit at all keeps its own answer beside an uncovered call.
func TestUncoveredHoldThatDoesNotFitKeepsItsAnswer(t *testing.T) {
	for _, rig := range orgLedgerRigs(t) {
		t.Run(rig.name, func(t *testing.T) {
			l, org := rig.ledger, newUncoveredOrg(rig.ledger, "org-large")
			wantReserve(t, l, org, "first", newUncovered, fits)
			wantReserveFor(t, l, org, "second", 995, time.Minute, newUncovered, billing.ReserveInFlight)
			wantReserveFor(t, l, org, "second", 1_001, time.Minute, newUncovered, billing.ReserveInsufficient)
		})
	}
}

// One reserve sweeps at most SweepLimit expired holds. One that it did not reach
// is over all the same.
func TestExpiredUncoveredHoldThatIsNotSweptIsOver(t *testing.T) {
	const ttl = time.Second
	for _, rig := range orgLedgerRigs(t) {
		t.Run(rig.name, func(t *testing.T) {
			l, org := rig.ledger, newUncoveredOrg(rig.ledger, "org-expired")
			for i := range billing.SweepLimit + 10 {
				wantReserveFor(t, l, org, fmt.Sprintf("old-%d", i), 1, ttl, newHold, fits)
			}
			wantReserveFor(t, l, org, "first", 1, ttl, newUncovered, fits)
			time.Sleep(ttl + 20*time.Millisecond)
			wantReserve(t, l, org, "next", newUncovered, fits)
			if a, err := l.Account(context.Background(), org); err != nil || a.HeldMicros != 21 {
				t.Errorf("account %+v, %v; want 21 held, for the new hold and 11 that were not swept", a, err)
			}
		})
	}
}

// An owned hold that was sent has no end of its own, and is recovered only after a
// day. When its request held uncovered before and its gateway is gone, the place
// comes free at the end of the uncovered hold.
func TestUncoveredHoldThatWentOnToAnOwnedOneGivesItsPlaceBack(t *testing.T) {
	const ttl = 500 * time.Millisecond
	for _, rig := range orgLedgerRigs(t) {
		t.Run(rig.name, func(t *testing.T) {
			ctx := context.Background()
			l, org := rig.ledger, newUncoveredOrg(rig.ledger, "org-owned")
			wantReserveFor(t, l, org, "first", 10, ttl, newUncovered, fits)
			start := time.Now()
			owned, ok := l.Ledger().(interface {
				inclusive.OwnedLedger
				ReserveOwned(context.Context, string, string, string, string, int64, time.Duration, billing.ReserveMode, bool, billing.Settlement) (billing.ReserveResult, error)
			})
			if !ok {
				t.Fatalf("%T has no owned holds", l.Ledger())
			}
			if res, err := owned.ReserveOwned(ctx, org, "first", "first.1", "a-model", 10, time.Minute, addHold, true, billing.Settlement{OrgID: org, RequestID: "first"}); err != nil || res.Status != fits {
				t.Fatal(res, err)
			}
			if err := owned.BeginInclusive(ctx, org, "first", "first.1"); err != nil {
				t.Fatal(err)
			}
			wantReserve(t, l, org, "second", newUncovered, waits)
			time.Sleep(time.Until(start.Add(ttl + 50*time.Millisecond)))
			wantReserve(t, l, org, "second", newUncovered, fits)
			wantReserve(t, l, org, "third", newUncovered, waits)
			if a, err := l.Account(ctx, org); err != nil || a.HeldMicros != 30 {
				t.Errorf("account %+v, %v; want 30 held: the owned request keeps its holds", a, err)
			}
		})
	}
}

// A hold that has an end keeps the place until then, also when a later attempt of
// its call moved it.
func TestUncoveredHoldKeepsItsPlaceUntilItsHoldEnds(t *testing.T) {
	const ttl = 500 * time.Millisecond
	for _, rig := range orgLedgerRigs(t) {
		t.Run(rig.name, func(t *testing.T) {
			l, org := rig.ledger, newUncoveredOrg(rig.ledger, "org-longer")
			wantReserveFor(t, l, org, "first", 10, ttl, newUncovered, fits)
			wantReserveFor(t, l, org, "first", 10, time.Minute, addHold, fits)
			time.Sleep(ttl + 50*time.Millisecond)
			wantReserve(t, l, org, "second", newUncovered, waits)
		})
	}
}
