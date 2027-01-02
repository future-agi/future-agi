package batch

import (
	"context"
	"errors"
	"fmt"
	"maps"
	"math/rand/v2"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// stopNow stops p as a gateway whose time is over: what still runs is cut.
func stopNow(t *testing.T, p *Processor) {
	t.Helper()
	over, end := context.WithTimeout(context.Background(), 0)
	defer end()
	p.StopWithin(over)
	ctx, cancel := context.WithTimeout(context.Background(), sharedWait)
	defer cancel()
	if err := p.Drain(ctx); err != nil {
		t.Error(err)
	}
}

// keptBatches is a gateway that stores its batches outside its memory. after reads
// a batch as another gateway, or this one after a start, does.
type keptBatches struct {
	p     *Processor
	after func(id string) *Batch
}

func inEachStore(t *testing.T, run BatchHandler, fn func(t *testing.T, k keptBatches)) {
	t.Run("shared store", func(t *testing.T) {
		store := newMemStore()
		p := newSharedReplica(t, store, "a", run, realClock{})
		fn(t, keptBatches{p, func(id string) *Batch {
			return readShared(t, newSharedReplica(t, store, "b", neverRun(t), nil), id)
		}})
	})
	t.Run("disk", func(t *testing.T) {
		path := t.TempDir()
		p := startOnDisk(t, path, diskRoom, run)
		fn(t, keptBatches{p, func(id string) *Batch {
			return readShared(t, startOnDisk(t, path, diskRoom, neverRun(t)), id)
		}})
	})
}

// The items that run when the gateway stops belong to their batch: they end, and it
// knows what they cost. Those that have not started are cancelled at once.
func TestItemsThatRunWhenTheGatewayStopsAreAnswered(t *testing.T) {
	for _, tc := range []struct {
		items        int
		status, code string
		want         map[string]int
	}{
		{5, "failed", OwnerLost, map[string]int{"success": 2, "cancelled": 3}},
		{2, "completed", "", map[string]int{"success": 2}}, // nothing is missing
	} {
		t.Run(fmt.Sprintf("2 of %d items run", tc.items), func(t *testing.T) {
			gate := newItemGate()
			inEachStore(t, gate.run, func(t *testing.T, k keptBatches) {
				b, err := k.p.SubmitFor(makeRequests(tc.items), 2, "", sharedCaller)
				if err != nil {
					t.Fatal(err)
				}
				gate.awaitArrival(t, "the first item")
				gate.awaitArrival(t, "the second item")
				k.p.Stop()
				if _, err := k.p.SubmitFor(makeRequests(1), 1, "", sharedCaller); !errors.Is(err, ErrStateUnavailable) {
					t.Errorf("a submit while the gateway stops: %v, want ErrStateUnavailable", err)
				}
				waitFor(t, "the cancelled items", func() bool { return b.Counts().Cancelled == tc.items-2 })
				if n := b.Counts(); b.GetStatus() != "processing" || n.Completed != 0 || n.Failed != 0 {
					t.Errorf("after the stop: %s, %+v; want the two items to go on", b.GetStatus(), n)
				}
				gate.letOneThrough(t)
				gate.letOneThrough(t)
				ctx, cancel := context.WithTimeout(t.Context(), sharedWait)
				defer cancel()
				if err := k.p.Drain(ctx); err != nil {
					t.Fatal(err)
				}

				read := k.after(b.ID)
				if got := countStatus(read); read.Status != tc.status || read.ErrorCode != tc.code || !maps.Equal(got, tc.want) {
					t.Errorf("%s %q, %v; want %s %q, %v", read.Status, read.ErrorCode, got, tc.status, tc.code, tc.want)
				}
				if s := read.Summary(); s.Completed != 2 || s.Failed != 0 || s.Cancelled != tc.items-2 || s.TotalCost != 0.002 || !s.CostKnown {
					t.Errorf("summary %+v, want the cost of two items", s)
				}
			})
		})
	}
}

// On a gateway with a state folder an item can wait for memory when the gateway stops: it
// has not started, and gives back what it got.
func TestItemsThatWaitForMemoryWhenTheGatewayStopsAreCancelled(t *testing.T) {
	for _, running := range []int{0, 1} {
		t.Run(fmt.Sprintf("%d run", running), func(t *testing.T) {
			path, gate, room := t.TempDir(), newItemGate(), newTestRoom(t)
			room.full.Store(running == 0)
			p := startOnDisk(t, path, diskRoom, func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
				room.full.Store(true)
				return gate.run(ctx, req)
			})
			b, err := p.SubmitFor(makeRequests(4), 1, "", sharedCaller.WithRoom(room))
			if err != nil {
				t.Fatal(err)
			}
			if running > 0 {
				gate.awaitArrival(t, "the first item")
			}
			p.Stop()
			if running > 0 {
				gate.letOneThrough(t)
			}
			ctx, cancel := context.WithTimeout(t.Context(), sharedWait)
			defer cancel()
			if err := p.Drain(ctx); err != nil {
				t.Fatal(err)
			}
			room.isBack(t, "at the end")
			read := readShared(t, startOnDisk(t, path, diskRoom, neverRun(t)), b.ID)
			if got := countStatus(read); read.Status != "failed" || read.ErrorCode != OwnerLost || got["cancelled"] != 4-running || got["success"] != running {
				t.Errorf("%s %q, %v", read.Status, read.ErrorCode, got)
			}
			if n := room.runs.Load(); n != 0 {
				t.Errorf("%d items still count as running", n)
			}
		})
	}
}

