package credits

import (
	"context"
	"fmt"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

func TestOrgCreditSyncStoreRealRedisHoldSettleAndMonotonicPush(t *testing.T) {
	rdb := redis.NewClient(&redis.Options{Addr: "127.0.0.1:6379", DB: 14})
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	if err := rdb.Ping(ctx).Err(); err != nil {
		t.Skipf("local redis unavailable: %v", err)
	}
	defer rdb.Close()

	store := NewOrgCreditSyncStore(rdb)
	orgID := fmt.Sprintf("org-sync-test-%d", time.Now().UnixNano())
	defer rdb.Del(context.Background(), "credits:org:"+orgID, "credits:org:"+orgID+":holds")

	// Push v2 granted=$10, then stale v1 granted=$1 -> stale push ignored.
	snap, applied, err := store.ApplyGrantedPush(ctx, orgID, 10_000_000, 2)
	if err != nil || !applied || snap.AvailableMicros != 10_000_000 {
		t.Fatalf("ApplyGrantedPush v2 failed: snap=%+v applied=%v err=%v", snap, applied, err)
	}
	snap, applied, err = store.ApplyGrantedPush(ctx, orgID, 1_000_000, 1)
	if err != nil || applied || snap.GrantedMicros != 10_000_000 {
		t.Fatalf("stale v1 push should be ignored: snap=%+v applied=%v err=%v", snap, applied, err)
	}

	// Hold $6 -> available $4; second hold $5 fails.
	ok, snap := store.Hold(ctx, orgID, "h1", 6_000_000)
	if !ok || snap.AvailableMicros != 4_000_000 {
		t.Fatalf("Hold $6 failed: ok=%v snap=%+v", ok, snap)
	}
	ok, snap = store.Hold(ctx, orgID, "h2", 5_000_000)
	if ok {
		t.Fatalf("Hold $5 should fail when $4 available: ok=%v snap=%+v", ok, snap)
	}

	// Settle h1 for $3 -> spent=$3, held=$0, available=$7.
	snap = store.Settle(ctx, orgID, "h1", 3_000_000)
	if snap.SpentMicros != 3_000_000 || snap.HeldMicros != 0 || snap.AvailableMicros != 7_000_000 {
		t.Fatalf("Settle unexpected snapshot: %+v", snap)
	}
	// Duplicate settle must be idempotent (no double spend).
	snap = store.Settle(ctx, orgID, "h1", 3_000_000)
	if snap.SpentMicros != 3_000_000 || snap.HeldMicros != 0 || snap.AvailableMicros != 7_000_000 {
		t.Fatalf("Duplicate Settle double-counted: %+v", snap)
	}
	snap, err = store.Snapshot(ctx, orgID)
	if err != nil {
		t.Fatalf("Snapshot failed: %v", err)
	}
	if snap.SpentMicros != 3_000_000 || snap.HeldMicros != 0 || snap.AvailableMicros != 7_000_000 {
		t.Fatalf("unexpected snapshot after settle: %+v", snap)
	}
}
