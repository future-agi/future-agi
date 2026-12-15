package prefixmesh

import (
	"fmt"
	"sync"
	"testing"
	"time"
)

func TestRadixCompressionSplitAndPrune(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	mesh := New(Config{
		MaxEntries: 100,
		DefaultTTL: 10 * time.Minute,
		ShardCount: 4,
		Now:        func() time.Time { return now },
	})

	// Insert long path -> single compressed edge of length 5.
	p1 := []string{"b0", "b1", "b2", "b3", "b4"}
	mesh.RecordWarmPrefix("org-a", p1, "rep-1", "prov-1", 20_000, 10*time.Minute)

	// Insert diverging path sharing ["b0","b1","b2"] -> forces radix edge split.
	p2 := []string{"b0", "b1", "b2", "b3x", "b4x"}
	mesh.RecordWarmPrefix("org-a", p2, "rep-2", "prov-1", 20_000, 10*time.Minute)

	// Insert ancestor prefix at split point ["b0","b1","b2"].
	pShared := []string{"b0", "b1", "b2"}
	mesh.RecordWarmPrefix("org-a", pShared, "rep-shared", "prov-1", 12_000, 10*time.Minute)

	// Query matching p1 + extra suffix -> longest match is rep-1 (depth 5).
	got := mesh.SelectWarmReplica("org-a", []string{"b0", "b1", "b2", "b3", "b4", "b5"}, nil)
	if !got.Matched || got.ReplicaID != "rep-1" || got.MatchedBlocks != 5 {
		t.Fatalf("expected rep-1 depth 5, got %+v", got)
	}

	// If rep-1 is unhealthy, seamlessly fall back to healthy ancestor rep-shared (depth 3).
	gotFallback := mesh.SelectWarmReplica("org-a", []string{"b0", "b1", "b2", "b3", "b4", "b5"}, func(rep, _ string) bool {
		return rep != "rep-1"
	})
	if !gotFallback.Matched || gotFallback.ReplicaID != "rep-shared" || gotFallback.MatchedBlocks != 3 {
		t.Fatalf("expected fallback rep-shared depth 3, got %+v", gotFallback)
	}

	// Brand-new agent in org-a sharing ["b0","b1","b2"] with unseen suffix routes straight to rep-shared.
	gotNewAgent := mesh.SelectWarmReplica("org-a", []string{"b0", "b1", "b2", "new-agent-turn-1"}, nil)
	if !gotNewAgent.Matched || gotNewAgent.ReplicaID != "rep-shared" || gotNewAgent.MatchedBlocks != 3 {
		t.Fatalf("expected cross-agent warm hit rep-shared depth 3, got %+v", gotNewAgent)
	}

	// Invalidate rep-1 and rep-shared -> radix tree must coalesce back cleanly and still match p2.
	if n := mesh.InvalidateReplica("org-a", "rep-1"); n != 1 {
		t.Fatalf("expected 1 invalidated for rep-1, got %d", n)
	}
	if n := mesh.InvalidateReplica("org-a", "rep-shared"); n != 1 {
		t.Fatalf("expected 1 invalidated for rep-shared, got %d", n)
	}
	gotP2 := mesh.SelectWarmReplica("org-a", []string{"b0", "b1", "b2", "b3x", "b4x", "extra"}, nil)
	if !gotP2.Matched || gotP2.ReplicaID != "rep-2" || gotP2.MatchedBlocks != 5 {
		t.Fatalf("expected rep-2 after coalescing, got %+v", gotP2)
	}
	if n := mesh.InvalidateReplica("org-a", "rep-2"); n != 1 {
		t.Fatalf("expected 1 invalidated for rep-2, got %d", n)
	}
	st := mesh.Stats()
	if st.Entries != 0 || st.Tenants != 0 {
		t.Fatalf("expected completely pruned mesh after removing all entries, got %+v", st)
	}
}

func TestStrictTenantIsolation(t *testing.T) {
	mesh := New(Config{MaxEntries: 100, ShardCount: 8})
	sharedBlocks := HashBlocks([][]byte{[]byte("system-prompt"), []byte("tool-catalog"), []byte("repo-index")})

	mesh.RecordWarmPrefix("tenant-alpha", sharedBlocks, "rep-alpha", "prov-a", 16_384, 5*time.Minute)

	// Tenant Beta with identical prefix hashes MUST NOT match Tenant Alpha's entry.
	if res := mesh.SelectWarmReplica("tenant-beta", sharedBlocks, nil); res.Matched {
		t.Fatalf("tenant isolation breach: tenant-beta matched %+v", res)
	}
	if res := mesh.SelectWarmReplica("tenant-alpha", sharedBlocks, nil); !res.Matched || res.ReplicaID != "rep-alpha" {
		t.Fatalf("expected tenant-alpha hit, got %+v", res)
	}
}

