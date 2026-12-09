package prefixmesh

import (
	"fmt"
	"strings"
	"testing"
	"time"
)

func TestP1_5_PrefixMeshZeroCrossTenantEvictionBoundedDepthAndNoCallbackDeadlock(t *testing.T) {
	now := time.Unix(1_765_000_000, 0)

	// 1. Force both tenants onto the EXACT SAME single shard (ShardCount: 1, MaxEntries: 16).
	mesh := New(Config{
		MaxEntries: 16,
		DefaultTTL: 10 * time.Minute,
		ShardCount: 1,
		Now:        func() time.Time { return now },
	})

	// Victim inserts 3 warm prefixes.
	for i := 0; i < 3; i++ {
		mesh.RecordWarmPrefix("tenant-victim", []string{"sys", fmt.Sprintf("v-%d", i)}, fmt.Sprintf("rep-v%d", i), "prov-a", 8192, 10*time.Minute)
	}

	// Attacker floods 500 unique prefixes into the same shard.
	for i := 0; i < 500; i++ {
		mesh.RecordWarmPrefix("tenant-attacker", []string{"flood", fmt.Sprintf("a-%d", i)}, fmt.Sprintf("rep-a%d", i), "prov-b", 4096, 10*time.Minute)
	}

	// All 3 victim prefixes MUST survive intact (0 cross-tenant eviction!).
	for i := 0; i < 3; i++ {
		res := mesh.SelectWarmReplica("tenant-victim", []string{"sys", fmt.Sprintf("v-%d", i)}, nil)
		if !res.Matched || res.ReplicaID != fmt.Sprintf("rep-v%d", i) {
			t.Fatalf("P1-5 cross-tenant shard eviction: victim prefix v-%d was evicted (%+v)", i, res)
		}
	}

	// 2. Adversarial deep path (5,000 blocks) with oversized 32 KiB block strings must be bounded cleanly.
	hugeBlock := strings.Repeat("X", 32*1024)
	deepPath := make([]string, 5000)
	for i := range deepPath {
		deepPath[i] = fmt.Sprintf("%s-%d", hugeBlock, i)
	}
	mesh.RecordWarmPrefix("tenant-deep", deepPath, "rep-deep", "prov-d", 16_384, 10*time.Minute)
	deepRes := mesh.SelectWarmReplica("tenant-deep", deepPath, nil)
	if !deepRes.Matched || deepRes.ReplicaID != "rep-deep" || deepRes.MatchedBlocks > DefaultMaxPrefixBlocks {
		t.Fatalf("P1-5 bounded depth check failed: %+v", deepRes)
	}

	// 3. Re-entrant ReplicaFilter callback calling InvalidateReplica & RecordWarmPrefix on the SAME shard
	// MUST NOT deadlock (verifying shard RLock is released before calling healthy!).
	done := make(chan MatchResult, 1)
	go func() {
		res := mesh.SelectWarmReplica("tenant-victim", []string{"sys", "v-0"}, func(replicaID, _ string) bool {
			// Re-entrant write calls on the same shard!
			mesh.RecordWarmPrefix("tenant-victim", []string{"sys", "reentrant"}, "rep-reentrant", "prov-a", 1024, 5*time.Minute)
			if replicaID == "rep-v0" {
				mesh.InvalidateReplica("tenant-victim", "rep-v0")
				return false
			}
			return true
		})
		done <- res
	}()

	select {
	case <-done:
	case <-time.After(3 * time.Second):
		t.Fatal("P1-5 deadlock: re-entrant ReplicaFilter deadlocked holding shard RLock")
	}

	// 4. P2-5: MaxEntries=3 with large ShardCount must never exceed MaxEntries capacity.
	small := New(Config{MaxEntries: 3, ShardCount: 64})
	totalCap := 0
	for _, s := range small.shards {
		totalCap += s.maxEntries
	}
	if totalCap > 3 {
		t.Fatalf("P2-5 capacity rounding bug: total shard capacity=%d > MaxEntries=3", totalCap)
	}
}
