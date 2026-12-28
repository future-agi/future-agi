package redisstate

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
)

// A late settlement that comes second is told how long ago the first one was, by the clock
// of Redis. A marker that does not say it counts as older than any that does.
func TestTheLedgerSaysHowLongAgoACallWasSettled(t *testing.T) {
	s, rdb, _ := managedTestStore(t)
	if _, err := s.Grant(bg, "org-a", billing.GrantPush{GrantedTotalMicros: 1_000_000, Version: 1}); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Reserve(bg, "org-a", "hold", 100, time.Minute, billing.ReserveNew); err != nil {
		t.Fatal(err)
	}
	settle := func(id string) billing.SettleResult {
		t.Helper()
		rec := spendRecord("org-a", "hold", 70)
		rec.LateID = id
		res, err := s.Settle(bg, "org-a", "hold", rec)
		if err != nil {
			t.Fatal(err)
		}
		return res
	}
	if res := settle("one"); !res.Applied || res.LateAge != 0 {
		t.Fatalf("the first: %+v", res)
	}
	marker := s.keys("org-a").settled("hold")
	for name, tc := range map[string]struct {
		age      func()
		min, max time.Duration
	}{
		"now":            {func() {}, 0, 5 * time.Second},
		"30 minutes ago": {func() { rdb.Expire(bg, marker, billing.SettledMarkerTTL-30*time.Minute) }, 30 * time.Minute, 30*time.Minute + 5*time.Second},
		"not known":      {func() { rdb.Persist(bg, marker) }, billing.SettledMarkerTTL, billing.SettledMarkerTTL + time.Minute},
	} {
		tc.age()
		if res := settle("two"); res.Applied || !res.Late || res.LateAge < tc.min || res.LateAge > tc.max {
			t.Errorf("%s: %+v, want an age from %v to %v", name, res, tc.min, tc.max)
		}
		rdb.Expire(bg, marker, billing.SettledMarkerTTL)
	}
}

// The marker of a late booking outlives the time in which the call may be booked again.
func TestTheMarkerOfALateBookingLivesLongEnough(t *testing.T) {
	c := newFaultyRedis(t)
	ctx, rdb := bg, c.Redis()
	if !NewBudgetStore(c.Client, c.prefix).RecordLateSpend("late:req", "org", "org", "", "monthly", "m", 0.1) {
		t.Fatal("not recorded")
	}
	if _, err := NewAgentBudgetStore(c.Client, c.prefix).SettleLate(ctx, "late:req", "org", "run", "hold", 5, time.Hour); err != nil {
		t.Fatal(err)
	}
	markers := rdb.Keys(ctx, c.prefix+"*:late:req").Val()
	if len(markers) != 2 {
		t.Fatalf("markers %v, want one for each budget", markers)
	}
	for _, k := range markers {
		if left := rdb.TTL(ctx, k).Val(); left < billing.LateBookingWindow+10*time.Minute || left > 2*billing.LateBookingWindow {
			t.Errorf("%s lives for %v", k, left)
		}
	}
}