func TestTTLDecayAndLRUEviction(t *testing.T) {
	mu := sync.Mutex{}
	now := time.Unix(1_700_000_000, 0)
	nowFn := func() time.Time {
		mu.Lock()
		defer mu.Unlock()
		return now
	}

	// Single shard with max 3 entries to verify deterministic LRU eviction.
	mesh := New(Config{
		MaxEntries: 3,
		DefaultTTL: 1 * time.Minute,
		ShardCount: 1,
		Now:        nowFn,
	})

	mesh.RecordWarmPrefix("t1", []string{"a", "1"}, "r1", "p1", 4096, 2*time.Minute)
	now = now.Add(1 * time.Second)
	mesh.RecordWarmPrefix("t1", []string{"a", "2"}, "r2", "p1", 4096, 2*time.Minute)
	now = now.Add(1 * time.Second)
	mesh.RecordWarmPrefix("t1", []string{"a", "3"}, "r3", "p1", 4096, 2*time.Minute)

	// Touch ["a","1"] via lookup so ["a","2"] becomes the least recently used.
	now = now.Add(1 * time.Second)
	if res := mesh.SelectWarmReplica("t1", []string{"a", "1"}, nil); !res.Matched || res.ReplicaID != "r1" {
		t.Fatalf("expected r1 hit, got %+v", res)
	}

	// Insert 4th entry -> must evict r2, keeping r1, r3, r4.
	now = now.Add(1 * time.Second)
	mesh.RecordWarmPrefix("t1", []string{"a", "4"}, "r4", "p1", 4096, 2*time.Minute)

	if res := mesh.SelectWarmReplica("t1", []string{"a", "2"}, nil); res.Matched {
		t.Fatalf("expected LRU victim r2 to be evicted, got %+v", res)
	}
	if res := mesh.SelectWarmReplica("t1", []string{"a", "1"}, nil); !res.Matched || res.ReplicaID != "r1" {
		t.Fatalf("expected hot entry r1 to survive eviction, got %+v", res)
	}
	if st := mesh.Stats(); st.Entries != 3 || st.Evictions != 1 {
		t.Fatalf("unexpected stats after eviction: %+v", st)
	}

	// Advance past TTL -> lookups must miss and PurgeExpired must reclaim all 3.
	now = now.Add(3 * time.Minute)
	if res := mesh.SelectWarmReplica("t1", []string{"a", "1"}, nil); res.Matched {
		t.Fatalf("expected expired entry r1 to miss, got %+v", res)
	}
	if purged := mesh.PurgeExpired(); purged != 3 {
		t.Fatalf("expected 3 purged entries, got %d", purged)
	}
	if st := mesh.Stats(); st.Entries != 0 || st.Tenants != 0 {
		t.Fatalf("expected empty mesh after purge, got %+v", st)
	}
}

func TestHashPromptBytesDeterministicAndPositionDependent(t *testing.T) {
	a := HashBlocks([][]byte{[]byte("chunk"), []byte("chunk")})
	if len(a) != 2 || a[0] == a[1] {
		t.Fatalf("expected chained block hashes to differ by position, got %v", a)
	}
	b := HashPromptBytes([]byte("0123456789abcdef"), 8)
	if len(b) != 2 {
		t.Fatalf("expected 2 blocks, got %d", len(b))
	}
	b2 := HashPromptBytes([]byte("0123456789abcdef"), 8)
	if b[0] != b2[0] || b[1] != b2[1] {
		t.Fatalf("expected deterministic hashes, got %v vs %v", b, b2)
	}
}

func TestConcurrentRaceSafety(t *testing.T) {
	mesh := New(Config{MaxEntries: 2048, DefaultTTL: 5 * time.Minute, ShardCount: 32})
	var wg sync.WaitGroup
	for g := 0; g < 32; g++ {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			tenant := fmt.Sprintf("tenant-%d", id%4)
			for i := 0; i < 200; i++ {
				blocks := []string{
					fmt.Sprintf("sys-%d", id%4),
					fmt.Sprintf("repo-%d", id%8),
					fmt.Sprintf("turn-%d", i%12),
				}
				rep := fmt.Sprintf("rep-%d", (id+i)%8)
				mesh.RecordWarmPrefix(tenant, blocks, rep, "prov-a", 16_384, 2*time.Minute)
				_ = mesh.SelectWarmReplica(tenant, blocks, nil)
				if i%50 == 0 {
					mesh.InvalidateReplica(tenant, rep)
				}
				if i%75 == 0 {
					mesh.PurgeExpired()
				}
			}
		}(g)
	}
	wg.Wait()
	if st := mesh.Stats(); st.Lookups != 32*200 {
		t.Fatalf("expected %d lookups, got %d", 32*200, st.Lookups)
	}
}
