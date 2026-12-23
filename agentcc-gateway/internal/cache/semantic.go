package cache

import (
	"slices"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// SemanticStore provides vector similarity-based caching.
// Thread-safe with per-store mutex. Uses brute-force linear scan.
type SemanticStore struct {
	mu        sync.Mutex
	entries   []*semanticEntry
	threshold float64
	dims      int
	maxSize   int
	bytes     int64 // what the entries hold, see responseSize
	maxBytes  int64 // 0 = no limit
}

type semanticEntry struct {
	vector    []float32
	scope     string // tenant partition (OrgScope); search never crosses it
	model     string
	key       string // exact-match key for dedup
	entitySig string // canonical signature of distinctive IDs/numbers in prompt
	response  *models.ChatCompletionResponse
	size      int64
	expiresAt time.Time
	lastUsed  time.Time
}

// NewSemanticStore creates a new semantic cache store.
func NewSemanticStore(threshold float64, dims, maxEntries int) *SemanticStore {
	if threshold <= 0 || threshold > 1 {
		threshold = 0.95
	}
	if dims <= 0 {
		dims = 256
	}
	if maxEntries <= 0 {
		maxEntries = 50000
	}
	return &SemanticStore{
		entries:   make([]*semanticEntry, 0, 1024),
		threshold: threshold,
		dims:      dims,
		maxSize:   maxEntries,
	}
}

// NewSemanticStoreWithMaxBytes is NewSemanticStore with a limit on the memory
// the entries hold too. 0 is no limit.
func NewSemanticStoreWithMaxBytes(threshold float64, dims, maxEntries int, maxBytes int64) *SemanticStore {
	s := NewSemanticStore(threshold, dims, maxEntries)
	s.maxBytes = maxBytes
	return s
}

// SearchResult contains a semantic cache hit.
type SearchResult struct {
	Response   *models.ChatCompletionResponse
	Similarity float64
}

// Search finds the most similar cached response for the given vector and model
// among the entries stored under scope. Returns nil if no match exceeds the
// threshold.
func (s *SemanticStore) Search(scope string, vector []float32, model string) *SearchResult {
	return s.search(scope, "", false, vector, model)
}

// SearchWithText finds the most similar cached response while requiring exact
// agreement on any distinctive identifier or numeric tokens in promptText.
// Entries stored without text-guard metadata fail closed (cache miss).
func (s *SemanticStore) SearchWithText(scope, promptText string, vector []float32, model string) *SearchResult {
	return s.search(scope, EntityGuardToken(promptText), true, vector, model)
}

func (s *SemanticStore) search(scope, entitySig string, checkEntity bool, vector []float32, model string) *SearchResult {
	s.mu.Lock()
	defer s.mu.Unlock()

	now := time.Now()
	var bestEntry *semanticEntry
	var bestSim float64

	for _, e := range s.entries {
		// Skip expired.
		if now.After(e.expiresAt) {
			continue
		}
		// Scope (the tenant) and model must match.
		if e.scope != scope || e.model != model {
			continue
		}
		if checkEntity && (e.entitySig == "" || e.entitySig != entitySig) {
			continue
		}

		sim := CosineSimilarity(vector, e.vector)
		if sim >= s.threshold && sim > bestSim {
			bestSim = sim
			bestEntry = e
		}
	}

	if bestEntry == nil {
		return nil
	}

	bestEntry.lastUsed = now
	return &SearchResult{
		Response:   copyResponse(bestEntry.response),
		Similarity: bestSim,
	}
}

// Set stores a vector entry in the semantic cache under scope.
func (s *SemanticStore) Set(scope, key string, vector []float32, model string, resp *models.ChatCompletionResponse, ttl time.Duration) {
	s.set(scope, key, "", vector, model, resp, ttl)
}

// SetWithText stores a vector entry together with the prompt's distinctive
// identifier/numeric token signature for exact-entity verification on SearchWithText.
func (s *SemanticStore) SetWithText(scope, key, promptText string, vector []float32, model string, resp *models.ChatCompletionResponse, ttl time.Duration) {
	s.set(scope, key, EntityGuardToken(promptText), vector, model, resp, ttl)
}

func (s *SemanticStore) set(scope, key, entitySig string, vector []float32, model string, resp *models.ChatCompletionResponse, ttl time.Duration) {
	if ttl <= 0 || resp == nil {
		return
	}

	now := time.Now()
	entry := &semanticEntry{
		vector:    vector,
		scope:     scope,
		model:     model,
		key:       key,
		entitySig: entitySig,
		response:  resp,
		expiresAt: now.Add(ttl),
		lastUsed:  now,
	}
	entry.size = entryOverhead + int64(4*cap(vector)+len(scope)+len(model)+len(key)+len(entitySig)) + responseSize(resp)

	s.mu.Lock()
	defer s.mu.Unlock()

	// The entry being replaced goes first, also when the new response is too
	// large to store, as in Store.Set.
	for i, e := range s.entries {
		if e.key == key && e.model == model && e.scope == scope {
			s.removeAtLocked(i)
			break
		}
	}
	if s.maxBytes > 0 && entry.size > s.maxBytes {
		return
	}

	// Evict expired entries first.
	s.evictExpiredLocked(now)

	s.makeRoomLocked(entry.size)

	s.entries = append(s.entries, entry)
	s.bytes += entry.size
}

// Len returns the number of entries.
func (s *SemanticStore) Len() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return len(s.entries)
}

// Dims returns the configured vector dimensions.
func (s *SemanticStore) Dims() int {
	return s.dims
}

func (s *SemanticStore) evictExpiredLocked(now time.Time) {
	n := 0
	for _, e := range s.entries {
		if !now.After(e.expiresAt) {
			s.entries[n] = e
			n++
		} else {
			s.bytes -= e.size
		}
	}
	// Clear dangling pointers.
	for i := n; i < len(s.entries); i++ {
		s.entries[i] = nil
	}
	s.entries = s.entries[:n]
}

// makeRoomLocked evicts the least recently used entries until both limits have
// room for one more entry of the given size.
func (s *SemanticStore) makeRoomLocked(size int64) {
	full := func() bool {
		return len(s.entries) >= s.maxSize || (s.maxBytes > 0 && s.bytes+size > s.maxBytes)
	}
	if full() {
		s.evictOldestLocked()
	}
	if !full() {
		return
	}
	// A large reply can need the room of many small ones: order the entries
	// once, instead of a scan for each eviction.
	slices.SortFunc(s.entries, func(a, b *semanticEntry) int { return b.lastUsed.Compare(a.lastUsed) })
	for full() {
		s.removeAtLocked(len(s.entries) - 1)
	}
}

func (s *SemanticStore) evictOldestLocked() {
	if len(s.entries) == 0 {
		return
	}
	oldest := 0
	for i := 1; i < len(s.entries); i++ {
		if s.entries[i].lastUsed.Before(s.entries[oldest].lastUsed) {
			oldest = i
		}
	}
	s.removeAtLocked(oldest)
}

// removeAtLocked removes the entry at i by swapping it with the last.
func (s *SemanticStore) removeAtLocked(i int) {
	s.bytes -= s.entries[i].size
	last := len(s.entries) - 1
	s.entries[i] = s.entries[last]
	s.entries[last] = nil
	s.entries = s.entries[:last]
}
