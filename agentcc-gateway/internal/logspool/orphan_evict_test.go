package logspool

import (
	"context"
	"encoding/json"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

func TestOrphanEvictionFoldsSpendAndClearsLeftovers(t *testing.T) {
	ctx := context.Background()
	now := time.Now().UTC()
	store, rdb := testStore(t, "daily", 4096)

	const orphanID = "orphan-batch-1"
	const orgID = "org-orphan"
	tombKey := "spend:daily:" + now.Format("2006-01-02") + ":" + orgID
	metaBytes, err := json.Marshal(map[string]any{
		"t": []map[string]any{
			{
				"k": tombKey,
				"f": "total",
				"c": 1.25,
				"e": now.Add(time.Hour).UnixMilli(),
			},
		},
	})
	if err != nil {
		t.Fatal(err)
	}

	// Seed an orphan: age index + meta + bytes counter exist, but batch payload in bKey is gone.
	if err := rdb.ZAdd(ctx, store.tKey(), redis.Z{Score: 1, Member: orphanID}).Err(); err != nil {
		t.Fatal(err)
	}
	if err := rdb.HSet(ctx, store.sKey(), orphanID, string(metaBytes)).Err(); err != nil {
		t.Fatal(err)
	}
	if err := rdb.Set(ctx, store.bytesKey(), 4000, 0).Err(); err != nil {
		t.Fatal(err)
	}

	// Trigger Put so total bytes (4000 + len(b)) exceeds maxBytes (4096) and putScript evicts oldest (orphanID).
	b := batch(t, entry("org-other", "req-new-1", 0.5, now))
	if _, _, err := store.Put(ctx, b); err != nil {
		t.Fatalf("Put: %v", err)
	}

	// Verify spend from orphan meta was folded into tombstones.
	got, err := rdb.HGet(ctx, store.tombPrefix()+tombKey, "total").Float64()
	if err != nil {
		t.Fatalf("expected folded tombstone spend, got err: %v", err)
	}
	if got != 1.25 {
		t.Fatalf("tombstone spend = %v, want 1.25", got)
	}

	// Verify no leftovers remain in tKey, sKey, or dKey for orphanID.
	if _, err := rdb.ZScore(ctx, store.tKey(), orphanID).Result(); err == nil {
		t.Fatalf("orphanID still present in age index")
	}
	if exists, err := rdb.HExists(ctx, store.sKey(), orphanID).Result(); err != nil || exists {
		t.Fatalf("orphanID meta leftover: exists=%v err=%v", exists, err)
	}
	if member, err := rdb.SIsMember(ctx, store.dKey(), orphanID).Result(); err != nil || member {
		t.Fatalf("orphanID delivered mark leftover: member=%v err=%v", member, err)
	}
}
