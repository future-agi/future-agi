package redisstate

import (
	"context"
	"errors"
	"fmt"
	"reflect"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost"
)

func finalCostTestStore(t *testing.T) (*FinalCostStore, *ManagedCreditStore) {
	t.Helper()
	ledger, _, prefix := managedTestStore(t)
	return NewFinalCostStore(ledger.client, prefix), ledger
}

func waitingCall(org, hold string) finalcost.Record {
	return finalcost.Record{
		OrgID: org, HoldID: hold, AttemptID: hold + ".1", AttemptLandedMicros: 7, Provider: "openrouter",
		GenerationID: "gen-" + hold, Credential: "sha256:synthetic", EndedAt: time.UnixMilli(1_000_000).UTC(),
		Fallback: billing.Settlement{RequestID: hold, OrgID: org, BilledMicros: 47_000, MarkupBps: 500,
			Attempts: []billing.AttemptSummary{{AttemptID: hold + ".1", BilledMicros: 47_000}}},
	}
}

func upTo(n int) finalcost.Limits { return finalcost.Limits{Pending: n, PendingPerOrg: n} }

func at(ms int64) time.Time { return time.UnixMilli(ms) }

func TestFinalCostStoreKeepsTheRecord(t *testing.T) {
	s, _ := finalCostTestStore(t)
	rec := waitingCall("org", "req")
	rec.Version = finalcost.RecordVersion
	if err := s.Save(bg, rec, at(100), upTo(10)); err != nil {
		t.Fatal(err)
	}
	if c, err := s.Claim(bg, at(99), at(200)); err != nil || c != nil {
		t.Fatalf("claimed %+v (%v) before it was due", c, err)
	}
	c, err := s.Claim(bg, at(100), at(200))
	if err != nil || c == nil || !reflect.DeepEqual(c.Record, rec) {
		t.Fatalf("claimed %+v (%v), want %+v", c, err, rec)
	}
	final := billing.Settlement{RequestID: "req", BilledMicros: 90}
	c.LastMicros, c.Decided = 90, &final
	if err := s.Update(bg, c, at(300)); err != nil {
		t.Fatal(err)
	}
	next, err := s.Claim(bg, at(300), at(400))
	if err != nil || next == nil || !reflect.DeepEqual(next.Record, c.Record) {
		t.Fatalf("claimed %+v (%v), want %+v", next, err, c)
	}
	if err := s.End(bg, next); err != nil {
		t.Fatal(err)
	}
	if n, err := s.redis.client.Redis().Exists(bg, s.keys...).Result(); err != nil || n != 0 {
		t.Fatalf("%d keys left after the last call ended (%v)", n, err)
	}
}

func TestFinalCostStoreGivesACallToOneWorker(t *testing.T) {
	s, _ := finalCostTestStore(t)
	const calls = 40
	for i := range calls {
		if err := s.Save(bg, waitingCall("org", fmt.Sprint("req", i)), at(100), upTo(calls)); err != nil {
			t.Fatal(err)
		}
	}
	var mu sync.Mutex
	got := map[string]int{}
	var workers sync.WaitGroup
	for range 8 {
		workers.Go(func() {
			for {
				c, err := s.Claim(bg, at(100), at(200))
				if err != nil {
					t.Error(err)
				}
				if c == nil {
					return
				}
				mu.Lock()
				got[c.HoldID]++
				mu.Unlock()
			}
		})
	}
	workers.Wait()
	if len(got) != calls {
		t.Fatalf("%d of %d calls claimed", len(got), calls)
	}
	for id, n := range got {
		if n != 1 {
			t.Errorf("%s claimed %d times", id, n)
		}
	}
}

func TestFinalCostStoreTakesOverAfterTheLease(t *testing.T) {
	s, _ := finalCostTestStore(t)
	if err := s.Save(bg, waitingCall("org", "req"), at(100), upTo(10)); err != nil {
		t.Fatal(err)
	}
	gone, _ := s.Claim(bg, at(100), at(200))
	if c, _ := s.Claim(bg, at(199), at(300)); c != nil {
		t.Fatal("claimed during another worker's lease")
	}
	c, err := s.Claim(bg, at(200), at(300))
	if err != nil || c == nil {
		t.Fatalf("not claimed after the lease: %v", err)
	}
	gone.LastMicros = 1
	if err := s.Update(bg, gone, at(900)); !errors.Is(err, finalcost.ErrLost) {
		t.Errorf("update with a lost claim: %v", err)
	}
	if err := s.End(bg, gone); !errors.Is(err, finalcost.ErrLost) {
		t.Errorf("end with a lost claim: %v", err)
	}
	if err := s.Update(bg, c, at(300)); err != nil {
		t.Errorf("the lost worker's calls changed the claim: %v", err)
	}
	if err := s.End(bg, c); err != nil {
		t.Error(err)
	}
	if err := s.Update(bg, c, at(400)); !errors.Is(err, finalcost.ErrLost) {
		t.Errorf("an ended call came back: %v", err)
	}
}

