package async

import (
	"encoding/json"
	"slices"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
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

	// CallerMetadataKeys records the Metadata keys supplied by the caller
	// (x-agentcc-metadata header or request body metadata) so queued execution
	// restores RequestContext.CustomMetadataKeys before running the pipeline.
	CallerMetadataKeys []string `json:"caller_metadata_keys,omitempty"`

	// Principal is derived from verified key metadata at submission, never a client org header.
	// Empty identifies jobs in explicitly unauthenticated deployments.
	Principal string `json:"-"`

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

// Store is a thread-safe in-memory store for async jobs.
type Store struct {
	mu   sync.RWMutex
	jobs map[string]*Job
}

// NewStore creates a new async job store.
func NewStore() *Store {
	return &Store{
		jobs: make(map[string]*Job),
	}
}

// Put stores a job.
func (s *Store) Put(job *Job) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.jobs[job.ID] = job
}

// Get retrieves a job by ID. Returns a snapshot copy (nil if not found).
func (s *Store) Get(id string) *Job {
	s.mu.RLock()
	defer s.mu.RUnlock()
	job := s.jobs[id]
	if job == nil {
		return nil
	}
	return job.snapshot()
}

// GetForOrg retrieves a job by ID, verifying org ownership.
// Returns a snapshot copy (nil if not found or if the org doesn't match).
func (s *Store) GetForOrg(id, orgID string) *Job {
	s.mu.RLock()
	defer s.mu.RUnlock()
	job := s.jobs[id]
	if job == nil {
		return nil
	}
	// If orgID is set on the job, verify it matches.
	if job.OrgID != "" && orgID != "" && job.OrgID != orgID {
		return nil
	}
	return job.snapshot()
}

// GetForPrincipal returns the same absence result for missing and non-owned jobs.
func (s *Store) GetForPrincipal(id, principal string) *Job {
	s.mu.RLock()
	defer s.mu.RUnlock()
	job := s.jobs[id]
	if job == nil || job.Principal != principal {
		return nil
	}
	return job.snapshot()
}

// snapshot returns a shallow copy of the Job safe for reading outside the lock.
func (j *Job) snapshot() *Job {
	cp := *j
	cp.CallerMetadataKeys = slices.Clone(j.CallerMetadataKeys)
	cp.CancelFn = nil // don't leak cancel function
	return &cp
}

// Update applies a mutation function to a job under the write lock.
// Returns false if the job was not found.
func (s *Store) Update(id string, fn func(job *Job)) bool {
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
	return s.cancel(id, nil)
}

// CancelForPrincipal checks ownership and removes the live job in the same critical section.
// A missing job and a job belonging to another principal are indistinguishable.
func (s *Store) CancelForPrincipal(id, principal string) bool {
	return s.cancel(id, &principal)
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
	s.mu.RLock()
	defer s.mu.RUnlock()
	return len(s.jobs)
}
