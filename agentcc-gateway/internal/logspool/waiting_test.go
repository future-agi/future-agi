package logspool

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"slices"
	"strconv"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
)

// A batch that waited before a read of the recorded spend and waits no more after
// it may be counted in that read, unless it was dropped with its spend kept.
func TestOnlyADeliveredBatchCountsAsDelivered(t *testing.T) {
	ctx, now := context.Background(), time.Now().UTC()
	store, _ := testStore(t, "daily", 1<<20)
	put := func(id string) *Batch {
		b := batch(t, entry("org", id, 1, now))
		if _, err := store.Put(ctx, b); err != nil {
			t.Fatal(err)
		}
		return b
	}
	first, second, _ := put("req-1"), put("req-2"), put("req-3")
	before, err := store.Waiting(ctx)
	if err != nil || len(before) != 3 {
		t.Fatalf("Waiting() = %v, %v, want three batches", before, err)
	}
	var last *Raw
	want := func(when string, delivered bool, spend float64) {
		t.Helper()
		raw, err := store.Snapshot(ctx, last, testKey)
		if err != nil {
			t.Fatal(err)
		}
		last = raw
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
}

// redisHook sees each command before it runs, also those that are sent together.
type redisHook func(cmd redis.Cmder)

func (redisHook) DialHook(next redis.DialHook) redis.DialHook { return next }
func (h redisHook) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return func(ctx context.Context, cmds []redis.Cmder) error {
		for _, cmd := range cmds {
			h(cmd)
		}
		return next(ctx, cmds)
	}
}
func (h redisHook) ProcessHook(next redis.ProcessHook) redis.ProcessHook {
	return func(ctx context.Context, cmd redis.Cmder) error {
		h(cmd)
		return next(ctx, cmd)
	}
}

// The waiting logs can take as much memory as the spool, and each org's own read
// asks for their spend: a batch is read once, and few at a time.
func TestSnapshotReadsEachBatchOnceAndFewAtATime(t *testing.T) {
	ctx, now := context.Background(), time.Now().UTC()
	store, rdb := testStore(t, "daily", 1<<20)
	put := func(n int) {
		for i := range n {
			if _, err := store.Put(ctx, batch(t, entry("org-"+strconv.Itoa(i%2), rand.Text(), 1, now))); err != nil {
				t.Fatal(err)
			}
		}
	}
	read := map[string]int{}
	rdb.AddHook(redisHook(func(cmd redis.Cmder) {
		if args := cmd.Args(); cmd.Name() == "hmget" && args[1] == store.bKey() {
			if len(args)-2 > snapshotBatches {
				t.Errorf("%d batches are read at once", len(args)-2)
			}
			for _, id := range args[2:] {
				read[id.(string)]++
			}
		}
	}))
	var last *Raw
	for _, step := range []struct{ put, all int }{{10, 10}, {0, 10}, {2, 12}} {
		put(step.put)
		raw, err := store.Snapshot(ctx, last, testKey)
		if err != nil {
			t.Fatal(err)
		}
		last = raw
		start := PeriodStart("daily", now)
		if got := raw.Spend("daily", start); got.Orgs["org-0"].TotalSpend != float64(step.all/2) || len(got.Orgs) != 2 {
			t.Errorf("with %d batches the spend is %v", step.all, got.Orgs)
		}
		if got, _ := raw.Parts("org-1", "daily", start); got.Orgs["org-1"].TotalSpend != float64(step.all/2) || len(got.Orgs) != 1 {
			t.Errorf("with %d batches the spend of one org is %v", step.all, got.Orgs)
		}
	}
	for id, n := range read {
		if n != 1 {
			t.Errorf("batch %s was read %d times", id, n)
		}
	}
	if len(read) != 12 {
		t.Errorf("%d batches were read, want 12", len(read))
	}
}

// Batches leave the spool also while Snapshot reads them.
func TestABatchThatLeavesDuringTheSnapshotCountsOnce(t *testing.T) {
	for name, tc := range map[string]struct {
		leave     func(Lease, context.Context, string) error
		delivered bool
		spend     float64
	}{
		"dropped, its spend is kept": {Lease.Evict, false, 6},
		"delivered":                  {Lease.Delivered, true, 5},
	} {
		for _, which := range []int{0, 5} { // read before that, or not yet
			t.Run(name+" "+strconv.Itoa(which), func(t *testing.T) {
				ctx, now := context.Background(), time.Now().UTC()
				store, rdb := testStore(t, "daily", 1<<20)
				var ids []string
				for i := range 6 {
					b := batch(t, entry("org", strconv.Itoa(i), 1, now))
					b.SpooledAt = now.Add(time.Duration(i) * time.Second)
					b.Seal(testKey)
					if _, err := store.Put(ctx, b); err != nil {
						t.Fatal(err)
					}
					ids = append(ids, b.ID)
				}
				lease, err := store.Acquire(ctx)
				if err != nil || lease == nil {
					t.Fatalf("no lease: %v", err)
				}
				reads := 0
				rdb.AddHook(redisHook(func(cmd redis.Cmder) {
					if cmd.Name() == "hmget" && cmd.Args()[1] == store.bKey() {
						if reads++; reads == 2 {
							if err := tc.leave(lease, ctx, ids[which]); err != nil {
								t.Error(err)
							}
						}
					}
				}))
				before, err := store.Waiting(ctx)
				if err != nil {
					t.Fatal(err)
				}
				raw, err := store.Snapshot(ctx, nil, testKey)
				if err != nil {
					t.Fatal(err)
				}
				if got := raw.Delivered(before); got != tc.delivered {
					t.Errorf("Delivered() = %v, want %v", got, tc.delivered)
				}
				if got := raw.Spend("daily", PeriodStart("daily", now)).Orgs["org"].TotalSpend; got != tc.spend {
					t.Errorf("spend %v, want %v", got, tc.spend)
				}
			})
		}
	}
}

