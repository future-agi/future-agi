package responses

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

// DefaultResponseTTL is how long stored responses are kept.
const DefaultResponseTTL = 24 * time.Hour

// DefaultMaxPayloadBytes is the per-object payload size limit for the shared
// Redis response store: the 10 MiB that the gateway reads of a provider's
// response, and room for what the gateway itself writes into it (store: true).
const DefaultMaxPayloadBytes = 10<<20 + 64<<10

// ErrPayloadTooLarge is returned when a response body exceeds the shared
// response store's per-object size limit.
var ErrPayloadTooLarge = errors.New("response payload exceeds shared store limit")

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
	// bodyOnDisk is set when Body is empty here and in the store's folder.
	bodyOnDisk bool
	// recorded is set when the store's folder has the id and the binding of a
	// streamed response, whose body follows once it is checked.
	recorded bool
	// ContinuationBinding is an opaque upstream namespace, never sent to callers.
	// An empty binding permits retrieval only, not native continuation.
	ContinuationBinding string
	// ProviderID is the provider that answered; with Redis, a pending response
	// is refreshed through it.
	ProviderID string
	// Pending marks a background response whose final answer has not been stored.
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
	// payer is who pays for a pending background response, until TakePayerErr
	// takes it. Every copy of a record shares it.
	payer *atomic.Pointer[[]byte]
}

// Store is a thread-safe response store for the Responses API backed by
// process memory, a folder on disk or Redis.
// Each org has its own response ids: the same id stores and reads separately
// per org, so no org can hold, read, replace or delete another org's
// response, whatever id its upstream answers with.
type Store struct {
	mu        sync.RWMutex
	responses map[storeKey]*StoredResponse // unused with Redis
	ttl       time.Duration
	redis     *redisBackend
	dir       *dirBackend
	// refused holds what RefuseOrg says when only memory keeps the responses.
	refused statedir.Refused
	// now supplies the current time; nil uses time.Now.
	now func() time.Time
}

func (s *Store) currentTime() time.Time {
	if s.now != nil {
		return s.now()
	}
	return time.Now()
}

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
		refused:   make(statedir.Refused),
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

// SetMaxPayloadBytes overrides the per-object payload limit on a Redis-backed
// store. Non-positive values reset it to DefaultMaxPayloadBytes.
func (s *Store) SetMaxPayloadBytes(n int) {
	if s.redis == nil {
		return
	}
	if n <= 0 {
		n = DefaultMaxPayloadBytes
	}
	s.redis.maxPayloadBytes = n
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
	return s.PutBackgroundErr(id, orgID, binding, providerID, body, nil, refresh)
}