// A gateway that is killed while its running items end has said before which ones it
// never sent.
func TestAKillDuringTheStopLeavesTheCancelledItems(t *testing.T) {
	const items = 500
	gate := newItemGate()
	start := func(t *testing.T, p *Processor) string {
		b, err := p.SubmitFor(makeRequests(items), 2, "", sharedCaller)
		if err != nil {
			t.Fatal(err)
		}
		gate.awaitArrival(t, "the first item")
		gate.awaitArrival(t, "the second item")
		p.Stop()
		return b.ID
	}
	check := func(t *testing.T, read *Batch) {
		t.Helper()
		if got := countStatus(read); read.Status != "failed" || read.ErrorCode != OwnerLost || !maps.Equal(got, map[string]int{"pending": 2, "cancelled": items - 2}) {
			t.Errorf("%s %q, %v", read.Status, read.ErrorCode, got)
		}
		if s := read.Summary(); s.Cancelled != items-2 {
			t.Errorf("summary %+v", s)
		}
	}
	t.Run("shared store", func(t *testing.T) {
		store := newMemStore()
		p := newSharedReplica(t, store, "a", gate.run, realClock{})
		id := start(t, p)
		other := newSharedReplica(t, store, "b", neverRun(t), nil)
		waitFor(t, "the cancelled items in the store", func() bool { return countStatus(readShared(t, other, id))["cancelled"] == items-2 })
		if status := readShared(t, other, id).Status; status != "processing" {
			t.Errorf("the batch reads %s while its items run", status)
		}
		store.expireLease(id) // killed
		check(t, readShared(t, other, id))
		stopNow(t, p)
	})
	t.Run("disk", func(t *testing.T) {
		path := t.TempDir()
		p := startOnDisk(t, path, diskRoom, gate.run)
		id := start(t, p)
		waitFor(t, "the cancelled items on the disk", func() bool { return onDiskRecord(t, path, id).Counts.Cancelled == items-2 })
		check(t, readShared(t, startOnDisk(t, path, diskRoom, neverRun(t)), id)) // killed, and started again
	})
}

// A store that is slow at the stop does not hold up the end of the items.
func TestASlowStoreAtTheStopDoesNotDelayTheCut(t *testing.T) {
	store, held := newMemStore(), make(chan struct{})
	release := sync.OnceFunc(func() { close(held) })
	defer release()
	started, cut := make(chan struct{}, 1), make(chan time.Time, 1)
	p := NewProcessor(func(ctx context.Context, _ *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		started <- struct{}{}
		<-ctx.Done()
		cut <- time.Now()
		return nil, nil, ctx.Err()
	}, WithSharedStore(&watchedStore{SharedStore: store.replica("a"), before: func(w Write) error {
		if len(w.Results) == 3 {
			<-held
		}
		return nil
	}}, "a"))
	b := submitShared(t, p, 4)
	<-started
	ctx, cancel := context.WithTimeout(t.Context(), 500*time.Millisecond)
	defer cancel()
	p.StopWithin(ctx)
	select {
	case <-cut:
	case <-time.After(sharedWait):
		t.Fatal("the item was not cut while the store was slow")
	}
	release()
	last, end := context.WithTimeout(t.Context(), sharedWait)
	defer end()
	if err := p.Drain(last); err != nil {
		t.Fatal(err)
	}
	read := readShared(t, newSharedReplica(t, store, "b", neverRun(t), nil), b.ID)
	if got := countStatus(read); read.Status != "failed" || !maps.Equal(got, map[string]int{"error": 1, "cancelled": 3}) {
		t.Errorf("%s, %v", read.Status, got)
	}
}

