package responses

import (
	"context"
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
	// deleted marks a payload-free tombstone retained for a full TTL after DELETE.
	deleted bool
	// ContinuationBinding is an opaque upstream namespace, never sent to callers.
	// An empty binding permits retrieval only, not native continuation.
	ContinuationBinding string
	// ProviderID is the provider that answered; with Redis, a pending response
	// is refreshed through it.
	ProviderID string
	// Pending marks a background response whose final answer has not been read.
	Pending   bool
	ID        string
	OrgID     string
	Body      []byte // Raw JSON response body
	CreatedAt time.Time
	ExpiresAt time.Time
	// Refresh is set only while a background response is pending, and only
	// without Redis: a function cannot be shared between replicas. It captures
	// its originating provider, never a pooled request context.
	Refresh func(context.Context) ([]byte, error)
}

// Store is a thread-safe response store for the Responses API backed by either
// process memory or Redis.
// Each org has its own response ids: the same id stores and reads separately
// per org, so no org can hold, read, replace or delete another org's
// response, whatever id its upstream answers with.
type Store struct {
	mu        sync.RWMutex
	responses map[storeKey]*StoredResponse // unused with Redis
	swept     time.Time                    // when expired responses were last removed
	ttl       time.Duration
	redis     *redisBackend
}

// sweepEvery is how often a write removes the expired responses from memory.
const sweepEvery = time.Minute

// storeKey is a response's id within the org that stored it ("" is the
// no-org tenant, not a wildcard).
type storeKey struct {
	orgID, id string
}

// NewStore creates a new in-memory response store.
func NewStore(ttl time.Duration) *Store {
	if ttl <= 0 {
		ttl = DefaultResponseTTL
	}
	return &Store{
		responses: make(map[storeKey]*StoredResponse),
		ttl:       ttl,
	}
}

// NewRedisStore creates a Redis-backed response store shared across replicas.
func NewRedisStore(client *redisstate.Client, prefix string, ttl time.Duration) *Store {
	if ttl <= 0 {
		ttl = DefaultResponseTTL
	}
	return &Store{ttl: ttl, redis: newRedisBackend(client, prefix, ttl)}
}

// Shared reports whether the store is backed by Redis rather than local memory.
func (s *Store) Shared() bool {
	return s.redis != nil
}

// Put stores a response under orgID unless that org has deleted the ID within
// the tombstone retention window. Another org's IDs never block or change this
// org's responses. An existing live response in the same org is replaced.
func (s *Store) Put(id, orgID string, body []byte) bool {
	return s.PutBound(id, orgID, "", body)
}

// PutErr stores a response, returning a *StoreError on shared-store failure.
func (s *Store) PutErr(id, orgID string, body []byte) error {
	_, err := s.PutWithRefreshErr(id, orgID, "", "", append([]byte(nil), body...), nil)
	return err
}

// PutBound stores an upstream response and its continuation authority together.
// A nil body records a streaming ID before a checked answer is available for
// retrieval. Such a record may authorize a continuation but Get cannot expose it.
func (s *Store) PutBound(id, orgID, binding string, body []byte) bool {
	return s.PutWithRefresh(id, orgID, binding, body, nil)
}

// PutWithRefresh stores a bound snapshot with an optional background retrieval
// call. Published snapshots are immutable, including their refresh function.
func (s *Store) PutWithRefresh(id, orgID, binding string, body []byte, refresh func(context.Context) ([]byte, error)) bool {
	ok, _ := s.PutWithRefreshErr(id, orgID, binding, "", body, refresh)
	return ok
}

// PutWithRefreshErr stores a bound snapshot with an optional background retrieval
// call and returns any shared-store write error instead of swallowing it. With
// Redis the call itself is not kept: the response is marked pending, and any
// replica makes the call again from providerID and binding.
func (s *Store) PutWithRefreshErr(id, orgID, binding, providerID string, body []byte, refresh func(context.Context) ([]byte, error)) (bool, error) {
	now := time.Now()
	rec := &StoredResponse{
		ContinuationBinding: binding,
		ProviderID:          providerID,
		Pending:             refresh != nil,
		ID:                  id,
		OrgID:               orgID,
		Body:                body,
		CreatedAt:           now,
		ExpiresAt:           now.Add(s.ttl),
		Refresh:             refresh,
	}
	if s.redis != nil {
		return s.redis.put(rec)
	}

	key := storeKey{orgID: orgID, id: id}
	s.mu.Lock()
	defer s.mu.Unlock()
	if now.Sub(s.swept) >= sweepEvery {
		s.swept = now
		s.removeExpiredLocked(now)
	}
	if current := s.responses[key]; current != nil && current.deleted && !now.After(current.ExpiresAt) {
		return false, nil
	}
	s.responses[key] = rec
	return true, nil
}