// PutBackgroundErr is PutWithRefreshErr with payer, which says who pays for the
// answer once it is final. It is kept for TakePayerErr only while the response
// is pending.
func (s *Store) PutBackgroundErr(id, orgID, binding, providerID string, body, payer []byte, refresh func(context.Context) ([]byte, error)) (bool, error) {
	now := s.currentTime()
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
	if refresh == nil {
		payer = nil
	}
	if s.redis != nil {
		return s.redis.put(rec, payer)
	}
	if payer != nil {
		rec.payer = new(atomic.Pointer[[]byte])
		rec.payer.Store(&payer)
	}

	key := storeKey{orgID: orgID, id: id}
	s.mu.Lock()
	current := s.responses[key]
	if current != nil && current.deleted && !s.currentTime().After(current.ExpiresAt) || s.refused.Has(orgID) {
		s.mu.Unlock()
		return false, nil
	}
	if current := s.responses[key]; current != nil && current.recorded && current.ContinuationBinding == binding && !s.currentTime().After(current.ExpiresAt) {
		rec.recorded = len(body) == 0 && refresh == nil
	}
	s.responses[key] = rec
	s.mu.Unlock()
	if s.dir != nil {
		s.saveOrKeepInMemory(key)
	}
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
	r := s.responses[storeKey{orgID: orgID, id: id}]
	s.mu.RUnlock()
	if r == nil || r.deleted || (len(r.Body) == 0 && !r.bodyOnDisk) {
		return nil, nil
	}
	if s.currentTime().After(r.ExpiresAt) {
		return nil, nil
	}
	if r.bodyOnDisk {
		return s.readFromDir(r)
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
	return r != nil && !r.deleted && r.ContinuationBinding == binding && !s.currentTime().After(r.ExpiresAt), nil
}

// ContinuationMetaErr returns the creating provider ID and continuation binding
// for any live response owned by orgID, including unfinished streams whose
// final body has not been written yet.
func (s *Store) ContinuationMetaErr(id, orgID string) (providerID, binding string, found bool, err error) {
	if s.redis != nil {
		return s.redis.continuationMeta(id, orgID)
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	r := s.responses[storeKey{orgID: orgID, id: id}]
	if r == nil || r.deleted || s.currentTime().After(r.ExpiresAt) {
		return "", "", false, nil
	}
	return r.ProviderID, r.ContinuationBinding, true, nil
}

// TakePayerErr returns the payer that r was put with, to the first call only,
// whichever replica makes it. Every later call, and one for a response that was
// deleted or replaced, returns nil.
func (s *Store) TakePayerErr(r *StoredResponse) ([]byte, error) {
	if s.redis != nil {
		return s.redis.takePayer(r)
	}
	if r.payer == nil {
		return nil, nil
	}
	s.mu.RLock()
	current := s.responses[storeKey{orgID: r.OrgID, id: r.ID}]
	s.mu.RUnlock()
	if current == nil || current.payer != r.payer {
		return nil, nil
	}
	if payer := r.payer.Swap(nil); payer != nil {
		return *payer, nil
	}
	return nil, nil
}

// Update replaces only the snapshot that was polled. A concurrent refresh or
// new POST wins over a stale poll, and deletion or expiry cannot be undone.
// Refreshing preserves the original TTL and continuation binding. Terminal
// responses release the provider reference and need no more upstream calls.
func (s *Store) Update(previous *StoredResponse, body []byte, pending bool) *StoredResponse {
	r, _ := s.UpdateErr(previous, body, pending)
	return r
}

// UpdateErr is Update, returning a *StoreError on backend failure. Redis does
// not take a body over its size limit: this caller gets it, and the record
// stays pending, so that the next GET, on any replica, polls again.
func (s *Store) UpdateErr(previous *StoredResponse, body []byte, pending bool) (*StoredResponse, error) {
	if s.redis != nil {
		first, err := s.redis.update(previous, body, pending)
		if err != nil {
			return nil, err
		}
		current, err := s.GetErr(previous.ID, previous.OrgID)
		if current == nil || len(body) <= s.redis.payloadLimit() {
			return current, err
		}
		if first {
			slog.Warn("a finished background response is too large to store: each GET asks the provider for it", "response_id", previous.ID, "bytes", len(body))
		}
		answer := *current
		answer.Body = body
		return &answer, nil
	}
	key := storeKey{orgID: previous.OrgID, id: previous.ID}
	updated := s.update(key, previous, body, pending)
	if s.dir == nil || updated == nil {
		return updated, nil
	}
	if updated.bodyOnDisk {
		updated, _ = s.readFromDir(updated)
		return updated, nil
	}
	if !pending {
		s.saveOrKeepInMemory(key)
	}
	return updated, nil
}

func (s *Store) update(key storeKey, previous *StoredResponse, body []byte, pending bool) *StoredResponse {
	s.mu.Lock()
	defer s.mu.Unlock()
	current := s.responses[key]
	if current == nil || current.deleted || s.currentTime().After(current.ExpiresAt) {
		return nil
	}
	if current != previous {
		return current
	}
	updated := *current
	updated.Body = body
	updated.Pending = pending
	if !pending {
		updated.Refresh = nil
	}
	s.responses[key] = &updated
	return &updated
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
	k := storeKey{orgID: orgID, id: id}
	current := s.responses[k]
	if current == nil || current.deleted {
		s.mu.Unlock()
		return false, nil
	}
	now := s.currentTime()
	tombstone := &StoredResponse{
		deleted:   true,
		ID:        id,
		OrgID:     orgID,
		CreatedAt: now,
		ExpiresAt: now.Add(s.ttl),
	}
	s.responses[k] = tombstone
	s.mu.Unlock()
	if s.dir != nil {
		if err := s.save(k); err != nil {
			// Still on the disk, so not deleted: the caller can try again.
			s.mu.Lock()
			if s.responses[k] == tombstone {
				s.responses[k] = current
			}
			s.mu.Unlock()
			return false, fmt.Errorf("responses store delete: %w", err)
		}
	}
	return true, nil
}

// RefuseOrg makes the store take no new response of orgID for an hour, or take
// them again. Redis goes on taking them, and drops them when they expire.
func (s *Store) RefuseOrg(orgID string, refuse bool) {
	switch {
	case s.redis != nil:
	case s.dir != nil:
		s.dir.dir.RefuseOwner(orgID, refuse)
	default:
		s.mu.Lock()
		defer s.mu.Unlock()
		s.refused.Set(orgID, refuse)
	}
}

// RemoveOrg removes every response of orgID. others is the number of damaged
// records in the folder that do not say whose they are. After an error the call
// can be repeated. In Redis the responses stay until they expire.
func (s *Store) RemoveOrg(orgID string) (removed, others int, err error) {
	inFolder := map[storeKey]bool{}
	if s.dir != nil {
		s.mu.RLock()
		for key := range s.responses {
			if key.orgID == orgID && s.dir.dir.Size(key.recordName()) > 0 {
				inFolder[key] = true
			}
		}
		s.mu.RUnlock()
		if removed, others, err = s.dir.dir.RemoveOwner(orgID); err != nil {
			err = fmt.Errorf("responses store remove: %w", err)
		}
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	for key, r := range s.responses {
		if key.orgID != orgID || s.dir != nil && s.dir.dir.Size(key.recordName()) > 0 {
			continue
		}
		delete(s.responses, key)
		// In the folder it is counted already.
		if !r.deleted && !inFolder[key] {
			removed++
		}
	}
	return removed, others, err
}

// KeepClean calls CleanExpired at every interval until ctx ends.
func (s *Store) KeepClean(ctx context.Context, every time.Duration) {
	tick := time.NewTicker(every)
	defer tick.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-tick.C:
			s.cleanExpired(ctx)
		}
	}
}

// CleanExpired removes expired responses and tombstones. Returns the count removed.
func (s *Store) CleanExpired() int {
	return s.cleanExpired(context.Background())
}

// cleanExpired takes one record at a time, so that no caller waits for it, and
// stops when ctx ends.
func (s *Store) cleanExpired(ctx context.Context) int {
	if s.redis != nil {
		return 0
	}
	now := s.currentTime()
	s.mu.RLock()
	var expired []storeKey
	for k, r := range s.responses {
		if now.After(r.ExpiresAt) {
			expired = append(expired, k)
		}
	}
	s.mu.RUnlock()

	removed := 0
	for _, k := range expired {
		if ctx.Err() != nil {
			break
		}
		s.mu.Lock()
		// A new response may have taken the id meanwhile.
		r := s.responses[k]
		gone := r != nil && now.After(r.ExpiresAt)
		if gone {
			delete(s.responses, k)
		}
		s.mu.Unlock()
		if !gone {
			continue
		}
		removed++
		if s.dir != nil {
			s.removeExpired(k)
		}
	}
	if s.dir != nil {
		if err := s.dir.dir.RemoveSetAside(now.Add(-s.ttl)); err != nil {
			slog.Warn("damaged responses cannot be removed from the disk", "error", err)
		}
	}
	if s.dir != nil && removed > 0 {
		if err := s.dir.dir.Sync(); err != nil {
			slog.Warn("the removal of expired responses may not outlast a power cut", "error", err)
		}
	}
	return removed
}
