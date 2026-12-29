package async

import (
	"context"
	"encoding/json"
	"errors"
	"slices"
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

// DefaultMaxPayloadBytes is the per-object serialized payload size limit for
// the shared Redis async-job store (4 MiB, well below the 50 MB request body limit).
const DefaultMaxPayloadBytes = 4 << 20

// ErrPayloadTooLarge is returned when a serialized async job exceeds the shared
// async store's per-object size limit.
var ErrPayloadTooLarge = errors.New("async job payload exceeds shared store limit")

// ErrJobExpired is returned when a job's ExpiresAt has passed before the shared
// async store could keep it, so the job was not stored.
var ErrJobExpired = errors.New("async job expired before it was stored")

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
	Provider     string                         `json:"provider,omitempty"` // the provider that ran the job, set when it finishes
	CreatedAt    time.Time                      `json:"created_at"`
	StartedAt    *time.Time                     `json:"started_at,omitempty"`
	CompletedAt  *time.Time                     `json:"completed_at,omitempty"`
	TTL          time.Duration                  `json:"-"`
	ExpiresAt    time.Time                      `json:"expires_at"`

	// CredentialSource is whose credentials the provider call that ran the
	// job used: "org" (the org's own provider config) or "platform" (the
	// gateway's). Set with Provider; "" when no provider was called.
	CredentialSource string `json:"credential_source,omitempty"`

	// CallerMetadataKeys records the Metadata keys supplied by the caller
	// (x-agentcc-metadata header or request body metadata) so queued execution
	// restores RequestContext.CustomMetadataKeys before running the pipeline.
	CallerMetadataKeys []string `json:"caller_metadata_keys,omitempty"`

	// Routing records the validated routing preferences parsed from the
	// request body (provider, models, route, plugins, transforms, etc.) so
	// another replica claiming this job preserves the caller's routing rules.
	Routing *models.RoutingOptions `json:"routing,omitempty"`

	// Principal is who owns the job, from the verified key at submission,
	// never a client header: "org:<id>" for a key with an org, "key:<id>" for
	// a key without one. Empty only where key auth is explicitly off.
	Principal string `json:"-"`

	// Exec runs the job. The handler that admitted the request builds it, so
	// the job runs with that request's routing and pipeline. A job without
	// one fails: the worker resolves nothing itself.
	Exec Executor `json:"-"`

	// SubmitterKeyID, SubmitterOrgID and SubmitterHash preserve the verified
	// credential identity across Redis without storing a raw bearer token.
	SubmitterKeyID string `json:"-"`
	SubmitterOrgID string `json:"-"`
	SubmitterHash  string `json:"-"`

	// CancelFn stops the running Exec. The worker sets it when the job
	// starts; removing the job (DeleteForOrg, Cancel, CancelForPrincipal,
	// DeleteForOwner) calls it. Snapshots never carry it.
	CancelFn func() `json:"-"`
}

// Executor runs a job's request and reports what it produced. The context
// carries the job's timeout and is cancelled when the job is deleted.
type Executor func(ctx context.Context) (*Execution, error)

// Execution is what running a job produced: the response (nil on failure),
// the provider that ran it, and the request metadata the pipeline left.
// CredentialSource is whose credentials that provider used: "org" or
// "platform", "" when no provider was called.
type Execution struct {
	Response         *models.ChatCompletionResponse
	Provider         string
	CredentialSource string
	Metadata         map[string]string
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
	Provider     string           `json:"provider,omitempty"`
	Response     json.RawMessage  `json:"response,omitempty"`
	Error        *models.APIError `json:"error,omitempty"`

	// CredentialSource is "org" or "platform"; see Job.CredentialSource.
	CredentialSource string `json:"credential_source,omitempty"`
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
		Provider:     j.Provider,
		Error:        redactedResponseError(j.Error),

		CredentialSource: j.CredentialSource,
	}

	if j.Response != nil {
		data, _ := json.Marshal(j.Response)
		jr.Response = data
	}

	return jr
}

