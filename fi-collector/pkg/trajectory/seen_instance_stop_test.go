package trajectory

import (
	"context"
	"io"
	"log/slog"
	"math"
	"sync/atomic"
	"testing"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"gopkg.in/yaml.v3"
)

// seenStopUsageStream is the usage emitter's stream key (auth.usageStreamKey).
const seenStopUsageStream = "usage:events"

// Above the instance stop the store refuses its own writes, decided from one
// cached INFO sample for several commits, and counts each refusal. Every item
// stays New, so the request's items are written and billed in full: dedup is
// pass-through, nothing is dropped. Below the stop, writes are admitted again.
func TestSeenInstanceStopRefusesOwnWritesThenReadmits(t *testing.T) {
	env := newSeenV2Env(t)
	ctx := context.Background()
	const maxMem = 100 << 20
	var used, probes atomic.Int64
	used.Store(95 << 20) // above the default 90% stop, while the ledger is empty
	pod := env.store(SeenOptions{MemoryProbe: func(context.Context) (int64, int64, error) {
		probes.Add(1)
		return used.Load(), maxMem, nil
	}})
	items := seenV2Items(seenV2Pid)

	first := pod.Check(ctx, items, seenV2TokA)
	seenV2WantAll(t, "first request over the stop", first, SeenNew)
	if got := len(first.Write()); got != len(items) {
		t.Fatalf("first request writes %d items, want %d", got, len(items))
	}
	recorder := &seenV2RecordHook{}
	env.rdb.AddHook(recorder)
	pod.CommitChecked(ctx, first, SeenStamp{Committer: seenV2TokA})
	pod.Commit(ctx, seenV2Items(seenV2Pid2), SeenStamp{Committer: seenV2TokA})
	seenV2AssertNoRedisWrites(t, recorder)
	if keys := env.seenKeys(); len(keys) != 0 {
		t.Fatalf("seen keys written above the instance stop: %v", keys)
	}
	if w, err := env.rdb.Get(ctx, seenBudgetWitness).Result(); err != nil || w != "0" {
		t.Fatalf("refused commits changed the reservations: %q, %v", w, err)
	}
	st := pod.Stats()
	if st.InstanceMemStops != 2 || st.BudgetSkips != 2 || st.MemProbeErrors != 0 || st.RedisErrors != 0 || probes.Load() != 1 {
		t.Fatalf("over the stop: stats=%+v probes=%d, want 2 stops from one cached sample", st, probes.Load())
	}

	// Pass-through: another pod finds nothing shared and writes and bills
	// every item again.
	remote := env.pod().Check(ctx, items, seenV2TokB)
	seenV2WantAll(t, "other pod over the stop", remote, SeenNew)
	if got := len(remote.Write()); got != len(items) || remote.BilledItemBytes() != seenV2Bytes(items) {
		t.Fatalf("other pod over the stop: writes %d items, billed %d; want %d, %d", got, remote.BilledItemBytes(), len(items), seenV2Bytes(items))
	}

	// Below the stop the next sample admits writes again.
	used.Store(50 << 20)
	env.advance(seenMemProbeTTL)
	pod.Commit(ctx, items, SeenStamp{Committer: seenV2TokA})
	if len(env.seenKeys()) == 0 {
		t.Fatal("commit below the stop was not admitted")
	}
	seenV2WantAll(t, "other pod after recovery", env.pod().Check(ctx, items, seenV2TokB), SeenReuseOther)
	if st := pod.Stats(); st.InstanceMemStops != 2 || st.BudgetSkips != 2 || st.RedisErrors != 0 || probes.Load() != 2 {
		t.Fatalf("after recovery: stats=%+v probes=%d", st, probes.Load())
	}
}

// The stop gates only the seen store's own writes. In the same over-stop
// state, the real usage emitter's XADDs on the shared client still land, and
// the store stays in pass-through after them.
func TestSeenInstanceStopNeverBlocksUsageXAdd(t *testing.T) {
	env := newSeenV2Env(t)
	ctx := context.Background()
	pod := env.store(SeenOptions{MemoryProbe: func(context.Context) (int64, int64, error) {
		return 99 << 20, 100 << 20, nil
	}})
	items := seenV2Items(seenV2Pid)
	pod.Commit(ctx, items, SeenStamp{Committer: seenV2TokA})
	if st := pod.Stats(); st.InstanceMemStops != 1 || len(env.seenKeys()) != 0 {
		t.Fatalf("store not in the over-stop state: stats=%+v keys=%v", st, env.seenKeys())
	}

	const org = "99999999-9999-4999-8999-999999999999"
	usage := auth.NewUsageEmitter(env.rdb, nil, slog.New(slog.NewTextHandler(io.Discard, nil)), 1000)
	usage.EmitIngestion(org, 1, 2, 4096, "instance-stop-ingestion")
	usage.EmitIngestionDedup(org, 1, 2, 4096, 1024, 512, 3072, 1, 1, true, "instance-stop-dedup")
	entries, err := env.rdb.XRange(ctx, seenStopUsageStream, "-", "+").Result()
	if err != nil || len(entries) != 2 {
		t.Fatalf("usage XADD over the instance stop: %d entries, %v; want 2", len(entries), err)
	}
	for i, e := range entries {
		if e.Values["event_type"] != "observe_add" || e.Values["org_id"] != org {
			t.Fatalf("usage entry %d: %v", i, e.Values)
		}
	}

	pod.Commit(ctx, items, SeenStamp{Committer: seenV2TokA})
	if st := pod.Stats(); st.InstanceMemStops != 2 || len(env.seenKeys()) != 0 {
		t.Fatalf("store left pass-through after usage writes: stats=%+v keys=%v", st, env.seenKeys())
	}
	seenV2WantAll(t, "other pod over the stop", env.pod().Check(ctx, items, seenV2TokB), SeenNew)
}

