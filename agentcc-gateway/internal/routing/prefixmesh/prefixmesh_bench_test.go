package prefixmesh

import (
	"container/list"
	"fmt"
	"slices"
	"sync"
	"testing"
	"time"
)

// simulatedReplica models a GPU inference replica's bounded LRU KV-cache block
// store (matching SGLang RadixAttention / vLLM Automatic Prefix Caching).
// A prompt hits cached KV blocks along the longest contiguous prefix starting
// from block 0, refreshing all accessed blocks to MRU.
type simulatedReplica struct {
	id         string
	maxBlocks  int
	lru        *list.List
	cachedKeys map[string]*list.Element
}

func newSimulatedReplica(id string, maxBlocks int) *simulatedReplica {
	return &simulatedReplica{
		id:         id,
		maxBlocks:  maxBlocks,
		lru:        list.New(),
		cachedKeys: make(map[string]*list.Element, maxBlocks),
	}
}

// infer returns how many contiguous prefix blocks were KV-cache hits on this
// replica and promotes/inserts the prompt's blocks in LRU order.
func (r *simulatedReplica) infer(prefixBlocks []string) (hitBlocks int) {
	// Prefix KV cache requires contiguous prefix match from block 0.
	for i, blk := range prefixBlocks {
		elem, ok := r.cachedKeys[blk]
		if !ok {
			hitBlocks = i
			break
		}
		r.lru.MoveToFront(elem)
		hitBlocks = i + 1
	}
	for _, blk := range prefixBlocks {
		if elem, ok := r.cachedKeys[blk]; ok {
			r.lru.MoveToFront(elem)
			continue
		}
		if r.lru.Len() >= r.maxBlocks {
			back := r.lru.Back()
			if back != nil {
				delete(r.cachedKeys, back.Value.(string))
				r.lru.Remove(back)
			}
		}
		r.cachedKeys[blk] = r.lru.PushFront(blk)
	}
	return hitBlocks
}

