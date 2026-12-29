package trajectory

import (
	"context"
	"fmt"
	"os"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
)

// budgetTestDB is the Redis the budget proofs run against.
type budgetTestDB struct {
	r *redis.Client
	// probe is the stores' memory probe: nil (the default INFO probe) on a
	// real Redis, a fixed sample on miniredis, which has no INFO memory.
	probe func(context.Context) (int64, int64, error)
	// real is true on a real Redis server.
	real bool
}

// memoryUsage is MEMORY USAGE of key: exact (SAMPLES 0) on a real Redis.
// miniredis rejects any SAMPLES argument and reports its own, smaller sizes.
func (db budgetTestDB) memoryUsage(ctx context.Context, key string) (int64, error) {
	if db.real {
		return db.r.MemoryUsage(ctx, key, 0).Result()
	}
	return db.r.MemoryUsage(ctx, key).Result()
}

// budgetDB runs the proofs on miniredis, so they run in every `go test ./...`
// (the CI unit job). With SEEN_BUDGET_TEST_REDIS set to a disposable loopback
// Redis they run on its DB 12 instead, where MEMORY USAGE is Redis's own
// accounting. Use only an isolated disposable DB. Never flush a DB or change
// server config.
func budgetDB(t *testing.T) (budgetTestDB, context.Context) {
	t.Helper()
	ctx := context.Background()
	addr := os.Getenv("SEEN_BUDGET_TEST_REDIS")
	if addr == "" {
		mr := miniredis.RunT(t)
		r := redis.NewClient(&redis.Options{Addr: mr.Addr()})
		t.Cleanup(func() { _ = r.Close() })
		return budgetTestDB{r: r, probe: seenTestMemoryProbe}, ctx
	}
	if !strings.HasPrefix(addr, "127.0.0.1:") {
		t.Fatal("loopback required")
	}
	r := redis.NewClient(&redis.Options{Addr: addr, DB: 12})
	n, err := r.DBSize(ctx).Result()
	if err != nil || n != 0 {
		t.Fatalf("need empty test DB 12: size %d err %v", n, err)
	}
	t.Cleanup(func() {
		keys, e := r.Keys(ctx, "*").Result()
		if e == nil && len(keys) > 0 {
			r.Del(ctx, keys...)
		}
		r.Close()
	})
	return budgetTestDB{r: r, real: true}, ctx
}

func TestBudgetExpiredBatch(t *testing.T) {
	db, ctx := budgetDB(t)
	r := db.r
	s := NewSeenStoreWithOptions(r, SeenOptions{RedisMaxFraction: -1, MemoryProbe: db.probe})
	s.Commit(ctx, []Item{{ProjectID: seenV2Pid, ScopeID: "s", ItemHash: "a"}, {ProjectID: seenV2Pid, ScopeID: "s", ItemHash: "b"}}, SeenStamp{At: time.Unix(100, 0)})
	if ks := r.Keys(ctx, seenKeyPrefix+"*").Val(); len(ks) != 0 {
		t.Fatalf("expired multi-field batch recreated %v (TTL %v)", ks, r.TTL(ctx, ks[0]).Val())
	}
	if st := s.Stats(); st.BudgetSkips == 0 || st.RedisErrors != 0 {
		t.Fatalf("expired batch must be refused by admission, not fail: %+v", st)
	}
	// Positive control: the same store admits a current commit, so the
	// refusal above is the expiry check, not a store that writes nothing.
	s.Commit(ctx, []Item{{ProjectID: seenV2Pid, ScopeID: "s", ItemHash: "c"}}, SeenStamp{})
	ks := r.Keys(ctx, seenKeyPrefix+"*").Val()
	if len(ks) != 1 || r.HGet(ctx, ks[0], "c").Val() != SeenAnyCommitter || r.TTL(ctx, ks[0]).Val() <= 0 {
		t.Fatalf("current commit not admitted: keys %v", ks)
	}
	if st := s.Stats(); st.RedisErrors != 0 {
		t.Fatalf("control commit failed: %+v", st)
	}
}

