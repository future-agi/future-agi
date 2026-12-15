package redisstate

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

// Failures on a client made by WithOwnBreaker open only its own breaker, and
// closing it leaves the shared connection pool open for the original client.
func TestWithOwnBreaker_IsolatesFailuresAndSharesThePool(t *testing.T) {
	rdb := redis.NewClient(&redis.Options{Addr: "127.0.0.1:1"})
	base := &Client{rdb: rdb, breaker: newCircuitBreaker(3, time.Minute)}
	t.Cleanup(func() { _ = base.Close() })

	state := base.WithOwnBreaker()
	if state.Redis() != base.Redis() {
		t.Fatal("WithOwnBreaker made a new connection pool, want the original's")
	}
	if state.breaker == base.breaker {
		t.Fatal("WithOwnBreaker shares the original's breaker")
	}

	for i := 0; i < 3; i++ {
		_ = state.Do(func(redis.UniversalClient) error { return context.DeadlineExceeded })
	}
	if state.Available() {
		t.Fatal("state breaker still closed after 3 transport failures")
	}
	if err := state.Do(func(redis.UniversalClient) error { return nil }); !errors.Is(err, ErrCircuitOpen) {
		t.Fatalf("Do on the open state breaker = %v, want ErrCircuitOpen", err)
	}
	if !base.Available() {
		t.Fatal("state-store failures opened the original client's breaker")
	}

	if err := state.Close(); err != nil {
		t.Fatalf("state.Close() = %v", err)
	}
	if err := base.Close(); err != nil {
		t.Fatalf("base.Close() after state.Close() = %v, want nil: the shared pool was already closed", err)
	}
}

// A client made while the original's breaker is open (Redis down at boot)
// starts open too, so its callers still fail closed.
func TestWithOwnBreaker_StartsOpenWhenTheOriginalIsOpen(t *testing.T) {
	base := &Client{rdb: redis.NewClient(&redis.Options{Addr: "127.0.0.1:1"}), breaker: newCircuitBreaker(3, time.Minute)}
	t.Cleanup(func() { _ = base.Close() })
	base.breaker.openNow()

	if base.WithOwnBreaker().Available() {
		t.Fatal("WithOwnBreaker of an open client starts closed, want open")
	}
	if (*Client)(nil).WithOwnBreaker() != nil {
		t.Fatal("WithOwnBreaker of a nil client is not nil")
	}
}
