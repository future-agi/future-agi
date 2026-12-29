package batch

import (
	"context"
	"errors"
	"sync"
	"sync/atomic"
	"testing"
	"testing/synctest"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// testRoom is the Room of one batch, held from its submit until it is given back. It
// cannot be got again.
type testRoom struct {
	back atomic.Int32
	kept atomic.Int64
	gone atomic.Bool
	full atomic.Bool  // no item starts
	over atomic.Bool  // and none ever will
	asks atomic.Int32 // of items that have a place
	runs atomic.Int32 // items that have started and not ended
	all  atomic.Int32 // items that have started
	read atomic.Bool
}

func (r *testRoom) Keep(n int64) {
	if !r.gone.Load() {
		r.kept.Add(n)
	}
}

func (r *testRoom) Forget() {
	r.gone.Store(true)
	r.kept.Store(0)
}

func (r *testRoom) Start(ctx context.Context, stop <-chan struct{}) (ok, full bool) {
	for r.full.Load() && !r.over.Load() {
		select {
		case <-ctx.Done():
			return false, false
		case <-stop:
			return false, false
		case <-time.After(time.Millisecond):
		}
	}
	if r.over.Load() {
		return false, true
	}
	r.runs.Add(1)
	r.all.Add(1)
	return true, false
}

func (r *testRoom) StillFits() bool {
	if r.asks.Add(1) > 1000 {
		r.full.Store(false) // ends a busy loop, which stops the clock of synctest
	}
	if r.full.Load() {
		r.runs.Add(-1)
		return false
	}
	return true
}

func (r *testRoom) Ended(n int64) {
	r.runs.Add(-1)
	r.Keep(n)
}

func (r *testRoom) WasRead(bool, func()) { r.read.Store(true) }

type inTestRoom struct{}

func newTestRoom(t *testing.T) *testRoom {
	r := &testRoom{}
	t.Cleanup(func() {
		if n := r.back.Load(); n > 1 {
			t.Errorf("the room was given back %d times, want once", n)
		}
		if n := r.runs.Load(); n != 0 && r.isGiven() {
			t.Errorf("%d items count as running at the end", n)
		}
	})
	return r
}

func (r *testRoom) GiveBack() { r.back.Add(1) }

func (r *testRoom) isGiven() bool { return r.back.Load() > 0 }

func (r *testRoom) isHeld(t *testing.T, when string) {
	t.Helper()
	if r.isGiven() {
		t.Errorf("the room is back %s, want it held", when)
	}
}

func (r *testRoom) ForItems(ctx context.Context) context.Context {
	return context.WithValue(ctx, inTestRoom{}, r)
}

func (r *testRoom) isBack(t *testing.T, when string) {
	t.Helper()
	waitFor(t, "the room to be back "+when, r.isGiven)
}

// roomGate runs items that the test lets end. A cancel does not end them: what they keep
// in memory is still there.
type roomGate struct {
	*countingHandler
	in, end chan struct{}
}

func newRoomGate() *roomGate {
	return &roomGate{countingHandler: newCountingHandler(), in: make(chan struct{}, 100), end: make(chan struct{})}
}

func (g *roomGate) handle(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
	if ctx.Value(inTestRoom{}) == nil {
		return nil, nil, errors.New("the item does not know that its batch holds room")
	}
	g.in <- struct{}{}
	<-g.end
	return g.countingHandler.handle(ctx, req)
}

// started waits for the next item to run.
func (g *roomGate) started(t *testing.T) {
	t.Helper()
	select {
	case <-g.in:
	case <-time.After(15 * time.Second):
		t.Fatal("no item runs")
	}
}

func roomCaller(room Room) Caller {
	_, k := callerTestKeys()
	return apiKeyTestCaller(nil, nil, k).WithRoom(room)
}

// eachBatchStorage runs fn for a batch in memory, on disk, in a shared store and in a
// replicated one, with an idempotency key and without. start returns a processor that
// knows the key of caller.
func eachBatchStorage(t *testing.T, fn func(t *testing.T, start func(BatchHandler) (p *Processor, caller Caller), key string)) {
	type processor = func(t *testing.T, h BatchHandler) *Processor
	storages := map[string]processor{
		"memory": func(t *testing.T, h BatchHandler) *Processor {
			p := NewProcessor(h)
			t.Cleanup(p.Stop)
			return p
		},
		"disk": func(t *testing.T, h BatchHandler) *Processor { return startOnDisk(t, t.TempDir(), 1<<20, h) },
		"shared": func(t *testing.T, h BatchHandler) *Processor {
			return newSharedReplica(t, newMemStore(), "a", h, nil)
		},
	}
	for _, f := range storeFactories() {
		storages["replicated "+f.name] = func(t *testing.T, h BatchHandler) *Processor {
			return replicaReapingEvery(t, h, f.new(t), time.Hour)
		}
	}
	for name, storage := range storages {
		for _, key := range []string{"", "key-1"} {
			if name == "shared" && key != "" {
				continue // a batch with a key is in the replicated store then
			}
			t.Run(name+"/key="+key, func(t *testing.T) {
				fn(t, func(h BatchHandler) (*Processor, Caller) {
					p := storage(t, h)
					keys, k := callerTestKeys()
					WithKeyStore(keys, true)(p)
					return p, apiKeyTestCaller(t, p, k)
				}, key)
			})
		}
	}
}

func submitIn(p *Processor, caller Caller, key string, requests []*models.ChatCompletionRequest) (*Batch, error) {
	if key == "" {
		return p.SubmitFor(requests, 2, "", caller)
	}
	return p.SubmitWithKeyAs(context.Background(), caller, key, "", requests, 2)
}

func TestABatchHoldsItsRoomUntilItEnds(t *testing.T) {
	eachBatchStorage(t, func(t *testing.T, start func(BatchHandler) (*Processor, Caller), key string) {
		gate, room := newRoomGate(), newTestRoom(t)
		p, caller := start(gate.handle)
		b, err := submitIn(p, caller.WithRoom(room), key, namedRequests(3))
		if err != nil {
			t.Fatal(err)
		}
		gate.started(t)
		gate.started(t)
		room.isHeld(t, "while two items run")
		close(gate.end)
		room.isBack(t, "at the end")
		done, err := p.GetFor(b.ID, callerTestKeyOrg)
		if err != nil || done.CompletedCount() != 3 {
			t.Errorf("%+v, %v; want 3 items", done, err)
		}
	})
}

func TestACancelledBatchHoldsItsRoomUntilItsItemsEnd(t *testing.T) {
	eachBatchStorage(t, func(t *testing.T, start func(BatchHandler) (*Processor, Caller), key string) {
		gate, room := newRoomGate(), newTestRoom(t)
		p, caller := start(gate.handle)
		b, err := submitIn(p, caller.WithRoom(room), key, namedRequests(3))
		if err != nil {
			t.Fatal(err)
		}
		gate.started(t)
		gate.started(t)
		if b, err = p.CancelFor(b.ID, callerTestKeyOrg); err != nil || b.GetStatus() != "cancelled" {
			t.Fatalf("cancel = %+v, %v", b, err)
		}
		room.isHeld(t, "while two items still run")
		close(gate.end)
		room.isBack(t, "after the cancel")
	})
}

// An item that waits for credit keeps its request, also while no item runs.
func TestABatchHoldsItsRoomWhileItsItemsWaitForCredit(t *testing.T) {
	eachBatchStorage(t, func(t *testing.T, start func(BatchHandler) (*Processor, Caller), key string) {
		c, room := newCredit(0, 0), newTestRoom(t)
		p, caller := start(c.handle)
		p.creditWait = quickWait
		b, err := submitIn(p, caller.WithRoom(room), key, namedRequests(3))
		if err != nil {
			t.Fatal(err)
		}
		waitFor(t, "each item to be refused and tried again", func() bool { refused, _, _ := c.seen(); return refused > 6 })
		room.isHeld(t, "while all items wait")
		c.change(1)
		room.isBack(t, "at the end")
		done, err := p.GetFor(b.ID, callerTestKeyOrg)
		if err != nil || countStatus(done)["success"] != 3 {
			t.Errorf("%+v, %v; want 3 answers", done, err)
		}
	})
}

// A retry with the same key starts nothing, and so does one with other requests: their
// room is back, and the first batch still holds its own.
func TestARetryWithTheSameKeyGivesItsRoomBack(t *testing.T) {
	eachBatchStorage(t, func(t *testing.T, start func(BatchHandler) (*Processor, Caller), key string) {
		if key == "" {
			return
		}
		gate, room := newRoomGate(), newTestRoom(t)
		p, caller := start(gate.handle)
		b, err := submitIn(p, caller.WithRoom(room), key, namedRequests(2))
		if err != nil {
			t.Fatal(err)
		}
		gate.started(t)
		retry, other := newTestRoom(t), newTestRoom(t)
		if got, err := submitIn(p, caller.WithRoom(retry), key, namedRequests(2)); err != nil || got.ID != b.ID {
			t.Errorf("the retry = %+v, %v; want batch %s", got, err, b.ID)
		}
		if _, err := submitIn(p, caller.WithRoom(other), key, namedRequests(1)); !errors.Is(err, ErrIdempotencyKeyReused) {
			t.Errorf("other requests under the key: %v", err)
		}
		if !retry.isGiven() || !other.isGiven() {
			t.Errorf("back: the retry %v, the other %v; want both", retry.isGiven(), other.isGiven())
		}
		room.isHeld(t, "after the retries")
		close(gate.end)
		room.isBack(t, "at the end")
	})
}

func TestASubmitThatFailsGivesItsRoomBack(t *testing.T) {
	replicated := func(store ReplicatedStore) func(t *testing.T) *Processor {
		return func(t *testing.T) *Processor { return replicaReapingEvery(t, successHandler, store, time.Hour) }
	}
	flaky := func(set func(*flakyKeyedStore)) ReplicatedStore {
		s := &flakyKeyedStore{ReplicatedStore: newRepMemStore()}
		set(s)
		return s
	}
	stopped := func(p *Processor) *Processor { p.Stop(); return p }
	for name, c := range map[string]struct {
		start func(t *testing.T) *Processor
		keys  []string
	}{
		"an organization whose content was removed": {func(t *testing.T) *Processor {
			p := NewProcessor(successHandler)
			t.Cleanup(p.Stop)
			p.RefuseOrg(callerTestKeyOrg, true)
			return p
		}, []string{"", "key-1"}},
		"an expired key": {func(t *testing.T) *Processor {
			p := NewProcessor(successHandler)
			t.Cleanup(p.Stop)
			p.expiredKeys.Store(keyedBatchID(callerTestKeyOrg, "key-1"), time.Now())
			return p
		}, []string{"key-1"}},
		"a shared store that is away": {func(t *testing.T) *Processor {
			store := newMemStore()
			store.setDown("a", true)
			return newSharedReplica(t, store, "a", successHandler, nil)
		}, []string{""}},
		"a create that fails":   {replicated(flaky(func(s *flakyKeyedStore) { s.failCreate.Store(true) })), []string{"", "key-1"}},
		"a register that fails": {replicated(flaky(func(s *flakyKeyedStore) { s.failRegister.Store(true) })), []string{"", "key-1"}},
		"a confirm that fails":  {replicated(&confirmStore{ReplicatedStore: newRepMemStore(), failCount: 9}), []string{"", "key-1"}},
		"a gateway that stops": {func(t *testing.T) *Processor {
			return stopped(replicaReapingEvery(t, successHandler, newRepMemStore(), time.Hour))
		}, []string{"", "key-1"}},
	} {
		for _, key := range c.keys {
			t.Run(name+"/key="+key, func(t *testing.T) {
				p, room := c.start(t), newTestRoom(t)
				if b, err := submitIn(p, roomCaller(room), key, namedRequests(2)); err == nil {
					t.Fatalf("submitted %+v, want an error", b)
				}
				if !room.isGiven() {
					t.Error("the room is still held after the answer")
				}
			})
		}
	}
	t.Run("nobody to own it", func(t *testing.T) {
		room := newTestRoom(t)
		p := NewProcessor(successHandler)
		t.Cleanup(p.Stop)
		if _, err := p.SubmitWithKeyAs(context.Background(), Caller{}.WithRoom(room), "key-1", "", namedRequests(1), 1); !errors.Is(err, ErrOwnerRequired) {
			t.Fatal(err)
		}
		if !room.isGiven() {
			t.Error("the room is still held")
		}
	})
}

// Another replica took the batch over: the room is back once the items here have ended.
func TestALostLeaseGivesTheRoomBack(t *testing.T) {
	start := func(p *Processor) Caller {
		keys, k := callerTestKeys()
		WithKeyStore(keys, true)(p)
		return apiKeyTestCaller(t, p, k)
	}
	t.Run("replicated", func(t *testing.T) {
		gate, room, store := newRoomGate(), newTestRoom(t), newRepMemStore()
		p := replicaReapingEvery(t, gate.handle, store, time.Hour)
		b, err := submitIn(p, start(p).WithRoom(room), "key-1", namedRequests(2))
		if err != nil {
			t.Fatal(err)
		}
		gate.started(t)
		store.mu.Lock()
		store.batches[b.ID].leaseOwner = "another replica"
		store.mu.Unlock()
		close(gate.end)
		room.isBack(t, "after the lease was lost")
	})
	t.Run("shared", func(t *testing.T) {
		gate, room, store, clock := newRoomGate(), newTestRoom(t), newMemStore(), newOwnerTicks()
		p := newSharedReplica(t, store, "a", gate.handle, clock)
		b, err := submitIn(p, start(p).WithRoom(room), "", namedRequests(2))
		if err != nil {
			t.Fatal(err)
		}
		gate.started(t)
		store.expireLease(b.ID)
		clock.tick(t, time.Second)
		close(gate.end)
		room.isBack(t, "after the lease was lost")
	})
}

// roomStore can be away for a part of what a batch needs.
type roomStore struct {
	ReplicatedStore
	noItems, noClaims, noReads, noEnd, noMeta, noRequests, noRelease, noList, gone atomic.Bool

	refusedItems atomic.Int32

	metaRead func() // runs after each read of a batch's state
}

func (s *roomStore) MarkStarted(ctx context.Context, l Lease, idx int, maxAge time.Duration) (bool, error) {
	if s.noItems.Load() {
		s.refusedItems.Add(1)
		return false, &StoreError{Op: "mark started"}
	}
	return s.ReplicatedStore.MarkStarted(ctx, l, idx, maxAge)
}

func (s *roomStore) Claim(ctx context.Context, id, owner string, ttl time.Duration) (Lease, error) {
	if s.noClaims.Load() {
		return Lease{}, &StoreError{Op: "claim"}
	}
	return s.ReplicatedStore.Claim(ctx, id, owner, ttl)
}

func (s *roomStore) Requests(ctx context.Context, id string) ([]*models.ChatCompletionRequest, error) {
	if s.noRequests.Load() {
		return nil, ErrNotFound
	}
	if s.noReads.Load() {
		return nil, &StoreError{Op: "read"}
	}
	return s.ReplicatedStore.Requests(ctx, id)
}

func (s *roomStore) Meta(ctx context.Context, id string) (*Meta, error) {
	if s.noMeta.Load() {
		return nil, &StoreError{Op: "read"}
	}
	if s.gone.Load() {
		return nil, ErrNotFound
	}
	m, err := s.ReplicatedStore.Meta(ctx, id)
	if s.metaRead != nil {
		s.metaRead()
	}
	return m, err
}

func (s *roomStore) Release(ctx context.Context, l Lease) error {
	if s.noRelease.Load() {
		return &StoreError{Op: "release"}
	}
	return s.ReplicatedStore.Release(ctx, l)
}

func (s *roomStore) Unleased(ctx context.Context) ([]string, error) {
	if s.noList.Load() {
		return nil, &StoreError{Op: "unleased"}
	}
	return s.ReplicatedStore.Unleased(ctx)
}

func (s *roomStore) Finish(ctx context.Context, l Lease, at time.Time, retention time.Duration) error {
	if s.noEnd.Load() {
		return &StoreError{Op: "finish"}
	}
	return s.ReplicatedStore.Finish(ctx, l, at, retention)
}

// roomReplica is a replica that looks for batches to run only when the test says so, and
// the caller whose batches it runs.
func roomReplica(t *testing.T, h BatchHandler, store ReplicatedStore) (*Processor, Caller) {
	p := replicaReapingEvery(t, h, store, time.Hour)
	keys, k := callerTestKeys()
	WithKeyStore(keys, true)(p)
	return p, apiKeyTestCaller(t, p, k)
}

func isUnleased(store ReplicatedStore, id string) func() bool {
	return func() bool {
		ids, err := store.Unleased(context.Background())
		return err == nil && len(ids) == 1 && ids[0] == id
	}
}

// hasEnded says that p has no run of the batch. A run that was only started counts as none
// yet, so ask first for something that it does before it ends.
func hasEnded(p *Processor, id string) bool {
	_, runs := p.local.Load(id)
	return !runs
}

func ranOnce(t *testing.T, gate *roomGate, n int) {
	t.Helper()
	for _, r := range namedRequests(n) {
		if got := gate.count(r.Model); got != 1 {
			t.Errorf("item %s ran %d times, want once", r.Model, got)
		}
	}
}

// The store goes away and comes back. The batch keeps its room while nobody runs it, so
// that it goes on here also when others hold all the rest.
func TestABatchThatGoesOnKeepsItsRoom(t *testing.T) {
	ctx := context.Background()
	for name, away := range map[string]func(s *roomStore) *atomic.Bool{
		"the store of the items": func(s *roomStore) *atomic.Bool { return &s.noItems },
		"the first claim":        func(s *roomStore) *atomic.Bool { return &s.noClaims },
		"the first read":         func(s *roomStore) *atomic.Bool { return &s.noReads },
	} {
		t.Run(name, func(t *testing.T) {
			forEachStore(t, func(t *testing.T, inner ReplicatedStore) {
				store := &roomStore{ReplicatedStore: inner}
				gate, room := newRoomGate(), newTestRoom(t)
				p, caller := roomReplica(t, gate.handle, store)
				away(store).Store(true)
				b, err := submitIn(p, caller.WithRoom(room), "key-1", namedRequests(3))
				if err != nil {
					t.Fatal(err)
				}
				handedBack := func() bool { return isUnleased(store, b.ID)() && hasEnded(p, b.ID) }
				waitFor(t, "the batch to be handed back", handedBack)
				room.isHeld(t, "when nobody runs the batch")
				p.reapOnce(ctx)
				waitFor(t, "the batch to be handed back once more", handedBack)
				room.isHeld(t, "after a pass that could not run it")

				away(store).Store(false)
				p.reapOnce(ctx)
				gate.started(t)
				room.isHeld(t, "while the batch goes on")
				close(gate.end)
				waitDoneFor(t, p, callerTestKeyOrg, b.ID)
				room.isBack(t, "at the end")
				ranOnce(t, gate, 3)
			})
		})
	}
}

// The whole store is away for longer than another replica leaves the batch to this one.
// Nobody else can have the room meanwhile, and all items run here when the store is back.
func TestABatchKeepsItsRoomWhileTheStoreIsAway(t *testing.T) {
	forEachStore(t, func(t *testing.T, inner ReplicatedStore) {
		ctx := context.Background()
		store := &roomStore{ReplicatedStore: inner}
		away := func(is bool) {
			for _, part := range []*atomic.Bool{&store.noItems, &store.noRelease, &store.noList, &store.noMeta, &store.noClaims} {
				part.Store(is)
			}
		}
		store.noItems.Store(true)
		store.noRelease.Store(true)
		gate, room := newRoomGate(), newTestRoom(t)
		close(gate.end)
		p, caller := roomReplica(t, gate.handle, store)
		p.unheldGrace = 50 * time.Millisecond
		other, _ := roomReplica(t, successHandler, inner)
		b, err := submitIn(p, caller.WithRoom(room), "key-1", namedRequests(3))
		if err != nil {
			t.Fatal(err)
		}
		waitFor(t, "the run to stop", func() bool { return store.refusedItems.Load() > 0 && hasEnded(p, b.ID) })
		away(true)
		since := time.Now()
		waitFor(t, "the time of the others to pass", func() bool {
			p.reapOnce(ctx)
			return time.Since(since) > 2*p.unheldGrace
		})
		room.isHeld(t, "while the store is away")

		away(false)
		p.reapOnce(ctx)
		room.isHeld(t, "while the lease from before is left")
		expireLease(t, inner, b.ID)
		other.reapOnce(ctx)
		p.reapOnce(ctx)
		done := waitDoneFor(t, p, callerTestKeyOrg, b.ID)
		if n := countStatus(done)["success"]; n != 3 {
			t.Errorf("%d items have an answer, want 3", n)
		}
		ranOnce(t, gate, 3)
		room.isBack(t, "at the end")
	})
}

// The items have ended and the end could not be stored: the batch is still open.
func TestABatchWhoseEndIsNotStoredKeepsItsRoom(t *testing.T) {
	forEachStore(t, func(t *testing.T, inner ReplicatedStore) {
		store := &roomStore{ReplicatedStore: inner}
		store.noEnd.Store(true)
		gate, room := newRoomGate(), newTestRoom(t)
		close(gate.end)
		p, caller := roomReplica(t, gate.handle, store)
		b, err := submitIn(p, caller.WithRoom(room), "key-1", namedRequests(3))
		if err != nil {
			t.Fatal(err)
		}
		waitFor(t, "the run to end", func() bool { return gate.total() == 3 && hasEnded(p, b.ID) })
		room.isHeld(t, "before the end is stored")
		store.noEnd.Store(false)
		expireLease(t, inner, b.ID)
		p.reapOnce(context.Background())
		room.isBack(t, "at the end")
		ranOnce(t, gate, 3)
	})
}

// A batch that has ended without its requests holds no room.
func TestABatchWithoutItsRequestsGivesItsRoomBack(t *testing.T) {
	forEachStore(t, func(t *testing.T, inner ReplicatedStore) {
		store := &roomStore{ReplicatedStore: inner}
		store.noRequests.Store(true)
		p, caller := roomReplica(t, successHandler, store)
		room := newTestRoom(t)
		b, err := submitIn(p, caller.WithRoom(room), "key-1", namedRequests(2))
		if err != nil {
			t.Fatal(err)
		}
		waitDoneFor(t, p, callerTestKeyOrg, b.ID)
		room.isBack(t, "at the end")
	})
}

// A batch that this replica does not run keeps its room until it has ended.
func TestABatchThatEndsElsewhereGivesItsRoomBack(t *testing.T) {
	ctx := context.Background()
	start := func(t *testing.T, inner ReplicatedStore) (*Processor, *roomStore, *roomGate, *testRoom, *Batch) {
		store := &roomStore{ReplicatedStore: inner}
		store.noClaims.Store(true)
		gate, room := newRoomGate(), newTestRoom(t)
		close(gate.end)
		p, caller := roomReplica(t, gate.handle, store)
		b, err := submitIn(p, caller.WithRoom(room), "key-1", namedRequests(2))
		if err != nil {
			t.Fatal(err)
		}
		store.noClaims.Store(false)
		return p, store, gate, room, b
	}
	forEachStore(t, func(t *testing.T, inner ReplicatedStore) {
		t.Run("finished", func(t *testing.T) {
			p, _, gate, room, b := start(t, inner)
			other, _ := roomReplica(t, successHandler, inner)
			other.unheldGrace = 0
			other.reapOnce(ctx)
			waitDoneFor(t, other, callerTestKeyOrg, b.ID)
			room.isHeld(t, "before this replica knows")
			p.reapOnce(ctx)
			if !room.isGiven() || gate.total() != 0 {
				t.Errorf("back %v after %d items here; want it back after none", room.isGiven(), gate.total())
			}
		})
	})
	forEachStore(t, func(t *testing.T, inner ReplicatedStore) {
		p, store, gate, room, b := start(t, inner)
		lease, err := inner.Claim(ctx, b.ID, "another replica", time.Hour)
		if err != nil {
			t.Fatal(err)
		}
		p.reapOnce(ctx)
		room.isHeld(t, "while another replica has the lease")
		store.noMeta.Store(true)
		p.reapOnce(ctx)
		room.isHeld(t, "when its state cannot be read")
		store.noMeta.Store(false)
		if err := inner.Release(ctx, lease); err != nil {
			t.Fatal(err)
		}
		p.reapOnce(ctx)
		waitDoneFor(t, p, callerTestKeyOrg, b.ID)
		room.isBack(t, "at the end")
		ranOnce(t, gate, 2)
	})
	forEachStore(t, func(t *testing.T, inner ReplicatedStore) {
		p, store, _, room, b := start(t, inner)
		if _, err := inner.Claim(ctx, b.ID, "another replica", time.Hour); err != nil {
			t.Fatal(err)
		}
		store.gone.Store(true)
		p.reapOnce(ctx)
		if !room.isGiven() {
			t.Error("the room of a batch that is no longer stored is still held")
		}
	})
	t.Run("too old", func(t *testing.T) {
		p, _, _, room, b := start(t, newRepMemStore())
		v, _ := p.callers.Load(b.ID)
		as := v.(runAs)
		as.accepted = as.accepted.Add(-2 * p.maxAge)
		p.callers.Store(b.ID, as)
		p.forgetStaleCallers()
		if !room.isGiven() {
			t.Error("the room of a batch past its age is still held")
		}
	})
}

// A submit that cannot tell whether its batch was accepted leaves the room to the batch.
func TestABatchOfUnknownOutcomeKeepsItsRoom(t *testing.T) {
	ctx := context.Background()
	submit := func(t *testing.T, store *confirmStore, gate *roomGate, key string) (*Processor, Caller, *testRoom, string) {
		p, caller := roomReplica(t, gate.handle, store)
		room := newTestRoom(t)
		_, err := submitIn(p, caller.WithRoom(room), key, namedRequests(2))
		var unknown *UnknownOutcomeError
		if !errors.As(err, &unknown) {
			t.Fatalf("the submit answered %v, want an unknown outcome", err)
		}
		room.isHeld(t, "after the submit")
		return p, caller, room, unknown.ID
	}
	newGate := func() *roomGate {
		gate := newRoomGate()
		close(gate.end)
		return gate
	}
	t.Run("accepted", func(t *testing.T) {
		forEachStore(t, func(t *testing.T, inner ReplicatedStore) {
			for _, key := range []string{"", "key-1"} {
				gate := newGate()
				p, _, room, id := submit(t, &confirmStore{ReplicatedStore: inner, failCount: 3, applied: true, failDiscard: true}, gate, key)
				p.reapOnce(ctx)
				waitDoneFor(t, p, callerTestKeyOrg, id)
				room.isBack(t, "at the end")
				ranOnce(t, gate, 2)
			}
		})
	})
	t.Run("not accepted", func(t *testing.T) {
		inner, gate := newRepMemStore(), newGate()
		store := &confirmStore{ReplicatedStore: inner, failCount: 3, failDiscard: true}
		p, _, room, id := submit(t, store, gate, "key-1")
		store.failDiscard = false
		p.reapOnce(ctx)
		room.isHeld(t, "while it may still be accepted")
		inner.mu.Lock()
		inner.batches[id].meta.CreatedAt = time.Now().Add(-2 * acceptWindow)
		inner.mu.Unlock()
		p.reapOnce(ctx) // ends the batch
		p.reapOnce(ctx)
		if !room.isGiven() || gate.total() != 0 {
			t.Errorf("back %v after %d items; want it back after none", room.isGiven(), gate.total())
		}
	})
	t.Run("submitted again", func(t *testing.T) {
		forEachStore(t, func(t *testing.T, inner ReplicatedStore) {
			gate := newRoomGate()
			p, caller, room, id := submit(t, &confirmStore{ReplicatedStore: inner, failCount: 3, failDiscard: true}, gate, "key-1")
			if err := inner.Discard(ctx, id, time.Now(), time.Hour); err != nil {
				t.Fatal(err)
			}
			second := newTestRoom(t)
			if b, err := submitIn(p, caller.WithRoom(second), "key-1", namedRequests(2)); err != nil || b.ID != id {
				t.Fatalf("submitted again: %+v, %v; want batch %s", b, err, id)
			}
			gate.started(t)
			if !room.isGiven() {
				t.Error("the first submit still holds room")
			}
			second.isHeld(t, "while its batch runs")
			close(gate.end)
			second.isBack(t, "at the end")
		})
	})
}

// A pass reads that a batch has ended while a new submit under its key replaces it.
func TestAPassLeavesTheRoomOfANewerBatch(t *testing.T) {
	inner := newRepMemStore()
	store := &roomStore{ReplicatedStore: inner}
	store.noClaims.Store(true)
	p, caller := roomReplica(t, successHandler, store)
	b, err := submitIn(p, caller.WithRoom(newTestRoom(t)), "key-1", namedRequests(1))
	if err != nil {
		t.Fatal(err)
	}
	inner.mu.Lock()
	at := time.Now()
	inner.batches[b.ID].meta.CompletedAt = &at
	inner.mu.Unlock()
	newer := newTestRoom(t)
	store.metaRead = func() {
		p.callers.Store(b.ID, runAs{caller: caller.WithRoom(newer), accepted: at, createdNs: at.UnixNano()})
	}
	p.reapOnce(context.Background())
	newer.isHeld(t, "after the pass")
	if _, held := p.callers.Load(b.ID); !held {
		t.Error("the newer batch has no caller any more")
	}
}

// The store lost a batch, and has a later one under its id: the room of the first is back.
func TestALaterBatchUnderTheSameIDFreesTheRoom(t *testing.T) {
	ctx := context.Background()
	for name, then := range map[string]func(t *testing.T, p *Processor, inner ReplicatedStore, caller Caller, id string){
		"a resume here": func(t *testing.T, p *Processor, _ ReplicatedStore, caller Caller, id string) {
			if _, err := p.ResumeAs(ctx, caller, id, ""); err != nil {
				t.Fatal(err)
			}
		},
		"it runs elsewhere": func(t *testing.T, p *Processor, inner ReplicatedStore, _ Caller, id string) {
			if _, err := inner.Claim(ctx, id, "another replica", time.Hour); err != nil {
				t.Fatal(err)
			}
			p.reapOnce(ctx)
		},
	} {
		t.Run(name, func(t *testing.T) {
			forEachStore(t, func(t *testing.T, inner ReplicatedStore) {
				store := &roomStore{ReplicatedStore: inner}
				store.noClaims.Store(true)
				p, caller := roomReplica(t, successHandler, store)
				room := newTestRoom(t)
				b, err := submitIn(p, caller.WithRoom(room), "key-1", namedRequests(1))
				if err != nil {
					t.Fatal(err)
				}
				v, _ := p.callers.Load(b.ID)
				first := v.(runAs)
				first.createdNs--
				p.callers.Store(b.ID, first)
				room.isHeld(t, "before this replica knows")
				then(t, p, inner, caller, b.ID)
				if !room.isGiven() {
					t.Error("the room of the first batch is still held")
				}
			})
		})
	}
}

// A resume on the replica that took the batch uses the room that the batch has there.
func TestAResumedBatchKeepsItsRoom(t *testing.T) {
	forEachStore(t, func(t *testing.T, inner ReplicatedStore) {
		ctx := context.Background()
		store := &roomStore{ReplicatedStore: inner}
		store.noClaims.Store(true)
		gate, room := newRoomGate(), newTestRoom(t)
		p, caller := roomReplica(t, gate.handle, store)
		b, err := submitIn(p, caller.WithRoom(room), "key-1", namedRequests(2))
		if err != nil {
			t.Fatal(err)
		}
		if _, err := p.ResumeAs(ctx, caller, b.ID, ""); err != nil {
			t.Fatal(err)
		}
		room.isHeld(t, "after a resume whose claim fails")
		store.noClaims.Store(false)
		if _, err := p.ResumeAs(ctx, caller, b.ID, ""); err != nil {
			t.Fatal(err)
		}
		gate.started(t)
		room.isHeld(t, "while the batch goes on")
		close(gate.end)
		waitDoneFor(t, p, callerTestKeyOrg, b.ID)
		room.isBack(t, "at the end")
		ranOnce(t, gate, 2)
	})
}

// inMemory is what the results take that p holds of b.
func inMemory(p *Processor, id string) (bytes int64) {
	b, ok := p.Get(id)
	if !ok {
		return 0
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	for _, r := range b.Results {
		bytes += int64(len(r.text)+len(r.text)/10) + 512
	}
	return bytes
}

// The room counts the results that are in memory: until the folder has the end, or until
// the batch expires when memory is the only place that has it. Redis has them at once.
func TestTheRoomCountsTheResultsInMemory(t *testing.T) {
	for name, tc := range map[string]struct {
		start             func(t *testing.T, h BatchHandler) *Processor
		open, end, remove bool // counted while the batch is open, once it has ended; can go after a read
	}{
		"memory": {func(t *testing.T, h BatchHandler) *Processor {
			p := NewProcessor(h)
			t.Cleanup(p.Stop)
			return p
		}, true, true, true},
		"folder":        {func(t *testing.T, h BatchHandler) *Processor { return startOnDisk(t, t.TempDir(), 1<<20, h) }, true, false, false},
		"a full folder": {func(t *testing.T, h BatchHandler) *Processor { return startOnDisk(t, t.TempDir(), 0, h) }, true, true, false},
		"redis": {func(t *testing.T, h BatchHandler) *Processor {
			return newSharedReplica(t, newMemStore(), "a", h, nil)
		}, false, false, false},
	} {
		t.Run(name, func(t *testing.T) {
			last := make(chan struct{})
			quick := answers(1000, 2000, 10)
			p := tc.start(t, func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
				if req.Model == "m2" {
					<-last
				}
				return quick(ctx, req)
			})
			room := newTestRoom(t)
			b, err := p.SubmitFor(numbered(3), 3, "", sharedCaller.WithRoom(room))
			if err != nil {
				t.Fatal(err)
			}
			counted := func(when string, want bool) {
				t.Helper()
				waitFor(t, when, func() bool {
					held := int64(0)
					if want {
						held = inMemory(p, b.ID)
					}
					kept := room.kept.Load()
					return kept == held && (kept > 3000) == want
				})
			}
			waitFor(t, "two results", func() bool { return b.CompletedCount() == 2 })
			counted("the count of an open batch", tc.open)
			close(last)
			room.isBack(t, "at the end")
			counted("the count of a batch that has ended", tc.end)
			if p.WasRead(b, true); room.read.Load() != tc.remove {
				t.Errorf("the batch can go after a read: %v, want %v", !tc.remove, tc.remove)
			}
			p.evictExpiredLocal(time.Now().Add(365 * 24 * time.Hour))
			if kept := room.kept.Load(); kept != 0 {
				t.Errorf("expired: %d counted", kept)
			}
		})
	}
}

func TestItemsWaitForRoomForTheirResults(t *testing.T) {
	h := newCountingHandler()
	p := NewProcessor(h.handle)
	t.Cleanup(p.Stop)
	for _, cancelled := range []bool{false, true} {
		room := newTestRoom(t)
		room.full.Store(true)
		b, err := p.SubmitFor(namedRequests(3), 2, "", sharedCaller.WithRoom(room))
		if err != nil {
			t.Fatal(err)
		}
		time.Sleep(50 * time.Millisecond)
		if n := b.CompletedCount(); n != 0 {
			t.Errorf("%d items ran without room", n)
		}
		want := "completed"
		if cancelled {
			want = "cancelled"
			p.CancelForOrg(b.ID, sharedOrg)
		} else {
			room.full.Store(false)
		}
		room.isBack(t, "at the end")
		if status := b.GetStatus(); status != want || (b.CompletedCount() == 3) == cancelled {
			t.Errorf("the batch ended %s with %d results, want %s", status, b.CompletedCount(), want)
		}
	}
}

func TestTheWaitForRoomEndsWithStop(t *testing.T) {
	room, stop := newTestRoom(t), make(chan struct{})
	room.full.Store(true)
	free := newPlaces(1, creditWait{})
	free.room = room
	placed := make(chan bool)
	go func() { placed <- free.take(context.Background(), stop) }()
	time.Sleep(20 * time.Millisecond)
	close(stop)
	select {
	case got := <-placed:
		if got {
			t.Error("the item started")
		}
	case <-time.After(5 * time.Second):
		t.Error("the item still waits")
	}
}

// The folder has a batch that has ended, and memory does not: a submit under its key still
// starts none.
func TestABatchInTheFolderIsARepeat(t *testing.T) {
	for name, start := range map[string]func(t *testing.T) *Processor{
		"memory": func(t *testing.T) *Processor {
			p := NewProcessor(successHandler)
			t.Cleanup(p.Stop)
			return p
		},
		"folder": func(t *testing.T) *Processor { return startOnDisk(t, t.TempDir(), 1<<20, successHandler) },
	} {
		t.Run(name, func(t *testing.T) {
			p, room := start(t), newTestRoom(t)
			b, err := p.SubmitWithKeyAs(context.Background(), sharedCaller.WithRoom(room), "key-1", "", namedRequests(2), 2)
			if err != nil {
				t.Fatal(err)
			}
			room.isBack(t, "at the end")
			if p.disk != nil {
				waitFor(t, "memory lets go of it", func() bool { _, ok := p.batches.Load(b.ID); return !ok })
			}
			for key, want := range map[string]bool{"key-1": true, "key-2": false, "": false} {
				if got := p.Repeats(sharedCaller, key); got != want {
					t.Errorf("key %q repeats a batch: %v, want %v", key, got, want)
				}
			}
		})
	}
}

// With one item at once, the next one starts only after the result of the one before counts.
func TestAPlaceComesWithTheCountOfTheResultBefore(t *testing.T) {
	var room *testRoom
	var counted []int64
	quick := answers(1000, 1000, 1000)
	p := NewProcessor(func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		counted = append(counted, room.kept.Load())
		return quick(ctx, req)
	})
	t.Cleanup(p.Stop)
	for range 20 {
		room, counted = newTestRoom(t), nil
		if _, err := p.SubmitFor(numbered(3), 1, "", sharedCaller.WithRoom(room)); err != nil {
			t.Fatal(err)
		}
		room.isBack(t, "at the end")
		if len(counted) != 3 || counted[1]-counted[0] < 1000 || counted[2]-counted[1] < 1000 {
			t.Fatalf("the items started with %d counted, want 1000 more for each result", counted)
		}
	}
}

