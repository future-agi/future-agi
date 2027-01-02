package cache

import (
	"slices"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// SemanticStore caches responses by prompt text (see TextToken).
// Thread-safe with per-store mutex. Uses brute-force linear scan.
type SemanticStore struct {
	mu       sync.Mutex
	entries  []*semanticEntry
	maxSize  int
	bytes    int64 // what the entries hold, see responseSize
	maxBytes int64 // 0 = no limit
}

type semanticEntry struct {
	token     string // TextToken of the prompt
	scope     string // tenant partition (OrgScope); search never crosses it
	model     string
	key       string // exact-match key for dedup
	response  *models.ChatCompletionResponse
	size      int64
	expiresAt time.Time
	lastUsed  time.Time
}

// NewSemanticStore creates a new text-match cache store.
func NewSemanticStore(maxEntries int) *SemanticStore {
	if maxEntries <= 0 {
		maxEntries = 50000
	}
	return &SemanticStore{
		entries: make([]*semanticEntry, 0, 1024),
		maxSize: maxEntries,
	}
}

// NewSemanticStoreWithMaxBytes is NewSemanticStore with a limit on the memory
// the entries hold too. 0 is no limit.
func NewSemanticStoreWithMaxBytes(maxEntries int, maxBytes int64) *SemanticStore {
	s := NewSemanticStore(maxEntries)
	s.maxBytes = maxBytes
	return s
}

// Search returns the response stored under scope for the same text and model,
// or nil.
func (s *SemanticStore) Search(scope, text, model string) *models.ChatCompletionResponse {
	token := TextToken(text)

	s.mu.Lock()
	defer s.mu.Unlock()

	now := time.Now()
	for _, e := range s.entries {
		// Scope is the tenant.
		if e.token != token || e.scope != scope || e.model != model || now.After(e.expiresAt) {
			continue
		}
		e.lastUsed = now
		return copyResponse(e.response)
	}
	return nil
}

// Set stores the response to text under scope.
func (s *SemanticStore) Set(scope, key, text, model string, resp *models.ChatCompletionResponse, ttl time.Duration) {
	if ttl <= 0 || resp == nil {
		return
	}

	now := time.Now()
	entry := &semanticEntry{
		token:     TextToken(text),
		scope:     scope,
		model:     model,
		key:       key,
		response:  resp,
		expiresAt: now.Add(ttl),
		lastUsed:  now,
	}
	entry.size = entryOverhead + int64(len(entry.token)+len(scope)+len(model)+len(key)) + responseSize(resp)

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
