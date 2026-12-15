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
// A submit that reports failure never leaves a batch that runs
// ---------------------------------------------------------------------------

// lossyCreateStore applies Create and then reports it failed, as a lost reply
// does: Redis wrote the batch, the caller was told it did not.
type lossyCreateStore struct {
	ReplicatedStore
	failDiscard bool
	discards    atomic.Int32
}

func (s *lossyCreateStore) Create(ctx context.Context, m Meta, requests []*models.ChatCompletionRequest, maxAge time.Duration) error {
	if err := s.ReplicatedStore.Create(ctx, m, requests, maxAge); err != nil {
		return err
	}
	return &StoreError{Op: "create"}
}

func (s *lossyCreateStore) Discard(ctx context.Context, id string, at time.Time, retention time.Duration) error {
	s.discards.Add(1)
	if s.failDiscard {
		return &StoreError{Op: "discard"}
	}
	return s.ReplicatedStore.Discard(ctx, id, at, retention)
}

// The batch the caller was told did not exist is never sent upstream, whether or
// not the cleanup works: it was never registered for the reaper, and it is
// finished when the cleanup does work.
func TestSubmitThatReportsFailureAfterTheWriteNeverRuns(t *testing.T) {
	for _, failDiscard := range []bool{false, true} {
		name := "cleanup works"
		if failDiscard {
			name = "cleanup also fails"
		}
		t.Run(name, func(t *testing.T) {
			forEachStore(t, func(t *testing.T, inner ReplicatedStore) {
				store := &lossyCreateStore{ReplicatedStore: inner, failDiscard: failDiscard}
				h := newCountingHandler()
				// Two replicas, both reaping fast: either could pick the batch up.
				a, b := fastReplica(t, h.handle, store), fastReplica(t, h.handle, store)

				created, err := a.SubmitCtx(context.Background(), testOwner, namedRequests(3), 2)
				var storeErr *StoreError
				if !errors.As(err, &storeErr) || created != nil {
					t.Fatalf("SubmitCtx = %+v, %v; want the store error and no batch", created, err)
				}
				if store.discards.Load() != 1 {
					t.Fatalf("the failed submit tried the cleanup %d times, want 1", store.discards.Load())
				}
				// Give both reapers many passes.
				time.Sleep(1200 * time.Millisecond)
				if n := h.total(); n != 0 {
					t.Fatalf("a batch whose creation was reported failed sent %d items upstream, want 0", n)
				}
				if ids, _ := inner.Unleased(context.Background()); len(ids) != 0 {
					t.Fatalf("the reaper's list holds %v after a failed submit", ids)
				}
				_ = b
			})
		})
	}
}

type registerFailureStore struct {
	ReplicatedStore
	id       string
	attempts int
	claims   atomic.Int32
}

func (s *registerFailureStore) Register(_ context.Context, id string, _ time.Duration) error {
	s.id = id
	s.attempts++
	return &StoreError{Op: "register"}
}

func (s *registerFailureStore) Claim(context.Context, string, string, time.Duration) (Lease, error) {
	s.claims.Add(1)
	return Lease{}, &StoreError{Op: "claim"}
}

func TestFailedRegistrationDiscardsBatchWithoutSending(t *testing.T) {
	forEachStore(t, func(t *testing.T, inner ReplicatedStore) {
		ctx := context.Background()
		store := &registerFailureStore{ReplicatedStore: inner}
		h := newCountingHandler()
		p := replicaReapingEvery(t, h.handle, store, time.Hour)
		b, err := p.SubmitCtx(ctx, testOwner, namedRequests(2), 1)
		var storeErr *StoreError
		if b != nil || !errors.As(err, &storeErr) || storeErr.Op != "register" {
			t.Fatalf("want a registration error and no batch; got batch=%t, err=%v", b != nil, err)
		}
		if store.attempts != 3 || store.claims.Load() != 0 {
			t.Fatalf("registration attempts = %d, claims = %d; want 3 and 0", store.attempts, store.claims.Load())
		}
		m, err := inner.Meta(ctx, store.id)
		if err != nil || m.CompletedAt == nil || m.Status != "cancelled" {
			t.Fatal("the unregistered batch was not discarded")
		}
		if _, err := inner.Requests(ctx, store.id); !errors.Is(err, ErrNotFound) {
			t.Fatal("the unregistered batch retained its requests")
		}
		// Even a healthy replica cannot pick it up once the store recovers.
		if _, err := inner.Claim(ctx, store.id, "survivor", time.Minute); !errors.Is(err, ErrNotFound) {
			t.Fatalf("claim after discard = %v, want ErrNotFound", err)
		}
		if ids, err := inner.Unleased(ctx); err != nil || len(ids) != 0 {
			t.Fatal("the discarded batch is still listed for takeover")
		}
		if n := h.total(); n != 0 {
			t.Fatalf("upstream calls = %d, want 0", n)
		}
	})
}

// ---------------------------------------------------------------------------
// A batch is unclaimable until its acceptance is confirmed
// ---------------------------------------------------------------------------

// lostRegisterStore applies Register and reports it failed, as a lost reply
// does, and cannot reach the store to discard: the worst case for a submit.
type lostRegisterStore struct {
	ReplicatedStore
	id string
}