func TestFinalCostStoreLimit(t *testing.T) {
	s, _ := finalCostTestStore(t)
	for i, org := range []string{"a", "b"} {
		if err := s.Save(bg, waitingCall(org, "req"), at(100), upTo(2)); err != nil {
			t.Fatalf("call %d: %v", i, err)
		}
	}
	if err := s.Save(bg, waitingCall("c", "req"), at(100), upTo(2)); !errors.Is(err, finalcost.ErrFull) {
		t.Fatalf("a third call: %v, want ErrFull", err)
	}
	again := waitingCall("a", "req")
	again.GenerationID = "another"
	if err := s.Save(bg, again, at(500), upTo(2)); err != nil {
		t.Fatalf("the same call again: %v", err)
	}
	c, _ := s.Claim(bg, at(100), at(200))
	if c == nil || c.GenerationID != "gen-req" {
		t.Fatalf("a second save changed the call: %+v", c)
	}
	if err := s.End(bg, c); err != nil {
		t.Fatal(err)
	}
	if err := s.Save(bg, waitingCall("c", "req"), at(100), upTo(2)); err != nil {
		t.Fatalf("no room after one ended: %v", err)
	}
}

func TestFinalCostStoreLimitPerOrganization(t *testing.T) {
	s, _ := finalCostTestStore(t)
	limits := finalcost.Limits{Pending: 10, PendingPerOrg: 2}
	for _, hold := range []string{"1", "2"} {
		if err := s.Save(bg, waitingCall("busy", hold), at(100), limits); err != nil {
			t.Fatal(err)
		}
	}
	if err := s.Save(bg, waitingCall("busy", "2"), at(100), limits); err != nil {
		t.Fatalf("the same call again: %v", err)
	}
	if err := s.Save(bg, waitingCall("busy", "3"), at(100), limits); !errors.Is(err, finalcost.ErrOrgFull) {
		t.Fatalf("a third call of one organization: %v, want ErrOrgFull", err)
	}
	if err := s.Save(bg, waitingCall("other", "1"), at(200), limits); err != nil {
		t.Fatalf("another organization: %v", err)
	}
	c, _ := s.Claim(bg, at(100), at(200))
	for range 2 {
		_ = s.End(bg, c) // the second does nothing
	}
	if err := s.Save(bg, waitingCall("busy", "3"), at(100), limits); err != nil {
		t.Fatalf("no room after one ended: %v", err)
	}
	if err := s.Save(bg, waitingCall("busy", "4"), at(100), limits); !errors.Is(err, finalcost.ErrOrgFull) {
		t.Fatalf("one ended call made room for two: %v", err)
	}
	// No call can wait any more, and each organization is told its own reason.
	limits.Pending = 3
	for org, want := range map[string]error{"busy": finalcost.ErrOrgFull, "other": finalcost.ErrFull, "new": finalcost.ErrFull} {
		if err := s.Save(bg, waitingCall(org, "9"), at(100), limits); !errors.Is(err, want) {
			t.Errorf("a call of %q: %v, want %v", org, err, want)
		}
	}
}