// A batch that is removed before its retention ends gives back what its results count for.
func TestARemovedBatchCountsForNothing(t *testing.T) {
	for name, remove := range map[string]func(p *Processor){
		"its organization is removed": func(p *Processor) { _, _, _ = p.RemoveOrg(sharedCaller.OrgID) },
		"its key is sent again after its retention": func(p *Processor) {
			p.retention = time.Nanosecond
			_, _ = p.SubmitWithKeyAs(context.Background(), sharedCaller, "key-1", "", namedRequests(2), 2)
		},
	} {
		t.Run(name, func(t *testing.T) {
			p, room := NewProcessor(successHandler), newTestRoom(t)
			t.Cleanup(p.Stop)
			b, err := p.SubmitWithKeyAs(context.Background(), sharedCaller.WithRoom(room), "key-1", "", namedRequests(2), 2)
			if err != nil {
				t.Fatal(err)
			}
			room.isBack(t, "at the end")
			waitFor(t, "the end", func() bool { return b.GetCompletedAt() != nil })
			if kept := room.kept.Load(); kept < 1024 {
				t.Fatalf("%d counted for two results", kept)
			}
			remove(p)
			if kept := room.kept.Load(); kept != 0 || !room.gone.Load() {
				t.Errorf("%d still counted", kept)
			}
		})
	}
}

