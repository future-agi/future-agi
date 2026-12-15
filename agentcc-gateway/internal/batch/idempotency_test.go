package batch

import (
	"context"
	"errors"
	"fmt"
	"os"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

// chargeLedger stands for the downstream usage ledger: it records, per upstream
// call, the item's request id (the request log's id) and the model sent.
type chargeLedger struct {
	mu      sync.Mutex
	charges map[string]int // request id -> usage records
	calls   map[string]int // model -> upstream calls
}

func newChargeLedger() *chargeLedger {
	return &chargeLedger{charges: map[string]int{}, calls: map[string]int{}}
}

func (l *chargeLedger) record(ctx context.Context, req *models.ChatCompletionRequest) {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.charges[ItemRequestID(ctx)]++
	l.calls[req.Model]++
}

func (l *chargeLedger) handle(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
	l.record(ctx, req)
	return successHandler(ctx, req)
}

// assertOneChargePerItem checks that every item of the batch was sent upstream
// once and has exactly one usage record, under its stable request id.
func (l *chargeLedger) assertOneChargePerItem(t *testing.T, batchID string, n int) {
	t.Helper()
	l.mu.Lock()
	defer l.mu.Unlock()
	if len(l.charges) != n {
		t.Fatalf("usage records under %d request ids, want %d: %v", len(l.charges), n, l.charges)
	}
	for i := 0; i < n; i++ {
		id := fmt.Sprintf("%s-item-%d", batchID, i)
		if l.charges[id] != 1 {
			t.Fatalf("usage records for %s = %d, want 1 (all: %v)", id, l.charges[id], l.charges)
		}
		if c := l.calls[fmt.Sprintf("m%d", i)]; c != 1 {
			t.Fatalf("m%d was sent upstream %d times, want 1", i, c)
		}
	}
}

// expireLease ends the batch's current lease at once, as when its replica stalls
// past the lease TTL, without waiting for the TTL.
func expireLease(t *testing.T, store ReplicatedStore, id string) {
	t.Helper()
	switch s := store.(type) {
	case *repMemStore:
		s.mu.Lock()
		defer s.mu.Unlock()
		s.batches[id].leaseExpiry = time.Now().Add(-time.Second)
	case *RedisStore:
		if err := s.client.Redis().Del(context.Background(), s.key(id, "lease")).Err(); err != nil {
			t.Fatal("could not expire the lease")
		}
	default:
		t.Fatalf("expireLease: unsupported store %T", store)
	}
}

func drainAll(t *testing.T, ps ...*Processor) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	for _, p := range ps {
		if err := p.Drain(ctx); err != nil {
			t.Fatal(err)
		}
	}
}

// ---------------------------------------------------------------------------
// One upstream call and one charge per item, whichever replicas run it
// ---------------------------------------------------------------------------

// Replica A sends an item and stalls with the call in flight; its lease is
// taken over by replica B, which runs the same batch. The item's atomic started
// claim keeps B from sending it again: across both replicas every item is sent
// upstream once and has one usage record, under the same request id. A's late
// result is fenced out. State-driven: the takeover happens while A's call is
// held, and no replica heartbeats or reaps on a timer.
func TestTwoReplicasRunningTheSameItemCallUpstreamOnceAndChargeOnce(t *testing.T) {
	forEachStore(t, func(t *testing.T, store ReplicatedStore) {
		ctx := context.Background()
		ledger := newChargeLedger()
		entered := make(chan string, 1)
		release := make(chan struct{})
		releaseOnce := sync.OnceFunc(func() { close(release) })
		t.Cleanup(releaseOnce)
		var first atomic.Bool
		stalling := func(c context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
			ledger.record(c, req)
			if first.CompareAndSwap(false, true) {
				entered <- req.Model
				<-release
			}
			return successHandler(c, req)
		}
		a := newSharedProcessor(stalling, store, time.Hour, time.Hour, time.Hour)
		t.Cleanup(a.Stop)
		b := newSharedProcessor(ledger.handle, store, time.Hour, time.Hour, time.Hour)
		t.Cleanup(b.Stop)

		// One item at a time: A holds the only slot with its stalled call.
		created, err := a.SubmitCtx(ctx, testOwner, namedRequests(2), 1)
		if err != nil {
			t.Fatal(err)
		}
		var stalled string
		select {
		case stalled = <-entered:
		case <-time.After(10 * time.Second):
			t.Fatal("replica A never sent an item")
		}

		expireLease(t, store, created.ID)
		b.reapOnce(ctx)
		done := waitDone(t, b, created.ID)
		releaseOnce()
		drainAll(t, a, b)

		ledger.assertOneChargePerItem(t, created.ID, 2)
		final, err := b.Lookup(ctx, testOwner, created.ID)
		if err != nil {
			t.Fatal(err)
		}
		for i, r := range final.GetResults() {
			if fmt.Sprintf("m%d", i) == stalled {
				if r.Status != "error" || r.Error != interruptedMessage {
					t.Fatalf("result[%d] = %+v; want the interrupted error, not A's late result", i, r)
				}
				continue
			}
			if r.Status != "success" {
				t.Fatalf("result[%d] = %+v, want success", i, r)
			}
		}
		if done.GetStatus() != "completed" {
			t.Fatalf("status = %q, want completed", done.GetStatus())
		}
	})
}

