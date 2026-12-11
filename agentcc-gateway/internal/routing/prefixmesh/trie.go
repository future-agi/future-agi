// Package prefixmesh implements a tenant-isolated, sharded Radix Prefix-Trie
// KV-Mesh Router for fleet-wide prompt prefix cache affinity.
//
// Any agent within a tenant sharing a system prompt, tool catalog, or
// repository context prefix is routed to the healthy inference replica holding
// the longest matching warm KV-cache prefix, even when that prefix was warmed
// by a different agent in the same organization.
package prefixmesh

import (
	"crypto/sha256"
	"encoding/hex"
	"hash/maphash"
	"slices"
	"sync"
	"sync/atomic"
	"time"
)

const (
	// DefaultMaxEntries bounds total warm (tenant, prefix, replica) entries across all shards.
	DefaultMaxEntries = 100_000
	// DefaultTTL is the default warm KV-cache lifetime on a replica.
	DefaultTTL = 15 * time.Minute
	// DefaultShardCount is the default number of tenant-partitioned trie shards.
	DefaultShardCount = 64
	// DefaultMaxPrefixBlocks caps trie depth per entry to prevent memory amplification DoS.
	DefaultMaxPrefixBlocks = 256
	// DefaultMaxBlockKeyBytes caps individual block string length stored in trie edges.
	DefaultMaxBlockKeyBytes = 128
)

// Config configures a PrefixMesh router.
type Config struct {
	MaxEntries          int
	MaxEntriesPerTenant int
	MaxPrefixBlocks     int
	MaxBlockKeyBytes    int
	DefaultTTL          time.Duration
	ShardCount          int
	Now                 func() time.Time
}

// MatchResult describes the longest warm prefix match found for a tenant.
type MatchResult struct {
	Matched        bool
	ReplicaID      string
	ProviderID     string
	WarmTokens     int
	MatchedBlocks  int
	TotalBlocks    int
	PrefixMatchPct float64
	ExpiresAt      time.Time
}

// ReplicaFilter reports whether a candidate (replicaID, providerID) is healthy
// and eligible to serve traffic (e.g. circuit breaker closed, capacity available).
// A nil filter accepts all replicas.
type ReplicaFilter func(replicaID, providerID string) bool

// MeshStats summarizes operational counters across all shards.
type MeshStats struct {
	Entries     int64
	Tenants     int64
	Lookups     uint64
	Hits        uint64
	Misses      uint64
	Inserts     uint64
	Updates     uint64
	Evictions   uint64
	Expirations uint64
}

// HashBlocks computes position-dependent chained SHA-256 block hashes for a
// sequence of prompt prefix blocks. Chaining ensures identical content at
// different offsets produces distinct hashes.
func HashBlocks(blocks [][]byte) []string {
	if len(blocks) == 0 {
		return nil
	}
	out := make([]string, len(blocks))
	var prev [sha256.Size]byte
	h := sha256.New()
	for i, blk := range blocks {
		h.Reset()
		if i > 0 {
			h.Write(prev[:])
		}
		h.Write(blk)
		var sum [sha256.Size]byte
		h.Sum(sum[:0])
		prev = sum
		// 16 bytes (32 hex chars, 128-bit collision resistance) keeps trie keys compact.
		out[i] = hex.EncodeToString(sum[:16])
	}
	return out
}

// HashPromptBytes chunks raw prompt bytes into fixed-size blocks and computes
// chained prefix block hashes.
func HashPromptBytes(prompt []byte, blockBytes int) []string {
	if len(prompt) == 0 {
		return nil
	}
	if blockBytes <= 0 {
		blockBytes = 4096
	}
	count := (len(prompt) + blockBytes - 1) / blockBytes
	blocks := make([][]byte, 0, count)
	for off := 0; off < len(prompt); off += blockBytes {
		end := off + blockBytes
		if end > len(prompt) {
			end = len(prompt)
		}
		blocks = append(blocks, prompt[off:end])
	}
	return HashBlocks(blocks)
}