func TestBudgetAttribution(t *testing.T) {
	db, ctx := budgetDB(t)
	r := db.r
	const capBytes = 64 << 10
	opts := SeenOptions{RedisMaxBytes: capBytes, RedisMaxFraction: -1, MemoryProbe: db.probe}
	a := NewSeenStoreWithOptions(r, opts)
	b := NewSeenStoreWithOptions(r, opts)
	item := func(i int) Item { return Item{ProjectID: seenV2Pid, ScopeID: "s", ItemHash: fmt.Sprintf("%032x", i)} }
	count := func() int64 {
		var n int64
		for _, k := range r.Keys(ctx, seenKeyPrefix+"*").Val() {
			n += r.HLen(ctx, k).Val()
		}
		return n
	}
	a.MarkCommitted(ctx, []Item{item(0)})
	before := count()
	// Return the data plane to the identical empty state; start with identical
	// empty store state and change only unrelated occupancy before replay.
	for _, key := range r.Keys(ctx, seenKeyPrefix+"*").Val() {
		if err := r.Del(ctx, key).Err(); err != nil {
			t.Fatal(err)
		}
	}
	if err := r.Del(ctx, seenBudgetKey, seenBudgetWitness, SeenEpochKey).Err(); err != nil {
		t.Fatal(err)
	}
	if err := r.Set(ctx, "unrelated", strings.Repeat("x", 2<<20), 0).Err(); err != nil {
		t.Fatal(err)
	}
	b.MarkCommitted(ctx, []Item{item(0)})
	if before != 1 || count() != before {
		t.Fatalf("below store cap, before/after unrelated occupancy: %d/%d admitted", before, count())
	}
	var wg sync.WaitGroup
	for j, s := range []*SeenStore{a, b} {
		wg.Add(1)
		go func() {
			defer wg.Done()
			var batch []Item
			for i := 0; i < 1024; i++ {
				batch = append(batch, item(2+1024*j+i))
			}
			s.MarkCommitted(ctx, batch)
		}()
	}
	wg.Wait()
	n := count()
	if n <= 2 || n >= 2050 || a.Stats().BudgetSkips+b.Stats().BudgetSkips == 0 {
		t.Fatalf("own growth not limited: n=%d", n)
	}
	// On miniredis MEMORY USAGE is miniredis's own estimate, smaller than
	// Redis's; the exact attribution proof needs SEEN_BUDGET_TEST_REDIS.
	var measured int64
	for _, k := range r.Keys(ctx, "traj:*").Val() {
		n, err := db.memoryUsage(ctx, k)
		if err != nil || n <= 0 {
			t.Fatalf("MEMORY USAGE %s = %d, %v", k, n, err)
		}
		measured += n
	}
	if measured > capBytes {
		t.Fatalf("attributable MEMORY USAGE %d exceeds %d", measured, capBytes)
	}
	reserved, err := r.Get(ctx, seenBudgetWitness).Int64()
	if err != nil {
		t.Fatal(err)
	}
	t.Logf("admitted %d entries; field+key reservations=%d attributable MEMORY USAGE=%d cap=%d", n, reserved, measured, capBytes)
}

