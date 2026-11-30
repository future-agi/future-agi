package trajectory

import (
	"context"
	"fmt"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

// Use only an isolated disposable DB. Never flush a DB or change server config.
func budgetDB(t *testing.T) (*redis.Client, context.Context) {
	t.Helper()
	addr := os.Getenv("SEEN_BUDGET_TEST_REDIS")
	if addr == "" {
		t.Skip("SEEN_BUDGET_TEST_REDIS (disposable loopback Redis) not set")
	}
	if !strings.HasPrefix(addr, "127.0.0.1:") {
		t.Fatal("loopback required")
	}
	r := redis.NewClient(&redis.Options{Addr: addr, DB: 12})
	ctx := context.Background()
	n, err := r.DBSize(ctx).Result()
	if err != nil || n != 0 {
		t.Fatalf("need empty test DB 12: size %d err %v", n, err)
	}
	t.Cleanup(func() {
		keys, e := r.Keys(ctx, "*").Result()
		if e == nil && len(keys) > 0 {
			r.Del(ctx, keys...)
		}
		r.Close()
	})
	return r, ctx
}
func TestBudgetExpiredBatch(t *testing.T) {
	r, ctx := budgetDB(t)
	s := NewSeenStoreWithOptions(r, SeenOptions{RedisMaxFraction: -1})
	s.Commit(ctx, []Item{{ProjectID: "p", ScopeID: "s", ItemHash: "a"}, {ProjectID: "p", ScopeID: "s", ItemHash: "b"}}, SeenStamp{At: time.Unix(100, 0)})
	if ks := r.Keys(ctx, seenKeyPrefix+"*").Val(); len(ks) != 0 {
		t.Fatalf("expired multi-field batch recreated %v (TTL %v)", ks, r.TTL(ctx, ks[0]).Val())
	}
}
func TestBudgetAttribution(t *testing.T) {
	r, ctx := budgetDB(t)
	const capBytes = 64 << 10
	opts := SeenOptions{RedisMaxBytes: capBytes, RedisMaxFraction: -1}
	a := NewSeenStoreWithOptions(r, opts)
	b := NewSeenStoreWithOptions(r, opts)
	item := func(i int) Item { return Item{ProjectID: "p", ScopeID: "s", ItemHash: fmt.Sprintf("%032x", i)} }
	count := func() int64 {
		var n int64
		for _, k := range r.Keys(ctx, seenKeyPrefix+"*").Val() {
			n += r.HLen(ctx, k).Val()
		}
		return n
	}
	a.MarkCommitted(ctx, []Item{item(0)})
	before := count()
	// Return the data plane to the identical empty state; retain the same
	// epoch and change only the instance occupancy before replaying the write.
	for _, key := range r.Keys(ctx, seenKeyPrefix+"*").Val() {
		if err := r.Del(ctx, key).Err(); err != nil {
			t.Fatal(err)
		}
	}
	if err := r.Set(ctx, "unrelated", strings.Repeat("x", 2<<20), 0).Err(); err != nil {
		t.Fatal(err)
	}
	b.MarkCommitted(ctx, []Item{item(0)})
	if before != 1 || count() != before {
		t.Fatalf("below store cap, before/after unrelated occupancy: %d/%d admitted", before, count())
	}
	var wg sync.WaitGroup
	for j, s := range []*SeenStore{a, b} {
		wg.Add(1)
		go func() {
			defer wg.Done()
			var batch []Item
			for i := 0; i < 1024; i++ {
				batch = append(batch, item(2+1024*j+i))
			}
			s.MarkCommitted(ctx, batch)
		}()
	}
	wg.Wait()
	n := count()
	if n <= 2 || n >= 2050 || a.Stats().BudgetSkips+b.Stats().BudgetSkips == 0 {
		t.Fatalf("own growth not limited: n=%d", n)
	}
	var measured int64
	for _, k := range r.Keys(ctx, "traj:*").Val() {
		measured += r.MemoryUsage(ctx, k, 0).Val()
	}
	if measured > capBytes {
		t.Fatalf("attributable MEMORY USAGE %d exceeds %d", measured, capBytes)
	}
}