// What still runs when the gateway has to end is cut, in time for its result to be stored.
func TestWhatRunsWhenTheGatewayEndsIsCut(t *testing.T) {
	var cause atomic.Value
	started := make(chan struct{}, 1)
	run := func(ctx context.Context, _ *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		if models.ServerStop(ctx) == nil {
			t.Error("the end of the listeners would cut the item")
		}
		started <- struct{}{}
		<-ctx.Done()
		cause.Store(context.Cause(ctx))
		return nil, nil, ctx.Err()
	}
	cutIn := func(t *testing.T, p *Processor) {
		t.Helper()
		<-started
		ctx, cancel := context.WithTimeout(t.Context(), time.Second)
		defer cancel()
		p.StopWithin(ctx)
		// The cut comes 100ms ahead of ctx's end. A loaded machine can take longer than
		// that to store the result, so this wait has a limit of its own.
		select {
		case <-p.drained:
		case <-time.After(sharedWait):
			t.Fatal("the end of the batch was not stored after the cut")
		}
		if err, _ := cause.Load().(error); !errors.Is(err, models.ErrBatchCut) {
			t.Errorf("the call ended with %v, want %v", err, models.ErrBatchCut)
		}
	}
	inEachStore(t, run, func(t *testing.T, k keptBatches) {
		b := submitShared(t, k.p, 2)
		cutIn(t, k.p)
		read := k.after(b.ID)
		if got := countStatus(read); read.Status != "failed" || read.ErrorCode != OwnerLost || !maps.Equal(got, map[string]int{"error": 1, "cancelled": 1}) {
			t.Errorf("%s %q, %v", read.Status, read.ErrorCode, got)
		}
		for _, r := range read.GetResults() {
			if r.Status == "error" && (r.Error != interruptedMessage || r.CostKnown) {
				t.Errorf("the item that was cut: %+v", r)
			}
		}
	})
	forEachStore(t, func(t *testing.T, store ReplicatedStore) {
		p := fastReplica(t, run, store)
		b, err := p.SubmitCtx(t.Context(), testOwner, namedRequests(2), 1)
		if err != nil {
			t.Fatal(err)
		}
		cutIn(t, p)
		fastReplica(t, successHandler, store) // sends the item that had not started
		results := waitDone(t, p, b.ID).GetResults()
		if r := results[0]; r.Status != "error" || r.Error != interruptedMessage {
			t.Errorf("the item that was cut: %+v", r)
		}
		if r := results[1]; r.Status != "success" {
			t.Errorf("the item that had not started: %+v", r)
		}
	})
}

// A gateway that lost a batch cuts its calls: another one has said how it ended.
func TestALostBatchIsCut(t *testing.T) {
	store, clock := newMemStore(), newOwnerTicks()
	cause := make(chan error, 1)
	started := make(chan struct{}, 1)
	owner := newSharedReplica(t, store, "a", func(ctx context.Context, _ *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		started <- struct{}{}
		<-ctx.Done()
		cause <- context.Cause(ctx)
		return nil, nil, ctx.Err()
	}, clock)
	b := submitShared(t, owner, 3)
	<-started
	store.expireLease(b.ID)
	clock.tick(t, defaultLeaseRenew)
	select {
	case err := <-cause:
		if !errors.Is(err, models.ErrBatchCut) {
			t.Errorf("the call ended with %v, want %v", err, models.ErrBatchCut)
		}
	case <-time.After(sharedWait):
		t.Fatal("the call goes on")
	}
	store.await(t, "the last write", isSave("a", true))
	read := readShared(t, newSharedReplica(t, store, "b", neverRun(t), nil), b.ID)
	if got := countStatus(read); read.Status != "failed" || read.ErrorCode != OwnerLost || !maps.Equal(got, map[string]int{"error": 1, "cancelled": 2}) {
		t.Errorf("%s %q, %v", read.Status, read.ErrorCode, got)
	}
}

