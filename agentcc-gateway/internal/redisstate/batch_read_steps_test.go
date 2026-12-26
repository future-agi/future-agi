package redisstate

import (
	"bytes"
	"context"
	"errors"
	"testing"
)

func TestBatchStoreReadsLargeResultsInSteps(t *testing.T) {
	store, client, _ := newTestBatchStore(t)
	ctx, id := context.Background(), "batch-steps"
	createTestBatch(t, store, id, testBatchOrg)
	results := map[int][]byte{}
	for i, kib := range []int{400, 400, 400, 3 << 10, 1, 900} { // index 6 never ran
		results[i] = bytes.Repeat([]byte{byte('a' + i)}, kib<<10)
	}
	client.Redis().HSet(ctx, store.resultsKey(id), 0, results[0], 1, results[1], 2, results[2], 3, results[3], 4, results[4], 5, results[5])
	stored, found, err := store.Load(ctx, id)
	if err != nil || !found || len(stored.Results) != 0 {
		t.Fatalf("Load = %d results, found %v, %v", len(stored.Results), found, err)
	}

	read, starts := map[int][]byte{}, []int{}
	for from := 0; from < 7; {
		starts = append(starts, from)
		part, next, err := stored.ResultsFrom(ctx, from, 7)
		if err != nil {
			t.Fatal(err)
		}
		size := 0
		for index, result := range part {
			size, read[index] = size+len(result), result
		}
		if size > 1<<20 && len(part) > 1 {
			t.Errorf("the step from %d read %d results of %d bytes", from, len(part), size)
		}
		from = next
	}
	if len(starts) != 4 || len(read) != len(results) {
		t.Errorf("read %d results in steps from %v, want %d results in 4 steps", len(read), starts, len(results))
	}
	for index, want := range results {
		if !bytes.Equal(read[index], want) {
			t.Errorf("result %d differs from the stored one", index)
		}
	}

	for _, gone := range []string{store.resultsKey(id), store.recordKey(id)} {
		client.Redis().Del(ctx, gone)
		if part, _, err := stored.ResultsFrom(ctx, 2, 7); err == nil {
			t.Errorf("without %s a later step read %d results and no error", gone, len(part))
		}
	}
	if client.breaker.failures.Load() != 0 {
		t.Error("a batch that is gone counted as a failure of Redis")
	}
}

// The circuit stays open for longer than an owner goes without a renewal.
func TestBatchStoreRenewsALeaseWhileTheCircuitIsOpen(t *testing.T) {
	store, client, _ := newTestBatchStore(t)
	createTestBatch(t, store, "batch-open", testBatchOrg)
	client.breaker.openNow()
	if _, _, err := store.Load(context.Background(), "batch-open"); !errors.Is(err, ErrCircuitOpen) {
		t.Fatalf("Load = %v, want an open circuit", err)
	}
	held, _, err := store.Renew(context.Background(), "batch-open", testBatchOrg, testBatchOwner, testBatchLease, testBatchTTL)
	if err != nil || !held {
		t.Errorf("Renew = held %v, %v; want held", held, err)
	}
	if client.Available() {
		t.Error("the renewal closed the circuit")
	}
}