func (s *lostRegisterStore) Register(ctx context.Context, id string, maxAge time.Duration) error {
	s.id = id
	if err := s.ReplicatedStore.Register(ctx, id, maxAge); err != nil {
		return err
	}
	return &StoreError{Op: "register"}
}

func (s *lostRegisterStore) Discard(context.Context, string, time.Time, time.Duration) error {
	return &StoreError{Op: "discard", CircuitOpen: true}
}

// Registration applied with its reply lost, and the discard cannot reach the
// store: the client is told the submit failed, so no replica may run the batch.
func TestUnconfirmedBatchIsNeverClaimedEvenWhenDiscardFails(t *testing.T) {
	forEachStore(t, func(t *testing.T, inner ReplicatedStore) {
		ctx := context.Background()
		store := &lostRegisterStore{ReplicatedStore: inner}
		h := newCountingHandler()
		a, b := fastReplica(t, h.handle, store), fastReplica(t, h.handle, store)

		created, err := a.SubmitCtx(ctx, testOwner, namedRequests(3), 2)
		var storeErr *StoreError
		if !errors.As(err, &storeErr) || created != nil {
			t.Fatalf("SubmitCtx = %+v, %v; want the store error and no batch", created, err)
		}
		time.Sleep(1200 * time.Millisecond) // many reap passes on both replicas
		if n := h.total(); n != 0 {
			t.Fatalf("an unconfirmed batch sent %d items upstream, want 0", n)
		}
		if ids, _ := inner.Unleased(ctx); len(ids) != 0 {
			t.Fatalf("the reaper's list holds the unconfirmed batch %v", ids)
		}
		if _, err := inner.Claim(ctx, store.id, "survivor", time.Minute); !errors.Is(err, ErrNotFound) {
			t.Fatalf("Claim of an unconfirmed batch = %v, want ErrNotFound", err)
		}
		// Stop the reapers so only this test claims from here on.
		a.Stop()
		b.Stop()

		// Once acceptance is confirmed the same batch can be listed and claimed.
		if err := inner.Confirm(ctx, store.id); err != nil {
			t.Fatal(err)
		}
		if ids, _ := inner.Unleased(ctx); len(ids) != 1 || ids[0] != store.id {
			t.Fatalf("Unleased after Confirm = %v, want the batch", ids)
		}
		if _, err := inner.Claim(ctx, store.id, "survivor", time.Minute); err != nil {
			t.Fatalf("Claim after Confirm = %v", err)
		}
	})
}

// confirmStore fails Confirm: with applied it is applied and the reply is lost
// (for the first failCount calls), otherwise nothing is written.
type confirmStore struct {
	ReplicatedStore
	failCount   int
	applied     bool
	failDiscard bool
	calls       atomic.Int32
	id          string // the batch confirmed last (Confirm runs on the submitting goroutine)
}

func (s *confirmStore) Confirm(ctx context.Context, id string) error {
	s.id = id
	if int(s.calls.Add(1)) > s.failCount {
		return s.ReplicatedStore.Confirm(ctx, id)
	}
	if s.applied {
		if err := s.ReplicatedStore.Confirm(ctx, id); err != nil {
			return err
		}
	}
	return &StoreError{Op: "confirm"}
}

func (s *confirmStore) Discard(ctx context.Context, id string, at time.Time, retention time.Duration) error {
	if s.failDiscard {
		return &StoreError{Op: "discard"}
	}
	return s.ReplicatedStore.Discard(ctx, id, at, retention)
}

// A lost confirm reply is retried (the confirm is idempotent): the batch is
// accepted, runs once, and the caller gets it.
func TestLostConfirmReplyIsRetriedAndTheBatchRunsOnce(t *testing.T) {
	forEachStore(t, func(t *testing.T, inner ReplicatedStore) {
		store := &confirmStore{ReplicatedStore: inner, failCount: 1, applied: true}
		h := newCountingHandler()
		p := fastReplica(t, h.handle, store)
		b, err := p.SubmitCtx(context.Background(), testOwner, namedRequests(3), 2)
		if err != nil || b == nil {
			t.Fatalf("SubmitCtx = %+v, %v; want the batch", b, err)
		}
		waitDone(t, p, b.ID)
		for i := 0; i < 3; i++ {
			if n := h.count(fmt.Sprintf("m%d", i)); n != 1 {
				t.Fatalf("m%d was sent upstream %d times, want 1", i, n)
			}
		}
	})
}

// confirmAfterEndStore accepts the batch on the first Confirm but answers it
// with an error only once the batch has run to completion, so every retry of
// the confirm comes after the batch ended.
type confirmAfterEndStore struct {
	ReplicatedStore
	calls atomic.Int32
	// endedBeforeReply is set when the first Confirm saw the batch end before
	// it answered.
	endedBeforeReply atomic.Bool
}

func (s *confirmAfterEndStore) Confirm(ctx context.Context, id string) error {
	if s.calls.Add(1) > 1 {
		return s.ReplicatedStore.Confirm(ctx, id)
	}
	if err := s.ReplicatedStore.Confirm(ctx, id); err != nil {
		return err
	}
	for deadline := time.Now().Add(2 * time.Second); time.Now().Before(deadline); time.Sleep(5 * time.Millisecond) {
		if m, err := s.ReplicatedStore.Meta(context.Background(), id); err == nil && m.CompletedAt != nil {
			s.endedBeforeReply.Store(true)
			break
		}
	}
	return &StoreError{Op: "confirm"}
}