// A call that this gateway cannot read keeps no worker from the others. It is removed
// only at the age at which nobody may settle it any more.
func TestFinalCostStorePutsBackWhatItCannotRead(t *testing.T) {
	s, _ := finalCostTestStore(t)
	rdb := s.redis.client.Redis()
	for i, damage := range []string{"{", `{"org_id":"another","hold_id":"damaged"}`, ""} {
		for due, hold := range map[int64]string{100: "damaged", 150: "good"} {
			if err := s.Save(bg, waitingCall("org", hold), at(due), upTo(2)); err != nil {
				t.Fatal(err)
			}
		}
		call := finalCostCall(waitingCall("org", "damaged"))
		if damage == "" {
			rdb.HDel(bg, s.keys[1], call)
		} else {
			rdb.HSet(bg, s.keys[1], call, damage)
		}
		notReadable := func(now time.Time) {
			t.Helper()
			if c, err := s.Claim(bg, now, now.Add(time.Second)); !errors.Is(err, finalcost.ErrNotReadable) || c != nil {
				t.Fatalf("%d: claimed %+v (%v), want ErrNotReadable", i, c, err)
			}
		}
		notReadable(at(200))
		c, err := s.Claim(bg, at(200), at(300))
		if err != nil || c == nil || c.HoldID != "good" {
			t.Fatalf("%d: the next call is not served: %+v %v", i, c, err)
		}
		if err := s.End(bg, c); err != nil {
			t.Fatal(err)
		}
		ended := waitingCall("org", "damaged").EndedAt
		notReadable(ended.Add(finalcost.MaxAge))
		if n, _ := rdb.ZCard(bg, s.keys[0]).Result(); n != 1 {
			t.Fatalf("%d: the call was removed too early", i)
		}
		notReadable(ended.Add(finalcost.MaxAge + 2*time.Hour))
		if n, _ := rdb.Exists(bg, s.keys...).Result(); n != 0 {
			t.Fatalf("%d: %d keys left", i, n)
		}
	}
}

func TestFinalCostStorePause(t *testing.T) {
	s, _ := finalCostTestStore(t)
	begin := time.UnixMilli(time.Now().UnixMilli())
	for _, p := range []struct {
		key   string
		until time.Duration
	}{{"key", time.Second}, {"key", 500 * time.Millisecond}, {"other", 700 * time.Millisecond}} {
		if err := s.Pause(bg, p.key, begin.Add(p.until)); err != nil {
			t.Fatal(err)
		}
	}
	for key, want := range map[string]time.Time{"key": begin.Add(time.Second), "other": begin.Add(700 * time.Millisecond), "third": {}} {
		rec := waitingCall("org", key)
		rec.Provider = key
		if err := s.Save(bg, rec, at(100), upTo(1)); err != nil {
			t.Fatal(err)
		}
		c, err := s.Claim(bg, at(200), at(300))
		if err != nil || c == nil || !c.PausedUntil.Equal(want) {
			t.Fatalf("%s: claimed %+v (%v), want a pause until %s", key, c, err, want)
		}
		if err := s.End(bg, c); err != nil {
			t.Fatal(err)
		}
	}
	time.Sleep(time.Until(begin.Add(1100 * time.Millisecond)))
	if n, _ := s.redis.client.Redis().Exists(bg, s.keys...).Result(); n != 0 {
		t.Errorf("%d keys left after the pauses", n)
	}
}

// Two gateway versions run side by side during an update. The older one leaves the
// calls of the newer one alone, and each call is charged once.
func TestFinalCostOfTwoGatewayVersions(t *testing.T) {
	older, ledger := finalCostTestStore(t)
	newer := *older
	newer.version++
	const calls = 6
	mustGrant(t, ledger, "org", 1_000_000, 1, 0)
	begin := time.Now()
	now := func() time.Time { return begin.Add(20 * time.Since(begin)) }
	for i := range calls {
		rec := waitingCall("org", fmt.Sprint("req", i))
		rec.EndedAt = begin
		store := older
		if i%2 == 1 {
			store = &newer
		}
		if err := store.Save(bg, rec, begin, upTo(calls)); err != nil {
			t.Fatal(err)
		}
	}
	ctx, stop := context.WithCancel(bg)
	var workers sync.WaitGroup
	var mu sync.Mutex
	settled := map[int][]int{} // by the gateway's version: the versions it settled
	for i, store := range []*FinalCostStore{older, &newer} {
		w := &finalcost.Worker{
			Store: store, Lookups: []time.Duration{time.Second}, MaxLookups: 4, Now: now,
			Cost: func(context.Context, finalcost.Record) (int64, error) { return 1000, nil },
			AtCost: func(_ finalcost.Record, micros int64) billing.Settlement {
				return billing.Settlement{BilledMicros: micros}
			},
			Settle: func(ctx context.Context, rec finalcost.Record) error {
				mu.Lock()
				settled[store.version] = append(settled[store.version], rec.Version)
				mu.Unlock()
				_, err := ledger.Settle(ctx, rec.OrgID, rec.HoldID, *rec.Decided)
				return err
			},
		}
		workers.Go(func() { w.Run(ctx) })
		// The older gateway is alone at first, and sees the other calls many times.
		waitUntilWaiting(t, older, []int64{calls / 2, 0}[i])
		time.Sleep(time.Second)
	}
	stop()
	workers.Wait()
	if acct, err := ledger.Account(bg, "org"); err != nil || acct.SpentMicros != calls*1000 {
		t.Errorf("account %+v (%v), want %d spent", acct, err, calls*1000)
	}
	if total := len(settled[older.version]) + len(settled[newer.version]); total != calls {
		t.Errorf("%d settlements, want %d: %v", total, calls, settled)
	}
	if len(settled[newer.version]) != calls/2 || slices.Contains(settled[older.version], newer.version) {
		t.Errorf("settled %v, want each gateway version to settle its own", settled)
	}
}

