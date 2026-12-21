package scheduled

import (
	"crypto/rand"
	"encoding/hex"
	"errors"
	"sort"
	"sync"
	"time"
)

var (
	// ErrJobNotFound is returned when a scheduled job is not found, including
	// a job that belongs to another principal.
	ErrJobNotFound = errors.New("scheduled job not found")
	// ErrJobNotCancellable is returned when the owner cancels a job that is no
	// longer pending.
	ErrJobNotCancellable = errors.New("scheduled job cannot be cancelled")
	// ErrOrgLimitExceeded is returned when the org has too many pending jobs.
	ErrOrgLimitExceeded = errors.New("maximum pending jobs exceeded for this organization")
	// ErrLeaseLost is returned when a fenced update or renewal runs with a
	// lease that has expired or been superseded by another replica.
	ErrLeaseLost = errors.New("scheduled job lease lost")
)

// interruptedJobMessage is recorded when a leased running job's holder stops
// before storing an outcome. The job is not retried automatically because its
// upstream call may already have been sent.
const interruptedJobMessage = "interrupted: the replica running this job stopped; its outcome is unknown and it was not retried"

// Lease represents exclusive execution ownership of one scheduled job attempt.
// Fence increases monotonically on every claim so a replica whose lease expired
// cannot overwrite the job state after another replica reaps it.
type Lease struct {
	ID    string
	Owner string
	Fence int64
}

// StoreError is how a shared-store backend failure surfaces. It intentionally
// carries neither raw backend errors nor keys or job payloads.
type StoreError struct {
	Op          string
	CircuitOpen bool
}

func (e *StoreError) Error() string {
	if e.CircuitOpen {
		return "scheduled store " + e.Op + ": redis unavailable (circuit open)"
	}
	return "scheduled store " + e.Op + ": redis operation failed"
}

// NewJobID returns "sched-" followed by 128 random bits from crypto/rand, in
// hex. It is never derived from the request id.
func NewJobID() string {
	b := make([]byte, 16)
	if _, err := rand.Read(b); err != nil {
		panic("crypto/rand.Read failed: " + err.Error())
	}
	return "sched-" + hex.EncodeToString(b)
}

// Store manages scheduled job persistence.
type Store interface {
	Create(job *ScheduledJob) error
	Get(id string) (*ScheduledJob, error)
	GetForOrg(id, orgID string) (*ScheduledJob, error)
	// GetForPrincipal returns the job only to its owner; any other principal
	// gets ErrJobNotFound, exactly as for an unknown id. An empty principal
	// owns nothing, and a job without an owner is returned to no one; the same
	// holds for CancelForPrincipal and ListByPrincipal.
	GetForPrincipal(id, principal string) (*ScheduledJob, error)
	// CancelForPrincipal checks the owner and cancels in one step. Another
	// principal gets ErrJobNotFound and the job is left unchanged; the owner
	// gets ErrJobNotCancellable (with the job) when it is no longer pending.
	CancelForPrincipal(id, principal string) (*ScheduledJob, error)
	Update(job *ScheduledJob) error
	Delete(id string) error
	ListByOrg(orgID string, status string, limit int) ([]*ScheduledJob, error)
	// ListByPrincipal lists only the principal's own jobs.
	ListByPrincipal(principal string, status string, limit int) ([]*ScheduledJob, error)
	GetDueJobs(now time.Time, limit int) ([]*ScheduledJob, error)
	// Claim moves the job from pending to running only if it is still pending
	// (compare and swap) and due, and returns a copy. A job cancelled after it
	// was picked is not claimed, so it does not run; nor is a stale pick of a
	// job that went back to pending to wait for a retry.
	Claim(id string) (*ScheduledJob, bool)
	CountPendingByOrg(orgID string) int
	GarbageCollect(now time.Time)
}