// Without maxmemory there is no denominator: the stop does not apply and the
// reservation ledger (here the absolute cap) alone bounds the store. A
// configured stop share applies on its own, independent of RedisMaxFraction.
func TestSeenInstanceStopFallbackAndOption(t *testing.T) {
	env := newSeenV2Env(t)
	ctx := context.Background()
	unset := env.store(SeenOptions{RedisMaxBytes: 1 << 20, MemoryProbe: func(context.Context) (int64, int64, error) {
		return 4 << 30, 0, nil
	}})
	unset.Commit(ctx, seenV2Items(seenV2Pid), SeenStamp{Committer: seenV2TokA})
	if st := unset.Stats(); st.InstanceMemStops != 0 || st.BudgetSkips != 0 || len(env.seenKeys()) == 0 {
		t.Fatalf("maxmemory 0 must leave the instance stop off: stats=%+v keys=%v", st, env.seenKeys())
	}

	before := len(env.seenKeys())
	half := env.store(SeenOptions{RedisMaxBytes: 1 << 20, RedisMaxFraction: -1, RedisStopFraction: 0.5,
		MemoryProbe: func(context.Context) (int64, int64, error) { return 60 << 20, 100 << 20, nil }})
	half.Commit(ctx, seenV2Items(seenV2Pid2), SeenStamp{Committer: seenV2TokA})
	if st := half.Stats(); st.InstanceMemStops != 1 || len(env.seenKeys()) != before {
		t.Fatalf("a 50%% stop at 60%% used must refuse: stats=%+v keys=%v", st, env.seenKeys())
	}

	for _, f := range []float64{0, -1, 1, 1.5, math.NaN()} {
		if got := env.store(SeenOptions{RedisStopFraction: f}).stopFrac; got != SeenDefaultRedisStopFraction {
			t.Fatalf("RedisStopFraction %v -> %v, want the default %v", f, got, SeenDefaultRedisStopFraction)
		}
	}
}

// seen_redis_stop_percent: 0 uses the default 90%, 1..99 is accepted from
// YAML or env and reaches the store as a fraction, anything else is rejected.
func TestConfigSeenRedisStopPercent(t *testing.T) {
	if got := NewSeenStoreFor(Config{}, nil).stopFrac; got != SeenDefaultRedisStopFraction {
		t.Fatalf("default stop fraction %v, want %v", got, SeenDefaultRedisStopFraction)
	}
	if want := float64(DefaultSeenRedisStopPercent) / 100; SeenDefaultRedisStopFraction != want {
		t.Fatalf("SeenDefaultRedisStopFraction %v, want DefaultSeenRedisStopPercent/100 = %v", SeenDefaultRedisStopFraction, want)
	}
	for _, ok := range []int{0, 1, 50, MaxSeenRedisStopPercent} {
		if err := (Config{SeenRedisStopPercent: ok}).Validate(); err != nil {
			t.Fatalf("seen_redis_stop_percent %d rejected: %v", ok, err)
		}
	}
	for _, bad := range []int{-1, 100, 101} {
		if err := (Config{SeenRedisStopPercent: bad}).Validate(); err == nil {
			t.Fatalf("seen_redis_stop_percent %d must be rejected", bad)
		}
	}

	cfg, err := ConfigFromEnv(Config{SeenRedisStopPercent: 70}, envOf(map[string]string{"FI_TRAJECTORY_SEEN_REDIS_STOP_PERCENT": "80"}))
	if err != nil || cfg.SeenRedisStopPercent != 80 {
		t.Fatalf("env stop percent: %d, %v", cfg.SeenRedisStopPercent, err)
	}
	if got := NewSeenStoreFor(cfg, nil).stopFrac; got != 0.8 {
		t.Fatalf("stop percent 80 reached the store as %v", got)
	}
	for _, v := range []string{"-1", "100", "0.9", "90%", "abc"} {
		if _, err := ConfigFromEnv(Config{}, envOf(map[string]string{"FI_TRAJECTORY_SEEN_REDIS_STOP_PERCENT": v})); err == nil {
			t.Fatalf("FI_TRAJECTORY_SEEN_REDIS_STOP_PERCENT=%s must be rejected", v)
		}
	}

	var y Config
	if err := yaml.Unmarshal([]byte("seen_redis_stop_percent: 85"), &y); err != nil || y.SeenRedisStopPercent != 85 {
		t.Fatalf("yaml stop percent: %d, %v", y.SeenRedisStopPercent, err)
	}
	if err := y.Validate(); err != nil {
		t.Fatal(err)
	}
	if err := yaml.Unmarshal([]byte("seen_redis_stop_percent: 150"), &y); err != nil || y.Validate() == nil {
		t.Fatalf("yaml stop percent 150 must fail Validate: %v", err)
	}
}
