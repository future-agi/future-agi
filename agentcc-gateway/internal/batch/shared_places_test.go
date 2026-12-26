package batch

import (
	"context"
	"slices"
	"strconv"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func newGate(most, ofTenant int) *sharedPlaces {
	var p Processor
	WithItemLimit(most, ofTenant)(&p)
	return p.items
}

func batchOf(g *sharedPlaces, tenant string, most int) *places {
	p := newPlaces(most, creditWait{})
	p.gate, p.tenant = g, tenant
	return p
}

func noPlaceIsTaken(t *testing.T, g *sharedPlaces) {
	t.Helper()
	if g.running != 0 || len(g.tenants) != 0 {
		t.Errorf("%d places are still taken, by %v", g.running, g.tenants)
	}
}

func TestWhichItemGetsAFreePlace(t *testing.T) {
	for range 20 { // the order of a map differs
		synctest.Test(t, whichItemGetsAFreePlace)
	}
}

func whichItemGetsAFreePlace(t *testing.T) {
	g := newGate(4, 3)
	a1, a2, b, c := batchOf(g, "a", 9), batchOf(g, "a", 9), batchOf(g, "b", 9), batchOf(g, "c", 9)
	var got []int
	for i, p := range []*places{a1, a1, a1, a1, b, b, a2, a2, c} {
		go func() {
			if g.take(t.Context(), nil, p) {
				got = append(got, i) // one at a time: synctest.Wait follows each
			}
		}()
		synctest.Wait()
	}
	if want := []int{0, 1, 2, 4}; !slices.Equal(got, want) {
		t.Fatalf("the items %v run, want %v", got, want)
	}
	got = nil
	for _, p := range []*places{a1, a1, b, c, b, a1} {
		g.leave(p)
		synctest.Wait()
	}
	if want := []int{
		8, // the tenant with the fewest items
		6, // all have one: the tenant whose item waits longest, there the batch with the fewest
		5,
		3, // both batches have one: the item that waits longest
		7, // not before a place of its own tenant is free
	}; !slices.Equal(got, want) {
		t.Errorf("free places went to %v, want %v", got, want)
	}
	for _, p := range []*places{a1, a2, a2} {
		g.leave(p)
	}
	noPlaceIsTaken(t, g)
}

// runItems runs a batch whose items take 10 s each, and up to a hundred times spread more,
// and calls done after each one.
func runItems(ctx context.Context, p *places, items int, spread time.Duration, done func()) {
	for i := range items {
		go func() {
			if !p.take(ctx, nil) {
				return
			}
			select {
			case <-time.After(10*time.Second + time.Duration(i%100)*spread):
				done()
			case <-ctx.Done():
			}
			p.release(true)
		}()
	}
	synctest.Wait()
}

func TestASmallBatchIsNotSlowBesideALargeOne(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ctx, cancel := context.WithCancel(t.Context())
		defer cancel()
		g := newGate(256, 0)
		runItems(ctx, batchOf(g, "a", 400), 4000, 100*time.Millisecond, func() {})
		start := time.Now()
		var small sync.WaitGroup
		small.Add(20)
		runItems(ctx, batchOf(g, "a", 2), 20, 0, small.Done)
		small.Wait()
		if took, alone := time.Since(start), 100*time.Second; took > alone*6/5 {
			t.Errorf("the small batch took %v, and %v alone", took, alone)
		}
	})
}

func TestALargeBatchGoesOnWhileSmallOnesKeepComing(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ctx, cancel := context.WithCancel(t.Context())
		defer cancel()
		g := newGate(2, 0)
		var ended atomic.Int64
		runItems(ctx, batchOf(g, "a", 400), 400, 0, func() { ended.Add(1) })
		for range 500 {
			runItems(ctx, batchOf(g, "a", 1), 1, 0, func() {})
			time.Sleep(time.Second)
		}
		if n := ended.Load(); n < 40 {
			t.Errorf("%d items of the large batch ended in 500 s, want one in about 10 s", n)
		}
	})
}

// Items that wait and are cancelled together leave without a search for each: that would
// hold the gate for seconds, also for other tenants.
func TestACancelOfManyWaitingItemsIsShort(t *testing.T) {
	n := 50000
	if raceEnabled { // it allows about 8,000 goroutines
		n = 5000
	}
	g := newGate(1, 0)
	other, p := batchOf(g, "other", 1), batchOf(g, "a", n)
	g.take(t.Context(), nil, other)
	ctx, cancel := context.WithCancel(t.Context())
	var items sync.WaitGroup
	start := time.Now()
	for range n {
		items.Go(func() { g.take(ctx, nil, p) })
	}
	waitFor(t, "the items to wait", func() bool {
		g.mu.Lock()
		defer g.mu.Unlock()
		return g.asked == int64(n+1)
	})
	asked := time.Since(start)
	start = time.Now()
	cancel()
	items.Wait()
	if took := time.Since(start); took > 20*asked {
		t.Errorf("%d items asked in %v, and their cancel took %v", n, asked, took)
	}
	g.leave(other)
	noPlaceIsTaken(t, g)
}