// PrefixMesh is a concurrency-safe, tenant-isolated Radix Prefix-Trie router
// with per-tenant LRU eviction isolation, bounded trie depth/keys, and TTL decay.
type PrefixMesh struct {
	shards              []*meshShard
	shardMask           uint64
	hashSeed            maphash.Seed
	defaultTTL          time.Duration
	maxEntriesPerTenant int
	maxPrefixBlocks     int
	maxBlockKeyBytes    int
	now                 func() time.Time

	inserts     atomic.Uint64
	updates     atomic.Uint64
	evictions   atomic.Uint64
	expirations atomic.Uint64
}

type tenantState struct {
	root    *radixNode
	entries int
	lruHead *replicaEntry // most recently used for this tenant
	lruTail *replicaEntry // least recently used for this tenant
}

type meshShard struct {
	mu         sync.RWMutex
	maxEntries int
	entries    int
	tenants    map[string]*tenantState

	// Per-shard counters avoid global cache-line bouncing under high concurrency.
	lookups atomic.Uint64
	hits    atomic.Uint64
	misses  atomic.Uint64
	_       [40]byte // cache-line padding
}

type radixNode struct {
	tenantID string
	parent   *radixNode
	edge     []string
	children map[string]*radixNode
	replicas map[string]*replicaEntry
}

type replicaEntry struct {
	tenantID       string
	replicaID      string
	providerID     string
	warmTokens     int
	expiresAtNano  int64
	lastAccessNano atomic.Int64
	node           *radixNode
	prev           *replicaEntry
	next           *replicaEntry
}

// New creates a PrefixMesh with the given configuration.
func New(cfg Config) *PrefixMesh {
	maxEntries := cfg.MaxEntries
	if maxEntries <= 0 {
		maxEntries = DefaultMaxEntries
	}
	defaultTTL := cfg.DefaultTTL
	if defaultTTL <= 0 {
		defaultTTL = DefaultTTL
	}
	shardCount := nextPow2(cfg.ShardCount)
	if cfg.ShardCount <= 0 {
		shardCount = DefaultShardCount
	}
	if shardCount > maxEntries {
		shardCount = prevPow2(maxEntries)
		if shardCount < 1 {
			shardCount = 1
		}
	}
	maxPrefixBlocks := cfg.MaxPrefixBlocks
	if maxPrefixBlocks <= 0 {
		maxPrefixBlocks = DefaultMaxPrefixBlocks
	}
	maxBlockKeyBytes := cfg.MaxBlockKeyBytes
	if maxBlockKeyBytes <= 0 {
		maxBlockKeyBytes = DefaultMaxBlockKeyBytes
	}
	nowFn := cfg.Now
	if nowFn == nil {
		nowFn = time.Now
	}

	perShard := maxEntries / shardCount
	rem := maxEntries % shardCount
	shards := make([]*meshShard, shardCount)
	for i := range shards {
		capShard := perShard
		if i < rem {
			capShard++
		}
		if capShard < 1 {
			capShard = 1
		}
		shards[i] = &meshShard{
			maxEntries: capShard,
			tenants:    make(map[string]*tenantState),
		}
	}

	return &PrefixMesh{
		shards:              shards,
		shardMask:           uint64(shardCount - 1),
		hashSeed:            maphash.MakeSeed(),
		defaultTTL:          defaultTTL,
		maxEntriesPerTenant: cfg.MaxEntriesPerTenant,
		maxPrefixBlocks:     maxPrefixBlocks,
		maxBlockKeyBytes:    maxBlockKeyBytes,
		now:                 nowFn,
	}
}

func nextPow2(v int) int {
	if v <= 1 {
		return 1
	}
	p := 1
	for p < v && p < 1024 {
		p <<= 1
	}
	return p
}

func prevPow2(v int) int {
	if v <= 1 {
		return 1
	}
	p := 1
	for (p << 1) <= v && p < 1024 {
		p <<= 1
	}
	return p
}