func waitUntilNoneWaits(t *testing.T, s *FinalCostStore) {
	t.Helper()
	waitUntilWaiting(t, s, 0)
}

func waitUntilWaiting(t *testing.T, s *FinalCostStore, want int64) {
	t.Helper()
	for deadline := time.Now().Add(30 * time.Second); ; time.Sleep(50 * time.Millisecond) {
		n, err := s.redis.client.Redis().ZCard(bg, s.keys[0]).Result()
		if err != nil {
			t.Fatal(err)
		}
		if n <= want {
			return
		}
		if time.Now().After(deadline) {
			t.Fatalf("%d calls still wait", n)
		}
	}
}

// Nobody asked for the cost for longer than the hold lived. The hold is gone and the
// organization spent the rest, but the call is still charged, once.
func TestFinalCostAfterTheHoldEnded(t *testing.T) {
	s, ledger := finalCostTestStore(t)
	mustGrant(t, ledger, "org", 100_000, 1, 0)
	if _, err := ledger.Reserve(bg, "org", "req", 47_000, 20*time.Millisecond, billing.ReserveNew); err != nil {
		t.Fatal(err)
	}
	rec := waitingCall("org", "req")
	rec.EndedAt = time.Now().Add(-30 * time.Minute)
	if err := s.Save(bg, rec, rec.EndedAt, upTo(1)); err != nil {
		t.Fatal(err)
	}
	time.Sleep(50 * time.Millisecond)
	if res, err := ledger.Reserve(bg, "org", "next", 100_000, time.Hour, billing.ReserveNew); err != nil || res.Status != billing.ReserveOK {
		t.Fatalf("the ended hold still counts: %+v %v", res, err)
	}
	if _, err := ledger.Settle(bg, "org", "next", billing.Settlement{RequestID: "next", OrgID: "org", BilledMicros: 100_000}); err != nil {
		t.Fatal(err)
	}
	lookups := 0
	w := &finalcost.Worker{
		Store: s, Lookups: []time.Duration{time.Second, 600 * time.Second}, MaxLookups: 1,
		Cost: func(context.Context, finalcost.Record) (int64, error) { lookups++; return 0, errors.New("not yet") },
		Settle: func(ctx context.Context, rec finalcost.Record) error {
			for range 2 { // the second one is a worker that does not know of the first
				if _, err := ledger.Settle(ctx, rec.OrgID, rec.HoldID, *rec.Decided); err != nil {
					return err
				}
			}
			return nil
		},
	}
	ctx, stop := context.WithCancel(bg)
	var worker sync.WaitGroup
	worker.Go(func() { w.Run(ctx) })
	waitUntilNoneWaits(t, s)
	stop()
	worker.Wait()
	acct, err := ledger.Account(bg, "org")
	if err != nil || acct.SpentMicros != 147_000 || acct.HeldMicros != 0 || lookups != 1 {
		t.Fatalf("account %+v (%v) after %d lookups, want 147000 spent of 100000, nothing held, 1 lookup", acct, err, lookups)
	}
}

