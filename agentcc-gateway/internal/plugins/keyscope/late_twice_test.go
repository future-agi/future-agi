package keyscope

import (
	"context"
	"testing"
	"time"

	ks "github.com/futureagi/agentcc-gateway/internal/keyscope"
)

// A call that waited is booked again when its gateway stopped or stood still before it had
// ended the call. Every gateway reads its cost once on the budget of its key: the one whose
// settlement the ledger took (0), one that books it again (1), and one that never did (2).
func TestALateCallBookedAgainCountsOnceOnItsKey(t *testing.T) {
	type booked struct {
		by    int
		again bool
	}
	for _, period := range []string{ks.PeriodDaily, ks.PeriodMonthly, ks.PeriodGrant} {
		for name, order := range map[string][]booked{
			"by the same gateway":                        {{0, false}, {0, true}, {0, true}},
			"by another one":                             {{0, false}, {1, true}, {0, true}, {1, true}},
			"the first one stood still before it booked": {{1, true}, {0, false}},
			"the first one stopped before it booked":     {{1, true}, {1, true}},
		} {
			t.Run(period+"/"+name, func(t *testing.T) {
				shared, _, _ := testRedisStore(t)
				if shared == nil {
					t.Skip("TEST_REDIS_ADDR is not set")
				}
				store, keys := newStore(t, "1.00", period)
				key := keys[rawBudgeted]
				b, _ := ks.ParseBudget(store.MetadataOf(key))
				spends := []*ks.Spend{ks.NewSpend(shared), ks.NewSpend(shared), ks.NewSpend(shared)}
				rc := rcFor(key)
				defer rc.Release()
				booking, err := New(store, spends[0]).Booking(rc)
				if err != nil {
					t.Fatal(err)
				}
				for _, o := range order {
					if err := New(store, spends[o.by]).Book(context.Background(), "late:req", o.again, booking, 250_000); err != nil {
						t.Fatal(err)
					}
					for i, s := range spends {
						if got := s.Spent("org-1", key.ID, b, time.Now()); got != 250_000 {
							t.Errorf("after %v, gateway %d reads %d, want 250000", o, i, got)
						}
					}
				}
				if err := New(store, spends[1]).Book(context.Background(), "late:other", false, booking, 250_000); err != nil {
					t.Fatal(err)
				}
				if got := spends[2].Spent("org-1", key.ID, b, time.Now()); got != 500_000 {
					t.Errorf("with another call %d, want 500000", got)
				}
			})
		}
	}
}

// Redis takes nothing. The gateway that booked the call has it in its own count. One that
// books it again says that the budget misses it, but for a grant, which sends it later.
func TestALateCallThatRedisDoesNotTake(t *testing.T) {
	for period, missed := range map[string]bool{ks.PeriodMonthly: true, ks.PeriodGrant: false} {
		t.Run(period, func(t *testing.T) {
			store, keys := newStore(t, "1.00", period)
			key := keys[rawBudgeted]
			b, _ := ks.ParseBudget(store.MetadataOf(key))
			spend := ks.NewSpend(&fullStore{})
			p := New(store, spend)
			rc := rcFor(key)
			defer rc.Release()
			booking, err := p.Booking(rc)
			if err != nil {
				t.Fatal(err)
			}
			if err := p.Book(context.Background(), "late:req", false, booking, 250_000); err != nil {
				t.Error(err)
			}
			for range 2 {
				if err := p.Book(context.Background(), "late:req", true, booking, 250_000); (err != nil) != missed {
					t.Errorf("again: %v, want an error %v", err, missed)
				}
			}
			if got := spend.Spent("org-1", key.ID, b, time.Now()); got != 250_000 {
				t.Errorf("reads %d, want 250000", got)
			}
		})
	}
}

// lateStore is a Redis that takes no late booking while it is down.
type lateStore struct {
	ks.SharedSpend
	down bool
}

func (s *lateStore) RecordLateSpend(id, org, level, key, period, model string, cost float64) bool {
	return !s.down && s.SharedSpend.RecordLateSpend(id, org, level, key, period, model, cost)
}

// Redis did not take the first booking on a grant and takes the second. The gateway no
// longer keeps the first one for the grant's next call, and reads the call once.
func TestAGrantKeepsNoLateCallThatRedisHas(t *testing.T) {
	shared, client, prefix := testRedisStore(t)
	if shared == nil {
		t.Skip("TEST_REDIS_ADDR is not set")
	}
	store, keys := newStore(t, "1.00", ks.PeriodGrant)
	key, redis := keys[rawBudgeted], &lateStore{SharedSpend: shared, down: true}
	b, _ := ks.ParseBudget(store.MetadataOf(key))
	spend := ks.NewSpend(redis)
	p := New(store, spend)
	rc := rcFor(key)
	defer rc.Release()
	booking, err := p.Booking(rc)
	if err != nil {
		t.Fatal(err)
	}
	book := func(id string, again bool, want int64) {
		t.Helper()
		if err := p.Book(context.Background(), id, again, booking, 250_000); err != nil {
			t.Fatal(err)
		}
		if got := spend.Spent("org-1", key.ID, b, time.Now()); got != want {
			t.Errorf("reads %d, want %d", got, want)
		}
	}
	book("late:one", false, 250_000)
	book("late:two", false, 500_000)
	redis.down = false
	book("late:one", true, 500_000)
	book("late:two", true, 500_000)
	for _, k := range client.Redis().Keys(context.Background(), prefix+"sent:*").Val() { // the time of the markers is over
		client.Redis().Del(context.Background(), k)
	}
	spend.Record("org-1", key.ID, b, 1, time.Now())
	if got := spend.Spent("org-1", key.ID, b, time.Now()); got != 500_001 {
		t.Errorf("after the grant's next call %d, want 500001", got)
	}
}
