package logspool

import (
	"context"
	"encoding/json"
	"testing"
	"time"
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