// A confirm whose reply was lost is retried after the batch it accepted has
// already run to completion: the retry still confirms it, the caller gets the
// batch, and each item ran once.
func TestLostConfirmReplyRetriedAfterTheBatchEndedReturnsTheBatch(t *testing.T) {
	forEachStore(t, func(t *testing.T, inner ReplicatedStore) {
		store := &confirmAfterEndStore{ReplicatedStore: inner}
		h := newCountingHandler()
		p := fastReplica(t, h.handle, store)
		b, err := p.SubmitCtx(context.Background(), testOwner, namedRequests(3), 2)
		if err != nil || b == nil {
			t.Fatalf("SubmitCtx = %+v, %v; want the batch", b, err)
		}
		if got := store.calls.Load(); got < 2 {
			t.Fatalf("Confirm was called %d times, want the lost reply retried", got)
		}
		if !store.endedBeforeReply.Load() {
			t.Fatal("the batch did not end before the first confirm answered; want every retry after the end")
		}
		waitDone(t, p, b.ID)
		for i := 0; i < 3; i++ {
			if n := h.count(fmt.Sprintf("m%d", i)); n != 1 {
				t.Fatalf("m%d was sent upstream %d times, want 1", i, n)
			}
		}
	})
}

// When the confirm never succeeds the caller gets the error, and the batch is
// never run, whether or not the cleanup works.
func TestSubmitWhoseConfirmFailsNeverRuns(t *testing.T) {
	for _, failDiscard := range []bool{false, true} {
		t.Run(fmt.Sprintf("discard fails=%t", failDiscard), func(t *testing.T) {
			forEachStore(t, func(t *testing.T, inner ReplicatedStore) {
				store := &confirmStore{ReplicatedStore: inner, failCount: 100, failDiscard: failDiscard}
				h := newCountingHandler()
				a, b := fastReplica(t, h.handle, store), fastReplica(t, h.handle, store)
				created, err := a.SubmitCtx(context.Background(), testOwner, namedRequests(3), 2)
				var storeErr *StoreError
				var unknown *UnknownOutcomeError
				if failDiscard {
					// The discard is not confirmed, so the caller is not told to resubmit.
					if !errors.As(err, &unknown) || unknown.ID == "" || created != nil {
						t.Fatalf("SubmitCtx = %+v, %v; want an unknown outcome carrying the id", created, err)
					}
				} else if !errors.As(err, &storeErr) || storeErr.Op != "confirm" || created != nil {
					t.Fatalf("SubmitCtx = %+v, %v; want the confirm error and no batch", created, err)
				}
				if store.calls.Load() != 3 {
					t.Fatalf("confirm attempts = %d, want 3", store.calls.Load())
				}
				time.Sleep(1200 * time.Millisecond)
				if n := h.total(); n != 0 {
					t.Fatalf("an unconfirmed batch sent %d items upstream, want 0", n)
				}
				a.Stop()
				b.Stop()
			})
		})
	}
}

// The confirm was applied and its reply lost, every retry failed, and the
// discard cannot reach the store. The batch is accepted and runs, once, on one
// of the two reapers; the caller is given its id and told the outcome is
// unknown, never to resubmit.
func TestAppliedConfirmWithLostReplyAndFailedDiscardRunsOnceAndIsReportedUnknown(t *testing.T) {
	forEachStore(t, func(t *testing.T, inner ReplicatedStore) {
		store := &confirmStore{ReplicatedStore: inner, failCount: 100, applied: true, failDiscard: true}
		h := newCountingHandler()
		a, b := fastReplica(t, h.handle, store), fastReplica(t, h.handle, store)
		created, err := a.SubmitCtx(context.Background(), testOwner, namedRequests(3), 2)
		var unknown *UnknownOutcomeError
		if !errors.As(err, &unknown) || unknown.ID == "" || created != nil {
			t.Fatalf("SubmitCtx = %+v, %v; want an unknown outcome carrying the id", created, err)
		}
		var storeErr *StoreError
		if errors.As(err, &storeErr) {
			t.Fatal("the outcome-unknown error also reads as a plain store failure the caller would retry")
		}
		done := waitDone(t, b, unknown.ID)
		time.Sleep(300 * time.Millisecond) // more reap passes on both replicas
		for i := 0; i < 3; i++ {
			if n := h.count(fmt.Sprintf("m%d", i)); n != 1 {
				t.Fatalf("m%d was sent upstream %d times, want 1", i, n)
			}
		}
		if h.total() != 3 || done.GetStatus() != "completed" {
			t.Fatalf("upstream calls = %d, status = %q; want 3 and completed", h.total(), done.GetStatus())
		}
		a.Stop()
		b.Stop()
	})
}

// reapDuringConfirmStore applies the first Confirm and then loses its reply. In
// between, reap stands for another replica's reaper: it claims the now accepted
// batch and sends items upstream (or runs it to the end). Every later Confirm
// reports failure without reaching the store.
type reapDuringConfirmStore struct {
	ReplicatedStore
	reap  func(id string)
	calls atomic.Int32
}