// The request id an item's usage record carries is "<batch id>-item-<index>", in
// memory mode and in shared mode, and nothing outside a batch item has one.
func TestChargeRecordIDsAreStablePerBatchItem(t *testing.T) {
	if id := ItemRequestID(context.Background()); id != "" {
		t.Fatalf("ItemRequestID outside a batch item = %q, want empty", id)
	}
	t.Run("local", func(t *testing.T) {
		ledger := newChargeLedger()
		p := NewProcessor(ledger.handle)
		t.Cleanup(p.Stop)
		b, err := p.SubmitCtx(context.Background(), testOwner, namedRequests(3), 2)
		if err != nil {
			t.Fatal(err)
		}
		waitDone(t, p, b.ID)
		ledger.assertOneChargePerItem(t, b.ID, 3)
	})
	forEachStore(t, func(t *testing.T, store ReplicatedStore) {
		ledger := newChargeLedger()
		p := fastReplica(t, ledger.handle, store)
		b, err := p.SubmitCtx(context.Background(), testOwner, namedRequests(3), 2)
		if err != nil {
			t.Fatal(err)
		}
		waitDone(t, p, b.ID)
		ledger.assertOneChargePerItem(t, b.ID, 3)
	})
}

// ---------------------------------------------------------------------------
// A resubmit with the same idempotency key never creates a second batch
// ---------------------------------------------------------------------------

// The confirm was applied and its reply lost, and the discard failed: the submit
// answered outcome_unknown. A resubmit with the same key, on another replica,
// before and after the batch ran, returns the same batch and creates, confirms
// and runs nothing new. The same key with other requests is refused.
func TestResubmitWithTheSameKeyAfterAnUnknownOutcomeReturnsTheBatchAndRunsNothingNew(t *testing.T) {
	forEachStore(t, func(t *testing.T, inner ReplicatedStore) {
		ctx := context.Background()
		store := &confirmStore{ReplicatedStore: inner, failCount: 3, applied: true, failDiscard: true}
		ledger := newChargeLedger()
		// Only the explicit reap pass below reaps.
		a := replicaReapingEvery(t, ledger.handle, store, time.Hour)
		b := replicaReapingEvery(t, ledger.handle, store, time.Hour)
		const key = "order-7"

		_, err := a.SubmitWithKey(ctx, testOwner, key, namedRequests(3), 2)
		var unknown *UnknownOutcomeError
		if !errors.As(err, &unknown) || unknown.ID == "" {
			t.Fatalf("SubmitWithKey = %v; want an unknown outcome carrying the id", err)
		}

		again, err := b.SubmitWithKey(ctx, testOwner, key, namedRequests(3), 2)
		if err != nil || again == nil || again.ID != unknown.ID {
			t.Fatalf("resubmit = %+v, %v; want the batch %s", again, err, unknown.ID)
		}
		if n := store.calls.Load(); n != 3 {
			t.Fatalf("confirm attempts = %d, want 3 (the resubmit must not confirm)", n)
		}

		b.reapOnce(ctx)
		waitDone(t, b, unknown.ID)

		after, err := a.SubmitWithKey(ctx, testOwner, key, namedRequests(3), 2)
		if err != nil || after == nil || after.ID != unknown.ID || after.GetStatus() != "completed" {
			t.Fatalf("resubmit after the run = %+v, %v; want the completed batch %s", after, err, unknown.ID)
		}
		if s := after.Summary(); s.Completed != 3 {
			t.Fatalf("the resubmit's summary = %+v, want the first run's 3 results", s)
		}
		if _, err := a.SubmitWithKey(ctx, testOwner, key, namedRequests(2), 2); !errors.Is(err, ErrIdempotencyKeyReused) {
			t.Fatalf("the same key with other requests = %v, want ErrIdempotencyKeyReused", err)
		}

		a.reapOnce(ctx)
		b.reapOnce(ctx)
		drainAll(t, a, b)
		ledger.assertOneChargePerItem(t, unknown.ID, 3)
		if keyedBatchID("org-other", key) == unknown.ID {
			t.Fatal("another owner's same key names the same batch")
		}
	})
}