// A worker may settle a call a second time when it does not know that it did. The
// ledger must then still know the hold, at the greatest age a call can have.
func TestSettledMarkerOutlivesTheWaitingCall(t *testing.T) {
	_, ledger := finalCostTestStore(t)
	mustGrant(t, ledger, "org", 1_000_000, 1, 0)
	if _, err := ledger.Reserve(bg, "org", "req", 1000, time.Hour, billing.ReserveNew); err != nil {
		t.Fatal(err)
	}
	if _, err := ledger.Settle(bg, "org", "req", waitingCall("org", "req").Fallback); err != nil {
		t.Fatal(err)
	}
	keys, err := ledger.client.Redis().Keys(bg, ledger.prefix+"*settled:req").Result()
	if err != nil || len(keys) != 1 {
		t.Fatalf("settled markers %v (%v)", keys, err)
	}
	life, err := ledger.client.Redis().TTL(bg, keys[0]).Result()
	if err != nil || life < finalcost.MaxAge+time.Hour {
		t.Fatalf("the ledger knows a settled hold for %s (%v); a call can wait for %s", life, err, finalcost.MaxAge)
	}
}

func TestFinalCostStoreWithoutRedis(t *testing.T) {
	s := NewFinalCostStore(nil, "")
	if err := s.Save(bg, waitingCall("org", "req"), at(100), upTo(10)); !errors.Is(err, billing.ErrUnavailable) {
		t.Errorf("save: %v", err)
	}
	if _, err := s.Claim(bg, at(100), at(200)); !errors.Is(err, billing.ErrUnavailable) {
		t.Errorf("claim: %v", err)
	}
	for _, org := range []string{"", "a{b"} {
		if err := s.Save(bg, waitingCall(org, "req"), at(100), upTo(10)); !errors.Is(err, errBadOrg) {
			t.Errorf("org %q: %v", org, err)
		}
	}
}

// Three replicas, each call told a cost of its own, and settlements that fail now and
// then: every hold is settled once, at its cost, and nothing stays held or waiting.
func TestFinalCostWorkersSettleEachHoldOnce(t *testing.T) {
	s, ledger := finalCostTestStore(t)
	const calls, hold = 30, 47_000
	mustGrant(t, ledger, "org", 100_000_000, 1, 0)
	begin := time.Now()
	now := func() time.Time { return begin.Add(20 * time.Since(begin)) } // a lease is 1.5 s
	var want int64
	for i := range calls {
		id := fmt.Sprint("req", i)
		if res, err := ledger.Reserve(bg, "org", id, hold, time.Hour, billing.ReserveNew); err != nil || res.Status != billing.ReserveOK {
			t.Fatalf("reserve: %+v %v", res, err)
		}
		rec := waitingCall("org", id)
		rec.EndedAt = begin
		if err := s.Save(bg, rec, begin.Add(2*time.Second), upTo(calls)); err != nil {
			t.Fatal(err)
		}
		want += int64(1000 + i)
	}
	ctx, stop := context.WithCancel(bg)
	defer stop()
	var tries atomic.Int64
	var replicas sync.WaitGroup
	for range 3 {
		w := &finalcost.Worker{
			Store: s, Lookups: []time.Duration{2 * time.Second, 600 * time.Second}, MaxLookups: 4, Now: now,
			Cost: func(_ context.Context, rec finalcost.Record) (int64, error) {
				var i int64
				_, err := fmt.Sscanf(strings.TrimPrefix(rec.HoldID, "req"), "%d", &i)
				return 1000 + i, err
			},
			AtCost: func(rec finalcost.Record, micros int64) billing.Settlement {
				rec.Fallback.BilledMicros = micros
				return rec.Fallback
			},
			Settle: func(ctx context.Context, rec finalcost.Record) error {
				n := tries.Add(1)
				if n%5 == 1 {
					return billing.ErrUnavailable // not settled
				}
				_, err := ledger.Settle(ctx, rec.OrgID, rec.HoldID, *rec.Decided)
				if err == nil && n%5 == 2 {
					return billing.ErrUnavailable // settled, but the worker does not know
				}
				return err
			},
		}
		replicas.Go(func() { w.Run(ctx) })
	}
	waitUntilNoneWaits(t, s)
	stop()
	replicas.Wait()
	acct, err := ledger.Account(bg, "org")
	if err != nil || acct.SpentMicros != want || acct.HeldMicros != 0 {
		t.Fatalf("account %+v (%v), want spent %d and nothing held", acct, err, want)
	}
	if n, _ := ledger.OutboxPending(bg, "org"); n != calls {
		t.Errorf("%d settlement records, want %d", n, calls)
	}
	if tries.Load() <= calls {
		t.Error("no settlement was repeated: the test shows nothing")
	}
}