func TestBudgetLifetime(t *testing.T) {
	env := newSeenV2Env(t)
	ctx := context.Background()
	opts := SeenOptions{RedisMaxBytes: 1 << 20, RedisMaxFraction: -1}
	items := seenV2Items(seenV2Pid)
	s := env.store(opts)
	s.MarkCommitted(ctx, items)
	reserved := func() int64 {
		n, err := env.rdb.Get(ctx, seenBudgetWitness).Int64()
		if err != nil {
			t.Fatal(err)
		}
		return n
	}
	original := reserved()
	if original == 0 || len(env.seenKeys()) != 2 {
		t.Fatal("not admitted")
	}
	env.store(opts).MarkCommitted(ctx, items)
	if reserved() != original {
		t.Fatal("new collector double-reserved retry")
	}
	if _, err := s.EraseProject(ctx, seenV2Pid); err != nil {
		t.Fatal(err)
	}
	if len(env.seenKeys()) != 0 || reserved() != original {
		t.Fatal("erase did not leave only conservative anonymous reservations")
	}
	s.MarkCommitted(ctx, items)
	if reserved() != 2*original {
		t.Fatal("recreation must reserve before writing")
	}
	env.advance(6 * 24 * time.Hour)
	s.MarkCommitted(ctx, items)
	if reserved() != original {
		t.Fatalf("expired reservation not reclaimed: %d vs %d", reserved(), original)
	}
	env.mr.Del(seenBudgetKey)
	s.MarkCommitted(ctx, seenV2Items(seenV2Pid2))
	if len(env.seenKeys()) != 2 || s.RedisErrors() == 0 {
		t.Fatal("incomplete ledger must deny shared writes")
	}
	env.mr.Del(seenBudgetWitness)
	s.MarkCommitted(ctx, seenV2Items(seenV2Pid2))
	if len(env.seenKeys()) != 2 {
		t.Fatal("lost ledger and witness with surviving epoch must not bootstrap")
	}
}

// The cap refuses a shared write once the reservations reach it, and admits
// the same write again once the UTC day that released the first reservation
// has begun. The store clock and Redis TIME (which reserve uses) both move.
func TestBudgetCapRefusesThenReadmitsAfterExpiryDay(t *testing.T) {
	env := newSeenV2Env(t)
	ctx := context.Background()
	x := Item{ProjectID: seenV2Pid, ScopeID: seenV2Sess, ItemHash: seenV2HashA}
	y := Item{ProjectID: seenV2Pid, ScopeID: seenV2Sess, ItemHash: seenV2HashB}

	// Create the epoch and the empty ledger, then size the cap from the
	// admission formula in reserve: 2048 plus MEMORY USAGE of the epoch key
	// as fixed overhead, 256 + 2*(field+value) per field, 512 + 2*len(key)
	// per new key. The cap admits x (a new key) with 100 bytes to spare, less
	// than the 352 bytes y's field costs in the same key.
	env.pod().Check(ctx, []Item{x}, seenV2TokA)
	em, err := env.rdb.MemoryUsage(ctx, SeenEpochKey).Result()
	if err != nil || em <= 0 {
		t.Fatalf("MEMORY USAGE %s = %d, %v", SeenEpochKey, em, err)
	}
	keyCost := func(key string) int64 { return 512 + 2*int64(len(key)) }
	fieldCost := int64(256 + 2*(len(seenV2HashA)+len(seenV2TokA)))
	g := seenGen(seenV2T0, seenV2Rlen)
	key := seenKey(seenV2Pid, env.epoch(), seenV2Sess, g, seenV2Rlen)
	first := fieldCost + keyCost(key)
	s := env.store(SeenOptions{RedisMaxBytes: 2048 + em + first + 100, RedisMaxFraction: -1})
	witness := func() int64 {
		t.Helper()
		n, err := env.rdb.Get(ctx, seenBudgetWitness).Int64()
		if err != nil {
			t.Fatal(err)
		}
		return n
	}

	s.Commit(ctx, []Item{x}, SeenStamp{Committer: seenV2TokA})
	if v := env.mr.HGet(key, x.ItemHash); v != seenV2TokA {
		t.Fatalf("first commit not admitted: %q", v)
	}
	if w := witness(); w != first {
		t.Fatalf("first reservation %d, want %d", w, first)
	}
	if st := s.Stats(); st.BudgetSkips != 0 || st.RedisErrors != 0 {
		t.Fatalf("first commit: %+v", st)
	}

	s.Commit(ctx, []Item{y}, SeenStamp{Committer: seenV2TokA})
	if v := env.mr.HGet(key, y.ItemHash); v != "" {
		t.Fatalf("commit over the cap reached Redis: %q", v)
	}
	if w := witness(); w != first {
		t.Fatalf("refused commit changed the reservations: %d, want %d", w, first)
	}
	if st := s.Stats(); st.BudgetSkips != 1 || st.RedisErrors != 0 {
		t.Fatalf("refusal must count one budget skip and no Redis error: %+v", st)
	}

	// reserve files a field under the UTC day ceil(expiry/86400), and
	// parseLedger drops that day once Redis TIME reaches it.
	exp := seenExpireAt(g, seenV2Rlen).Unix()
	release := time.Unix((exp+86399)/86400*86400, 0)
	env.advance(release.Sub(seenV2T0))
	s.Commit(ctx, []Item{y}, SeenStamp{Committer: seenV2TokA})
	key2 := seenKey(seenV2Pid, env.epoch(), seenV2Sess, seenGen(release, seenV2Rlen), seenV2Rlen)
	if v := env.mr.HGet(key2, y.ItemHash); v != seenV2TokA {
		t.Fatalf("commit after the expiry day not admitted: %q", v)
	}
	if w, want := witness(), fieldCost+keyCost(key2); w != want {
		t.Fatalf("reservations after the expiry day %d, want only the new %d", w, want)
	}
	if st := s.Stats(); st.BudgetSkips != 1 || st.RedisErrors != 0 {
		t.Fatalf("readmitted commit: %+v", st)
	}
}