// Once a batch has ended, no write finds an item that has not started undecided.
func TestTheEndOfABatchDecidesTheItemsThatHaveNotStarted(t *testing.T) {
	const items = 2000
	for name, end := range map[string]func(p *Processor, store *memStore, b *Batch){
		"the gateway ends": func(p *Processor, _ *memStore, b *Batch) { p.stop(b, "failed", OwnerLost) },
		"the lease is lost": func(p *Processor, store *memStore, b *Batch) {
			store.expireLease(b.ID)
			_ = p.publish(b, nil, false)
		},
	} {
		t.Run(name, func(t *testing.T) {
			gate, store := newItemGate(), newMemStore()
			cause := make(chan error, 1)
			p := newSharedReplica(t, store, "a", func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
				answer, metadata, err := gate.run(ctx, req)
				cause <- context.Cause(ctx)
				return answer, metadata, err
			}, realClock{})
			b := submitShared(t, p, items)
			gate.awaitArrival(t, "the first item")
			end(p, store, b)
			if cancelled := b.cancelled.Load(); cancelled != items-1 {
				t.Errorf("%d items are cancelled, want %d", cancelled, items-1)
			}
			if err := <-cause; !errors.Is(err, models.ErrBatchCut) {
				t.Errorf("the call that ran ended with %v, want %v", err, models.ErrBatchCut)
			}
		})
	}
}

// A call that does not end when it is cut leaves no item without a result.
func TestAnItemThatDoesNotComeBackIsInterrupted(t *testing.T) {
	gate := newItemGate()
	run := func(_ context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		return gate.run(context.Background(), req)
	}
	inEachStore(t, run, func(t *testing.T, k keptBatches) {
		b := submitShared(t, k.p, 2)
		gate.awaitArrival(t, "the first item")
		// A short time to stop: the end of the batch is stored within it.
		ctx, cancel := context.WithTimeout(t.Context(), 2*time.Second)
		defer cancel()
		if err := k.p.Drain(ctx); err != nil {
			t.Fatal(err)
		}
		gate.letOneThrough(t) // too late
		waitFor(t, "the end of the item", func() bool { return b.GetCompletedAt() != nil })
		read := k.after(b.ID)
		if got := countStatus(read); read.Status != "failed" || read.ErrorCode != OwnerLost || !maps.Equal(got, map[string]int{"error": 1, "cancelled": 1}) {
			t.Errorf("%s %q, %v", read.Status, read.ErrorCode, got)
		}
		if s := read.Summary(); s.Completed != 0 || s.Failed != 1 || s.Cancelled != 1 || s.CostKnown {
			t.Errorf("summary %+v", s)
		}
		if read.CompletedAt == nil || read.ExpiresAt == nil || !read.ExpiresAt.After(*read.CompletedAt) {
			t.Errorf("ended at %v and kept until %v, want both", read.CompletedAt, read.ExpiresAt)
		}
		if completed, failed := b.CompletedCount(), b.FailedCount(); completed != 0 || failed != 1 {
			t.Errorf("%d completed and %d failed items after the late answer, want 0 and 1", completed, failed)
		}
	})
}

// Whenever the gateway stops, each item of its batches has an end that is stored.
func TestAStopLeavesNoItemUndecided(t *testing.T) {
	const items = 40
	for _, cut := range []bool{false, true} {
		var ran atomic.Int32
		run := func(ctx context.Context, _ *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
			ran.Add(1)
			select {
			case <-ctx.Done():
				return nil, nil, ctx.Err()
			case <-time.After(rand.N(200 * time.Microsecond)):
				return &models.ChatCompletionResponse{ID: "item"}, map[string]string{"cost": "0.001", "cost_known": "true"}, nil
			}
		}
		t.Run(fmt.Sprintf("cut %v", cut), func(t *testing.T) {
			for range 60 {
				inEachStore(t, run, func(t *testing.T, k keptBatches) {
					ran.Store(0)
					b, err := k.p.SubmitFor(makeRequests(items), 4, "", sharedCaller)
					if err != nil {
						t.Fatal(err)
					}
					time.Sleep(rand.N(2 * time.Millisecond))
					if cut {
						stopNow(t, k.p)
					} else {
						ctx, cancel := context.WithTimeout(t.Context(), sharedWait)
						defer cancel()
						if err := k.p.Drain(ctx); err != nil {
							t.Fatal(err)
						}
					}
					read := k.after(b.ID)
					got, s, calls := countStatus(read), read.Summary(), int(ran.Load())
					if got["pending"] != 0 || got["cancelled"] != items-calls || got["success"]+got["error"] != calls || !cut && got["error"] != 0 {
						t.Fatalf("%s: %v after %d calls", read.Status, got, calls)
					}
					if s.Completed != got["success"] || s.Failed != got["error"] || s.Cancelled != got["cancelled"] {
						t.Fatalf("summary %+v, items %v", s, got)
					}
					if want := map[bool]string{true: "failed", false: "completed"}[calls < items]; !cut && read.Status != want {
						t.Fatalf("%s after %d of %d calls, want %s", read.Status, calls, items, want)
					}
				})
			}
		})
	}
}
