package async

import (
	"context"
	"encoding/json"
	"errors"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// JobStatus represents the state of an async job.
type JobStatus string

const (
	StatusQueued     JobStatus = "queued"
	StatusProcessing JobStatus = "processing"
	StatusCompleted  JobStatus = "completed"
	StatusFailed     JobStatus = "failed"
	StatusCancelled  JobStatus = "cancelled"
)

// StoreError reports a shared async-store backend failure without naming Redis
// keys, job IDs, request bodies, or raw backend error text.
type StoreError struct {
	Op          string
	CircuitOpen bool
}

func (e *StoreError) Error() string {
	if e.CircuitOpen {
		return "async store " + e.Op + ": redis unavailable (circuit open)"
	}
	return "async store " + e.Op + ": redis operation failed"
}

// Lease identifies a fenced single-worker claim on an async job.
type Lease struct {
	JobID string
	Owner string
	Fence int64
}

// ErrLeaseLost reports that a worker no longer owns the active lease on a job.
var ErrLeaseLost = errors.New("async job lease lost")

type submitterContextKey struct{}

type submitterInfo struct {
	keyID   string
	orgID   string
	keyHash string
}

func withSubmitter(ctx context.Context, keyID, orgID, keyHash string) context.Context {
	if keyID == "" {
		return ctx
	}
	return context.WithValue(ctx, submitterContextKey{}, submitterInfo{
		keyID:   keyID,
		orgID:   orgID,
		keyHash: keyHash,
	})
}

// SubmitterFromContext returns the non-bearer submitting key identity attached
// to an async job's execution context, when present.
func SubmitterFromContext(ctx context.Context) (keyID, orgID, keyHash string, ok bool) {
	info, ok := ctx.Value(submitterContextKey{}).(submitterInfo)
	if !ok || info.keyID == "" {
		return "", "", "", false
	}
	return info.keyID, info.orgID, info.keyHash, true
}

// Job represents an async inference job.
type Job struct {
	ID           string                         `json:"id"`
	Status       JobStatus                      `json:"status"`
	OrgID        string                         `json:"org_id,omitempty"`
	EndpointType string                         `json:"endpoint_type"` // "chat", "embedding", "image", etc.
	Request      *models.ChatCompletionRequest  `json:"request,omitempty"`
	Response     *models.ChatCompletionResponse `json:"response,omitempty"`
	Error        *models.APIError               `json:"error,omitempty"`
	Metadata     map[string]string              `json:"metadata,omitempty"`
	CreatedAt    time.Time                      `json:"created_at"`
	StartedAt    *time.Time                     `json:"started_at,omitempty"`
	CompletedAt  *time.Time                     `json:"completed_at,omitempty"`
	TTL          time.Duration                  `json:"-"`
	ExpiresAt    time.Time                      `json:"expires_at"`

	// Principal is derived from verified key metadata at submission, never a client org header.
	// Empty identifies jobs in explicitly unauthenticated deployments.
	Principal string `json:"-"`

	// SubmitterKeyID, SubmitterOrgID and SubmitterHash preserve the verified
	// credential identity across Redis without storing a raw bearer token.
	SubmitterKeyID string `json:"-"`
	SubmitterOrgID string `json:"-"`
	SubmitterHash  string `json:"-"`

	// CancelFn is set when the job is submitted for processing.
	CancelFn func() `json:"-"`
}

// JobResponse is the serialized form returned to clients.
type JobResponse struct {
	ID           string           `json:"id"`
	Status       JobStatus        `json:"status"`
	EndpointType string           `json:"endpoint_type"`
	CreatedAt    time.Time        `json:"created_at"`
	StartedAt    *time.Time       `json:"started_at,omitempty"`
	CompletedAt  *time.Time       `json:"completed_at,omitempty"`
	ExpiresAt    time.Time        `json:"expires_at"`
	Response     json.RawMessage  `json:"response,omitempty"`
	Error        *models.APIError `json:"error,omitempty"`
}

// ToResponse converts a Job to a client-facing JobResponse.
func (j *Job) ToResponse() *JobResponse {
	jr := &JobResponse{
		ID:           j.ID,
		Status:       j.Status,
		EndpointType: j.EndpointType,
		CreatedAt:    j.CreatedAt,
		StartedAt:    j.StartedAt,
		CompletedAt:  j.CompletedAt,
		ExpiresAt:    j.ExpiresAt,
	}
	if j.Error != nil {
		// Served from the job store, not through models.WriteError, so the
		// message is redacted here: an upstream's error text can quote a
		// credential back.
		e := *j.Error
		e.Message = models.RedactSecrets(e.Message)
		jr.Error = &e
	}

	if j.Response != nil {
		data, _ := json.Marshal(j.Response)
		jr.Response = data
	}

	return jr
}

// Store is a thread-safe store for async jobs backed by either process memory
// or Redis.
type Store struct {
	mu           sync.RWMutex
	jobs         map[string]*Job
	localCancels map[string]func()
	redis        *redisBackend
}

// NewStore creates a new in-memory async job store.
func NewStore() *Store {
	return &Store{
		jobs: make(map[string]*Job),
	}
}

// NewRedisStore creates a Redis-backed async job store shared across replicas.
func NewRedisStore(client *redisstate.Client, prefix string) *Store {
	return &Store{
		jobs:         make(map[string]*Job),
		localCancels: make(map[string]func()),
		redis:        newRedisBackend(client, prefix),
	}
}

// Shared reports whether the store is backed by Redis rather than local memory.
func (s *Store) Shared() bool {
	return s.redis != nil
}

// Put stores a job.
func (s *Store) Put(job *Job) {
	_ = s.PutErr(job)
}

// PutErr stores a job, returning a *StoreError on shared-store backend failure.
func (s *Store) PutErr(job *Job) error {
	if s.redis != nil {
		if job.CancelFn != nil {
			s.registerLocalCancel(job.ID, job.CancelFn)
		}
		return s.redis.put(job)
	}
	s.mu.Lock()
	s.jobs[job.ID] = job
	s.mu.Unlock()
	return nil
}

// Get retrieves a job by ID. Returns a snapshot copy (nil if not found).
func (s *Store) Get(id string) *Job {
	job, _ := s.GetErr(id)
	return job
}

// GetErr retrieves a job by ID, returning a *StoreError on backend failure.
func (s *Store) GetErr(id string) (*Job, error) {
	if s.redis != nil {
		return s.redis.get(id)
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	job := s.jobs[id]
	if job == nil {
		return nil, nil
	}
	return job.snapshot(), nil
}

// GetForOrg retrieves a job by ID, verifying org ownership.
// Returns a snapshot copy (nil if not found or if the org doesn't match).
func (s *Store) GetForOrg(id, orgID string) *Job {
	job, _ := s.GetForOrgErr(id, orgID)
	return job
}

// GetForOrgErr retrieves a job by ID verifying org ownership, returning a *StoreError on backend failure.
func (s *Store) GetForOrgErr(id, orgID string) (*Job, error) {
	if s.redis != nil {
		job, err := s.redis.get(id)
		if err != nil || job == nil {
			return nil, err
		}
		if job.OrgID != "" && orgID != "" && job.OrgID != orgID {
			return nil, nil
		}
		return job, nil
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	job := s.jobs[id]
	if job == nil {
		return nil, nil
	}
	// If orgID is set on the job, verify it matches.
	if job.OrgID != "" && orgID != "" && job.OrgID != orgID {
		return nil, nil
	}
	return job.snapshot(), nil
}

// GetForPrincipal returns the same absence result for missing and non-owned jobs.
func (s *Store) GetForPrincipal(id, principal string) *Job {
	job, _ := s.GetForPrincipalErr(id, principal)
	return job
}

// GetForPrincipalErr returns the job when owned by principal, nil when missing
// or owned by another principal, or a *StoreError on backend failure.
func (s *Store) GetForPrincipalErr(id, principal string) (*Job, error) {
	if s.redis != nil {
		job, err := s.redis.get(id)
		if err != nil || job == nil || job.Principal != principal {
			return nil, err
		}
		return job, nil
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	job := s.jobs[id]
	if job == nil || job.Principal != principal {
		return nil, nil
	}
	return job.snapshot(), nil
}

// snapshot returns a shallow copy of the Job safe for reading outside the lock.
func (j *Job) snapshot() *Job {
	cp := *j
	cp.CancelFn = nil // don't leak cancel function
	if j.Metadata != nil {
		cp.Metadata = make(map[string]string, len(j.Metadata))
		for k, v := range j.Metadata {
			cp.Metadata[k] = v
		}
	}
	return &cp
}

// Update applies a mutation function to a job under the write lock.
// Returns false if the job was not found.
func (s *Store) Update(id string, fn func(job *Job)) bool {
	if s.redis != nil {
		ok, _ := s.redis.update(id, func(job *Job) {
			fn(job)
			if job.CancelFn != nil {
				s.registerLocalCancel(id, job.CancelFn)
				job.CancelFn = nil
			}
		})
		return ok
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	job := s.jobs[id]
	if job == nil {
		return false
	}
	fn(job)
	return true
}

// start registers cancellation and claims a queued job atomically. A worker
// holding an earlier snapshot must not dispatch after the job has been removed.
func (s *Store) start(id string, cancel func()) bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	job := s.jobs[id]
	if job == nil || job.Status != StatusQueued {
		return false
	}
	now := time.Now()
	job.Status = StatusProcessing
	job.StartedAt = &now
	job.CancelFn = cancel
	return true
}

// Cancel invokes the live job's CancelFn (if any), marks it cancelled when
// it is still queued or processing, and removes it from the store.
// The cancel function is called after releasing the lock so a cancel
// callback cannot deadlock on s.mu. Returns false if the job was not found.
func (s *Store) Cancel(id string) bool {
	ok, _ := s.CancelErr(id)
	return ok
}

// CancelErr cancels and removes a job, returning a *StoreError on backend failure.
func (s *Store) CancelErr(id string) (bool, error) {
	if s.redis != nil {
		deleted, err := s.redis.cancel(id, nil)
		if err != nil {
			return false, err
		}
		if deleted {
			s.invokeLocalCancel(id)
		}
		return deleted, nil
	}
	return s.cancel(id, nil), nil
}

// CancelForPrincipal checks ownership and removes the live job in the same critical section.
// A missing job and a job belonging to another principal are indistinguishable.
func (s *Store) CancelForPrincipal(id, principal string) bool {
	ok, _ := s.CancelForPrincipalErr(id, principal)
	return ok
}

// CancelForPrincipalErr checks ownership and removes the job atomically,
// returning a *StoreError on backend failure.
func (s *Store) CancelForPrincipalErr(id, principal string) (bool, error) {
	if s.redis != nil {
		deleted, err := s.redis.cancel(id, &principal)
		if err != nil {
			return false, err
		}
		if deleted {
			s.invokeLocalCancel(id)
		}
		return deleted, nil
	}
	return s.cancel(id, &principal), nil
}

func (s *Store) cancel(id string, principal *string) bool {
	s.mu.Lock()
	job := s.jobs[id]
	if job == nil || (principal != nil && job.Principal != *principal) {
		s.mu.Unlock()
		return false
	}
	cancel := job.CancelFn
	if job.Status == StatusQueued || job.Status == StatusProcessing {
		now := time.Now()
		job.Status = StatusCancelled
		job.CompletedAt = &now
	}
	job.CancelFn = nil
	delete(s.jobs, id)
	s.mu.Unlock()

	if cancel != nil {
		cancel()
	}
	return true
}

// Delete removes a job.
func (s *Store) Delete(id string) bool {
	if s.redis != nil {
		deleted, _ := s.redis.cancel(id, nil)
		if deleted {
			s.invokeLocalCancel(id)
		}
		return deleted
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if _, ok := s.jobs[id]; ok {
		delete(s.jobs, id)
		return true
	}
	return false
}

// CleanExpired removes all expired jobs. Returns the number of jobs removed.
func (s *Store) CleanExpired() int {
	if s.redis != nil {
		return 0
	}
	now := time.Now()
	s.mu.Lock()
	defer s.mu.Unlock()

	removed := 0
	for id, job := range s.jobs {
		if !job.ExpiresAt.IsZero() && now.After(job.ExpiresAt) {
			delete(s.jobs, id)
			removed++
		}
	}
	return removed
}

// Count returns the number of jobs in the store.
func (s *Store) Count() int {
	if s.redis != nil {
		n, _ := s.redis.count()
		return n
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	return len(s.jobs)
}

// ReapExpiredLeases marks processing jobs whose worker lease expired as failed
// so they do not stay stuck in processing after a hard replica crash.
func (s *Store) ReapExpiredLeases() (int, error) {
	if s.redis == nil {
		return 0, nil
	}
	return s.redis.reapExpiredLeases(time.Now())
}

func (s *Store) registerLocalCancel(id string, cancel func()) {
	s.mu.Lock()
	if s.localCancels == nil {
		s.localCancels = make(map[string]func())
	}
	s.localCancels[id] = cancel
	s.mu.Unlock()
}

func (s *Store) unregisterLocalCancel(id string) {
	s.mu.Lock()
	delete(s.localCancels, id)
	s.mu.Unlock()
}

func (s *Store) invokeLocalCancel(id string) {
	s.mu.Lock()
	fn := s.localCancels[id]
	delete(s.localCancels, id)
	s.mu.Unlock()
	if fn != nil {
		fn()
	}
}