// The first submit's confirm never reached the store and its discard was
// applied: 503, the batch never ran. A resubmit with the same key replaces that
// batch under the same id and runs it, once.
func TestResubmitWithTheSameKeyAfterADiscardedSubmitRunsTheBatchOnce(t *testing.T) {
	forEachStore(t, func(t *testing.T, inner ReplicatedStore) {
		ctx := context.Background()
		store := &confirmStore{ReplicatedStore: inner, failCount: 3}
		ledger := newChargeLedger()
		p := replicaReapingEvery(t, ledger.handle, store, time.Hour)
		const key = "order-8"

		_, err := p.SubmitWithKey(ctx, testOwner, key, namedRequests(2), 1)
		var storeErr *StoreError
		var unknown *UnknownOutcomeError
		if !errors.As(err, &storeErr) || errors.As(err, &unknown) {
			t.Fatalf("SubmitWithKey = %v; want the plain store error (503, resubmit)", err)
		}
		discarded := store.id

		b, err := p.SubmitWithKey(ctx, testOwner, key, namedRequests(2), 1)
		if err != nil || b == nil || b.ID != discarded {
			t.Fatalf("resubmit = %+v, %v; want the batch %s", b, err, discarded)
		}
		done := waitDone(t, p, b.ID)
		drainAll(t, p)
		if done.GetStatus() != "completed" {
			t.Fatalf("status = %q, want completed", done.GetStatus())
		}
		ledger.assertOneChargePerItem(t, b.ID, 2)
	})
}

// flakyKeyedStore fails Create while failCreate is set, without writing
// anything, as a Redis error does; while lostCreate is set it writes the batch
// and then reports failure, as a lost reply does. It fails Register while
// failRegister is set and Discard while failDiscard is set.
type flakyKeyedStore struct {
	ReplicatedStore
	failCreate   atomic.Bool
	lostCreate   atomic.Bool
	failRegister atomic.Bool
	failDiscard  atomic.Bool
	discards     atomic.Int32
}

func (s *flakyKeyedStore) Create(ctx context.Context, m Meta, requests []*models.ChatCompletionRequest, maxAge time.Duration) error {
	if s.failCreate.Load() {
		return &StoreError{Op: "create"}
	}
	if err := s.ReplicatedStore.Create(ctx, m, requests, maxAge); err != nil {
		return err
	}
	if s.lostCreate.Load() {
		return &StoreError{Op: "create"}
	}
	return nil
}

func (s *flakyKeyedStore) Register(ctx context.Context, id string, maxAge time.Duration) error {
	if s.failRegister.Load() {
		return &StoreError{Op: "register"}
	}
	return s.ReplicatedStore.Register(ctx, id, maxAge)
}

func (s *flakyKeyedStore) Discard(ctx context.Context, id string, at time.Time, retention time.Duration) error {
	s.discards.Add(1)
	if s.failDiscard.Load() {
		return &StoreError{Op: "discard", CircuitOpen: true}
	}
	return s.ReplicatedStore.Discard(ctx, id, at, retention)
}

