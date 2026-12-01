package trajectory

import (
	"context"
	"strings"
	"testing"
	"time"
)

// F3: collectors with different reuse windows must not interpret the same
// numeric generation as shared state.
func TestSeenF3DifferentReuseWindowsKeepWarmColdParity(t *testing.T) {
	env := newSeenV2Env(t)
	ctx := context.Background()
	item := seenV2Items(seenV2Pid)[:1]
	short := env.store(SeenOptions{MaxReuseAge: 12 * time.Hour})
	long := env.store(SeenOptions{MaxReuseAge: 24 * time.Hour})
	short.Commit(ctx, item, SeenStamp{At: seenV2T0, Committer: seenV2TokA})
	long.Commit(ctx, item, SeenStamp{At: seenV2T0, Committer: seenV2TokB})
	if got := len(env.seenKeys()); got != 2 {
		t.Fatalf("different reuse windows shared Redis key: keys=%v", env.seenKeys())
	}
	if got := long.Check(ctx, item, seenV2TokB).Decisions[0].Class; got != SeenReuseSelf {
		t.Fatalf("long-window warm class=%s, want %s", got, SeenReuseSelf)
	}
	if got := short.Check(ctx, item, seenV2TokB).Decisions[0].Class; got != SeenReuseOther {
		t.Fatalf("same reuse window lost shared warm hit: class=%s, want %s", got, SeenReuseOther)
	}
}

// F4: the persisted timestamp, rather than the later acknowledgement time,
// determines the durable seen generation.
func TestSeenF4PersistedAtGenerationSurvivesDelayedInsert(t *testing.T) {
	env := newSeenV2Env(t)
	ctx := context.Background()
	item := seenV2Items(seenV2Pid)[:1]
	persisted := seenV2T0
	env.advance(seenV2Rlen + time.Minute)
	env.pod().MarkCommittedAt(ctx, item, persisted)
	key := SeenKey(seenV2Pid, env.epoch(), item[0].ScopeID, seenGen(persisted, seenV2Rlen))
	if got := env.mr.HGet(key, item[0].ItemHash); got == "" {
		t.Fatalf("persisted generation %d was not marked after delayed insert", seenGen(persisted, seenV2Rlen))
	}
}

// F5: equal numeric generations from two configuration epochs remain distinct
// in Redis, so a second pod with another reuse window starts cold.
func TestSeenF5GenerationLengthIsPartOfRedisIdentity(t *testing.T) {
	env := newSeenV2Env(t)
	ctx := context.Background()
	item := seenV2Items(seenV2Pid)[:1]
	env.store(SeenOptions{MaxReuseAge: 24 * time.Hour}).Commit(ctx, item, SeenStamp{Committer: seenV2TokA})
	if got := env.store(SeenOptions{MaxReuseAge: 48 * time.Hour}).Check(ctx, item, seenV2TokB).Decisions[0].Class; got != SeenNew {
		t.Fatalf("numeric generation aliased across reuse windows: class=%s, want %s", got, SeenNew)
	}
}

// F6: every generation key written by a commit must have an expiry.
func TestSeenF6MultiFieldCommitAlwaysExpires(t *testing.T) {
	env := newSeenV2Env(t)
	env.pod().Commit(context.Background(), seenV2Items(seenV2Pid), SeenStamp{At: env.clock.now(), Committer: seenV2TokA})
	for _, key := range env.seenKeys() {
		if ttl := env.mr.TTL(key); ttl <= 0 {
			t.Fatalf("generation key %s has TTL %s", key, ttl)
		}
	}
}

// F7: erasing a project prevents a completed read from repopulating its old
// state, without touching another project's state.
func TestSeenF7EraseWinsOverStaleRead(t *testing.T) {
	env := newSeenV2Env(t)
	ctx := context.Background()
	items := seenV2Items(seenV2Pid)
	neighbor := seenV2Items(seenV2Pid2)
	env.pod().Commit(ctx, items, SeenStamp{Committer: seenV2TokA})
	env.pod().Commit(ctx, neighbor, SeenStamp{Committer: seenV2TokB})
	env.pod().Forget(ctx, items)
	var keys []string
	for _, key := range env.mr.Keys() {
		if strings.HasPrefix(key, seenKeyPrefix+seenV2Pid+":") {
			keys = append(keys, key)
		}
	}
	if len(keys) != 0 {
		t.Fatalf("erased project retained keys: %v", keys)
	}
	if got := env.pod().Check(ctx, neighbor, seenV2TokA).Decisions[0].Class; got == SeenNew {
		t.Fatalf("neighbor project was erased with target project")
	}
}