func (m *PrefixMesh) shardFor(tenantID string) *meshShard {
	h := maphash.String(m.hashSeed, tenantID)
	return m.shards[h&m.shardMask]
}

// sanitizePrefixBlocks caps prefix depth and individual block key lengths so
// adversarial inputs cannot amplify trie memory consumption.
func (m *PrefixMesh) sanitizePrefixBlocks(blocks []string) []string {
	n := len(blocks)
	if n > m.maxPrefixBlocks {
		n = m.maxPrefixBlocks
	}
	// Fast path: check if any block exceeds maxBlockKeyBytes.
	needsNorm := false
	for i := 0; i < n; i++ {
		if len(blocks[i]) > m.maxBlockKeyBytes {
			needsNorm = true
			break
		}
	}
	if !needsNorm {
		return blocks[:n]
	}
	out := make([]string, n)
	for i := 0; i < n; i++ {
		b := blocks[i]
		if len(b) > m.maxBlockKeyBytes {
			sum := sha256.Sum256([]byte(b))
			out[i] = "sha256:" + hex.EncodeToString(sum[:16])
		} else {
			out[i] = b
		}
	}
	return out
}

// RecordWarmPrefix inserts or refreshes a warm KV-cache entry for
// (tenantID, prefixBlockHashes) on (replicaID, providerID).
func (m *PrefixMesh) RecordWarmPrefix(
	tenantID string,
	prefixBlockHashes []string,
	replicaID, providerID string,
	warmTokens int,
	ttl time.Duration,
) {
	if m == nil || tenantID == "" || len(prefixBlockHashes) == 0 || replicaID == "" {
		return
	}
	blocks := m.sanitizePrefixBlocks(prefixBlockHashes)
	if ttl <= 0 {
		ttl = m.defaultTTL
	}
	if warmTokens < 0 {
		warmTokens = 0
	}

	now := m.now()
	nowNano := now.UnixNano()
	expNano := now.Add(ttl).UnixNano()

	s := m.shardFor(tenantID)
	s.mu.Lock()
	defer s.mu.Unlock()

	ts := s.tenants[tenantID]
	if ts == nil {
		ts = &tenantState{root: &radixNode{tenantID: tenantID}}
		s.tenants[tenantID] = ts
	}

	node := insertRadixPath(ts.root, blocks)
	if node.replicas == nil {
		node.replicas = make(map[string]*replicaEntry, 2)
	}

	if existing, ok := node.replicas[replicaID]; ok {
		existing.providerID = providerID
		existing.warmTokens = warmTokens
		existing.expiresAtNano = expNano
		existing.lastAccessNano.Store(nowNano)
		ts.moveToFront(existing)
		m.updates.Add(1)
		return
	}

	entry := &replicaEntry{
		tenantID:      tenantID,
		replicaID:     replicaID,
		providerID:    providerID,
		warmTokens:    warmTokens,
		expiresAtNano: expNano,
		node:          node,
	}
	entry.lastAccessNano.Store(nowNano)
	node.replicas[replicaID] = entry
	ts.pushFront(entry)
	ts.entries++
	s.entries++
	m.inserts.Add(1)

	// Enforce explicit per-tenant entry quota first (evicting strictly from this tenant).
	if m.maxEntriesPerTenant > 0 {
		for ts.entries > m.maxEntriesPerTenant {
			victim := ts.selectEvictionVictim(nowNano)
			if victim == nil {
				break
			}
			expired := victim.expiresAtNano <= nowNano
			s.removeEntryLocked(ts, victim)
			if expired {
				m.expirations.Add(1)
			} else {
				m.evictions.Add(1)
			}
		}
	}

	// Enforce shard entry budget using fair-share per-tenant eviction so a noisy
	// tenant flooding this shard ONLY evicts its own entries (never a quiet neighbor).
	for s.entries > s.maxEntries {
		victimTS := s.selectVictimTenantLocked(ts, nowNano)
		if victimTS == nil {
			break
		}
		victim := victimTS.selectEvictionVictim(nowNano)
		if victim == nil {
			break
		}
		expired := victim.expiresAtNano <= nowNano
		s.removeEntryLocked(victimTS, victim)
		if expired {
			m.expirations.Add(1)
		} else {
			m.evictions.Add(1)
		}
	}
}

