package batch

import (
	"context"
	"os"
	"testing"
	"time"
)

func TestAFinishedBatchSaysUntilWhenItIsKept(t *testing.T) {
	p := NewProcessor(successHandler, WithRetention(72*time.Hour))
	defer p.Stop()
	b, err := p.SubmitFor(makeRequests(1), 1, "", sharedCaller)
	if err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the batch to finish", func() bool { return b.GetCompletedAt() != nil })

	rows, err := p.ListFor(sharedOrg)
	if err != nil || len(rows) != 1 {
		t.Fatalf("ListFor = %+v, %v", rows, err)
	}
	snapshot := b.Snapshot()
	for where, at := range map[string]*time.Time{"get": snapshot.ExpiresAt, "the listing": rows[0].ExpiresAt} {
		if at == nil || at.Sub(*snapshot.CompletedAt) != 72*time.Hour {
			t.Fatalf("%s: completed %v, expires %v; want 72h later", where, snapshot.CompletedAt, at)
		}
	}
	p.evictExpiredLocal(snapshot.ExpiresAt.Add(-time.Second))
	if _, err := p.GetFor(b.ID, sharedOrg); err != nil {
		t.Fatalf("a second before it expires: %v", err)
	}
	p.evictExpiredLocal(snapshot.ExpiresAt.Add(time.Second))
	if _, err := p.GetFor(b.ID, sharedOrg); err != ErrNotFound {
		t.Fatalf("a second after: %v, want ErrNotFound", err)
	}
}

func TestARunningBatchHasNoExpiry(t *testing.T) {
	gate := newItemGate()
	p := NewProcessor(gate.run)
	defer p.Stop()
	b, err := p.SubmitFor(makeRequests(1), 1, "", sharedCaller)
	if err != nil {
		t.Fatal(err)
	}
	gate.awaitArrival(t, "the item")
	if at := b.Snapshot().ExpiresAt; at != nil {
		t.Fatalf("a running batch expires at %v", at)
	}
	gate.letOneThrough(t)
	waitFor(t, "the batch to finish", func() bool { return b.GetCompletedAt() != nil })
}

// The owner's memory does not hold a batch as long as the store does.
func TestASharedBatchLeavesTheOwnersMemoryBeforeTheStore(t *testing.T) {
	store := newMemStore()
	owner := newSharedReplica(t, store, "a", successHandler, nil, WithRetention(72*time.Hour))
	other := newSharedReplica(t, store, "b", successHandler, nil)
	b := submitShared(t, owner, 1)
	store.await(t, "the owner's final write", isSave("a", true))
	want := marshalledShared(t, readShared(t, other, b.ID).Snapshot())

	owner.evictExpiredLocal(b.GetCompletedAt().Add(maxLocalCopyAge + time.Second))
	if _, ok := owner.Get(b.ID); ok {
		t.Fatal("the owner still holds the batch in memory")
	}
	if got := marshalledShared(t, readShared(t, owner, b.ID).Snapshot()); got != want {
		t.Fatalf("read from the store:\n%s\nwant\n%s", got, want)
	}
}

func TestABatchThatLostItsOwnerSaysUntilWhenItIsKept(t *testing.T) {
	store := newMemStore()
	gate := newItemGate()
	owner := newSharedReplica(t, store, "a", gate.run, nil, WithRetention(72*time.Hour))
	other := newSharedReplica(t, store, "b", successHandler, nil)
	b := submitShared(t, owner, 1)
	gate.awaitArrival(t, "the item")
	stopNow(t, owner)
	store.await(t, "the owner's final write", isSave("a", true))
	read := readShared(t, other, b.ID).Snapshot()
	if read.ErrorCode != OwnerLost || read.ExpiresAt == nil || time.Until(*read.ExpiresAt) < 71*time.Hour {
		t.Fatalf("status %s %s, expires %v; want owner_lost and about 72h from now", read.Status, read.ErrorCode, read.ExpiresAt)
	}
}

// The lease runs out while the owner still works: its next write stores the
// batch as lost, before its last items have ended.
func TestABatchThatLostItsLeaseSaysUntilWhenItIsKept(t *testing.T) {
	store := newMemStore()
	gate := newItemGate()
	owner := newSharedReplica(t, store, "a", gate.run, nil, WithRetention(72*time.Hour))
	other := newSharedReplica(t, store, "b", successHandler, nil)
	b := submitShared(t, owner, 1)
	gate.awaitArrival(t, "the item")
	store.expireLease(b.ID)
	if err := owner.publish(b, nil, false); err != nil {
		t.Fatal(err)
	}
	read := readShared(t, other, b.ID).Snapshot()
	if read.Status != "failed" || read.ErrorCode != OwnerLost || read.ExpiresAt == nil || time.Until(*read.ExpiresAt) < 71*time.Hour {
		t.Fatalf("status %s %s, expires %v; want failed, owner_lost and about 72h from now", read.Status, read.ErrorCode, read.ExpiresAt)
	}
}

func TestAReplicatedBatchExpiresWithItsKeys(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR unset")
	}
	store, client := newRedisTestStore(t, addr)
	ctx := context.Background()
	p := replicaReapingEvery(t, successHandler, store, time.Hour)
	WithRetention(72 * time.Hour)(p)
	b, err := p.SubmitWithKey(ctx, testOwner, "order-11", namedRequests(1), 1)
	if err != nil {
		t.Fatal(err)
	}
	read := waitDone(t, p, b.ID).Snapshot()
	rows, err := p.ListFor(testOwner)
	if err != nil || len(rows) != 1 {
		t.Fatalf("ListFor = %+v, %v", rows, err)
	}
	keys := time.Now().Add(client.Redis().PTTL(ctx, store.key(b.ID, "meta")).Val())
	for where, at := range map[string]*time.Time{"get": read.ExpiresAt, "the listing": rows[0].ExpiresAt} {
		if at == nil || at.Sub(keys).Abs() > 5*time.Second {
			t.Fatalf("%s: expires %v, its keys %v", where, at, keys)
		}
	}
	// A batch that ended on an earlier version.
	if err := client.Redis().HDel(ctx, store.key(b.ID, "meta"), "kept_ms").Err(); err != nil {
		t.Fatal(err)
	}
	if m, err := store.Meta(ctx, b.ID); err != nil || m.CompletedAt == nil || m.ExpiresAt != nil {
		t.Fatalf("Meta = %+v, %v; want no expiry", m, err)
	}
}
