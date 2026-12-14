package budget

import (
	"context"
	"fmt"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

func testRedisClientOrSkip(t *testing.T) *redis.Client {
	t.Helper()
	rdb := redis.NewClient(&redis.Options{Addr: "127.0.0.1:6379", DB: 14})
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	if err := rdb.Ping(ctx).Err(); err != nil {
		t.Skipf("local redis unavailable: %v", err)
	}
	t.Cleanup(func() { _ = rdb.Close() })
	return rdb
}

func TestSharedBudgetHoldStoreMultiReplicaAndIdempotentRelease(t *testing.T) {
	rdb := testRedisClientOrSkip(t)
	ctx := context.Background()
	orgID := fmt.Sprintf("regression-org-%d", time.Now().UnixNano())
	period := "2026-12"
	replicaA := NewSharedBudgetHoldStore(rdb)
	replicaB := NewSharedBudgetHoldStore(rdb)

	// Replica A holds $7 of a $10 cap.
	ok, err := replicaA.AcquireHold(ctx, orgID, period, "hold-1", 7.0, 10.0, 30*time.Second)
	if err != nil || !ok {
		t.Fatalf("replicaA AcquireHold failed: ok=%v err=%v", ok, err)
	}

	// Replica B attempts $4 against the same $10 cap -> MUST be denied (7+4 > 10).
	ok, err = replicaB.AcquireHold(ctx, orgID, period, "hold-2", 4.0, 10.0, 30*time.Second)
	if err != nil {
		t.Fatalf("replicaB AcquireHold error: %v", err)
	}
	if ok {
		t.Fatalf("expected replicaB AcquireHold($4) to be denied when $7 is already held on $10 cap")
	}

	// Replica B settles hold-1 for $6, then retries ReleaseHold (idempotent!).
	if err := replicaB.ReleaseHold(ctx, orgID, period, "hold-1", 6.0); err != nil {
		t.Fatalf("ReleaseHold first call failed: %v", err)
	}
	if err := replicaB.ReleaseHold(ctx, orgID, period, "hold-1", 6.0); err != nil {
		t.Fatalf("ReleaseHold duplicate call failed: %v", err)
	}

	// Spent must be $6 (NOT $12!), so $4 new hold now fits within $10 cap.
	spent, err := replicaA.GetSpent(ctx, orgID, period)
	if err != nil {
		t.Fatalf("GetSpent failed: %v", err)
	}
	if spent < 5.99 || spent > 6.01 {
		t.Fatalf("expected spent=6.0 after idempotent ReleaseHold, got %v", spent)
	}
	ok, err = replicaA.AcquireHold(ctx, orgID, period, "hold-3", 4.0, 10.0, 30*time.Second)
	if err != nil || !ok {
		t.Fatalf("expected $4 hold after idempotent $6 settle to succeed: ok=%v err=%v", ok, err)
	}

	// Short TTL hold expires cleanly without leaking into long-lived holds.
	orgTTL := fmt.Sprintf("regression-ttl-%d", time.Now().UnixNano())
	ok, err = replicaA.AcquireHold(ctx, orgTTL, period, "short", 8.0, 10.0, 1*time.Second)
	if err != nil || !ok {
		t.Fatalf("short hold failed: ok=%v err=%v", ok, err)
	}
	time.Sleep(1200 * time.Millisecond)
	ok, err = replicaB.AcquireHold(ctx, orgTTL, period, "after-expiry", 8.0, 10.0, 30*time.Second)
	if err != nil || !ok {
		t.Fatalf("expected expired hold to be purged automatically: ok=%v err=%v", ok, err)
	}
}