type replicaCandidate struct {
	replicaID     string
	providerID    string
	warmTokens    int
	expiresAtNano int64
	matchedBlocks int
	entry         *replicaEntry
}

// SelectWarmReplica walks the tenant's Radix Prefix-Trie along
// prefixBlockHashes and returns the healthy, unexpired replica with the
// longest matching warm prefix.
//
// Lookups hold only a shard RLock while collecting candidates, release the lock
// BEFORE invoking healthy(replicaID, providerID) (preventing callback deadlocks),
// and update access timestamps atomically.
func (m *PrefixMesh) SelectWarmReplica(
	tenantID string,
	prefixBlockHashes []string,
	healthy ReplicaFilter,
) MatchResult {
	res := MatchResult{TotalBlocks: len(prefixBlockHashes)}
	if m == nil || tenantID == "" || len(prefixBlockHashes) == 0 {
		if m != nil && len(m.shards) > 0 {
			m.shards[0].lookups.Add(1)
			m.shards[0].misses.Add(1)
		}
		return res
	}

	blocks := m.sanitizePrefixBlocks(prefixBlockHashes)
	s := m.shardFor(tenantID)
	s.lookups.Add(1)
	nowNano := m.now().UnixNano()

	// Fast path when healthy == nil: no callback invocation needed, zero extra allocs.
	if healthy == nil {
		s.mu.RLock()
		ts := s.tenants[tenantID]
		if ts == nil || ts.root == nil {
			s.mu.RUnlock()
			s.misses.Add(1)
			return res
		}

		var bestEntry *replicaEntry
		bestDepth := 0
		curr := ts.root
		depth := 0
		for depth < len(blocks) {
			if len(curr.children) == 0 {
				break
			}
			child := curr.children[blocks[depth]]
			if child == nil {
				break
			}
			edgeLen := len(child.edge)
			if depth+edgeLen > len(blocks) {
				break
			}
			matchedEdge := true
			for i := 1; i < edgeLen; i++ {
				if child.edge[i] != blocks[depth+i] {
					matchedEdge = false
					break
				}
			}
			if !matchedEdge {
				break
			}
			depth += edgeLen
			curr = child
			if cand := bestUnexpiredReplica(curr.replicas, nowNano); cand != nil {
				bestEntry = cand
				bestDepth = depth
			}
		}

		if bestEntry == nil {
			s.mu.RUnlock()
			s.misses.Add(1)
			return res
		}

		res.Matched = true
		res.ReplicaID = bestEntry.replicaID
		res.ProviderID = bestEntry.providerID
		res.WarmTokens = bestEntry.warmTokens
		res.MatchedBlocks = bestDepth
		res.PrefixMatchPct = float64(bestDepth) / float64(len(prefixBlockHashes))
		res.ExpiresAt = time.Unix(0, bestEntry.expiresAtNano)

		const accessCoalesceNs = int64(100 * time.Millisecond)
		if prev := bestEntry.lastAccessNano.Load(); nowNano-prev >= accessCoalesceNs {
			bestEntry.lastAccessNano.Store(nowNano)
		}
		s.mu.RUnlock()
		s.hits.Add(1)
		return res
	}

	// Callback path: snapshot candidates under RLock, then release RLock BEFORE
	// calling healthy(replicaID, providerID) so re-entrant callbacks can never deadlock.
	var candidates []replicaCandidate
	s.mu.RLock()
	ts := s.tenants[tenantID]
	if ts != nil && ts.root != nil {
		curr := ts.root
		depth := 0
		for depth < len(blocks) {
			if len(curr.children) == 0 {
				break
			}
			child := curr.children[blocks[depth]]
			if child == nil {
				break
			}
			edgeLen := len(child.edge)
			if depth+edgeLen > len(blocks) {
				break
			}
			matchedEdge := true
			for i := 1; i < edgeLen; i++ {
				if child.edge[i] != blocks[depth+i] {
					matchedEdge = false
					break
				}
			}
			if !matchedEdge {
				break
			}
			depth += edgeLen
			curr = child
			for _, e := range curr.replicas {
				if e.expiresAtNano <= nowNano {
					continue
				}
				candidates = append(candidates, replicaCandidate{
					replicaID:     e.replicaID,
					providerID:    e.providerID,
					warmTokens:    e.warmTokens,
					expiresAtNano: e.expiresAtNano,
					matchedBlocks: depth,
					entry:         e,
				})
			}
		}
	}
	s.mu.RUnlock()

	if len(candidates) == 0 {
		s.misses.Add(1)
		return res
	}

	// Sort candidates best-first: deepest matched prefix, then highest warmTokens,
	// latest expiry, and deterministic replicaID tie-breaker.
	slices.SortFunc(candidates, func(a, b replicaCandidate) int {
		if a.matchedBlocks != b.matchedBlocks {
			if a.matchedBlocks > b.matchedBlocks {
				return -1
			}
			return 1
		}
		if a.warmTokens != b.warmTokens {
			if a.warmTokens > b.warmTokens {
				return -1
			}
			return 1
		}
		if a.expiresAtNano != b.expiresAtNano {
			if a.expiresAtNano > b.expiresAtNano {
				return -1
			}
			return 1
		}
		if a.replicaID < b.replicaID {
			return -1
		}
		if a.replicaID > b.replicaID {
			return 1
		}
		return 0
	})

	for i := range candidates {
		c := &candidates[i]
		if !healthy(c.replicaID, c.providerID) {
			continue
		}
		res.Matched = true
		res.ReplicaID = c.replicaID
		res.ProviderID = c.providerID
		res.WarmTokens = c.warmTokens
		res.MatchedBlocks = c.matchedBlocks
		res.PrefixMatchPct = float64(c.matchedBlocks) / float64(len(prefixBlockHashes))
		res.ExpiresAt = time.Unix(0, c.expiresAtNano)

		const accessCoalesceNs = int64(100 * time.Millisecond)
		if prev := c.entry.lastAccessNano.Load(); nowNano-prev >= accessCoalesceNs {
			c.entry.lastAccessNano.Store(nowNano)
		}
		s.hits.Add(1)
		return res
	}

	s.misses.Add(1)
	return res
}