func (s *reapDuringConfirmStore) Confirm(ctx context.Context, id string) error {
	if s.calls.Add(1) == 1 {
		if err := s.ReplicatedStore.Confirm(ctx, id); err != nil {
			return err
		}
		s.reap(id)
	}
	return &StoreError{Op: "confirm"}
}

// The confirm was applied with its reply lost, and before the submit's discard
// another replica claimed the batch and sent items (or finished it). The
// discard is refused, so the caller gets the id and an unknown outcome, never
// the error it may resubmit on, and the batch runs exactly once. State-driven:
// the reap happens inside the lost confirm, before the discard; no replica
// reaps on a timer.
func TestAppliedConfirmThenARunBeforeTheDiscardIsReportedUnknownAndRunsOnce(t *testing.T) {
	for _, finished := range []bool{false, true} {
		name := "running when discarded"
		if finished {
			name = "finished when discarded"
		}
		t.Run(name, func(t *testing.T) {
			forEachStore(t, func(t *testing.T, inner ReplicatedStore) {
				ctx := context.Background()
				h := newCountingHandler()
				entered := make(chan struct{}, 8)
				release := make(chan struct{})
				releaseOnce := sync.OnceFunc(func() { close(release) })
				if finished {
					releaseOnce()
				}
				gated := func(c context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
					entered <- struct{}{}
					<-release
					return h.handle(c, req)
				}
				store := &reapDuringConfirmStore{ReplicatedStore: inner}
				// Only the explicit reap passes below reap.
				a := replicaReapingEvery(t, gated, store, time.Hour)
				b := replicaReapingEvery(t, gated, store, time.Hour)
				t.Cleanup(releaseOnce) // runs before the replicas' cleanups
				store.reap = func(id string) {
					b.reapOnce(ctx)
					select {
					case <-entered:
					case <-time.After(10 * time.Second):
						t.Fatal("the other replica never sent an item")
					}
					if finished {
						waitDone(t, b, id)
					}
				}

				created, err := a.SubmitCtx(ctx, testOwner, namedRequests(3), 2)
				var unknown *UnknownOutcomeError
				if !errors.As(err, &unknown) || unknown.ID == "" || created != nil {
					t.Fatalf("SubmitCtx = %+v, %v; want an unknown outcome carrying the id", created, err)
				}
				var storeErr *StoreError
				if errors.As(err, &storeErr) {
					t.Fatal("a batch that ran was reported with the error a caller may resubmit on")
				}
				if m, err := inner.Meta(ctx, unknown.ID); err != nil || !m.Accepted || m.CancelRequested {
					t.Fatalf("Meta = %+v, %v; the refused discard must leave the batch accepted, not cancelled", m, err)
				}

				releaseOnce()
				done := waitDone(t, b, unknown.ID)
				// Further reap passes on both replicas must not run it again.
				a.reapOnce(ctx)
				b.reapOnce(ctx)
				drainCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
				defer cancel()
				if err := a.Drain(drainCtx); err != nil {
					t.Fatal(err)
				}
				if err := b.Drain(drainCtx); err != nil {
					t.Fatal(err)
				}
				for i := 0; i < 3; i++ {
					if n := h.count(fmt.Sprintf("m%d", i)); n != 1 {
						t.Fatalf("m%d was sent upstream %d times, want 1", i, n)
					}
				}
				for i, r := range done.GetResults() {
					if r.Status != "success" {
						t.Fatalf("result[%d] = %+v; want success (the refused discard must not cancel)", i, r)
					}
				}
				if done.GetStatus() != "completed" {
					t.Fatalf("status = %q, want completed", done.GetStatus())
				}
			})
		})
	}
}

// The confirm was never applied, and the discard is: the batch ended while still
// unaccepted, so the caller gets the plain store error (503, resubmit) and the
// batch never runs. State-driven: after the submit a late confirm and a claim
// are refused, and a reap pass on each replica sends nothing.
func TestNeverAcceptedBatchWhoseDiscardIsAppliedNeverRuns(t *testing.T) {
	forEachStore(t, func(t *testing.T, inner ReplicatedStore) {
		ctx := context.Background()
		store := &confirmStore{ReplicatedStore: inner, failCount: 100}
		h := newCountingHandler()
		a := replicaReapingEvery(t, h.handle, store, time.Hour)
		b := replicaReapingEvery(t, h.handle, store, time.Hour)

		created, err := a.SubmitCtx(ctx, testOwner, namedRequests(3), 2)
		var storeErr *StoreError
		var unknown *UnknownOutcomeError
		if !errors.As(err, &storeErr) || storeErr.Op != "confirm" || errors.As(err, &unknown) || created != nil {
			t.Fatalf("SubmitCtx = %+v, %v; want the plain confirm error the caller may resubmit on", created, err)
		}
		m, err := inner.Meta(ctx, store.id)
		if err != nil || m.Accepted || m.CompletedAt == nil {
			t.Fatalf("Meta = %+v, %v; want the batch ended and not accepted", m, err)
		}
		if err := inner.Confirm(ctx, store.id); !errors.Is(err, ErrNotFound) {
			t.Fatalf("a late Confirm = %v, want ErrNotFound", err)
		}
		if _, err := inner.Claim(ctx, store.id, "survivor", time.Minute); !errors.Is(err, ErrNotFound) {
			t.Fatalf("Claim after the discard = %v, want ErrNotFound", err)
		}
		a.reapOnce(ctx)
		b.reapOnce(ctx)
		drainCtx, cancel := context.WithTimeout(ctx, 10*time.Second)
		defer cancel()
		if err := a.Drain(drainCtx); err != nil {
			t.Fatal(err)
		}
		if err := b.Drain(drainCtx); err != nil {
			t.Fatal(err)
		}
		if n := h.total(); n != 0 {
			t.Fatalf("a discarded batch sent %d items upstream, want 0", n)
		}
		// Had the caller held the id, it would read the batch as not accepted.
		if got, err := a.Lookup(ctx, testOwner, store.id); err != nil || got.GetStatus() != "not_accepted" {
			t.Fatalf("Lookup = %+v, %v; want not_accepted", got, err)
		}
	})
}