// An earlier submit under the key was accepted, and is running or has run. A
// resubmit whose create hits a store error is not told to resubmit (the plain
// store error, a 503 "try again"): the discard is refused for the accepted
// batch, so the resubmit answers with that batch, and nothing runs again.
// Other requests under the key are still refused.
func TestKeyedResubmitWhoseCreateFailsAnswersWithTheAcceptedBatch(t *testing.T) {
	for _, finished := range []bool{false, true} {
		name := "while it runs"
		if finished {
			name = "after it ran"
		}
		t.Run(name, func(t *testing.T) {
			forEachStore(t, func(t *testing.T, inner ReplicatedStore) {
				ctx := context.Background()
				store := &flakyKeyedStore{ReplicatedStore: inner}
				ledger := newChargeLedger()
				entered := make(chan struct{}, 2)
				release := make(chan struct{})
				releaseOnce := sync.OnceFunc(func() { close(release) })
				if finished {
					releaseOnce()
				}
				gated := func(c context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
					entered <- struct{}{}
					<-release
					return ledger.handle(c, req)
				}
				// Only the explicit reap pass below reaps.
				p := replicaReapingEvery(t, gated, store, time.Hour)
				t.Cleanup(releaseOnce) // runs before the replica's cleanup
				const key = "order-11"

				first, err := p.SubmitWithKey(ctx, testOwner, key, namedRequests(2), 2)
				if err != nil {
					t.Fatal(err)
				}
				select {
				case <-entered:
				case <-time.After(10 * time.Second):
					t.Fatal("the first submit never sent an item")
				}
				wantStatus := "processing"
				if finished {
					waitDone(t, p, first.ID)
					wantStatus = "completed"
				}

				store.failCreate.Store(true)
				again, err := p.SubmitWithKey(ctx, testOwner, key, namedRequests(2), 2)
				if err != nil || again == nil || again.ID != first.ID || again.GetStatus() != wantStatus {
					t.Fatalf("resubmit whose create failed = %+v, %v; want the %s batch %s, not a store error", again, err, wantStatus, first.ID)
				}
				if _, err := p.SubmitWithKey(ctx, testOwner, key, namedRequests(1), 2); !errors.Is(err, ErrIdempotencyKeyReused) {
					t.Fatalf("other requests under the key, create failed = %v; want ErrIdempotencyKeyReused", err)
				}
				if n := store.discards.Load(); n != 2 {
					t.Fatalf("discards = %d, want 2 (one per failed create)", n)
				}
				if m, err := inner.Meta(ctx, first.ID); err != nil || !m.Accepted || m.CancelRequested {
					t.Fatalf("Meta = %+v, %v; the refused discard must leave the batch accepted, not cancelled", m, err)
				}

				releaseOnce()
				waitDone(t, p, first.ID)
				p.reapOnce(ctx)
				drainAll(t, p)
				ledger.assertOneChargePerItem(t, first.ID, 2)
			})
		})
	}
}

// A submit whose create or registration fails gets the plain store error (503,
// resubmit) without a key, or with a key only when the discard was applied: the
// batch under the key's id then ended without ever being accepted. Any other
// keyed outcome (nothing to discard, the discard failed) is an unknown outcome
// carrying the key's batch id, because the id may name a batch that runs. In
// every case nothing runs, and after an applied discard a resubmit with the
// key runs the batch once.
func TestKeyedSubmitWhoseCreateOrRegisterFailsIsPlainOnlyWhenTheDiscardWasApplied(t *testing.T) {
	for _, tc := range []struct {
		name         string
		key          string
		create       string // "fails": nothing written; "lost": written, reply lost
		failRegister bool
		failDiscard  bool
		wantPlain    bool
	}{
		{name: "no key, create fails, discard fails", create: "fails", failDiscard: true, wantPlain: true},
		{name: "create lost, discard applied", key: "order-12", create: "lost", wantPlain: true},
		{name: "create fails, nothing to discard", key: "order-13", create: "fails"},
		{name: "create fails, discard fails", key: "order-14", create: "fails", failDiscard: true},
		{name: "create lost, discard fails", key: "order-15", create: "lost", failDiscard: true},
		{name: "registration fails, discard applied", key: "order-16", failRegister: true, wantPlain: true},
		{name: "registration fails, discard fails", key: "order-17", failRegister: true, failDiscard: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			forEachStore(t, func(t *testing.T, inner ReplicatedStore) {
				ctx := context.Background()
				store := &flakyKeyedStore{ReplicatedStore: inner}
				store.failCreate.Store(tc.create == "fails")
				store.lostCreate.Store(tc.create == "lost")
				store.failRegister.Store(tc.failRegister)
				store.failDiscard.Store(tc.failDiscard)
				h := newCountingHandler()
				// Only the explicit reap pass below reaps.
				p := replicaReapingEvery(t, h.handle, store, time.Hour)

				b, err := p.SubmitWithKey(ctx, testOwner, tc.key, namedRequests(2), 2)
				var storeErr *StoreError
				var unknown *UnknownOutcomeError
				if tc.wantPlain {
					if b != nil || !errors.As(err, &storeErr) || errors.As(err, &unknown) {
						t.Fatalf("SubmitWithKey = %+v, %v; want the plain store error (503, resubmit)", b, err)
					}
				} else if b != nil || !errors.As(err, &unknown) || unknown.ID != keyedBatchID(testOwner, tc.key) || errors.As(err, &storeErr) {
					t.Fatalf("SubmitWithKey = %+v, %v; want an unknown outcome carrying the key's batch id", b, err)
				}
				if n := store.discards.Load(); n != 1 {
					t.Fatalf("discards = %d, want 1", n)
				}
				p.reapOnce(ctx)
				if n := h.total(); n != 0 {
					t.Fatalf("a submit that was not confirmed sent %d items upstream, want 0", n)
				}
				if !tc.wantPlain || tc.key == "" {
					drainAll(t, p)
					return
				}

				// The discard was applied: a resubmit with the key runs the batch once.
				store.failCreate.Store(false)
				store.lostCreate.Store(false)
				store.failRegister.Store(false)
				again, err := p.SubmitWithKey(ctx, testOwner, tc.key, namedRequests(2), 2)
				if err != nil || again == nil || again.ID != keyedBatchID(testOwner, tc.key) {
					t.Fatalf("resubmit = %+v, %v; want the key's batch", again, err)
				}
				waitDone(t, p, again.ID)
				drainAll(t, p)
				for i := 0; i < 2; i++ {
					if n := h.count(fmt.Sprintf("m%d", i)); n != 1 {
						t.Fatalf("m%d was sent upstream %d times, want 1", i, n)
					}
				}
			})
		})
	}
}

