package credits

import (
	"context"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
)

func keepWaiting(t *testing.T, l *OrgLedger, org, id string, ttl time.Duration, want bool) {
	t.Helper()
	before, _ := l.Account(context.Background(), org)
	held, err := l.KeepWaiting(context.Background(), org, id, ttl)
	if err != nil || held != want {
		t.Fatalf("keep %s: held %v, %v; want %v", id, held, err, want)
	}
	if after, _ := l.Account(context.Background(), org); after != before {
		t.Errorf("keep %s changed the account from %+v to %+v", id, before, after)
	}
}

func settleHold(t *testing.T, l *OrgLedger, org, id string) {
	t.Helper()
	if res, err := l.Settle(context.Background(), org, id, billing.Settlement{OrgID: org, RequestID: id, BilledMicros: 5}); err != nil || !res.Applied {
		t.Fatalf("settle %s: %+v, %v", id, res, err)
	}
}

// The first uncovered call that waits for its cost gives the place back at once. The
// second one has the place until the first is settled.
func TestOneUncoveredCallThatWaitsGivesItsPlaceBack(t *testing.T) {
	for _, rig := range orgLedgerRigs(t) {
		t.Run(rig.name, func(t *testing.T) {
			l := rig.ledger
			org := newUncoveredOrg(l, "org-a")
			wantReserve(t, l, org, "first", newUncovered, fits)
			keepWaiting(t, l, org, "first", time.Hour, true)
			keepWaiting(t, l, org, "first", time.Hour, true) // the worker repeats it
			wantReserve(t, l, org, "second", newUncovered, fits)
			keepWaiting(t, l, org, "second", time.Hour, true)
			wantReserve(t, l, org, "third", newUncovered, waits)
			wantReserve(t, l, org, "covered", newHold, fits)
			keepWaiting(t, l, org, "covered", time.Hour, true)
			wantReserve(t, l, org, "third", newUncovered, waits)

			settleHold(t, l, org, "first")
			wantReserve(t, l, org, "third", newUncovered, fits)
			keepWaiting(t, l, org, "second", time.Hour, true)
			keepWaiting(t, l, org, "third", time.Hour, true)
			wantReserve(t, l, org, "fourth", newUncovered, waits)
			voidHold(t, l, org, "third")
			wantReserve(t, l, org, "fourth", newUncovered, fits)
			settleHold(t, l, org, "second")
			wantReserve(t, l, org, "fifth", newUncovered, waits) // the fourth has not ended
		})
	}
}

// A covered call that waits takes nobody's place, and so frees none.
func TestCoveredCallThatWaitsLeavesThePlace(t *testing.T) {
	for _, rig := range orgLedgerRigs(t) {
		t.Run(rig.name, func(t *testing.T) {
			l := rig.ledger
			org := newUncoveredOrg(l, "org-a")
			wantReserve(t, l, org, "covered", newHold, fits)
			wantReserve(t, l, org, "running", newUncovered, fits)
			keepWaiting(t, l, org, "covered", time.Hour, true)
			wantReserve(t, l, org, "next", newUncovered, waits)
			keepWaiting(t, l, org, "running", time.Hour, true)
			wantReserve(t, l, org, "next", newUncovered, fits)
		})
	}
}

func TestKeepWaitingLetsAHoldLiveLonger(t *testing.T) {
	for _, rig := range orgLedgerRigs(t) {
		t.Run(rig.name, func(t *testing.T) {
			l := rig.ledger
			org := newUncoveredOrg(l, "org-a")
			short := 200 * time.Millisecond
			wantReserveFor(t, l, org, "kept", 600, short, newHold, fits)
			wantReserveFor(t, l, org, "ends", 400, short, newHold, fits) // the balance is held in full
			keepWaiting(t, l, org, "kept", time.Hour, true)
			keepWaiting(t, l, org, "kept", time.Millisecond, true) // never shorter
			time.Sleep(short + 50*time.Millisecond)
			wantReserveFor(t, l, org, "next", 400, time.Minute, newHold, fits)
			wantReserveFor(t, l, org, "too much", 1, time.Minute, newHold, billing.ReserveInFlight)
			keepWaiting(t, l, org, "ends", time.Hour, false)
			keepWaiting(t, l, org, "never", time.Hour, false)
			settleHold(t, l, org, "kept")
			keepWaiting(t, l, org, "kept", time.Hour, false)
		})
	}
	if _, err := NewUnavailableOrgLedger().KeepWaiting(context.Background(), "org-a", "id", time.Hour); err == nil {
		t.Error("a ledger without a store answers")
	}
}

// A waiting call whose hold has ended does not keep others from giving the place back.
func TestEndedWaitingHoldFreesTheWaitingPlace(t *testing.T) {
	for _, rig := range orgLedgerRigs(t) {
		t.Run(rig.name, func(t *testing.T) {
			l := rig.ledger
			org := newUncoveredOrg(l, "org-a")
			wantReserveFor(t, l, org, "gone", 10, 100*time.Millisecond, newUncovered, fits)
			keepWaiting(t, l, org, "gone", 100*time.Millisecond, true)
			wantReserve(t, l, org, "second", newUncovered, fits)
			time.Sleep(150 * time.Millisecond)
			keepWaiting(t, l, org, "second", time.Hour, true)
			wantReserve(t, l, org, "third", newUncovered, fits)
		})
	}
}