// pipelineRaceHook calls race just before every pipeline that holds a command
// match accepts is sent, so a test can write the watched keys in between.
type pipelineRaceHook struct {
	match func(c redis.Cmder) bool
	race  func(ctx context.Context, matched []redis.Cmder)
}

func (h pipelineRaceHook) DialHook(next redis.DialHook) redis.DialHook { return next }

func (h pipelineRaceHook) ProcessHook(next redis.ProcessHook) redis.ProcessHook { return next }

func (h pipelineRaceHook) ProcessPipelineHook(next redis.ProcessPipelineHook) redis.ProcessPipelineHook {
	return func(ctx context.Context, cmds []redis.Cmder) error {
		var matched []redis.Cmder
		for _, c := range cmds {
			if h.match(c) {
				matched = append(matched, c)
			}
		}
		if len(matched) > 0 {
			h.race(ctx, matched)
		}
		return next(ctx, cmds)
	}
}

// isSeenCommit matches a seen commit's field write.
func isSeenCommit(c redis.Cmder) bool { return c.Name() == "hsetnx" }

// isLedgerCharge matches the reservation ledger write of a charge EXEC.
func isLedgerCharge(c redis.Cmder) bool {
	a := c.Args()
	return c.Name() == "set" && len(a) > 1 && a[1] == seenBudgetKey
}

func TestSeenCommitConflictWithTheSameItemIsReused(t *testing.T) {
	db, ctx := budgetDB(t)
	other := redis.NewClient(db.r.Options())
	t.Cleanup(func() { _ = other.Close() })
	attempts := 0
	// Another collector commits the same item between this one's read and
	// its EXEC, which aborts the EXEC.
	db.r.AddHook(pipelineRaceHook{match: isSeenCommit, race: func(ctx context.Context, hsetnx []redis.Cmder) {
		attempts++
		if attempts > 1 {
			return
		}
		for _, c := range hsetnx {
			a := c.Args()
			if err := other.HSet(ctx, a[1].(string), a[2].(string), SeenAnyCommitter).Err(); err != nil {
				t.Error(err)
			}
		}
	}})
	s := NewSeenStoreWithOptions(db.r, SeenOptions{RedisMaxFraction: -1, MemoryProbe: db.probe})
	item := Item{ProjectID: seenV2Pid, ScopeID: "s", ItemHash: "a"}
	s.Commit(ctx, []Item{item}, SeenStamp{})

	if attempts != 1 {
		t.Fatalf("commit pipelines with HSETNX = %d, want 1 (the raced one; the retry has nothing left to write)", attempts)
	}
	if st := s.Stats(); st.RedisErrors != 0 {
		t.Fatalf("a commit conflict resolved by the retry counted as a Redis error: %+v", st)
	}
	// A later request reuses the item the other collector committed.
	later := NewSeenStoreWithOptions(other, SeenOptions{RedisMaxFraction: -1, MemoryProbe: db.probe})
	if fresh, reused, _ := later.CheckNew(ctx, []Item{item}); len(fresh) != 0 || reused != 1 {
		t.Fatalf("committed item not reused: new %v, reused %d", fresh, reused)
	}
}