// Two batches of one organization, with a key each, have its places together. However a
// batch ends, its places come back.
func TestBatchesLeaveTheirPlaces(t *testing.T) {
	for name, tc := range map[string]struct {
		start func(t *testing.T, h BatchHandler, limit Option) *Processor
		key   string
	}{
		"memory": {start: func(_ *testing.T, h BatchHandler, limit Option) *Processor { return NewProcessor(h, limit) }},
		"redis": {start: func(_ *testing.T, h BatchHandler, limit Option) *Processor {
			return NewProcessor(h, WithSharedStore(newMemStore().replica("a"), "a"), limit)
		}},
		"redis with a key": {key: "key-1", start: func(t *testing.T, h BatchHandler, limit Option) *Processor {
			p := replicaReapingEvery(t, h, newRepMemStore(), time.Hour)
			limit(p)
			return p
		}},
	} {
		t.Run(name, func(t *testing.T) {
			for _, how := range []string{"complete", "cancel", "revoked key"} {
				h := newCountingHandler()
				running := make(chan struct{}, 100)
				end := make(chan struct{})
				p := tc.start(t, func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
					running <- struct{}{}
					select {
					case <-end:
					case <-ctx.Done():
						return nil, nil, ctx.Err()
					}
					return h.handle(ctx, req)
				}, WithItemLimit(5, 2))
				t.Cleanup(p.Stop)
				keys, k := callerTestKeys()
				WithKeyStore(keys, true)(p)
				keyOf := func(org string) Caller {
					k, _ := keys.Create(org, "owner", nil, nil, map[string]string{"org_id": org})
					return CallerForAPIKey(r7Submit(""), auth.Identity{KeyID: k.ID, OrgID: org})
				}
				callers := []Caller{apiKeyTestCaller(t, p, k), keyOf(callerTestKeyOrg), keyOf("another-org")}
				var ids []string
				for i, caller := range callers {
					key := tc.key
					if key != "" {
						key += strconv.Itoa(i)
					}
					b, err := submitIn(p, caller, key, namedRequests(5))
					if err != nil {
						t.Fatal(err)
					}
					ids = append(ids, b.ID)
				}
				for range 4 { // two items of each organization
					waitForBatchSignal(t, running)
				}
				time.Sleep(50 * time.Millisecond)
				if n := len(running); n != 0 {
					t.Errorf("%d more items run", n)
				}
				if how == "revoked key" { // the next item has its place when it finds that
					keys.Revoke(k.ID)
				}
				if how == "cancel" {
					for i, id := range ids {
						if _, err := p.CancelFor(id, callers[i].OrgID); err != nil {
							t.Fatal(err)
						}
					}
				} else {
					close(end)
				}
				waitFor(t, "the places to come back", func() bool {
					p.items.mu.Lock()
					defer p.items.mu.Unlock()
					return p.items.running == 0 && len(p.items.tenants) == 0
				})
			}
		})
	}
}

// An item that is refused for held credit waits without a place of the others.
func TestARefusedItemLeavesItsPlace(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		g := newGate(1, 0)
		p, other := batchOf(g, "a", 1), batchOf(g, "b", 1)
		if !p.take(t.Context(), nil) || !p.refused() {
			t.Fatal("the item did not run, or does not wait")
		}
		if !g.take(t.Context(), nil, other) {
			t.Fatal("no place for another tenant")
		}
		g.leave(other)
		if !p.take(t.Context(), nil) {
			t.Fatal("the item does not run again")
		}
		p.release(true)
		noPlaceIsTaken(t, g)
	})
}

func TestAWaitForAPlaceEnds(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		g := newGate(1, 0)
		holds, waits := batchOf(g, "a", 1), batchOf(g, "b", 2)
		g.take(t.Context(), nil, holds)
		ctx, cancel := context.WithCancel(t.Context())
		stop := make(chan struct{})
		got := make(chan bool)
		go func() { got <- g.take(ctx, nil, waits) }()
		go func() { got <- g.take(t.Context(), stop, waits) }()
		synctest.Wait()
		cancel()
		if <-got {
			t.Error("a cancelled item has a place")
		}
		close(stop)
		if <-got {
			t.Error("an item has a place after the gateway stops")
		}
		g.leave(holds)
		noPlaceIsTaken(t, g)
	})
}