// A batch whose content is lost, as when Redis runs out of memory, never leaves
// the list by being delivered: it must not look delivered for ever.
func TestABatchThatLostItsContentIsNotDelivered(t *testing.T) {
	ctx := context.Background()
	store, rdb := testStore(t, "daily", 1<<20)
	b := batch(t, entry("org", "req-1", 1, time.Now().UTC()))
	if _, err := store.Put(ctx, b); err != nil {
		t.Fatal(err)
	}
	before, err := store.Waiting(ctx)
	if err != nil || len(before) != 1 {
		t.Fatalf("Waiting() = %v, %v, want one batch", before, err)
	}
	if err := rdb.Del(ctx, store.bKey()).Err(); err != nil {
		t.Fatal(err)
	}
	raw, err := store.Snapshot(ctx, nil, testKey)
	if err != nil {
		t.Fatal(err)
	}
	if raw.Delivered(before) {
		t.Error("Delivered() = true for a batch that is still listed")
	}
}

// A budget that is corrected later needs to know whose logs are gone.
func TestAPutTellsWhoseBatchesItDropped(t *testing.T) {
	ctx := context.Background()
	first := batch(t, entry("org-a", "req-1", 1, time.Now()), entry("org-a", "req-2", 1, time.Now()), entry("org-b", "req-3", 1, time.Now()))
	raw, err := json.Marshal(first)
	if err != nil {
		t.Fatal(err)
	}
	inRedis, _ := testStore(t, "monthly", int64(len(raw))+64)
	inFolder, _ := openSpool(t, t.TempDir(), 16<<10)
	for name, s := range map[string]Spool{"Redis": inRedis, "folder": inFolder} {
		t.Run(name, func(t *testing.T) {
			var gone Evicted
			for i := 0; gone.Batches == 0; i++ {
				b := first
				if i > 0 {
					b = batch(t, entry("org-c", "req-c-"+strconv.Itoa(i), 1, time.Now()))
				}
				if gone, err = s.Put(ctx, b); err != nil || i > 100 {
					t.Fatalf("batch %d: %+v, %v", i, gone, err)
				}
			}
			// In the folder what is kept of their spend can take the room of one more.
			if gone.Records != 2+gone.Batches || gone.Unread != 0 || !slices.Contains(gone.Orgs, "org-a") || !slices.Contains(gone.Orgs, "org-b") ||
				slices.Contains(gone.Orgs, "org-c") != (gone.Batches > 1) {
				t.Errorf("dropped %+v, want the 3 logs of org-a and org-b first", gone)
			}
		})
	}
}

// Each gateway on one Redis sees whose logs any of them has dropped.
func TestEveryGatewaySeesWhoseLogsWereDropped(t *testing.T) {
	ctx, now := context.Background(), time.Now()
	a, rdb := testStore(t, "monthly", 1<<20)
	b := *a // another gateway
	put := func(orgs ...string) string {
		var entries []json.RawMessage
		for _, org := range orgs {
			entries = append(entries, entry(org, rand.Text(), 1, now))
		}
		one := batch(t, entries...)
		if _, err := b.Put(ctx, one); err != nil {
			t.Fatal(err)
		}
		return one.ID
	}
	lease := func() Lease {
		l, err := b.Acquire(ctx)
		if err != nil || l == nil {
			t.Fatalf("no lease: %v", err)
		}
		return l
	}
	for _, tc := range []struct {
		name string
		do   func() error
		lost []string // of org-a, org-b and org-c
	}{
		{"nothing", func() error { put("org-a"); return nil }, nil},
		{"delivered", func() error { l := lease(); defer l.Release(ctx); return l.Delivered(ctx, put("org-a")) }, nil},
		{"too old", func() error { l := lease(); defer l.Release(ctx); return l.Evict(ctx, put("org-a", "org-b")) }, []string{"org-a", "org-b"}},
		{"damaged", func() error { l := lease(); defer l.Release(ctx); return l.Drop(ctx, put("org-a")) }, []string{"org-a", "org-b", "org-c"}},
		{"malformed", func() error {
			_, err := b.KeepRefused(ctx, []json.RawMessage{entry("org-c", "r", 1, now)})
			return err
		}, []string{"org-c"}},
	} {
		before, err := a.Snapshot(ctx, nil, testKey)
		if err == nil {
			err = tc.do()
		}
		if err != nil {
			t.Fatal(tc.name, err)
		}
		after, err := a.Snapshot(ctx, before, testKey)
		if err != nil {
			t.Fatal(tc.name, err)
		}
		var lost []string
		for _, org := range []string{"org-a", "org-b", "org-c"} {
			if before.LostOf(org) != after.LostOf(org) {
				lost = append(lost, org)
			}
		}
		if !slices.Equal(lost, tc.lost) {
			t.Errorf("%s: logs of %v are lost, want %v", tc.name, lost, tc.lost)
		}
	}
	if ttl := rdb.TTL(ctx, a.tombPrefix()+"lost").Val(); ttl <= 0 {
		t.Errorf("the note is kept for ever (%v)", ttl)
	}
}
