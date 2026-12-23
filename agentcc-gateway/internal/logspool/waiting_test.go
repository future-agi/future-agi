package logspool

import (
	"context"
	"testing"
	"time"
)

// A batch that waited before a read of the recorded spend and waits no more after
// it may be counted in that read, unless it was dropped with its spend kept.
func TestOnlyADeliveredBatchCountsAsDelivered(t *testing.T) {
	ctx, now := context.Background(), time.Now().UTC()
	store, _ := testStore(t, "daily", 1<<20)
	put := func(id string) *Batch {
		b := batch(t, entry("org", id, 1, now))
		if _, _, err := store.Put(ctx, b); err != nil {
			t.Fatal(err)
		}
		return b
	}
	first, second, third := put("req-1"), put("req-2"), put("req-3")
	before, err := store.Waiting(ctx)
	if err != nil || len(before) != 3 {
		t.Fatalf("Waiting() = %v, %v, want three batches", before, err)
	}
	snapshot := func() *Raw {
		t.Helper()
		raw, err := store.Snapshot(ctx, testKey)
		if err != nil {
			t.Fatal(err)
		}
		return raw
	}
	want := func(when string, delivered bool, spend float64) {
		t.Helper()
		raw := snapshot()
		if got := raw.Delivered(before); got != delivered {
			t.Errorf("%s: Delivered() = %v, want %v", when, got, delivered)
		}
		if got := raw.Spend("daily", PeriodStart("daily", now)).Orgs["org"].TotalSpend; got != spend {
			t.Errorf("%s: spend %v, want %v", when, got, spend)
		}
	}
	want("nothing happened", false, 3)

	put("req-4")
	want("another batch waits", false, 4)

	lease, err := store.Acquire(ctx)
	if err != nil || lease == nil {
		t.Fatalf("no lease: %v", err)
	}
	if err := lease.Evict(ctx, first.ID); err != nil {
		t.Fatal(err)
	}
	want("one was dropped and its spend kept", false, 4)

	if err := lease.Delivered(ctx, second.ID); err != nil {
		t.Fatal(err)
	}
	want("one was delivered", true, 3)

	raw := snapshot()
	ids, err := store.Waiting(ctx)
	if err != nil || !raw.SameAs(ids, PeriodStart("daily", now)) {
		t.Errorf("SameAs(%v) = false with nothing changed (%v)", ids, err)
	}
	if err := lease.Delivered(ctx, third.ID); err != nil {
		t.Fatal(err)
	}
	if ids, _ = store.Waiting(ctx); raw.SameAs(ids, PeriodStart("daily", now)) {
		t.Error("SameAs() = true after another delivery")
	}
}

// A batch whose content is lost, as when Redis runs out of memory, never leaves
// the list by being delivered: it must not look delivered for ever.
func TestABatchThatLostItsContentIsNotDelivered(t *testing.T) {
	ctx := context.Background()
	store, rdb := testStore(t, "daily", 1<<20)
	b := batch(t, entry("org", "req-1", 1, time.Now().UTC()))
	if _, _, err := store.Put(ctx, b); err != nil {
		t.Fatal(err)
	}
	before, err := store.Waiting(ctx)
	if err != nil || len(before) != 1 {
		t.Fatalf("Waiting() = %v, %v, want one batch", before, err)
	}
	if err := rdb.Del(ctx, store.bKey()).Err(); err != nil {
		t.Fatal(err)
	}
	raw, err := store.Snapshot(ctx, testKey)
	if err != nil {
		t.Fatal(err)
	}
	if raw.Delivered(before) {
		t.Error("Delivered() = true for a batch that is still listed")
	}
}
