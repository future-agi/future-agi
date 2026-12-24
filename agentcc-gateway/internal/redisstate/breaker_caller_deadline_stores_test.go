package redisstate

import (
	"context"
	"net"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

// requestOps are the calls the request path makes on the shared client, each
// on the request's context. The usage reads fall back to the local limiter,
// so only the breaker tells whether Redis was reached.
func requestOps(client *Client, prefix string) map[string]func(context.Context) error {
	tools, approvals := NewToolCallBudgetStore(client), NewMCPApprovalStore(client)
	limiter := NewRateLimiter(client, &mockLocalLimiter{}, prefix)
	idempotency := NewRedisIdempotencyStore(client, prefix)
	limits := []ToolCallLimit{{Key: prefix + "{org}:tool", Limit: 1000}}
	return map[string]func(context.Context) error{
		"tool call rate": func(ctx context.Context) error { _, _, err := tools.Rate(ctx, limits); return err },
		"mcp approval":   func(ctx context.Context) error { _, _, err := approvals.Load(ctx, prefix+"approval"); return err },
		"usage counters": func(ctx context.Context) error {
			_, err := limiter.ReadCounters(ctx, []CounterQuery{{Key: "k"}})
			return err
		},
		"usage leases": func(ctx context.Context) error { _, err := limiter.ReadLeases(ctx, []string{"k"}); return err },
		"idempotency key": func(ctx context.Context) error {
			_, _, err := idempotency.Claim(ctx, "org", "key", "f", "o")
			return err
		},
	}
}

func TestCallerDeadlineOnRequestStoresDoesNotOpenTheSharedBreaker(t *testing.T) {
	store, _, prefix := managedTestStore(t)
	expired, cancel := context.WithDeadline(context.Background(), time.Now().Add(-time.Second))
	defer cancel()
	for name, op := range requestOps(store.client, prefix) {
		t.Run(name, func(t *testing.T) {
			store.client.breaker.recordSuccess()
			for i := 0; i < int(store.client.breaker.threshold)+1; i++ {
				if err := op(expired); err != nil {
					t.Errorf("call %d: %v", i+1, err)
				}
			}
			if got := store.client.breaker.failures.Load(); got != 0 {
				t.Fatalf("the callers' deadlines counted as %d Redis failures", got)
			}
		})
	}
}

// A Redis that accepts connections and never answers opens the breaker, with
// the options of both client constructors (NewClient, NewResilientClient).
func TestHungRedisOpensTheBreakerForRequestStores(t *testing.T) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { ln.Close() })
	for _, contextTimeout := range []bool{true, false} {
		for name := range requestOps(nil, "") {
			label := name + "/connection timeout"
			if contextTimeout {
				label = name + "/context timeout"
			}
			t.Run(label, func(t *testing.T) {
				t.Parallel()
				rdb := redis.NewClient(&redis.Options{
					Addr: ln.Addr().String(), ReadTimeout: 600 * time.Millisecond, ContextTimeoutEnabled: contextTimeout,
				})
				t.Cleanup(func() { rdb.Close() })
				client := &Client{rdb: rdb, breaker: newCircuitBreaker(3, time.Hour)}
				op := requestOps(client, "test:hung:")[name]
				for i := 0; i < 3; i++ {
					ctx, cancel := context.WithTimeout(context.Background(), time.Millisecond)
					_ = op(ctx)
					cancel()
				}
				if !client.breaker.open() {
					t.Fatal("the breaker stayed closed on a hung Redis")
				}
			})
		}
	}
}
