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
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// ---------------------------------------------------------------------------
// Store factories. The in-memory store always runs; the Redis store runs when
// TEST_REDIS_ADDR is set (the gateway CI job provides one), like the other
// Redis-backed tests in this repository.
// ---------------------------------------------------------------------------

type storeFactory struct {
	name string
	new  func(t *testing.T) SharedStore
}

func storeFactories() []storeFactory {
	factories := []storeFactory{{"memory", func(*testing.T) SharedStore { return newMemStore() }}}
	if addr := os.Getenv("TEST_REDIS_ADDR"); addr != "" {
		factories = append(factories, storeFactory{"redis", func(t *testing.T) SharedStore {
			s, _ := newRedisTestStore(t, addr)
			return s
		}})
	}
	return factories
}

func newRedisTestStore(t *testing.T, addr string) (*RedisStore, *redisstate.Client) {
	t.Helper()
	client, err := redisstate.NewClient(redisstate.Config{Address: addr, PoolSize: 20, Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	prefix := fmt.Sprintf("test:batch:%d:", time.Now().UnixNano())
	t.Cleanup(func() {
		ctx := context.Background()
		var cursor uint64
		for {
			keys, next, err := client.Redis().Scan(ctx, cursor, prefix+"*", 1000).Result()
			if err != nil {
				t.Error(err)
				break
			}
			if len(keys) > 0 {
				if err := client.Redis().Del(ctx, keys...).Err(); err != nil {
					t.Error(err)
				}
			}
			cursor = next
			if cursor == 0 {
				break
			}
		}
		_ = client.Close()
	})
	return NewRedisStore(client, prefix), client
}

func forEachStore(t *testing.T, fn func(t *testing.T, store SharedStore)) {
	for _, f := range storeFactories() {
		t.Run(f.name, func(t *testing.T) { fn(t, f.new(t)) })
	}
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

// fastReplica is a processor with short timings, standing for one gateway replica.
func fastReplica(t *testing.T, handler BatchHandler, store SharedStore) *Processor {
	t.Helper()
	return replicaReapingEvery(t, handler, store, 50*time.Millisecond)
}

func replicaReapingEvery(t *testing.T, handler BatchHandler, store SharedStore, reapEvery time.Duration) *Processor {
	t.Helper()
	p := newSharedProcessor(handler, store, time.Second, 50*time.Millisecond, reapEvery)
	t.Cleanup(p.Stop)
	return p
}

func namedRequests(n int) []*models.ChatCompletionRequest {
	reqs := make([]*models.ChatCompletionRequest, n)
	for i := range reqs {
		reqs[i] = &models.ChatCompletionRequest{Model: fmt.Sprintf("m%d", i)}
	}
	return reqs
}

func waitFor(t *testing.T, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(15 * time.Second)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for %s", what)
}

// testOwner is the owner of the batches the tests create: a batch with no owner
// is not readable.
const testOwner = "org-test"

func waitDone(t *testing.T, p *Processor, id string) *Batch {
	t.Helper()
	return waitDoneFor(t, p, testOwner, id)
}

func waitDoneFor(t *testing.T, p *Processor, owner, id string) *Batch {
	t.Helper()
	var b *Batch
	waitFor(t, "batch "+id+" to finish", func() bool {
		var err error
		b, err = p.Lookup(context.Background(), owner, id)
		return err == nil && b.GetCompletedAt() != nil
	})
	return b
}

// countingHandler records which models were sent upstream.
type countingHandler struct {
	mu    sync.Mutex
	calls map[string]int
}

func newCountingHandler() *countingHandler { return &countingHandler{calls: map[string]int{}} }

func (h *countingHandler) handle(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
	h.mu.Lock()
	h.calls[req.Model]++
	h.mu.Unlock()
	return successHandler(ctx, req)
}

func (h *countingHandler) count(model string) int {
	h.mu.Lock()
	defer h.mu.Unlock()
	return h.calls[model]
}

func (h *countingHandler) total() int {
	h.mu.Lock()
	defer h.mu.Unlock()
	n := 0
	for _, c := range h.calls {
		n += c
	}
	return n
}

// ---------------------------------------------------------------------------
// Store contract
// ---------------------------------------------------------------------------

func TestSharedStoreContract(t *testing.T) {
	forEachStore(t, func(t *testing.T, store SharedStore) {
		ctx := context.Background()
		m := Meta{ID: "batch-contract", Owner: "org-contract", Status: "processing", Total: 3, MaxConc: 2, CreatedAt: time.Now()}
		if _, err := store.Meta(ctx, m.ID); !errors.Is(err, ErrNotFound) {
			t.Fatalf("Meta of an unknown batch = %v, want ErrNotFound", err)
		}
		if err := store.Create(ctx, m, namedRequests(3), time.Hour); err != nil {
			t.Fatal(err)
		}
		// Created but not registered: the reaper does not see it yet.
		if ids, err := store.Unleased(ctx); err != nil || len(ids) != 0 {
			t.Fatalf("Unleased before Register = %v, %v, want none", ids, err)
		}
		if err := store.Register(ctx, m.ID, time.Hour); err != nil {
			t.Fatal(err)
		}
		// Registered but not confirmed: not listed for takeover, and not claimable.
		if ids, err := store.Unleased(ctx); err != nil || len(ids) != 0 {
			t.Fatalf("Unleased before Confirm = %v, %v, want none", ids, err)
		}
		if _, err := store.Claim(ctx, m.ID, "replica-a", time.Minute); !errors.Is(err, ErrNotFound) {
			t.Fatalf("Claim before Confirm = %v, want ErrNotFound", err)
		}
		if err := store.Confirm(ctx, m.ID); err != nil {
			t.Fatal(err)
		}
		if err := store.Confirm(ctx, m.ID); err != nil {
			t.Fatalf("a second Confirm = %v, want it idempotent", err)
		}
		got, err := store.Meta(ctx, m.ID)
		if err != nil || got.Owner != "org-contract" || got.Status != "processing" || got.Total != 3 || got.MaxConc != 2 || got.CancelRequested || got.CompletedAt != nil {
			t.Fatalf("Meta = %+v, %v", got, err)
		}
		if reqs, err := store.Requests(ctx, m.ID); err != nil || len(reqs) != 3 || reqs[2].Model != "m2" {
			t.Fatalf("Requests = %v, %v", reqs, err)
		}
		if ids, err := store.Unleased(ctx); err != nil || len(ids) != 1 || ids[0] != m.ID {
			t.Fatalf("Unleased = %v, %v, want the new batch", ids, err)
		}

		l1, err := store.Claim(ctx, m.ID, "replica-a", 600*time.Millisecond)
		if err != nil {
			t.Fatal(err)
		}
		if _, err := store.Claim(ctx, m.ID, "replica-b", time.Minute); !errors.Is(err, ErrLeaseHeld) {
			t.Fatalf("second Claim = %v, want ErrLeaseHeld", err)
		}
		if ids, _ := store.Unleased(ctx); len(ids) != 0 {
			t.Fatalf("Unleased while leased = %v", ids)
		}

		if ok, err := store.MarkStarted(ctx, l1, 0, time.Hour); err != nil || !ok {
			t.Fatalf("MarkStarted = %v, %v", ok, err)
		}
		if ok, err := store.MarkStarted(ctx, l1, 0, time.Hour); err != nil || ok {
			t.Fatalf("second MarkStarted = %v, %v, want false", ok, err)
		}
		if err := store.SetResult(ctx, l1, 0, &Result{Index: 0, Status: "success"}, time.Hour); err != nil {
			t.Fatal(err)
		}
		if err := store.SetResult(ctx, l1, 0, &Result{Index: 0, Status: "error", Error: "late"}, time.Hour); err != nil {
			t.Fatal(err)
		}
		if res, _ := store.Results(ctx, m.ID); len(res) != 1 || res[0].Status != "success" {
			t.Fatalf("first result must win, got %+v", res)
		}
		if started, _ := store.Started(ctx, m.ID); !started[0] || started[1] {
			t.Fatalf("Started = %v", started)
		}

		// The lease expires; a new claim gets a new fence and the old holder is locked out.
		waitFor(t, "the lease to expire", func() bool { return leaseGone(store, l1) })
		l2, err := store.Claim(ctx, m.ID, "replica-b", time.Minute)
		if err != nil {
			t.Fatal(err)
		}
		if l2.Fence <= l1.Fence {
			t.Fatalf("fence did not grow: %d then %d", l1.Fence, l2.Fence)
		}
		if err := store.Renew(ctx, l1, time.Minute, time.Hour); !errors.Is(err, ErrLeaseLost) {
			t.Fatalf("Renew with a stale lease = %v, want ErrLeaseLost", err)
		}
		if _, err := store.MarkStarted(ctx, l1, 1, time.Hour); !errors.Is(err, ErrLeaseLost) {
			t.Fatalf("MarkStarted with a stale lease = %v, want ErrLeaseLost", err)
		}
		if err := store.SetResult(ctx, l1, 1, &Result{Index: 1, Status: "success"}, time.Hour); !errors.Is(err, ErrLeaseLost) {
			t.Fatalf("SetResult with a stale lease = %v, want ErrLeaseLost", err)
		}
		if err := store.Finish(ctx, l1, time.Now(), time.Hour); !errors.Is(err, ErrLeaseLost) {
			t.Fatalf("Finish with a stale lease = %v, want ErrLeaseLost", err)
		}

		cm, err := store.Cancel(ctx, m.ID)
		if err != nil || cm.Status != "cancelled" || !cm.CancelRequested {
			t.Fatalf("Cancel = %+v, %v", cm, err)
		}
		if _, err := store.Cancel(ctx, "batch-unknown"); !errors.Is(err, ErrNotFound) {
			t.Fatalf("Cancel of an unknown batch = %v, want ErrNotFound", err)
		}

		// Once cancelled, no further item may be marked started, whoever holds the lease.
		if ok, err := store.MarkStarted(ctx, l2, 2, time.Hour); !errors.Is(err, ErrCancelled) || ok {
			t.Fatalf("MarkStarted after a cancel = %v, %v, want ErrCancelled", ok, err)
		}
		if started, _ := store.Started(ctx, m.ID); started[2] {
			t.Fatal("a cancelled batch marked an item as started")
		}

		if err := store.Finish(ctx, l2, time.Now(), time.Hour); err != nil {
			t.Fatal(err)
		}
		done, err := store.Meta(ctx, m.ID)
		if err != nil || done.CompletedAt == nil || done.Status != "cancelled" {
			t.Fatalf("Meta after Finish = %+v, %v (a cancelled batch stays cancelled)", done, err)
		}
		if _, err := store.Requests(ctx, m.ID); !errors.Is(err, ErrNotFound) {
			t.Fatalf("Requests after Finish = %v, want ErrNotFound (bodies are deleted)", err)
		}
		if res, _ := store.Results(ctx, m.ID); len(res) != 1 {
			t.Fatalf("results must be kept for the retention, got %+v", res)
		}
		if _, err := store.Claim(ctx, m.ID, "replica-c", time.Minute); !errors.Is(err, ErrNotFound) {
			t.Fatalf("Claim of a finished batch = %v, want ErrNotFound", err)
		}
		if ids, _ := store.Unleased(ctx); len(ids) != 0 {
			t.Fatalf("Unleased after Finish = %v", ids)
		}
	})
}

// leaseGone reports whether l can no longer be renewed (it expired).
func leaseGone(store SharedStore, l Lease) bool {
	return errors.Is(store.Renew(context.Background(), l, time.Millisecond, time.Hour), ErrLeaseLost)
}

func TestSharedStoreExactlyOneClaimant(t *testing.T) {
	forEachStore(t, func(t *testing.T, store SharedStore) {
		ctx := context.Background()
		if err := store.Create(ctx, Meta{ID: "batch-race", Status: "processing", Total: 1, MaxConc: 1, CreatedAt: time.Now()}, namedRequests(1), time.Hour); err != nil {
			t.Fatal(err)
		}
		if err := store.Confirm(ctx, "batch-race"); err != nil {
			t.Fatal(err)
		}
		var wins, held atomic.Int32
		var wg sync.WaitGroup
		start := make(chan struct{})
		for i := 0; i < 16; i++ {
			wg.Add(1)
			go func(i int) {
				defer wg.Done()
				<-start
				_, err := store.Claim(ctx, "batch-race", fmt.Sprintf("replica-%d", i), time.Minute)
				switch {
				case err == nil:
					wins.Add(1)
				case errors.Is(err, ErrLeaseHeld):
					held.Add(1)
				default:
					t.Errorf("Claim: %v", err)
				}
			}(i)
		}
		close(start)
		wg.Wait()
		if wins.Load() != 1 || held.Load() != 15 {
			t.Fatalf("claims won = %d, refused = %d; want exactly 1 and 15", wins.Load(), held.Load())
		}
	})
}

// ---------------------------------------------------------------------------
// Two replicas on one store
// ---------------------------------------------------------------------------

func TestSharedBatchIsVisibleFromAnotherReplica(t *testing.T) {
	forEachStore(t, func(t *testing.T, store SharedStore) {
		hA, hB := newCountingHandler(), newCountingHandler()
		a, b := fastReplica(t, hA.handle, store), fastReplica(t, hB.handle, store)

		created, err := a.SubmitCtx(context.Background(), testOwner, namedRequests(3), 2)
		if err != nil {
			t.Fatal(err)
		}
		// Submitted on A, read on B: it must be there at once.
		if got, err := b.Lookup(context.Background(), testOwner, created.ID); err != nil || got.Total != 3 {
			t.Fatalf("Lookup on the other replica = %+v, %v", got, err)
		}
		done := waitDone(t, b, created.ID)
		if done.GetStatus() != "completed" {
			t.Fatalf("status = %q, want completed", done.GetStatus())
		}
		for i, r := range done.GetResults() {
			if r.Status != "success" || r.Response == nil {
				t.Fatalf("result[%d] = %+v", i, r)
			}
		}
		if s := done.Summary(); s.Completed != 3 || s.TotalInputTokens != 300 {
			t.Fatalf("summary = %+v", s)
		}
		if hA.total() != 3 || hB.total() != 0 {
			t.Fatalf("upstream calls: replica A %d, replica B %d; want 3 and 0 (one executor)", hA.total(), hB.total())
		}
		if _, err := b.Lookup(context.Background(), testOwner, "batch-unknown"); !errors.Is(err, ErrNotFound) {
			t.Fatalf("Lookup of an unknown batch = %v, want ErrNotFound", err)
		}
	})
}

func TestSharedBatchCancelledOnAnotherReplicaStopsTheExecutor(t *testing.T) {
	forEachStore(t, func(t *testing.T, store SharedStore) {
		entered := make(chan struct{})
		var once sync.Once
		blocking := func(ctx context.Context, _ *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
			once.Do(func() { close(entered) })
			<-ctx.Done()
			return nil, nil, ctx.Err()
		}
		hB := newCountingHandler()
		a, b := fastReplica(t, blocking, store), fastReplica(t, hB.handle, store)

		created, err := a.SubmitCtx(context.Background(), testOwner, namedRequests(5), 1)
		if err != nil {
			t.Fatal(err)
		}
		select {
		case <-entered:
		case <-time.After(10 * time.Second):
			t.Fatal("the executor never started an item")
		}

		cancelled, err := b.CancelByID(context.Background(), testOwner, created.ID)
		if err != nil || cancelled.GetStatus() != "cancelled" {
			t.Fatalf("CancelByID on the other replica = %+v, %v", cancelled, err)
		}
		done := waitDone(t, b, created.ID)
		if done.GetStatus() != "cancelled" {
			t.Fatalf("status = %q, want cancelled", done.GetStatus())
		}
		failed, cancelledItems := 0, 0
		for i, r := range done.GetResults() {
			switch r.Status {
			case "error":
				failed++
				if r.Error != context.Canceled.Error() {
					t.Fatalf("result[%d].Error = %q", i, r.Error)
				}
			case "cancelled":
				cancelledItems++
			default:
				t.Fatalf("result[%d].Status = %q, want error or cancelled", i, r.Status)
			}
		}
		if failed != 1 || cancelledItems != 4 {
			t.Fatalf("errors = %d, cancelled = %d, want 1 and 4", failed, cancelledItems)
		}
		if s := done.Summary(); s.Completed != 1 || s.Failed != 1 || s.Cancelled != 4 {
			t.Fatalf("summary = %+v", s)
		}
		if hB.total() != 0 {
			t.Fatalf("the cancelling replica sent %d items upstream", hB.total())
		}
	})
}

// The replica that was running a batch stops: another replica resumes it.
// An item that was already sent but has no result is reported interrupted and is
// never sent again; an item never started runs.
func TestSharedBatchTakeoverNeverResendsAStartedItem(t *testing.T) {
	forEachStore(t, func(t *testing.T, store SharedStore) {
		ctx := context.Background()
		const id = "batch-takeover"
		if err := store.Create(ctx, Meta{ID: id, Owner: testOwner, Status: "processing", Total: 4, MaxConc: 2, CreatedAt: time.Now()}, namedRequests(4), time.Hour); err != nil {
			t.Fatal(err)
		}
		if err := store.Register(ctx, id, time.Hour); err != nil {
			t.Fatal(err)
		}
		if err := store.Confirm(ctx, id); err != nil {
			t.Fatal(err)
		}
		dead, err := store.Claim(ctx, id, "replica-dead", 200*time.Millisecond)
		if err != nil {
			t.Fatal(err)
		}
		// m0 and m2 were sent upstream; m1 finished; m3 was never started.
		for _, idx := range []int{0, 2} {
			if ok, err := store.MarkStarted(ctx, dead, idx, time.Hour); err != nil || !ok {
				t.Fatalf("MarkStarted(%d) = %v, %v", idx, ok, err)
			}
		}
		if ok, err := store.MarkStarted(ctx, dead, 1, time.Hour); err != nil || !ok {
			t.Fatal(ok, err)
		}
		if err := store.SetResult(ctx, dead, 1, &Result{Index: 1, Status: "success", InputTokens: 7}, time.Hour); err != nil {
			t.Fatal(err)
		}

		h := newCountingHandler()
		survivor := fastReplica(t, h.handle, store)
		done := waitDone(t, survivor, id)

		results := done.GetResults()
		for _, idx := range []int{0, 2} {
			if results[idx].Status != "error" || results[idx].Error != interruptedMessage {
				t.Fatalf("result[%d] = %+v, want the interrupted error", idx, results[idx])
			}
		}
		if results[1].Status != "success" || results[1].InputTokens != 7 {
			t.Fatalf("result[1] = %+v, want the original result kept", results[1])
		}
		if results[3].Status != "success" {
			t.Fatalf("result[3] = %+v, want the never-started item to run", results[3])
		}
		for _, model := range []string{"m0", "m1", "m2"} {
			if n := h.count(model); n != 0 {
				t.Fatalf("%s was sent upstream %d times by the survivor, want 0", model, n)
			}
		}
		if n := h.count("m3"); n != 1 {
			t.Fatalf("m3 was sent %d times, want exactly 1", n)
		}
		if done.GetStatus() != "completed" {
			t.Fatalf("status = %q", done.GetStatus())
		}
	})
}

// Several replicas look for unclaimed work at once: one runs it, each item is
// sent upstream once.
func TestSharedBatchHasOneExecutorUnderConcurrentReaping(t *testing.T) {
	forEachStore(t, func(t *testing.T, store SharedStore) {
		ctx := context.Background()
		const id = "batch-reap-race"
		if err := store.Create(ctx, Meta{ID: id, Owner: testOwner, Status: "processing", Total: 6, MaxConc: 3, CreatedAt: time.Now()}, namedRequests(6), time.Hour); err != nil {
			t.Fatal(err)
		}
		if err := store.Register(ctx, id, time.Hour); err != nil {
			t.Fatal(err)
		}
		if err := store.Confirm(ctx, id); err != nil {
			t.Fatal(err)
		}
		h := newCountingHandler()
		var replicas []*Processor
		for i := 0; i < 4; i++ {
			// Only the explicit reapOnce below reaps.
			replicas = append(replicas, replicaReapingEvery(t, h.handle, store, time.Hour))
		}
		var wg sync.WaitGroup
		start := make(chan struct{})
		for _, p := range replicas {
			wg.Add(1)
			go func(p *Processor) {
				defer wg.Done()
				<-start
				p.reapOnce(ctx)
			}(p)
		}
		close(start)
		wg.Wait()

		done := waitDone(t, replicas[0], id)
		if done.GetStatus() != "completed" {
			t.Fatalf("status = %q", done.GetStatus())
		}
		for i := 0; i < 6; i++ {
			if n := h.count(fmt.Sprintf("m%d", i)); n != 1 {
				t.Fatalf("m%d was sent upstream %d times, want 1", i, n)
			}
		}
	})
}

// ---------------------------------------------------------------------------
// Store failures are errors, never "not found"
// ---------------------------------------------------------------------------

type brokenStore struct{ SharedStore }

var errStoreDown = errors.New("store down")

func (brokenStore) Create(context.Context, Meta, []*models.ChatCompletionRequest, time.Duration) error {
	return errStoreDown
}
func (brokenStore) Meta(context.Context, string) (*Meta, error) { return nil, errStoreDown }
func (brokenStore) Cancel(context.Context, string) (*Meta, error) {
	return nil, errStoreDown
}
func (brokenStore) Unleased(context.Context) ([]string, error) { return nil, nil }
func (brokenStore) Discard(context.Context, string, time.Time, time.Duration) error {
	return nil
}

func TestSharedProcessorReportsStoreFailureNotNotFound(t *testing.T) {
	p := fastReplica(t, successHandler, brokenStore{})
	ctx := context.Background()

	if _, err := p.Lookup(ctx, testOwner, "batch-x"); !errors.Is(err, errStoreDown) || errors.Is(err, ErrNotFound) {
		t.Fatalf("Lookup = %v, want the store error and not ErrNotFound", err)
	}
	if _, err := p.CancelByID(ctx, testOwner, "batch-x"); !errors.Is(err, errStoreDown) || errors.Is(err, ErrNotFound) {
		t.Fatalf("CancelByID = %v, want the store error and not ErrNotFound", err)
	}
	if b, err := p.SubmitCtx(ctx, testOwner, namedRequests(1), 1); !errors.Is(err, errStoreDown) || b != nil {
		t.Fatalf("SubmitCtx = %+v, %v, want the store error and no batch", b, err)
	}
}

// ---------------------------------------------------------------------------
// Replica-local mode is unchanged
// ---------------------------------------------------------------------------

func TestLocalProcessorLookupAndCancelByID(t *testing.T) {
	p := NewProcessor(successHandler)
	b, err := p.SubmitCtx(context.Background(), testOwner, makeRequests(2), 2)
	if err != nil {
		t.Fatal(err)
	}
	if p.Shared() {
		t.Fatal("a plain processor must not be shared")
	}
	got, err := p.Lookup(context.Background(), testOwner, b.ID)
	if err != nil || got != b {
		t.Fatalf("Lookup = %v, %v, want the same local batch", got, err)
	}
	if _, err := p.Lookup(context.Background(), testOwner, "nonexistent"); !errors.Is(err, ErrNotFound) {
		t.Fatalf("Lookup of an unknown batch = %v", err)
	}
	if _, err := p.CancelByID(context.Background(), testOwner, "nonexistent"); !errors.Is(err, ErrNotFound) {
		t.Fatalf("CancelByID of an unknown batch = %v", err)
	}
	if c, err := p.CancelByID(context.Background(), testOwner, b.ID); err != nil || c != b {
		t.Fatalf("CancelByID = %v, %v", c, err)
	}
}

// ---------------------------------------------------------------------------
// Redis only: every key expires
// ---------------------------------------------------------------------------

func TestRedisRenewHonorsCreationDeadlineAndRefreshesPending(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR unset")
	}
	store, client := newRedisTestStore(t, addr)
	ctx := context.Background()
	rdb := client.Redis()
	now, err := rdb.Time(ctx).Result()
	if err != nil {
		t.Fatal(err)
	}
	const maxAge = 24 * time.Hour
	deadline := now.Add(time.Minute)
	m := Meta{ID: "batch-near-cap", Status: "processing", Total: 2, MaxConc: 1, CreatedAt: deadline.Add(-maxAge)}
	if err := store.Create(ctx, m, namedRequests(2), maxAge); err != nil {
		t.Fatal(err)
	}
	if err := store.Register(ctx, m.ID, maxAge); err != nil {
		t.Fatal(err)
	}
	if err := store.Confirm(ctx, m.ID); err != nil {
		t.Fatal(err)
	}
	l, err := store.Claim(ctx, m.ID, "executor", time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	writeItem := func(i int) {
		t.Helper()
		if ok, err := store.MarkStarted(ctx, l, i, maxAge); err != nil || !ok {
			t.Fatalf("MarkStarted = %t, %v", ok, err)
		}
		if err := store.SetResult(ctx, l, i, &Result{Index: i, Status: "success"}, maxAge); err != nil {
			t.Fatal(err)
		}
	}
	writeItem(0)
	// Simulate TTLs left by a previous executor; neither those nor the time of
	// this heartbeat should determine the unfinished batch's deadline.
	names := []string{"lease", "meta", "req", "started", "res"}
	for _, name := range names {
		if err := rdb.PExpire(ctx, store.key(m.ID, name), time.Hour).Err(); err != nil {
			t.Fatal("could not set the previous executor's TTL")
		}
	}
	if err := rdb.PExpire(ctx, store.pendingKey(), time.Minute).Err(); err != nil {
		t.Fatal("could not shorten the pending index TTL")
	}
	if err := store.Renew(ctx, l, time.Hour, maxAge); err != nil {
		t.Fatal(err)
	}
	checkDeadlines := func() {
		t.Helper()
		for _, name := range names {
			expires, err := rdb.Do(ctx, "PEXPIRETIME", store.key(m.ID, name)).Int64()
			if err != nil {
				t.Fatal("could not read batch expiry")
			}
			if expires != deadline.UnixMilli() {
				t.Errorf("%s expiry = %d; want creation deadline %d", name, expires, deadline.UnixMilli())
			}
		}
	}
	checkDeadlines()
	writeItem(1) // writes between heartbeats must respect the same cap
	checkDeadlines()
	if ttl, err := rdb.PTTL(ctx, store.pendingKey()).Result(); err != nil || ttl < maxAge || ttl > 2*maxAge {
		t.Errorf("pending index TTL = %v; want refreshed independently of the batch", ttl)
	}
}

func TestRedisStoreEveryKeyHasATTL(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR unset")
	}
	store, client := newRedisTestStore(t, addr)
	ctx := context.Background()

	assertTTLs := func(stage string) {
		t.Helper()
		var cursor uint64
		seen := 0
		for {
			keys, next, err := client.Redis().Scan(ctx, cursor, store.prefix+"*", 1000).Result()
			if err != nil {
				t.Fatal(err)
			}
			for _, key := range keys {
				seen++
				if ttl := client.Redis().PTTL(ctx, key).Val(); ttl <= 0 {
					t.Errorf("%s: key %s has no TTL (PTTL = %v)", stage, key, ttl)
				}
			}
			cursor = next
			if cursor == 0 {
				break
			}
		}
		if seen == 0 {
			t.Fatalf("%s: found no keys under the prefix", stage)
		}
	}

	if err := store.Create(ctx, Meta{ID: "batch-ttl", Status: "processing", Total: 2, MaxConc: 1, CreatedAt: time.Now()}, namedRequests(2), time.Hour); err != nil {
		t.Fatal(err)
	}
	assertTTLs("after Create")
	if err := store.Register(ctx, "batch-ttl", time.Hour); err != nil {
		t.Fatal(err)
	}
	assertTTLs("after Register")
	if err := store.Confirm(ctx, "batch-ttl"); err != nil {
		t.Fatal(err)
	}
	assertTTLs("after Confirm")
	l, err := store.Claim(ctx, "batch-ttl", "replica-a", time.Minute)
	if err != nil {
		t.Fatal(err)
	}
	assertTTLs("after Claim")
	if _, err := store.MarkStarted(ctx, l, 0, time.Hour); err != nil {
		t.Fatal(err)
	}
	if err := store.SetResult(ctx, l, 0, &Result{Index: 0, Status: "success"}, time.Hour); err != nil {
		t.Fatal(err)
	}
	assertTTLs("after a started item and a result")
	if err := store.Renew(ctx, l, time.Minute, time.Hour); err != nil {
		t.Fatal(err)
	}
	assertTTLs("after Renew")
	if err := store.Finish(ctx, l, time.Now(), 30*time.Minute); err != nil {
		t.Fatal(err)
	}
	assertTTLs("after Finish")
	if ttl := client.Redis().PTTL(ctx, store.key("batch-ttl", "meta")).Val(); ttl > 30*time.Minute {
		t.Errorf("meta TTL after Finish = %v, want at most the retention", ttl)
	}
	if n := client.Redis().Exists(ctx, store.key("batch-ttl", "req")).Val(); n != 0 {
		t.Error("the request bodies must be deleted when the batch is terminal")
	}
}