// LeaseStore is implemented by shared stores (such as RedisStore) that
// coordinate scheduled job execution across multiple gateway replicas using
// fenced single-runner leases.
type LeaseStore interface {
	Store
	// ClaimLease atomically moves a due pending job to running, acquires a
	// fenced lease for owner with duration ttl, and returns a copy of the job
	// alongside its lease. Returns (nil, Lease{}, false, nil) when the job is
	// missing, no longer pending, not yet due, or already leased.
	ClaimLease(id, owner string, ttl time.Duration) (*ScheduledJob, Lease, bool, error)
	// RenewLease extends the lease TTL only while owner and fence still match.
	// Returns ErrLeaseLost if the lease expired or was superseded.
	RenewLease(lease Lease, ttl time.Duration) error
	// FinishLease atomically verifies owner and fence, writes the updated job
	// state (completed, failed, or pending for retry), refreshes indexes and
	// TTLs, and deletes the lease. Returns ErrLeaseLost if the lease expired.
	FinishLease(lease Lease, job *ScheduledJob) error
	// ReapExpiredLeases finds running jobs whose lease has expired and marks
	// them failed with interruptedJobMessage so they never stay running
	// indefinitely and are never executed twice.
	ReapExpiredLeases(now time.Time) (int, error)
}

// cloneJob copies a job, including its maps, so callers never share state with
// the store. Request and Response bytes are never modified in place.
func cloneJob(j *ScheduledJob) *ScheduledJob {
	c := *j
	if j.Metadata != nil {
		c.Metadata = make(map[string]string, len(j.Metadata))
		for k, v := range j.Metadata {
			c.Metadata[k] = v
		}
	}
	if j.Headers != nil {
		c.Headers = make(map[string]string, len(j.Headers))
		for k, v := range j.Headers {
			c.Headers[k] = v
		}
	}
	return &c
}

func cloneJobs(in []*ScheduledJob) []*ScheduledJob {
	out := make([]*ScheduledJob, len(in))
	for i, j := range in {
		out[i] = cloneJob(j)
	}
	return out
}

// defaultStoreResultTTL is how long a cancelled job stays readable when the
// scheduler has not set the result TTL.
const defaultStoreResultTTL = 24 * time.Hour

// MemoryStore is an in-memory implementation of Store. It keeps its own copy of
// every job and returns copies, so the scheduler and the handlers never touch
// the stored struct without the lock.
type MemoryStore struct {
	mu             sync.RWMutex
	jobs           map[string]*ScheduledJob
	maxPendingJobs int
	resultTTL      time.Duration
}

// SetResultTTL sets how long a cancelled job stays before it is collected.
func (s *MemoryStore) SetResultTTL(ttl time.Duration) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.resultTTL = ttl
}

// GetForOrg returns the job only when it belongs to orgID, and ErrJobNotFound
// otherwise so a job id from another org reveals nothing. An orgID of "" is the
// no-org tenant (single-tenant or org-less keys), not a wildcard.
func (s *MemoryStore) GetForOrg(id, orgID string) (*ScheduledJob, error) {
	j, err := s.Get(id)
	if err != nil {
		return nil, err
	}
	if j.OrgID != orgID {
		return nil, ErrJobNotFound
	}
	return j, nil
}

// Claim implements Store.
func (s *MemoryStore) Claim(id string) (*ScheduledJob, bool) {
	s.mu.Lock()
	defer s.mu.Unlock()
	j, ok := s.jobs[id]
	now := time.Now()
	if !ok || j.Status != StatusPending || j.ScheduledAt.After(now) {
		return nil, false
	}
	j.Status = StatusRunning
	j.UpdatedAt = now
	return cloneJob(j), true
}

// NewMemoryStore creates an in-memory store.
func NewMemoryStore(maxPendingJobs int) *MemoryStore {
	if maxPendingJobs <= 0 {
		maxPendingJobs = 1000
	}
	return &MemoryStore{
		jobs:           make(map[string]*ScheduledJob),
		maxPendingJobs: maxPendingJobs,
		resultTTL:      defaultStoreResultTTL,
	}
}

func (s *MemoryStore) Create(job *ScheduledJob) error {
	s.mu.Lock()
	defer s.mu.Unlock()

	// Check org limit.
	if s.maxPendingJobs > 0 {
		count := 0
		for _, j := range s.jobs {
			if j.OrgID == job.OrgID && j.Status == StatusPending {
				count++
			}
		}
		if count >= s.maxPendingJobs {
			return ErrOrgLimitExceeded
		}
	}

	s.jobs[job.ID] = cloneJob(job)
	return nil
}

func (s *MemoryStore) Get(id string) (*ScheduledJob, error) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	j, ok := s.jobs[id]
	if !ok {
		return nil, ErrJobNotFound
	}
	return cloneJob(j), nil
}

