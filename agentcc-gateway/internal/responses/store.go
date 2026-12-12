package responses

import (
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// DefaultResponseTTL is how long stored responses are kept.
const DefaultResponseTTL = 24 * time.Hour

// StoreError reports a shared response-store backend failure without naming
// Redis keys, response IDs, response payloads, or raw backend error text.
type StoreError struct {
	Op          string
	CircuitOpen bool
}

func (e *StoreError) Error() string {
	if e.CircuitOpen {
		return "responses store " + e.Op + ": redis unavailable (circuit open)"
	}
	return "responses store " + e.Op + ": redis operation failed"
}

// StoredResponse holds a response for later retrieval.
type StoredResponse struct {
	ID        string
	OrgID     string
	Body      []byte // Raw JSON response body
	CreatedAt time.Time
	ExpiresAt time.Time
}

// Store is a thread-safe response store for the Responses API backed by either
// process memory or Redis.
type Store struct {
	mu        sync.RWMutex
	responses map[string]*StoredResponse
	ttl       time.Duration
	redis     *redisBackend
}

// NewStore creates a new in-memory response store.
func NewStore(ttl time.Duration) *Store {
	if ttl <= 0 {
		ttl = DefaultResponseTTL
	}
	return &Store{
		responses: make(map[string]*StoredResponse),
		ttl:       ttl,
	}
}

// NewRedisStore creates a Redis-backed response store shared across replicas.
func NewRedisStore(client *redisstate.Client, prefix string, ttl time.Duration) *Store {
	if ttl <= 0 {
		ttl = DefaultResponseTTL
	}
	return &Store{
		responses: make(map[string]*StoredResponse),
		ttl:       ttl,
		redis:     newRedisBackend(client, prefix, ttl),
	}
}

// Shared reports whether the store is backed by Redis rather than local memory.
func (s *Store) Shared() bool {
	return s.redis != nil
}

// Put stores a response.
func (s *Store) Put(id, orgID string, body []byte) {
	_ = s.PutErr(id, orgID, body)
}

// PutErr stores a response, returning a *StoreError on shared-store failure.
func (s *Store) PutErr(id, orgID string, body []byte) error {
	now := time.Now()
	rec := &StoredResponse{
		ID:        id,
		OrgID:     orgID,
		Body:      append([]byte(nil), body...),
		CreatedAt: now,
		ExpiresAt: now.Add(s.ttl),
	}
	if s.redis != nil {
		return s.redis.put(rec)
	}
	s.mu.Lock()
	s.responses[id] = rec
	s.mu.Unlock()
	return nil
}

// Get retrieves a response by ID. Returns nil if not found or expired.
// Enforces org isolation — orgID must match if set.
func (s *Store) Get(id, orgID string) *StoredResponse {
	r, _ := s.GetErr(id, orgID)
	return r
}

// GetErr retrieves a response by ID with org isolation, returning a *StoreError on backend failure.
func (s *Store) GetErr(id, orgID string) (*StoredResponse, error) {
	if s.redis != nil {
		return s.redis.get(id, orgID)
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	r := s.responses[id]
	if r == nil {
		return nil, nil
	}
	if time.Now().After(r.ExpiresAt) {
		return nil, nil
	}
	if r.OrgID != "" && orgID != "" && r.OrgID != orgID {
		return nil, nil
	}
	return r, nil
}

// Delete removes a response by ID. Returns true if deleted.
// Enforces org isolation.
func (s *Store) Delete(id, orgID string) bool {
	ok, _ := s.DeleteErr(id, orgID)
	return ok
}

// DeleteErr removes a response by ID with org isolation, returning a *StoreError on backend failure.
func (s *Store) DeleteErr(id, orgID string) (bool, error) {
	if s.redis != nil {
		return s.redis.delete(id, orgID)
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	r := s.responses[id]
	if r == nil {
		return false, nil
	}
	if r.OrgID != "" && orgID != "" && r.OrgID != orgID {
		return false, nil
	}
	delete(s.responses, id)
	return true, nil
}

// CleanExpired removes all expired responses. Returns the count removed.
func (s *Store) CleanExpired() int {
	if s.redis != nil {
		return 0
	}
	now := time.Now()
	s.mu.Lock()
	defer s.mu.Unlock()

	removed := 0
	for id, r := range s.responses {
		if now.After(r.ExpiresAt) {
			delete(s.responses, id)
			removed++
		}
	}
	return removed
}