func bestUnexpiredReplica(replicas map[string]*replicaEntry, nowNano int64) *replicaEntry {
	if len(replicas) == 0 {
		return nil
	}
	var best *replicaEntry
	for _, e := range replicas {
		if e.expiresAtNano <= nowNano {
			continue
		}
		if best == nil ||
			e.warmTokens > best.warmTokens ||
			(e.warmTokens == best.warmTokens && e.expiresAtNano > best.expiresAtNano) ||
			(e.warmTokens == best.warmTokens && e.expiresAtNano == best.expiresAtNano && e.replicaID < best.replicaID) {
			best = e
		}
	}
	return best
}

// InvalidateReplica removes all warm prefix entries for replicaID within tenantID
// (e.g. when a replica restarts or drops its KV cache).
func (m *PrefixMesh) InvalidateReplica(tenantID, replicaID string) int {
	if m == nil || tenantID == "" || replicaID == "" {
		return 0
	}
	s := m.shardFor(tenantID)
	s.mu.Lock()
	defer s.mu.Unlock()

	ts := s.tenants[tenantID]
	if ts == nil {
		return 0
	}
	removed := 0
	for e := ts.lruHead; e != nil; {
		next := e.next
		if e.replicaID == replicaID {
			s.removeEntryLocked(ts, e)
			removed++
		}
		e = next
	}
	return removed
}