// ownedBy reports whether j belongs to principal. An empty principal owns
// nothing and a job with no owner belongs to no one (fail closed).
func ownedBy(j *ScheduledJob, principal string) bool {
	return principal != "" && j.Principal == principal
}

func (s *MemoryStore) GetForPrincipal(id, principal string) (*ScheduledJob, error) {
	s.mu.RLock()
	defer s.mu.RUnlock()
	j, ok := s.jobs[id]
	if !ok || !ownedBy(j, principal) {
		return nil, ErrJobNotFound
	}
	return cloneJob(j), nil
}

func (s *MemoryStore) CancelForPrincipal(id, principal string) (*ScheduledJob, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	j, ok := s.jobs[id]
	if !ok || !ownedBy(j, principal) {
		return nil, ErrJobNotFound
	}
	if !j.CanCancel() {
		return cloneJob(j), ErrJobNotCancellable
	}
	now := time.Now()
	j.Status = StatusCancelled
	j.UpdatedAt = now
	// Without an expiry the garbage collector would never free the job.
	j.ExpiresAt = now.Add(s.resultTTL)
	return cloneJob(j), nil
}

func (s *MemoryStore) ListByPrincipal(principal string, status string, limit int) ([]*ScheduledJob, error) {
	s.mu.RLock()
	defer s.mu.RUnlock()

	var results []*ScheduledJob
	for _, j := range s.jobs {
		if !ownedBy(j, principal) {
			continue
		}
		if status != "" && j.Status != status {
			continue
		}
		results = append(results, j)
	}

	// Sort by created_at descending.
	sort.Slice(results, func(i, k int) bool {
		return results[i].CreatedAt.After(results[k].CreatedAt)
	})

	if limit > 0 && len(results) > limit {
		results = results[:limit]
	}
	return cloneJobs(results), nil
}

func (s *MemoryStore) Update(job *ScheduledJob) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if _, ok := s.jobs[job.ID]; !ok {
		return ErrJobNotFound
	}
	c := cloneJob(job)
	c.UpdatedAt = time.Now()
	s.jobs[job.ID] = c
	return nil
}

func (s *MemoryStore) Delete(id string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if _, ok := s.jobs[id]; !ok {
		return ErrJobNotFound
	}
	delete(s.jobs, id)
	return nil
}

func (s *MemoryStore) ListByOrg(orgID string, status string, limit int) ([]*ScheduledJob, error) {
	s.mu.RLock()
	defer s.mu.RUnlock()

	var results []*ScheduledJob
	for _, j := range s.jobs {
		if j.OrgID != orgID {
			continue
		}
		if status != "" && j.Status != status {
			continue
		}
		results = append(results, j)
	}

	// Sort by created_at descending.
	sort.Slice(results, func(i, k int) bool {
		return results[i].CreatedAt.After(results[k].CreatedAt)
	})

	if limit > 0 && len(results) > limit {
		results = results[:limit]
	}
	return cloneJobs(results), nil
}

func (s *MemoryStore) GetDueJobs(now time.Time, limit int) ([]*ScheduledJob, error) {
	s.mu.Lock()
	defer s.mu.Unlock()

	var due []*ScheduledJob
	for _, j := range s.jobs {
		if j.Status == StatusPending && !j.ScheduledAt.After(now) {
			due = append(due, j)
		}
	}

	// Sort by scheduled_at ascending (oldest first).
	sort.Slice(due, func(i, k int) bool {
		return due[i].ScheduledAt.Before(due[k].ScheduledAt)
	})

	if limit > 0 && len(due) > limit {
		due = due[:limit]
	}
	return cloneJobs(due), nil
}

func (s *MemoryStore) CountPendingByOrg(orgID string) int {
	s.mu.RLock()
	defer s.mu.RUnlock()
	count := 0
	for _, j := range s.jobs {
		if j.OrgID == orgID && j.Status == StatusPending {
			count++
		}
	}
	return count
}

func (s *MemoryStore) GarbageCollect(now time.Time) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for id, j := range s.jobs {
		if j.IsTerminal() && !j.ExpiresAt.IsZero() && now.After(j.ExpiresAt) {
			delete(s.jobs, id)
		}
	}
}