// Items in line for a place of all batches got room before that. When it is full by then,
// the place goes on at once, to the oldest batch at the end of the line.
func TestAnItemWithoutRoomPassesItsPlaceOn(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		gate := &sharedPlaces{most: 1, tenants: make(map[string]*tenantPlaces)}
		of := func(room *testRoom) *places {
			p := newPlaces(3, creditWait{})
			p.room, p.gate = room, gate
			return p
		}
		got := make(chan string, 4)
		start := func(name string, p *places) {
			go func() {
				if p.take(t.Context(), nil) {
					got <- name
				}
			}()
			synctest.Wait()
		}
		full, room := newTestRoom(t), newTestRoom(t)
		running, others, oldest := of(room), of(full), of(room)
		start("running", running)
		<-got
		for range 3 {
			start("other", others)
		}
		start("oldest", oldest)
		full.full.Store(true)
		at := time.Now()
		running.release(false)
		if name := <-got; name != "oldest" || time.Since(at) > 0 {
			t.Errorf("the place went to the batch %q after %s, want the oldest at once", name, time.Since(at))
		}
		oldest.release(false)
		time.Sleep(time.Minute)
		if asks := full.asks.Load(); asks != 3 {
			t.Errorf("3 items without room took the place %d times, want once each", asks)
		}
		full.full.Store(false)
		for range 3 {
			if name := <-got; name != "other" {
				t.Errorf("the place went to the batch %q", name)
			}
			others.release(false)
		}
	})
}