func TestSeenCommitConflictIsRetriedABoundedNumberOfTimes(t *testing.T) {
	db, ctx := budgetDB(t)
	other := redis.NewClient(db.r.Options())
	t.Cleanup(func() { _ = other.Close() })
	attempts := 0
	// Every attempt's watched key changes under it (another field of the same
	// key), so the conflict never clears.
	db.r.AddHook(pipelineRaceHook{match: isSeenCommit, race: func(ctx context.Context, hsetnx []redis.Cmder) {
		attempts++
		key := hsetnx[0].Args()[1].(string)
		if err := other.HSet(ctx, key, fmt.Sprintf("rival-%d", attempts), SeenAnyCommitter).Err(); err != nil {
			t.Error(err)
		}
	}})
	s := NewSeenStoreWithOptions(db.r, SeenOptions{RedisMaxFraction: -1, MemoryProbe: db.probe})
	item := Item{ProjectID: seenV2Pid, ScopeID: "s", ItemHash: "a"}
	s.Commit(ctx, []Item{item}, SeenStamp{})

	if attempts != seenCommitConflictAttempts {
		t.Fatalf("commit attempts = %d, want %d", attempts, seenCommitConflictAttempts)
	}
	if st := s.Stats(); st.RedisErrors != 1 {
		t.Fatalf("a conflict that outlasts every attempt must count once: %+v", st)
	}
	for _, k := range db.r.Keys(ctx, seenKeyPrefix+"*").Val() {
		if v := db.r.HGet(ctx, k, item.ItemHash).Val(); v != "" {
			t.Fatalf("aborted commits wrote the item: %s=%q", k, v)
		}
	}
}

func TestSeenLedgerContentionIsNotReplayedByTheCommitRetry(t *testing.T) {
	db, ctx := budgetDB(t)
	other := redis.NewClient(db.r.Options())
	t.Cleanup(func() { _ = other.Close() })
	charges := 0
	// Another collector writes the ledger witness (same value) before every
	// charge EXEC, so each charge is aborted and the reservation runs out of
	// its own attempts.
	db.r.AddHook(pipelineRaceHook{match: isLedgerCharge, race: func(ctx context.Context, _ []redis.Cmder) {
		charges++
		v, err := other.Get(ctx, seenBudgetWitness).Result()
		if err == nil {
			err = other.Set(ctx, seenBudgetWitness, v, 0).Err()
		}
		if err != nil {
			t.Error(err)
		}
	}})
	s := NewSeenStoreWithOptions(db.r, SeenOptions{RedisMaxFraction: -1, MemoryProbe: db.probe})
	item := Item{ProjectID: seenV2Pid, ScopeID: "s", ItemHash: "a"}
	s.Commit(ctx, []Item{item}, SeenStamp{})

	if charges != seenLedgerAttempts {
		t.Fatalf("ledger charges = %d, want %d (the reservation's own attempts, not run again per commit attempt)", charges, seenLedgerAttempts)
	}
	if st := s.Stats(); st.RedisErrors != 1 {
		t.Fatalf("a ledger that stays contended must count once: %+v", st)
	}
	for _, k := range db.r.Keys(ctx, seenKeyPrefix+"*").Val() {
		if v := db.r.HGet(ctx, k, item.ItemHash).Val(); v != "" {
			t.Fatalf("an uncharged commit wrote the item: %s=%q", k, v)
		}
	}
}