// redactedResponseError is apiErr as a client may see it, redacted as
// models.WriteError redacts an error body: credentials are removed from its
// message, type and code and from its metadata's string values. A provider's
// parsed error copies the upstream's type, code and metadata as it gave them,
// and the job's error is encoded as it is, not through models.WriteError.
// Every other field is unchanged, and an error with no credential in it is
// returned as it is. The stored error is not modified.
func redactedResponseError(apiErr *models.APIError) *models.APIError {
	if apiErr == nil {
		return nil
	}
	redacted := *apiErr
	redacted.Message = models.RedactForCaller(apiErr.Message)
	redacted.Type = models.RedactForCaller(apiErr.Type)
	redacted.Code = models.RedactForCaller(apiErr.Code)
	redacted.Metadata = models.RedactErrorMetadata(apiErr.Metadata)
	redacted.Param = models.RedactParam(apiErr.Param)
	return &redacted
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

// SetMaxPayloadBytes overrides the per-object payload limit on a Redis-backed
// async store. Non-positive values reset it to DefaultMaxPayloadBytes.
func (s *Store) SetMaxPayloadBytes(n int) {
	if s.redis == nil {
		return
	}
	if n <= 0 {
		n = DefaultMaxPayloadBytes
	}
	s.redis.maxPayloadBytes = n
}

// Put stores a job.
func (s *Store) Put(job *Job) {
	_ = s.PutErr(job)
}

// PutErr stores a job, returning a *StoreError on shared-store backend failure,
// or ErrPayloadTooLarge or ErrJobExpired for a job the shared store does not keep.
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
// Returns a snapshot copy (nil if not found or if the job's org is not orgID
// exactly: "" is the no-org tenant, not a wildcard).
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
		if job.OrgID != orgID {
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
	if job.OrgID != orgID {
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

func cloneRoutingOptions(r *models.RoutingOptions) *models.RoutingOptions {
	if r == nil {
		return nil
	}
	raw, err := json.Marshal(r)
	if err != nil {
		cp := *r
		return &cp
	}
	var cp models.RoutingOptions
	if err := json.Unmarshal(raw, &cp); err != nil {
		fallback := *r
		return &fallback
	}
	return &cp
}

// snapshot returns a shallow copy of the Job safe for reading outside the lock.
// It leaves out the executor and the cancel function: only the worker runs a
// job, and only removing it (remove) stops one.
func (j *Job) snapshot() *Job {
	cp := *j
	cp.Exec = nil
	cp.CallerMetadataKeys = slices.Clone(j.CallerMetadataKeys)
	cp.Routing = cloneRoutingOptions(j.Routing)
	cp.CancelFn = nil // don't leak cancel function
	if j.Metadata != nil {
		cp.Metadata = make(map[string]string, len(j.Metadata))
		for k, v := range j.Metadata {
			cp.Metadata[k] = v
		}
	}
	return &cp
}

// start moves a queued job to processing and records cancel as the way to
// stop it, in one step, so a delete either comes first (and the job never
// runs) or finds cancel to call. It hands the job's executor to the caller
// and drops it from the job, which may stay stored for its TTL after it
// runs. It returns false when the job is gone or no longer queued.
func (s *Store) start(id string, cancel context.CancelFunc) (Executor, *Job, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	job := s.jobs[id]
	if job == nil || job.Status != StatusQueued {
		return nil, nil, false
	}
	now := time.Now()
	job.Status = StatusProcessing
	job.StartedAt = &now
	job.CancelFn = cancel
	exec := job.Exec
	job.Exec = nil
	return exec, job.snapshot(), true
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

// ownedBy reports whether job belongs to the caller with orgID and principal.
// An org's job belongs to the org (every key of the org reads it), whatever
// principal it was stored with. A job with no org belongs to its principal
// exactly: the key without an org that submitted it, or, with key auth off,
// the single tenant ("").
func ownedBy(job *Job, orgID, principal string) bool {
	if job.OrgID != orgID {
		return false
	}
	return orgID != "" || job.Principal == principal
}

// GetForOwner retrieves a job its caller owns (ownedBy). A missing job,
// another org's job and another key's job are the same nil.
func (s *Store) GetForOwner(id, orgID, principal string) *Job {
	job, _ := s.GetForOwnerErr(id, orgID, principal)
	return job
}

// GetForOwnerErr retrieves a job its caller owns (ownedBy), returning a
// *StoreError on backend failure.
func (s *Store) GetForOwnerErr(id, orgID, principal string) (*Job, error) {
	if s.redis != nil {
		job, err := s.redis.get(id)
		if err != nil || job == nil || !ownedBy(job, orgID, principal) {
			return nil, err
		}
		return job, nil
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	job := s.jobs[id]
	if job == nil || !ownedBy(job, orgID, principal) {
		return nil, nil
	}
	return job.snapshot(), nil
}

// DeleteForOrg removes a job that belongs to orgID (exactly, as GetForOrg)
// and stops it if it is running: the context its executor runs under is
// cancelled, so the provider call ends. It reports false, and leaves the job
// untouched, when there is no such job in orgID.
func (s *Store) DeleteForOrg(id, orgID string) bool {
	return s.remove(id, func(job *Job) bool { return job.OrgID == orgID }) != nil
}

// DeleteForOwner removes and stops a job its caller owns (ownedBy), checking
// ownership and removing it in one critical section. A job of another org
// or another key is left untouched.
func (s *Store) DeleteForOwner(id, orgID, principal string) bool {
	removed, _ := s.DeleteForOwnerErr(id, orgID, principal)
	return removed != nil
}

// DeleteForOwnerErr removes and stops a job its caller owns (ownedBy),
// returning a *StoreError on backend failure. It returns the job as the
// removal found it, or nil when it removed none: StatusQueued means that no
// worker had claimed the job, and none can any more.
func (s *Store) DeleteForOwnerErr(id, orgID, principal string) (*Job, error) {
	if s.redis != nil {
		removed, err := s.redis.cancel(id, &principal)
		if err != nil {
			return nil, err
		}
		if removed != nil {
			s.invokeLocalCancel(id)
		}
		return removed, nil
	}
	return s.remove(id, func(job *Job) bool { return ownedBy(job, orgID, principal) }), nil
}

// Cancel removes a job and stops it if it is running. Returns false if the
// job was not found.
func (s *Store) Cancel(id string) bool {
	ok, _ := s.CancelErr(id)
	return ok
}

// CancelErr cancels and removes a job, returning a *StoreError on backend failure.
func (s *Store) CancelErr(id string) (bool, error) {
	if s.redis != nil {
		removed, err := s.redis.cancel(id, nil)
		if err != nil {
			return false, err
		}
		if removed != nil {
			s.invokeLocalCancel(id)
		}
		return removed != nil, nil
	}
	return s.remove(id, nil) != nil, nil
}

// CancelForPrincipal checks ownership and removes the live job in the same
// critical section. A missing job and a job belonging to another principal
// are indistinguishable.
func (s *Store) CancelForPrincipal(id, principal string) bool {
	ok, _ := s.CancelForPrincipalErr(id, principal)
	return ok
}

// CancelForPrincipalErr checks ownership and removes the job atomically,
// returning a *StoreError on backend failure.
func (s *Store) CancelForPrincipalErr(id, principal string) (bool, error) {
	if s.redis != nil {
		removed, err := s.redis.cancel(id, &principal)
		if err != nil {
			return false, err
		}
		if removed != nil {
			s.invokeLocalCancel(id)
		}
		return removed != nil, nil
	}
	return s.remove(id, func(job *Job) bool { return job.Principal == principal }) != nil, nil
}

// remove deletes the job when owns accepts it (nil accepts any), marks it
// cancelled if it was still queued or processing, and calls its CancelFn
// after releasing the lock, so a cancel callback cannot deadlock on s.mu.
// It returns a snapshot of the job from before it was marked. A job owns
// refuses is left untouched, and the result is nil, as for a missing job.
func (s *Store) remove(id string, owns func(*Job) bool) *Job {
	s.mu.Lock()
	job := s.jobs[id]
	if job == nil || (owns != nil && !owns(job)) {
		s.mu.Unlock()
		return nil
	}
	removed := job.snapshot()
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
	return removed
}

// Delete removes a job.
func (s *Store) Delete(id string) bool {
	if s.redis != nil {
		removed, _ := s.redis.cancel(id, nil)
		if removed != nil {
			s.invokeLocalCancel(id)
		}
		return removed != nil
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