// The retry that claims a lease keeps its room until the resumed work ends.
// Retries while a replica holds the lease return their room immediately.
func TestADelegatedRetryKeepsRoomOnlyWhenItClaimsTheBatch(t *testing.T) {
	forEachStore(t, func(t *testing.T, store ReplicatedStore) {
		ctx := context.Background()
		gate := newRoomGate()
		release := sync.OnceFunc(func() { close(gate.end) })
		t.Cleanup(release)
		originalRoom, retryRoom := newTestRoom(t), newTestRoom(t)
		a := newSharedProcessor(gate.handle, store, time.Hour, time.Hour, time.Hour)
		b := newSharedProcessor(gate.handle, store, time.Hour, time.Hour, time.Hour)
		t.Cleanup(a.Stop)
		t.Cleanup(b.Stop)
		keys := batch733Keys()
		WithKeyStore(keys, true)(a)
		WithKeyStore(keys, true)(b)
		const key = "room-resume"
		requests := namedRequests(2)

		created, err := a.SubmitWithKeyAs(ctx, batch733Caller(t, a).WithRoom(originalRoom), key, "", requests, 1)
		if err != nil {
			t.Fatal(err)
		}
		gate.started(t)
		retry := func(room *testRoom) {
			t.Helper()
			got, err := b.SubmitWithKeyAs(ctx, batch733Caller(t, b).WithRoom(room), key, "", requests, 1)
			if err != nil || got.ID != created.ID {
				t.Fatalf("retry = %+v, %v; want %s", got, err, created.ID)
			}
		}
		busy := newTestRoom(t)
		retry(busy)
		busy.isBack(t, "while the original replica holds the lease")

		expireLease(t, store, created.ID)
		retry(retryRoom)
		gate.started(t)
		retryRoom.isHeld(t, "while the resumed batch runs")
		repeat := newTestRoom(t)
		retry(repeat)
		repeat.isBack(t, "while the retry replica holds the lease")
		retryRoom.isHeld(t, "after another matching retry")

		release()
		waitDoneFor(t, b, batch733Org, created.ID)
		drainAll(t, a, b)
		retryRoom.isBack(t, "after the resumed batch ends")
		originalRoom.isBack(t, "after the original run settles")
	})
}