// PurgeExpired removes all expired entries across all shards and prunes empty trie paths.
func (m *PrefixMesh) PurgeExpired() int {
	if m == nil {
		return 0
	}
	nowNano := m.now().UnixNano()
	total := 0
	for _, s := range m.shards {
		s.mu.Lock()
		for _, ts := range s.tenants {
			for e := ts.lruTail; e != nil; {
				prev := e.prev
				if e.expiresAtNano <= nowNano {
					s.removeEntryLocked(ts, e)
					total++
				}
				e = prev
			}
		}
		s.mu.Unlock()
	}
	if total > 0 {
		m.expirations.Add(uint64(total))
	}
	return total
}

// Stats returns a point-in-time snapshot of router metrics.
func (m *PrefixMesh) Stats() MeshStats {
	if m == nil {
		return MeshStats{}
	}
	var entries, tenants int64
	var lookups, hits, misses uint64
	for _, s := range m.shards {
		s.mu.RLock()
		entries += int64(s.entries)
		tenants += int64(len(s.tenants))
		s.mu.RUnlock()
		lookups += s.lookups.Load()
		hits += s.hits.Load()
		misses += s.misses.Load()
	}
	return MeshStats{
		Entries:     entries,
		Tenants:     tenants,
		Lookups:     lookups,
		Hits:        hits,
		Misses:      misses,
		Inserts:     m.inserts.Load(),
		Updates:     m.updates.Load(),
		Evictions:   m.evictions.Load(),
		Expirations: m.expirations.Load(),
	}
}

// --- Radix tree internal operations (caller holds shard write lock) ---

func insertRadixPath(root *radixNode, path []string) *radixNode {
	curr := root
	idx := 0
	for idx < len(path) {
		first := path[idx]
		child := curr.children[first]
		if child == nil {
			leaf := &radixNode{
				tenantID: root.tenantID,
				parent:   curr,
				edge:     slices.Clone(path[idx:]),
			}
			if curr.children == nil {
				curr.children = make(map[string]*radixNode, 2)
			}
			curr.children[first] = leaf
			return leaf
		}

		// Find longest common prefix between path[idx:] and child.edge.
		common := 0
		rem := len(path) - idx
		limit := len(child.edge)
		if rem < limit {
			limit = rem
		}
		for common < limit && child.edge[common] == path[idx+common] {
			common++
		}

		if common == len(child.edge) {
			// Entire compressed edge matched; descend.
			curr = child
			idx += common
			continue
		}

		// Split child.edge at `common`.
		splitNode := &radixNode{
			tenantID: root.tenantID,
			parent:   curr,
			edge:     slices.Clone(child.edge[:common]),
			children: make(map[string]*radixNode, 2),
		}
		child.edge = slices.Clone(child.edge[common:])
		child.parent = splitNode
		splitNode.children[child.edge[0]] = child
		curr.children[first] = splitNode

		idx += common
		if idx == len(path) {
			return splitNode
		}

		leaf := &radixNode{
			tenantID: root.tenantID,
			parent:   splitNode,
			edge:     slices.Clone(path[idx:]),
		}
		splitNode.children[path[idx]] = leaf
		return leaf
	}
	return curr
}

func (ts *tenantState) pushFront(e *replicaEntry) {
	e.prev = nil
	e.next = ts.lruHead
	if ts.lruHead != nil {
		ts.lruHead.prev = e
	} else {
		ts.lruTail = e
	}
	ts.lruHead = e
}

func (ts *tenantState) unlink(e *replicaEntry) {
	if e.prev != nil {
		e.prev.next = e.next
	} else {
		ts.lruHead = e.next
	}
	if e.next != nil {
		e.next.prev = e.prev
	} else {
		ts.lruTail = e.prev
	}
	e.prev = nil
	e.next = nil
}