// Get retrieves a response by ID. Returns nil if not found, expired, or not
// stored under orgID exactly: "" is the no-org tenant, not a wildcard.
func (s *Store) Get(id, orgID string) *StoredResponse {
	r, _ := s.GetErr(id, orgID)
	return r
}

// GetErr retrieves a response by ID with org isolation, returning a *StoreError on backend failure.
func (s *Store) GetErr(id, orgID string) (*StoredResponse, error) {
	if s.redis != nil {
		r, err := s.redis.get(id, orgID)
		if r == nil || len(r.Body) == 0 {
			return nil, err
		}
		return r, nil
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	r := s.responses[storeKey{orgID: orgID, id: id}]
	if r == nil || r.deleted || len(r.Body) == 0 {
		return nil, nil
	}
	if time.Now().After(r.ExpiresAt) {
		return nil, nil
	}
	return r, nil
}

// CanContinue requires both the exact tenant and the effective upstream
// namespace. Records from Put (without a binding), expired and deleted records
// cannot authorize provider-side context, even when the ID still exists upstream.
func (s *Store) CanContinue(id, orgID, binding string) bool {
	ok, _ := s.CanContinueErr(id, orgID, binding)
	return ok
}

// CanContinueErr is CanContinue, returning a *StoreError on backend failure.
func (s *Store) CanContinueErr(id, orgID, binding string) (bool, error) {
	if binding == "" {
		return false, nil
	}
	if s.redis != nil {
		stored, err := s.redis.binding(id, orgID)
		return err == nil && stored == binding, err
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	r := s.responses[storeKey{orgID: orgID, id: id}]
	return r != nil && !r.deleted && r.ContinuationBinding == binding && !time.Now().After(r.ExpiresAt), nil
}

// Update replaces only the snapshot that was polled. A concurrent refresh or
// new POST wins over a stale poll, and deletion or expiry cannot be undone.
// Refreshing preserves the original TTL and continuation binding. Terminal
// responses release the provider reference and need no more upstream calls.
func (s *Store) Update(previous *StoredResponse, body []byte, pending bool) *StoredResponse {
	r, _ := s.UpdateErr(previous, body, pending)
	return r
}

// UpdateErr is Update, returning a *StoreError on backend failure.
func (s *Store) UpdateErr(previous *StoredResponse, body []byte, pending bool) (*StoredResponse, error) {
	if s.redis != nil {
		if err := s.redis.update(previous, body, pending); err != nil {
			return nil, err
		}
		return s.GetErr(previous.ID, previous.OrgID)
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	key := storeKey{orgID: previous.OrgID, id: previous.ID}
	current := s.responses[key]
	if current == nil || current.deleted || time.Now().After(current.ExpiresAt) {
		return nil, nil
	}
	if current != previous {
		return current, nil
	}
	updated := *current
	updated.Body = body
	updated.Pending = pending
	if !pending {
		updated.Refresh = nil
	}
	s.responses[key] = &updated
	return &updated, nil
}

// Delete revokes a response stored under orgID exactly. A payload-free tombstone
// blocks in-flight publications for a full TTL from deletion, rather than only
// the old response's remaining lifetime. Returns false if absent or deleted.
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
	k := storeKey{orgID: orgID, id: id}
	if current := s.responses[k]; current == nil || current.deleted {
		return false, nil
	}
	now := time.Now()
	s.responses[k] = &StoredResponse{
		deleted:   true,
		ID:        id,
		OrgID:     orgID,
		CreatedAt: now,
		ExpiresAt: now.Add(s.ttl),
	}
	return true, nil
}

// CleanExpired removes expired responses and tombstones. Returns the count
// removed. Writes do the same once per sweepEvery; Redis expires its own.
func (s *Store) CleanExpired() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.removeExpiredLocked(time.Now())
}

func (s *Store) removeExpiredLocked(now time.Time) int {
	removed := 0
	for k, r := range s.responses {
		if now.After(r.ExpiresAt) {
			delete(s.responses, k)
			removed++
		}
	}
	return removed
}