// Discard ends only a batch that was never accepted, and says so. A batch that
// may have run (accepted, running or finished) is left as it is: not cancelled,
// and still listed for takeover when it is unleased.
func TestDiscardEndsOnlyANeverAcceptedBatch(t *testing.T) {
	forEachStore(t, func(t *testing.T, store ReplicatedStore) {
		ctx := context.Background()
		create := func(id string, accept bool) {
			t.Helper()
			m := Meta{ID: id, Owner: testOwner, Status: "processing", Total: 2, MaxConc: 1, CreatedAt: time.Now(), CallerKind: callerKindInternal}
			if err := store.Create(ctx, m, namedRequests(2), time.Hour); err != nil {
				t.Fatal(err)
			}
			if err := store.Register(ctx, id, time.Hour); err != nil {
				t.Fatal(err)
			}
			if accept {
				if err := store.Confirm(ctx, id); err != nil {
					t.Fatal(err)
				}
			}
		}
		discard := func(id string) error { return store.Discard(ctx, id, time.Now(), time.Hour) }

		create("batch-unaccepted", false)
		if err := discard("batch-unaccepted"); err != nil {
			t.Fatalf("Discard of a never-accepted batch = %v, want nil", err)
		}
		if m, err := store.Meta(ctx, "batch-unaccepted"); err != nil || m.CompletedAt == nil || m.Accepted {
			t.Fatalf("Meta after Discard = %+v, %v; want ended and not accepted", m, err)
		}
		if err := store.Confirm(ctx, "batch-unaccepted"); !errors.Is(err, ErrNotFound) {
			t.Fatalf("Confirm after Discard = %v, want ErrNotFound", err)
		}
		if err := discard("batch-unaccepted"); !errors.Is(err, ErrNotDiscarded) {
			t.Fatalf("Discard of an ended batch = %v, want ErrNotDiscarded", err)
		}
		if err := discard("batch-missing"); !errors.Is(err, ErrNotFound) {
			t.Fatalf("Discard of a missing batch = %v, want ErrNotFound", err)
		}

		create("batch-accepted", true)
		create("batch-running", true)
		running, err := store.Claim(ctx, "batch-running", "replica-a", time.Minute)
		if err != nil {
			t.Fatal(err)
		}
		if ok, err := store.MarkStarted(ctx, running, 0, time.Hour); err != nil || !ok {
			t.Fatalf("MarkStarted = %t, %v", ok, err)
		}
		create("batch-finished", true)
		finished, err := store.Claim(ctx, "batch-finished", "replica-a", time.Minute)
		if err != nil {
			t.Fatal(err)
		}
		if err := store.Finish(ctx, finished, time.Now(), time.Hour); err != nil {
			t.Fatal(err)
		}
		for _, id := range []string{"batch-accepted", "batch-running", "batch-finished"} {
			before, err := store.Meta(ctx, id)
			if err != nil {
				t.Fatal(err)
			}
			if err := discard(id); !errors.Is(err, ErrNotDiscarded) {
				t.Fatalf("Discard of %s = %v, want ErrNotDiscarded", id, err)
			}
			after, err := store.Meta(ctx, id)
			if err != nil || after.CancelRequested || after.Status != before.Status || !after.Accepted {
				t.Fatalf("%s after a refused Discard = %+v, %v; want it unchanged", id, after, err)
			}
		}
		if _, err := store.Requests(ctx, "batch-running"); err != nil {
			t.Fatalf("the refused Discard deleted the running batch's requests: %v", err)
		}
		// The running batch still starts its next item: it was not cancelled.
		if ok, err := store.MarkStarted(ctx, running, 1, time.Hour); err != nil || !ok {
			t.Fatalf("MarkStarted after a refused Discard = %t, %v", ok, err)
		}
		// The accepted, unleased batch is still listed for takeover.
		if ids, err := store.Unleased(ctx); err != nil || len(ids) != 1 || ids[0] != "batch-accepted" {
			t.Fatalf("Unleased = %v, %v; want the accepted batch", ids, err)
		}
	})
}

