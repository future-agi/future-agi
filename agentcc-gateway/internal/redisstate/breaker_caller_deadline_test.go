package redisstate

import (
	"context"
	"net"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

// managedOps are the managed-billing stores' reads on client, each on the
// request's context.
func managedOps(client *Client, prefix string) map[string]func(context.Context) error {
	credits, guard := NewManagedCreditStore(client, prefix), NewSpendGuardStore(client, prefix)
	return map[string]func(context.Context) error{
		"managed credits": func(ctx context.Context) error { _, err := credits.Account(ctx, "org"); return err },
		"spend guard":     func(ctx context.Context) error { _, err := guard.Unpause(ctx, "org"); return err },
	}
}

// Callers whose own deadline has passed do not open the breaker every store
// shares: the operation runs on the store's timeout, and Redis answers.
func TestCallerDeadlineDoesNotOpenTheSharedBreaker(t *testing.T) {
	store, _, prefix := managedTestStore(t)
	expired, cancel := context.WithDeadline(context.Background(), time.Now().Add(-time.Second))
	defer cancel()
	for name, op := range managedOps(store.client, prefix) {
		t.Run(name, func(t *testing.T) {
			for i := 0; i < int(store.client.breaker.threshold)+1; i++ {
				if err := op(expired); err != nil {
					t.Fatalf("call %d: %v", i+1, err)
				}
			}
			if store.client.breaker.failures.Load() != 0 {
				t.Fatal("the callers' deadlines counted as Redis failures")
			}
		})
	}
}

// A Redis that accepts connections and never answers opens the breaker even
// when every caller has a shorter deadline than the store's timeout.
func TestHungRedisOpensTheBreakerUnderShortCallerDeadlines(t *testing.T) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { ln.Close() })
	for name := range managedOps(nil, "") {
		t.Run(name, func(t *testing.T) {
			rdb := redis.NewClient(&redis.Options{Addr: ln.Addr().String(), MaxRetries: -1, ContextTimeoutEnabled: true})
			t.Cleanup(func() { rdb.Close() })
			client := &Client{rdb: rdb, breaker: newCircuitBreaker(3, time.Hour)}
			op := managedOps(client, "test:hung:")[name]
			for i := 0; i < 3; i++ {
				ctx, cancel := context.WithTimeout(context.Background(), time.Millisecond)
				if err := op(ctx); err == nil {
					t.Fatal("a hung Redis answered")
				}
				cancel()
			}
			if !client.breaker.open() {
				t.Fatal("the breaker stayed closed on a hung Redis")
			}
		})
	}
}