func deniedAdmissionStore(env *seenV2Env, cap int) *SeenStore {
	return env.store(SeenOptions{LRUSize: cap, RedisMaxBytes: 1, RedisMaxFraction: -1,
		MemoryProbe: func(context.Context) (int64, int64, error) { return 2, 0, nil }})
}

// D1: a Redis hit wins over a denied local admission hint.
func TestSeenD1RedisWinnerBeatsDeniedLocalHint(t *testing.T) {
	env := newSeenV2Env(t)
	ctx := context.Background()
	item := seenV2Items(seenV2Pid)[:1]
	env.pod().Commit(ctx, item, SeenStamp{Committer: seenV2TokA})
	local := deniedAdmissionStore(env, 4)
	local.Commit(ctx, item, SeenStamp{Committer: seenV2TokB})
	got := local.Check(ctx, item, seenV2TokB).Decisions[0].Class
	if got != SeenReuseOther {
		t.Fatalf("denied local hint=%s, Redis winner=%s", got, SeenReuseOther)
	}
}

// D2: with Redis empty, a denied admission still classifies locally but does
// not promote the hint to shared state.
func TestSeenD2RedisEmptyUsesUnconfirmedLocalClassification(t *testing.T) {
	env := newSeenV2Env(t)
	ctx := context.Background()
	item := seenV2Items(seenV2Pid)[:1]
	s := deniedAdmissionStore(env, 4)
	s.Commit(ctx, item, SeenStamp{Committer: seenV2TokA})
	if got := s.Check(ctx, item, seenV2TokB).Decisions[0].Class; got != SeenReuseOther {
		t.Fatalf("local denied classification=%s, want %s", got, SeenReuseOther)
	}
	if keys := env.seenKeys(); len(keys) != 0 {
		t.Fatalf("denied admission promoted keys: %v", keys)
	}
}

// D3: denied entries count toward the local cap and are evicted first.
func TestSeenD3DeniedEntriesRespectCapAndEvictFirst(t *testing.T) {
	env := newSeenV2Env(t)
	ctx := context.Background()
	s := deniedAdmissionStore(env, 1)
	a := seenV2Items(seenV2Pid)[:1]
	b := seenV2Items(seenV2Pid2)[:1]
	s.Commit(ctx, a, SeenStamp{Committer: seenV2TokA})
	s.Commit(ctx, b, SeenStamp{Committer: seenV2TokB})
	if got := s.Check(ctx, a, seenV2TokB).Decisions[0].Class; got != SeenNew {
		t.Fatalf("old denied entry survived cap: class=%s", got)
	}
}

// D4: reset/erase removes denied local entries, and nil Redis remains local-only.
func TestSeenD4ResetAndEraseClearDeniedEntries(t *testing.T) {
	env := newSeenV2Env(t)
	ctx := context.Background()
	item := seenV2Items(seenV2Pid)[:1]
	s := deniedAdmissionStore(env, 4)
	s.Commit(ctx, item, SeenStamp{Committer: seenV2TokA})
	s.Forget(ctx, item)
	if got := s.Check(ctx, item, seenV2TokB).Decisions[0].Class; got != SeenNew {
		t.Fatalf("erase left denied entry: %s", got)
	}
	local := NewSeenStoreWithOptions(nil, SeenOptions{Now: env.clock.now})
	local.Commit(ctx, item, SeenStamp{Committer: seenV2TokA})
	if got := local.Check(ctx, item, seenV2TokB).Decisions[0].Class; got != SeenReuseOther {
		t.Fatalf("nil Redis changed local behavior: %s", got)
	}
}