func (ts *tenantState) moveToFront(e *replicaEntry) {
	if ts.lruHead == e {
		return
	}
	ts.unlink(e)
	ts.pushFront(e)
}

// selectEvictionVictim scans a small tail window (up to 8 entries) of a single
// tenant's LRU to prefer expired entries first and otherwise evict the entry
// with the oldest atomic lastAccessNano timestamp.
func (ts *tenantState) selectEvictionVictim(nowNano int64) *replicaEntry {
	const probeLimit = 8
	var victim *replicaEntry
	var oldestAccess int64

	curr := ts.lruTail
	for i := 0; i < probeLimit && curr != nil; i++ {
		prev := curr.prev
		if curr.expiresAtNano <= nowNano {
			return curr
		}
		acc := curr.lastAccessNano.Load()
		if victim == nil || acc < oldestAccess {
			victim = curr
			oldestAccess = acc
		}
		curr = prev
	}
	return victim
}

// selectVictimTenantLocked chooses which tenant to evict from when a shard is
// over capacity:
//  1. Prefer any tenant with an already-expired tail entry (zero live loss).
//  2. If the inserting tenant exceeds its fair share (max(1, maxEntries/len(tenants))),
//     evict strictly from the inserting tenant so noisy neighbors cannot evict others.
//  3. Otherwise evict from the tenant holding the most entries in this shard.
func (s *meshShard) selectVictimTenantLocked(inserting *tenantState, nowNano int64) *tenantState {
	if len(s.tenants) == 0 {
		return nil
	}
	if len(s.tenants) == 1 {
		return inserting
	}
	// 1. Reclaim expired tail entry first if available.
	for _, ts := range s.tenants {
		if ts.lruTail != nil && ts.lruTail.expiresAtNano <= nowNano {
			return ts
		}
	}
	// 2. Fair-share isolation: if inserting tenant is above its share, evict from itself.
	fairShare := s.maxEntries / len(s.tenants)
	if fairShare < 1 {
		fairShare = 1
	}
	if inserting != nil && inserting.entries > fairShare {
		return inserting
	}
	// 3. Otherwise evict from the heaviest tenant in the shard.
	var heaviest *tenantState
	for _, ts := range s.tenants {
		if ts.entries == 0 {
			continue
		}
		if heaviest == nil || ts.entries > heaviest.entries {
			heaviest = ts
		}
	}
	return heaviest
}

func (s *meshShard) removeEntryLocked(ts *tenantState, e *replicaEntry) {
	ts.unlink(e)
	ts.entries--
	s.entries--
	node := e.node
	if node == nil {
		return
	}
	delete(node.replicas, e.replicaID)
	e.node = nil
	s.pruneNodeLocked(node)
}

// pruneNodeLocked deletes empty leaf nodes and coalesces single-child internal
// nodes without replicas back into compressed radix edges.
func (s *meshShard) pruneNodeLocked(node *radixNode) {
	for node != nil {
		if node.parent == nil {
			// Tenant root.
			if len(node.replicas) == 0 && len(node.children) == 0 {
				delete(s.tenants, node.tenantID)
			}
			return
		}
		if len(node.replicas) > 0 {
			return
		}
		if len(node.children) == 0 {
			parent := node.parent
			delete(parent.children, node.edge[0])
			node.parent = nil
			node = parent
			continue
		}
		if len(node.children) == 1 {
			// Coalesce node with its sole child to preserve radix compression.
			var sole *radixNode
			for _, c := range node.children {
				sole = c
			}
			mergedEdge := make([]string, 0, len(node.edge)+len(sole.edge))
			mergedEdge = append(mergedEdge, node.edge...)
			mergedEdge = append(mergedEdge, sole.edge...)
			sole.edge = mergedEdge
			sole.parent = node.parent
			node.parent.children[mergedEdge[0]] = sole
			node.parent = nil
			node.children = nil
			return
		}
		return
	}
}