// TestFleet100AgentMultiRepoBenchmark deterministically compares stateless
// round-robin routing against PrefixMesh across a 100-agent multi-repo fleet
// under concurrent -race contention, verifying:
//   - >= 90% fleet-wide KV cache hit rate
//   - >= 65% simulated inference cost reduction vs round-robin
//   - < 50 us p99 trie lookup latency under concurrent -race contention
func TestFleet100AgentMultiRepoBenchmark(t *testing.T) {
	const (
		numAgents       = 100
		numTenants      = 5
		reposPerTenant  = 2 // 10 distinct repos across 5 tenants (10 agents/repo)
		turnsPerAgent   = 20
		numReplicas     = 16
		tokensPerBlock  = 4096
		sysBlocks       = 6 // 24,576 shared org system+tool tokens
		repoBlocks      = 8 // 32,768 shared repo index tokens
		outputTokPerReq = 400

		// Realistic Dec-2026 frontier pricing ($ per 1M tokens):
		// Uncached input: $3.00/M, Cached input (90% discount): $0.30/M, Output: $15.00/M.
		uncachedInputPerM = 3.00
		cachedInputPerM   = 0.30
		outputPerM        = 15.00

		// Finite per-replica KV block capacity (256 x 4K = 1M KV tokens per GPU node):
		// holds a full warm repo + active agent trajectories when affinity-routed,
		// while round-robin sprays all 10 repos x 100 agents across 16 replicas and thrashes.
		replicaKVBlockCap = 256
	)

	// Precompute deterministic chained prompt prefix blocks for all 100 agents x 20 turns.
	type agentTurn struct {
		tenantID string
		repoID   string
		agentID  int
		turn     int
		blocks   []string
		tokens   int
	}

	// Build shared tenant & repo raw block payloads first.
	tenantSysRaw := make([][][]byte, numTenants)
	for tid := 0; tid < numTenants; tid++ {
		tenantSysRaw[tid] = make([][]byte, sysBlocks)
		for b := 0; b < sysBlocks; b++ {
			tenantSysRaw[tid][b] = []byte(fmt.Sprintf("tenant:%d:sys-tool-catalog:block:%d", tid, b))
		}
	}
	repoRaw := make([][][][]byte, numTenants)
	for tid := 0; tid < numTenants; tid++ {
		repoRaw[tid] = make([][][]byte, reposPerTenant)
		for rid := 0; rid < reposPerTenant; rid++ {
			repoRaw[tid][rid] = make([][]byte, repoBlocks)
			for b := 0; b < repoBlocks; b++ {
				repoRaw[tid][rid][b] = []byte(fmt.Sprintf("tenant:%d:repo:%d:index-block:%d", tid, rid, b))
			}
		}
	}

	// Interleave turns across all 100 agents (round-by-round fleet execution).
	schedule := make([]agentTurn, 0, numAgents*turnsPerAgent)
	for turn := 0; turn < turnsPerAgent; turn++ {
		for a := 0; a < numAgents; a++ {
			tid := a % numTenants
			rid := (a / numTenants) % reposPerTenant
			raw := make([][]byte, 0, sysBlocks+repoBlocks+turn+1)
			raw = append(raw, tenantSysRaw[tid]...)
			raw = append(raw, repoRaw[tid][rid]...)
			for step := 0; step <= turn; step++ {
				raw = append(raw, []byte(fmt.Sprintf("agent:%d:turn:%d:delta", a, step)))
			}
			hashes := HashBlocks(raw)
			schedule = append(schedule, agentTurn{
				tenantID: fmt.Sprintf("tenant-%d", tid),
				repoID:   fmt.Sprintf("repo-%d-%d", tid, rid),
				agentID:  a,
				turn:     turn,
				blocks:   hashes,
				tokens:   len(hashes) * tokensPerBlock,
			})
		}
	}

	calcCost := func(totalPromptTok, cachedPromptTok, totalReqs int64) float64 {
		uncached := float64(totalPromptTok - cachedPromptTok)
		cached := float64(cachedPromptTok)
		out := float64(totalReqs * outputTokPerReq)
		return (uncached*uncachedInputPerM + cached*cachedInputPerM + out*outputPerM) / 1_000_000.0
	}

	// 1. Baseline: Stateless Round-Robin across 16 replicas.
	rrReplicas := make([]*simulatedReplica, numReplicas)
	for i := range rrReplicas {
		rrReplicas[i] = newSimulatedReplica(fmt.Sprintf("replica-%02d", i), replicaKVBlockCap)
	}
	var rrTotalTok, rrCachedTok int64
	for idx, req := range schedule {
		rep := rrReplicas[idx%numReplicas]
		hitBlocks := rep.infer(req.blocks)
		rrTotalTok += int64(req.tokens)
		rrCachedTok += int64(hitBlocks * tokensPerBlock)
	}
	rrHitRate := float64(rrCachedTok) / float64(rrTotalTok)
	rrCost := calcCost(rrTotalTok, rrCachedTok, int64(len(schedule)))

	// 2. PrefixMesh: Tenant-Isolated Radix Prefix-Trie KV-Mesh Router.
	meshReplicas := make([]*simulatedReplica, numReplicas)
	replicaIndex := make(map[string]*simulatedReplica, numReplicas)
	for i := range meshReplicas {
		id := fmt.Sprintf("replica-%02d", i)
		meshReplicas[i] = newSimulatedReplica(id, replicaKVBlockCap)
		replicaIndex[id] = meshReplicas[i]
	}

	simNow := time.Unix(1_765_000_000, 0)
	mesh := New(Config{
		MaxEntries: 50_000,
		DefaultTTL: 15 * time.Minute,
		ShardCount: 64,
		Now:        func() time.Time { return simNow },
	})

	var meshTotalTok, meshCachedTok int64
	nextColdReplica := 0
	for _, req := range schedule {
		match := mesh.SelectWarmReplica(req.tenantID, req.blocks, nil)
		var chosen *simulatedReplica
		if match.Matched {
			chosen = replicaIndex[match.ReplicaID]
		} else {
			// Cold prefix placement: spread distinct repos cleanly across replicas.
			chosen = meshReplicas[nextColdReplica%numReplicas]
			nextColdReplica++
		}

		hitBlocks := chosen.infer(req.blocks)
		meshTotalTok += int64(req.tokens)
		meshCachedTok += int64(hitBlocks * tokensPerBlock)

		// Record warm prefix milestones: shared repo prefix + full agent trajectory prefix
		// so both sibling agents on the same repo and this agent's next turn land here.
		repoPrefixLen := sysBlocks + repoBlocks
		mesh.RecordWarmPrefix(req.tenantID, req.blocks[:repoPrefixLen], chosen.id, "vllm-pool", repoPrefixLen*tokensPerBlock, 15*time.Minute)
		mesh.RecordWarmPrefix(req.tenantID, req.blocks, chosen.id, "vllm-pool", req.tokens, 15*time.Minute)
	}
	meshHitRate := float64(meshCachedTok) / float64(meshTotalTok)
	meshCost := calcCost(meshTotalTok, meshCachedTok, int64(len(schedule)))
	costReduction := (rrCost - meshCost) / rrCost

	// 3. Concurrent -race p99 Trie Lookup Latency across 100 concurrent agent goroutines.
	liveMesh := New(Config{
		MaxEntries: 50_000,
		DefaultTTL: 15 * time.Minute,
		ShardCount: 64,
	})
	// Pre-warm the 10 repo prefixes and initial agent prefixes.
	for a := 0; a < numAgents; a++ {
		req := schedule[a]
		repID := fmt.Sprintf("replica-%02d", a%numReplicas)
		liveMesh.RecordWarmPrefix(req.tenantID, req.blocks[:sysBlocks+repoBlocks], repID, "vllm-pool", (sysBlocks+repoBlocks)*tokensPerBlock, 15*time.Minute)
		liveMesh.RecordWarmPrefix(req.tenantID, req.blocks, repID, "vllm-pool", req.tokens, 15*time.Minute)
	}

	const lookupsPerAgent = 200
	latencies := make([]time.Duration, numAgents*lookupsPerAgent)
	var wg sync.WaitGroup
	for a := 0; a < numAgents; a++ {
		wg.Add(1)
		go func(agentIdx int) {
			defer wg.Done()
			baseOffset := agentIdx * lookupsPerAgent
			for i := 0; i < lookupsPerAgent; i++ {
				turnIdx := (i % turnsPerAgent)*numAgents + agentIdx
				req := schedule[turnIdx]
				start := time.Now()
				res := liveMesh.SelectWarmReplica(req.tenantID, req.blocks, nil)
				latencies[baseOffset+i] = time.Since(start)
				if !res.Matched {
					liveMesh.RecordWarmPrefix(req.tenantID, req.blocks, fmt.Sprintf("replica-%02d", agentIdx%numReplicas), "vllm-pool", req.tokens, 15*time.Minute)
				}
			}
		}(a)
	}
	wg.Wait()

	slices.Sort(latencies)
	p50 := latencies[len(latencies)*50/100]
	p95 := latencies[len(latencies)*95/100]
	p99 := latencies[len(latencies)*99/100]

	t.Logf("100-Agent Multi-Repo Fleet Benchmark (%d turns, %d replicas):", len(schedule), numReplicas)
	t.Logf("  Stateless Round-Robin : KV Hit = %6.2f%% | Simulated Cost = $%.4f", rrHitRate*100, rrCost)
	t.Logf("  PrefixMesh KV-Router  : KV Hit = %6.2f%% | Simulated Cost = $%.4f", meshHitRate*100, meshCost)
	t.Logf("  Cost Reduction        : %6.2f%% (target >= 65.00%%)", costReduction*100)
	t.Logf("  Concurrent Lookup Lat : p50=%v p95=%v p99=%v (target p99 < 50us)", p50, p95, p99)

	if meshHitRate < 0.90 {
		t.Fatalf("PrefixMesh fleet KV hit rate %.2f%% < required 90.00%%", meshHitRate*100)
	}
	if costReduction < 0.65 {
		t.Fatalf("PrefixMesh simulated inference cost reduction %.2f%% < required 65.00%%", costReduction*100)
	}
	if p99 >= 50*time.Microsecond {
		t.Fatalf("PrefixMesh concurrent lookup p99 %v >= required 50us", p99)
	}
}

func BenchmarkSelectWarmReplicaParallel(b *testing.B) {
	mesh := New(Config{MaxEntries: 50_000, ShardCount: 64})
	prefixes := make([][]string, 64)
	for i := range prefixes {
		raw := make([][]byte, 16)
		for j := range raw {
			raw[j] = []byte(fmt.Sprintf("tenant-%d-block-%d", i%8, j))
		}
		prefixes[i] = HashBlocks(raw)
		mesh.RecordWarmPrefix(fmt.Sprintf("tenant-%d", i%8), prefixes[i][:14], fmt.Sprintf("rep-%d", i%16), "prov-a", 57_344, 15*time.Minute)
	}
	b.ResetTimer()
	b.RunParallel(func(pb *testing.PB) {
		i := 0
		for pb.Next() {
			idx := i & 63
			_ = mesh.SelectWarmReplica(fmt.Sprintf("tenant-%d", idx%8), prefixes[idx], nil)
			i++
		}
	})
}