// A replica that is stopping writes nothing for a submit. Without a key that
// is a plain error (503, resubmit). With a key the id may name a batch an
// earlier submit under the key had accepted, running on another replica, so it
// is an unknown outcome carrying that id, never a "try again".
func TestKeyedSubmitToAStoppingReplicaIsAnUnknownOutcome(t *testing.T) {
	forEachStore(t, func(t *testing.T, store ReplicatedStore) {
		ctx := context.Background()
		h := newCountingHandler()
		running := replicaReapingEvery(t, h.handle, store, time.Hour)
		first, err := running.SubmitWithKey(ctx, testOwner, "order-18", namedRequests(2), 2)
		if err != nil {
			t.Fatal(err)
		}
		stopping := replicaReapingEvery(t, h.handle, store, time.Hour)
		stopping.Stop()

		_, err = stopping.SubmitWithKey(ctx, testOwner, "order-18", namedRequests(2), 2)
		var unknown *UnknownOutcomeError
		if !errors.As(err, &unknown) || unknown.ID != first.ID {
			t.Fatalf("keyed submit to a stopping replica = %v; want an unknown outcome carrying %s", err, first.ID)
		}
		_, err = stopping.SubmitWithKey(ctx, testOwner, "", namedRequests(2), 2)
		if err == nil || errors.As(err, &unknown) {
			t.Fatalf("submit without a key to a stopping replica = %v; want the plain error", err)
		}
		waitDone(t, running, first.ID)
		drainAll(t, running)
		for i := 0; i < 2; i++ {
			if n := h.count(fmt.Sprintf("m%d", i)); n != 1 {
				t.Fatalf("m%d was sent upstream %d times, want 1", i, n)
			}
		}
	})
}

// In memory mode the key holds while the replica keeps the batch.
func TestLocalResubmitWithTheSameKeyReturnsTheBatch(t *testing.T) {
	ctx := context.Background()
	ledger := newChargeLedger()
	p := NewProcessor(ledger.handle)
	t.Cleanup(p.Stop)
	first, err := p.SubmitWithKey(ctx, testOwner, "order-9", namedRequests(2), 2)
	if err != nil {
		t.Fatal(err)
	}
	again, err := p.SubmitWithKey(ctx, testOwner, "order-9", namedRequests(2), 2)
	if err != nil || again != first {
		t.Fatalf("resubmit = %+v, %v; want the first batch", again, err)
	}
	waitDone(t, p, first.ID)
	if _, err := p.SubmitWithKey(ctx, testOwner, "order-9", namedRequests(1), 2); !errors.Is(err, ErrIdempotencyKeyReused) {
		t.Fatalf("the same key with other requests = %v, want ErrIdempotencyKeyReused", err)
	}
	other, err := p.SubmitWithKey(ctx, "org-other", "order-9", namedRequests(2), 2)
	if err != nil || other.ID == first.ID {
		t.Fatalf("another owner's submit = %+v, %v; want a batch of its own", other, err)
	}
	waitDoneFor(t, p, "org-other", other.ID)
	ledger.mu.Lock()
	defer ledger.mu.Unlock()
	if ledger.charges[first.ID+"-item-0"] != 1 || ledger.charges[first.ID+"-item-1"] != 1 {
		t.Fatalf("usage records = %v; want one per item of the first batch", ledger.charges)
	}
}

