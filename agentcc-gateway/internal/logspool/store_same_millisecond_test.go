package logspool

import (
	"context"
	"encoding/json"
	"errors"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

// Batch ids are random, and batches spooled in the same millisecond share a
// score, so each round draws a new pair: a Put that depends on the pair's id
// order fails within a few rounds.
const sameMillisecondRounds = 40

// A Put over the spool's size evicts the older batch even when both were
// spooled in the same millisecond; the evicted spend stays as a tombstone.
func TestPutEvictsAnOlderBatchSpooledInTheSameMillisecond(t *testing.T) {
	ctx := context.Background()
	for i := 0; i < sameMillisecondRounds; i++ {
		now := time.Now()
		first, _, err := NewBatch(testKey, now, []json.RawMessage{entry("org-a", "req-1", 1.5, now)}, nil)
		if err != nil {
			t.Fatal(err)
		}
		second, _, err := NewBatch(testKey, now, []json.RawMessage{entry("org-a", "req-2", 2.0, now)}, nil)
		if err != nil {
			t.Fatal(err)
		}
		raw, _ := json.Marshal(first)
		s, _ := testStore(t, "monthly", int64(len(raw))+64)

		if n, err := s.Put(ctx, first); err != nil || n != 0 {
			t.Fatalf("round %d: first Put = %d, %v", i, n, err)
		}
		if n, err := s.Put(ctx, second); err != nil || n != 1 {
			t.Fatalf("round %d: second Put evicted %d (%v), want 1 (ids %s, %s)", i, n, err, first.ID, second.ID)
		}
		if got := total(spendOf(t, s, "monthly"), "org-a"); got != 3.5 {
			t.Fatalf("round %d: spool spend = %v, want 3.5", i, got)
		}
	}
}

// A batch id left in the spool's age index without its batch (lost to a
// partial write or to Redis evicting keys) does not stop a Put: the Put drops
// it from the index, evicts the next-oldest batch and returns.
func TestPutPassesABatchListedWithoutItsData(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	now := time.Now()
	older, _, err := NewBatch(testKey, now, []json.RawMessage{entry("org-a", "req-1", 1.5, now)}, nil)
	if err != nil {
		t.Fatal(err)
	}
	newer, _, err := NewBatch(testKey, now.Add(time.Second), []json.RawMessage{entry("org-a", "req-2", 2.0, now)}, nil)
	if err != nil {
		t.Fatal(err)
	}
	raw, _ := json.Marshal(older)
	s, rdb := testStore(t, "monthly", int64(len(raw))+64)
	if n, err := s.Put(ctx, older); err != nil || n != 0 {
		t.Fatalf("first Put = %d, %v", n, err)
	}
	const orphan = "batch-without-data"
	if err := rdb.ZAdd(ctx, s.tKey(), redis.Z{Score: 1, Member: orphan}).Err(); err != nil {
		t.Fatal(err)
	}

	n, err := s.Put(ctx, newer)

	if err != nil || n != 1 {
		t.Fatalf("Put with an orphaned id = %d, %v; want 1 eviction and no error", n, err)
	}
	if _, err := rdb.ZScore(ctx, s.tKey(), orphan).Result(); !errors.Is(err, redis.Nil) {
		t.Fatalf("orphaned id still indexed (%v)", err)
	}
	if got := total(spendOf(t, s, "monthly"), "org-a"); got != 3.5 {
		t.Fatalf("spool spend = %v, want 3.5", got)
	}
}
