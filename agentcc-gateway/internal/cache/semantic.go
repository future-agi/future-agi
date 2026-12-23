package cache

import (
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// SemanticStore caches responses by prompt text (see TextToken).
// Thread-safe with per-store mutex. Uses brute-force linear scan.
type SemanticStore struct {
	mu      sync.Mutex
	entries []*semanticEntry
	maxSize int
}

type semanticEntry struct {
	token     string // TextToken of the prompt
	scope     string // tenant partition (OrgScope); search never crosses it
	model     string
	key       string // exact-match key for dedup
	response  *models.ChatCompletionResponse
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

	token := TextToken(text)

	s.mu.Lock()
	defer s.mu.Unlock()

	now := time.Now()
	expiresAt := now.Add(ttl)

	// Check for dedup by key.
	for _, e := range s.entries {
		if e.key == key && e.model == model && e.scope == scope {
			e.token = token
			e.response = resp
			e.expiresAt = expiresAt
			e.lastUsed = now
			return
		}
	}

	// Evict expired entries first.
	s.evictExpiredLocked(now)

	// Evict LRU if at capacity.
	for len(s.entries) >= s.maxSize {
		s.evictOldestLocked()
	}

	s.entries = append(s.entries, &semanticEntry{
		token:     token,
		scope:     scope,
		model:     model,
		key:       key,
		response:  resp,
		expiresAt: expiresAt,
		lastUsed:  now,
	})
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
		}
	}
	// Clear dangling pointers.
	for i := n; i < len(s.entries); i++ {
		s.entries[i] = nil
	}
	s.entries = s.entries[:n]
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
	// Remove by swapping with last.
	last := len(s.entries) - 1
	s.entries[oldest] = s.entries[last]
	s.entries[last] = nil
	s.entries = s.entries[:last]
}
