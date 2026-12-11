package batch

import (
	"context"
	"fmt"
	"os"
	"sync"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// ---------------------------------------------------------------------------
// Store factories. The in-memory store always runs; the Redis store runs when
// TEST_REDIS_ADDR is set (the gateway CI job provides one), like the other
// Redis-backed tests in this repository.
// ---------------------------------------------------------------------------

type storeFactory struct {
	name string
	new  func(t *testing.T) ReplicatedStore
}

func storeFactories() []storeFactory {
	factories := []storeFactory{{"memory", func(*testing.T) ReplicatedStore { return newRepMemStore() }}}
	if addr := os.Getenv("TEST_REDIS_ADDR"); addr != "" {
		factories = append(factories, storeFactory{"redis", func(t *testing.T) ReplicatedStore {
			s, _ := newRedisTestStore(t, addr)
			return s
		}})
	}
	return factories
}

type testRedisRunner struct {
	rdb *redis.Client
}

func (r *testRedisRunner) Do(fn func(redis.UniversalClient) error) error { return fn(r.rdb) }
func (r *testRedisRunner) Redis() redis.UniversalClient                  { return r.rdb }

func newRedisTestStore(t *testing.T, addr string) (*RedisStore, *testRedisRunner) {
	t.Helper()
	rdb := redis.NewClient(&redis.Options{Addr: addr, PoolSize: 20})
	if err := rdb.Ping(context.Background()).Err(); err != nil {
		t.Fatal(err)
	}
	prefix := fmt.Sprintf("test:batch:%d:", time.Now().UnixNano())
	t.Cleanup(func() {
		defer rdb.Close()
		ctx := context.Background()
		var cursor uint64
		for {
			keys, next, err := rdb.Scan(ctx, cursor, prefix+"*", 1000).Result()
			if err != nil {
				t.Error(err)
				return
			}
			if len(keys) > 0 {
				if err := rdb.Del(ctx, keys...).Err(); err != nil {
					t.Error(err)
				}
			}
			cursor = next
			if cursor == 0 {
				return
			}
		}
	})
	runner := &testRedisRunner{rdb: rdb}
	return NewRedisStore(runner, prefix), runner
}

func forEachStore(t *testing.T, fn func(t *testing.T, store ReplicatedStore)) {
	for _, f := range storeFactories() {
		t.Run(f.name, func(t *testing.T) { fn(t, f.new(t)) })
	}
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

// fastReplica is a processor with short timings, standing for one gateway replica.
func fastReplica(t *testing.T, handler BatchHandler, store ReplicatedStore) *Processor {
	t.Helper()
	return replicaReapingEvery(t, handler, store, 50*time.Millisecond)
}

func replicaReapingEvery(t *testing.T, handler BatchHandler, store ReplicatedStore, reapEvery time.Duration) *Processor {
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