// A batch whose submit answered outcome_unknown and that was never accepted
// does not read as "processing" for its whole life. Within the accept window a
// read leaves it alone; after it, a read ends it and it reads as "not_accepted"
// from then on, a late confirm is refused, and it cannot be claimed. An accepted
// batch past the window reads as usual.
func TestUnacceptedBatchReadsNotAcceptedAfterTheAcceptWindow(t *testing.T) {
	forEachStore(t, func(t *testing.T, store ReplicatedStore) {
		ctx := context.Background()
		p := replicaReapingEvery(t, successHandler, store, time.Hour)
		create := func(id string, created time.Time) {
			t.Helper()
			m := Meta{ID: id, Owner: testOwner, Status: "processing", Total: 2, MaxConc: 1, CreatedAt: created, CallerKind: callerKindInternal}
			if err := store.Create(ctx, m, namedRequests(2), time.Hour); err != nil {
				t.Fatal(err)
			}
			if err := store.Register(ctx, id, time.Hour); err != nil {
				t.Fatal(err)
			}
		}
		old := time.Now().Add(-2 * acceptWindow)

		create("batch-young", time.Now())
		got, err := p.Lookup(ctx, testOwner, "batch-young")
		if err != nil || got.GetStatus() != "processing" || got.GetCompletedAt() != nil {
			t.Fatalf("Lookup of a young unaccepted batch = %+v, %v; want processing", got, err)
		}
		if m, err := store.Meta(ctx, "batch-young"); err != nil || m.CompletedAt != nil {
			t.Fatalf("a read within the window ended the batch: %+v, %v", m, err)
		}

		create("batch-old", old)
		for i := 0; i < 2; i++ {
			got, err := p.Lookup(ctx, testOwner, "batch-old")
			if err != nil || got.GetStatus() != "not_accepted" || got.GetCompletedAt() == nil {
				t.Fatalf("read %d = %+v, %v; want not_accepted and ended", i, got, err)
			}
		}
		if err := store.Confirm(ctx, "batch-old"); !errors.Is(err, ErrNotFound) {
			t.Fatalf("a late Confirm = %v, want ErrNotFound", err)
		}
		if _, err := store.Claim(ctx, "batch-old", "survivor", time.Minute); !errors.Is(err, ErrNotFound) {
			t.Fatalf("Claim of a not-accepted batch = %v, want ErrNotFound", err)
		}

		create("batch-old-accepted", old)
		if err := store.Confirm(ctx, "batch-old-accepted"); err != nil {
			t.Fatal(err)
		}
		got, err = p.Lookup(ctx, testOwner, "batch-old-accepted")
		if err != nil || got.GetStatus() != "processing" || got.GetCompletedAt() != nil {
			t.Fatalf("Lookup of an accepted batch = %+v, %v; want processing", got, err)
		}
	})
}

// ---------------------------------------------------------------------------
// Items not started before the maximum age are answered, and the batch ends
// ---------------------------------------------------------------------------

// An item still running when the batch reaches its maximum age is answered with
// a timeout result, whether or not its handler honours the context, and the
// batch ends with its results readable, not deleted.
func TestItemRunningPastTheDeadlineGetsATimeoutResultNotADeletedBatch(t *testing.T) {
	for _, honoursContext := range []bool{true, false} {
		t.Run(fmt.Sprintf("handler honours context=%t", honoursContext), func(t *testing.T) {
			forEachStore(t, func(t *testing.T, store ReplicatedStore) {
				ctx := context.Background()
				release := make(chan struct{})
				t.Cleanup(func() { close(release) })
				var calls atomic.Int32
				handler := func(c context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
					calls.Add(1)
					if honoursContext {
						<-c.Done()
						return nil, nil, c.Err()
					}
					<-release
					return successHandler(context.Background(), req)
				}
				p := fastReplica(t, handler, store)
				p.itemCeiling, p.finishReserve, p.deadlineGrace = 400*time.Millisecond, 500*time.Millisecond, 100*time.Millisecond
				// The batch's keys expire 2s from now: no item starts after about
				// 1.1s, every item is answered by 1.5s (the grace stays inside the
				// reserve), and the result is written before the keys go.
				created := time.Now().Add(-p.maxAge + 2*time.Second)
				const id = "batch-deadline"
				if err := store.Create(ctx, Meta{ID: id, Owner: testOwner, Status: "processing", Total: 1, MaxConc: 1, CreatedAt: created, CallerKind: callerKindInternal}, namedRequests(1), p.maxAge); err != nil {
					t.Fatal(err)
				}
				if err := store.Register(ctx, id, p.maxAge); err != nil {
					t.Fatal(err)
				}
				if err := store.Confirm(ctx, id); err != nil {
					t.Fatal(err)
				}
				done := waitDone(t, p, id)
				if calls.Load() != 1 {
					t.Fatalf("handler calls = %d, want 1", calls.Load())
				}
				r := done.GetResults()[0]
				if r.Status != "error" || r.Error != timeoutMessage {
					t.Fatalf("result = %+v, want the timeout result", r)
				}
				if done.GetStatus() != "failed" {
					t.Fatalf("status = %q, want failed", done.GetStatus())
				}
			})
		})
	}
}