// Create refuses an existing id, in one step with the check, unless its batch
// ended without ever being accepted and carries the same request hash.
func TestCreateReplacesOnlyADiscardedNeverAcceptedBatch(t *testing.T) {
	forEachStore(t, func(t *testing.T, store ReplicatedStore) {
		ctx := context.Background()
		m := Meta{ID: "batch-keyed", Owner: testOwner, Status: "processing", Total: 1, MaxConc: 1, CreatedAt: time.Now(), RequestHash: "hash-a", CallerKind: callerKindInternal}
		if err := store.Create(ctx, m, namedRequests(1), time.Hour); err != nil {
			t.Fatal(err)
		}
		if err := store.Create(ctx, m, namedRequests(1), time.Hour); !errors.Is(err, ErrBatchExists) {
			t.Fatalf("Create of a live unaccepted id = %v, want ErrBatchExists", err)
		}
		if err := store.Discard(ctx, m.ID, time.Now(), time.Hour); err != nil {
			t.Fatal(err)
		}
		other := m
		other.RequestHash = "hash-b"
		if err := store.Create(ctx, other, namedRequests(1), time.Hour); !errors.Is(err, ErrBatchExists) {
			t.Fatalf("Create over a discarded batch with other requests = %v, want ErrBatchExists", err)
		}
		if err := store.Create(ctx, m, namedRequests(1), time.Hour); err != nil {
			t.Fatalf("Create over a discarded never-accepted batch = %v, want it replaced", err)
		}
		got, err := store.Meta(ctx, m.ID)
		if err != nil || got.CompletedAt != nil || got.Accepted || got.RequestHash != "hash-a" {
			t.Fatalf("Meta after the replacement = %+v, %v; want a fresh unaccepted batch", got, err)
		}
		if err := store.Confirm(ctx, m.ID); err != nil {
			t.Fatal(err)
		}
		if err := store.Create(ctx, m, namedRequests(1), time.Hour); !errors.Is(err, ErrBatchExists) {
			t.Fatalf("Create of an accepted id = %v, want ErrBatchExists", err)
		}
	})
}

// Redis only: once a keyed batch's keys are gone (its results expired), its id
// is still marked used until its maximum age, so the same key does not run the
// work a second time.
func TestRedisKeyedBatchIsNotRunAgainAfterItsResultsExpire(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR unset")
	}
	store, client := newRedisTestStore(t, addr)
	ctx := context.Background()
	ledger := newChargeLedger()
	p := replicaReapingEvery(t, ledger.handle, store, time.Hour)
	b, err := p.SubmitWithKey(ctx, testOwner, "order-10", namedRequests(1), 1)
	if err != nil {
		t.Fatal(err)
	}
	waitDone(t, p, b.ID)
	// The retention ends: the batch's keys expire, its 'used' mark does not.
	for _, name := range []string{"meta", "res", "started"} {
		if err := client.Redis().Del(ctx, store.key(b.ID, name)).Err(); err != nil {
			t.Fatal("could not expire the batch")
		}
	}
	if ttl := client.Redis().PTTL(ctx, store.key(b.ID, "used")).Val(); ttl <= 0 {
		t.Fatalf("the used mark's TTL = %v, want it to outlive the batch", ttl)
	}
	if _, err := p.SubmitWithKey(ctx, testOwner, "order-10", namedRequests(1), 1); !errors.Is(err, ErrIdempotencyKeyExpired) {
		t.Fatalf("resubmit after the batch expired = %v, want ErrIdempotencyKeyExpired", err)
	}
	drainAll(t, p)
	ledger.assertOneChargePerItem(t, b.ID, 1)
}