func TestItemsNotStartedBeforeTheMaximumAgeGetAnExpiredResult(t *testing.T) {
	forEachStore(t, func(t *testing.T, store ReplicatedStore) {
		ctx := context.Background()
		h := newCountingHandler()
		p := fastReplica(t, h.handle, store)
		// Created almost a full maxAge ago: only the margin is left.
		created := time.Now().Add(-p.maxAge + 30*time.Second)
		const id = "batch-aged"
		if err := store.Create(ctx, Meta{ID: id, Owner: testOwner, Status: "processing", Total: 3, MaxConc: 2, CreatedAt: created, CallerKind: callerKindInternal}, namedRequests(3), p.maxAge); err != nil {
			t.Fatal(err)
		}
		if err := store.Register(ctx, id, p.maxAge); err != nil {
			t.Fatal(err)
		}
		if err := store.Confirm(ctx, id); err != nil {
			t.Fatal(err)
		}
		done := waitDone(t, p, id)
		if n := h.total(); n != 0 {
			t.Fatalf("%d items were sent upstream past the cutoff, want 0", n)
		}
		for i, r := range done.GetResults() {
			if r.Status != "error" || r.Error != expiredMessage {
				t.Fatalf("result[%d] = %+v, want the expired result", i, r)
			}
		}
	})
}

// ---------------------------------------------------------------------------
// Cancel stops new sends at once, on any replica
// ---------------------------------------------------------------------------

func TestCancelOnAnotherReplicaStopsNewSendsAtOnce(t *testing.T) {
	forEachStore(t, func(t *testing.T, store ReplicatedStore) {
		ctx := context.Background()
		var started atomic.Int32
		entered := make(chan struct{}, 32)
		release := make(chan struct{})
		// The executor ignores its context on purpose and never heartbeats within
		// the test, so only the store can tell it the batch was cancelled.
		slowToNotice := func(_ context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
			started.Add(1)
			entered <- struct{}{}
			<-release
			return successHandler(context.Background(), req)
		}
		a := newSharedProcessor(slowToNotice, store, time.Hour, time.Hour, 50*time.Millisecond)
		t.Cleanup(a.Stop)
		b := fastReplica(t, successHandler, store)

		created, err := a.SubmitCtx(ctx, testOwner, namedRequests(20), 2)
		if err != nil {
			t.Fatal(err)
		}
		for i := 0; i < 2; i++ {
			select {
			case <-entered:
			case <-time.After(10 * time.Second):
				t.Fatal("the executor never started two items")
			}
		}
		if _, err := b.CancelByID(ctx, testOwner, created.ID); err != nil {
			t.Fatal(err)
		}
		before := started.Load()
		close(release) // the two items in flight finish; the freed slots try to start more
		done := waitDoneFor(t, b, testOwner, created.ID)

		if after := started.Load(); after != before || after != 2 {
			t.Fatalf("items sent upstream: %d before the release, %d after; want 2 and 2 (nothing new after the cancel)", before, after)
		}
		cancelled := 0
		for _, r := range done.GetResults() {
			if r.Status == "cancelled" {
				cancelled++
			}
		}
		if cancelled != 18 {
			t.Fatalf("%d items cancelled, want 18", cancelled)
		}
	})
}

// ---------------------------------------------------------------------------
// A transient store error must not throw away the calls already in flight
// ---------------------------------------------------------------------------

// flakyMarkStore fails the third MarkStarted call once, with a store error.
type flakyMarkStore struct {
	ReplicatedStore
	calls  atomic.Int32
	failed atomic.Bool
}

func (s *flakyMarkStore) MarkStarted(ctx context.Context, l Lease, idx int, maxAge time.Duration) (bool, error) {
	if s.calls.Add(1) == 3 {
		s.failed.Store(true)
		return false, &StoreError{Op: "mark started"}
	}
	return s.ReplicatedStore.MarkStarted(ctx, l, idx, maxAge)
}

func TestTransientMarkStartedErrorLetsRunningItemsFinishAndKeepsTheirResults(t *testing.T) {
	forEachStore(t, func(t *testing.T, inner ReplicatedStore) {
		store := &flakyMarkStore{ReplicatedStore: inner}
		h := newCountingHandler()
		entered := make(chan struct{}, 8)
		release := make(chan struct{})
		gated := func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
			entered <- struct{}{}
			<-release
			return h.handle(ctx, req)
		}
		p := fastReplica(t, gated, store)

		created, err := p.SubmitCtx(context.Background(), testOwner, namedRequests(4), 4)
		if err != nil {
			t.Fatal(err)
		}
		for i := 0; i < 2; i++ {
			select {
			case <-entered:
			case <-time.After(10 * time.Second):
				t.Fatal("two items never started")
			}
		}
		waitFor(t, "the store error", func() bool { return store.failed.Load() })
		close(release) // the running items finish; the batch is then handed back and resumed

		done := waitDone(t, p, created.ID)
		for i, r := range done.GetResults() {
			if r.Status != "success" {
				t.Fatalf("result[%d] = %+v; a transient store error must not turn paid-for items into errors", i, r)
			}
		}
		for i := 0; i < 4; i++ {
			if n := h.count(namedRequests(4)[i].Model); n != 1 {
				t.Fatalf("item %d was sent upstream %d times, want exactly 1", i, n)
			}
		}
	})
}

type gatedResultStore struct {
	ReplicatedStore
	writing chan struct{}
	release chan struct{}
}

func (s *gatedResultStore) SetResult(ctx context.Context, l Lease, idx int, r *Result, maxAge time.Duration) error {
	close(s.writing)
	<-s.release
	return s.ReplicatedStore.SetResult(ctx, l, idx, r, maxAge)
}

func TestDrainWaitsForInFlightResult(t *testing.T) {
	store := &gatedResultStore{ReplicatedStore: newRepMemStore(), writing: make(chan struct{}), release: make(chan struct{})}
	release := sync.OnceFunc(func() { close(store.release) })
	defer release()
	p := newSharedProcessor(successHandler, store, time.Hour, time.Minute, time.Hour)
	defer p.Stop()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	b, err := p.SubmitCtx(ctx, testOwner, namedRequests(1), 1)
	if err != nil {
		t.Fatal(err)
	}
	select {
	case <-store.writing:
	case <-ctx.Done():
		t.Fatal("the in-flight item never reached its result write")
	}

	// The upstream handler has returned, but the write is still in flight.
	short, stop := context.WithTimeout(ctx, 25*time.Millisecond)
	defer stop()
	done := make(chan error, 1)
	go func() { done <- p.Drain(short) }()
	select {
	case err := <-done:
		if !errors.Is(err, context.DeadlineExceeded) {
			t.Fatalf("Drain with a blocked result write = %v, want deadline exceeded", err)
		}
	case <-ctx.Done():
		t.Fatal("Drain did not respect its deadline")
	}
	release()
	if err := p.Drain(ctx); err != nil {
		t.Fatal(err)
	}
	results, err := store.Results(ctx, b.ID)
	if err != nil || results[0] == nil || results[0].Status != "success" {
		t.Fatal("Drain returned without persisting the in-flight result")
	}
}

// ---------------------------------------------------------------------------
// A batch whose request bodies are gone ends once, not every reap pass
// ---------------------------------------------------------------------------

type claimCountingStore struct {
	ReplicatedStore
	claims atomic.Int32
}

func (s *claimCountingStore) Claim(ctx context.Context, id, owner string, ttl time.Duration) (Lease, error) {
	l, err := s.ReplicatedStore.Claim(ctx, id, owner, ttl)
	if err == nil {
		s.claims.Add(1)
	}
	return l, err
}

func TestUnfinishedBatchWithoutItsRequestsEndsOnceAndIsNotReclaimed(t *testing.T) {
	inner := newRepMemStore()
	store := &claimCountingStore{ReplicatedStore: inner}
	ctx := context.Background()
	const id = "batch-no-requests"
	if err := inner.Create(ctx, Meta{ID: id, Owner: testOwner, Status: "processing", Total: 3, MaxConc: 2, CreatedAt: time.Now(), CallerKind: callerKindInternal}, namedRequests(3), time.Hour); err != nil {
		t.Fatal(err)
	}
	if err := inner.Register(ctx, id, time.Hour); err != nil {
		t.Fatal(err)
	}
	if err := inner.Confirm(ctx, id); err != nil {
		t.Fatal(err)
	}
	// The bodies are evicted while the batch is unfinished.
	inner.mu.Lock()
	inner.batches[id].requests, inner.batches[id].hasRequests = nil, false
	inner.mu.Unlock()

	h := newCountingHandler()
	p := fastReplica(t, h.handle, store)
	done := waitDoneFor(t, p, testOwner, id)
	for i, r := range done.GetResults() {
		if r.Status != "error" || r.Error != lostRequestsMessage {
			t.Fatalf("result[%d] = %+v, want the lost-requests error", i, r)
		}
	}
	time.Sleep(500 * time.Millisecond) // ten more reap passes
	if n := store.claims.Load(); n != 1 {
		t.Fatalf("the batch was claimed %d times, want 1", n)
	}
	if h.total() != 0 {
		t.Fatalf("%d items were sent upstream without their request bodies", h.total())
	}
}

// ---------------------------------------------------------------------------
// Redis only: Finish never recreates an expired batch
// ---------------------------------------------------------------------------

func TestRedisFinishDoesNotRecreateAnExpiredBatch(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR unset")
	}
	store, client := newRedisTestStore(t, addr)
	ctx := context.Background()
	if err := store.Create(ctx, Meta{ID: "batch-expired", Owner: "org-a", Status: "processing", Total: 1, MaxConc: 1, CreatedAt: time.Now(), CallerKind: callerKindInternal}, namedRequests(1), time.Hour); err != nil {
		t.Fatal(err)
	}
	if err := store.Confirm(ctx, "batch-expired"); err != nil {
		t.Fatal(err)
	}
	l, err := store.Claim(ctx, "batch-expired", "replica-a", time.Minute)
	if err != nil {
		t.Fatal(err)
	}
	// The batch's state expires while it runs.
	if err := client.Redis().Del(ctx, store.key("batch-expired", "meta")).Err(); err != nil {
		t.Fatal(err)
	}
	if err := store.Finish(ctx, l, time.Now(), time.Hour); !errors.Is(err, ErrNotFound) {
		t.Fatalf("Finish of an expired batch = %v, want ErrNotFound", err)
	}
	if n := client.Redis().Exists(ctx, store.key("batch-expired", "meta")).Val(); n != 0 {
		t.Fatal("Finish recreated an ownerless meta for an expired batch")
	}
}
