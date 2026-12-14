package scheduled

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// memLeaseStore is an in-memory LeaseStore used so the multi-replica scheduler
// contract tests always run even when TEST_REDIS_ADDR is unset.
type memLeaseStore struct {
	mu             sync.Mutex
	jobs           map[string]*ScheduledJob
	fences         map[string]int64
	leases         map[string]memLease
	maxPendingJobs int
	resultTTL      time.Duration
}

type memLease struct {
	owner   string
	fence   int64
	expires time.Time
}

func newMemLeaseStore(maxPendingJobs int) *memLeaseStore {
	if maxPendingJobs <= 0 {
		maxPendingJobs = 1000
	}
	return &memLeaseStore{
		jobs:           make(map[string]*ScheduledJob),
		fences:         make(map[string]int64),
		leases:         make(map[string]memLease),
		maxPendingJobs: maxPendingJobs,
		resultTTL:      defaultStoreResultTTL,
	}
}

func (s *memLeaseStore) SetResultTTL(ttl time.Duration) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if ttl > 0 {
		s.resultTTL = ttl
	}
}

func (s *memLeaseStore) Create(job *ScheduledJob) error {
	s.mu.Lock()
	defer s.mu.Unlock()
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

func (s *memLeaseStore) Get(id string) (*ScheduledJob, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	j, ok := s.jobs[id]
	if !ok {
		return nil, ErrJobNotFound
	}
	return cloneJob(j), nil
}

func (s *memLeaseStore) GetForOrg(id, orgID string) (*ScheduledJob, error) {
	job, err := s.Get(id)
	if err != nil {
		return nil, err
	}
	if job.OrgID != orgID {
		return nil, ErrJobNotFound
	}
	return job, nil
}

func (s *memLeaseStore) GetForPrincipal(id, principal string) (*ScheduledJob, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	j, ok := s.jobs[id]
	if !ok || !ownedBy(j, principal) {
		return nil, ErrJobNotFound
	}
	return cloneJob(j), nil
}

func (s *memLeaseStore) CancelForPrincipal(id, principal string) (*ScheduledJob, error) {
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
	j.ExpiresAt = now.Add(s.resultTTL)
	return cloneJob(j), nil
}

func (s *memLeaseStore) Update(job *ScheduledJob) error {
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

func (s *memLeaseStore) Delete(id string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if _, ok := s.jobs[id]; !ok {
		return ErrJobNotFound
	}
	delete(s.jobs, id)
	delete(s.leases, id)
	return nil
}

func (s *memLeaseStore) ListByOrg(orgID string, status string, limit int) ([]*ScheduledJob, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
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
	sort.Slice(results, func(i, k int) bool { return results[i].CreatedAt.After(results[k].CreatedAt) })
	if limit > 0 && len(results) > limit {
		results = results[:limit]
	}
	return cloneJobs(results), nil
}

func (s *memLeaseStore) ListByPrincipal(principal string, status string, limit int) ([]*ScheduledJob, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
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
	sort.Slice(results, func(i, k int) bool { return results[i].CreatedAt.After(results[k].CreatedAt) })
	if limit > 0 && len(results) > limit {
		results = results[:limit]
	}
	return cloneJobs(results), nil
}

func (s *memLeaseStore) GetDueJobs(now time.Time, limit int) ([]*ScheduledJob, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var due []*ScheduledJob
	for _, j := range s.jobs {
		if j.Status == StatusPending && !j.ScheduledAt.After(now) {
			due = append(due, j)
		}
	}
	sort.Slice(due, func(i, k int) bool { return due[i].ScheduledAt.Before(due[k].ScheduledAt) })
	if limit > 0 && len(due) > limit {
		due = due[:limit]
	}
	return cloneJobs(due), nil
}

func (s *memLeaseStore) Claim(id string) (*ScheduledJob, bool) {
	j, _, ok, _ := s.ClaimLease(id, "local", defaultLeaseTTL)
	return j, ok
}

func (s *memLeaseStore) ClaimLease(id, owner string, ttl time.Duration) (*ScheduledJob, Lease, bool, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	now := time.Now()
	j, ok := s.jobs[id]
	if !ok || j.Status != StatusPending || j.ScheduledAt.After(now) {
		return nil, Lease{}, false, nil
	}
	if l, held := s.leases[id]; held && now.Before(l.expires) {
		return nil, Lease{}, false, nil
	}
	fence := s.fences[id] + 1
	s.fences[id] = fence
	j.Status = StatusRunning
	j.UpdatedAt = now
	s.leases[id] = memLease{owner: owner, fence: fence, expires: now.Add(ttl)}
	return cloneJob(j), Lease{ID: id, Owner: owner, Fence: fence}, true, nil
}

func (s *memLeaseStore) RenewLease(lease Lease, ttl time.Duration) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	now := time.Now()
	l, ok := s.leases[lease.ID]
	if !ok || l.owner != lease.Owner || l.fence != lease.Fence || !now.Before(l.expires) {
		return ErrLeaseLost
	}
	if _, exists := s.jobs[lease.ID]; !exists {
		return ErrLeaseLost
	}
	l.expires = now.Add(ttl)
	s.leases[lease.ID] = l
	return nil
}

func (s *memLeaseStore) FinishLease(lease Lease, job *ScheduledJob) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	now := time.Now()
	l, ok := s.leases[lease.ID]
	if !ok || l.owner != lease.Owner || l.fence != lease.Fence || !now.Before(l.expires) {
		return ErrLeaseLost
	}
	if _, exists := s.jobs[lease.ID]; !exists {
		return ErrJobNotFound
	}
	c := cloneJob(job)
	c.UpdatedAt = now
	s.jobs[lease.ID] = c
	delete(s.leases, lease.ID)
	return nil
}

func (s *memLeaseStore) ReapExpiredLeases(now time.Time) (int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	reaped := 0
	for id, j := range s.jobs {
		if j.Status != StatusRunning {
			continue
		}
		if l, ok := s.leases[id]; ok && now.Before(l.expires) {
			continue
		}
		s.fences[id]++
		j.Status = StatusFailed
		j.Error = interruptedJobMessage
		j.UpdatedAt = now
		j.ExpiresAt = now.Add(s.resultTTL)
		delete(s.leases, id)
		reaped++
	}
	return reaped, nil
}

func (s *memLeaseStore) CountPendingByOrg(orgID string) int {
	s.mu.Lock()
	defer s.mu.Unlock()
	n := 0
	for _, j := range s.jobs {
		if j.OrgID == orgID && j.Status == StatusPending {
			n++
		}
	}
	return n
}

func (s *memLeaseStore) GarbageCollect(now time.Time) {
	_, _ = s.ReapExpiredLeases(now)
	s.mu.Lock()
	defer s.mu.Unlock()
	for id, j := range s.jobs {
		if j.IsTerminal() && !j.ExpiresAt.IsZero() && now.After(j.ExpiresAt) {
			delete(s.jobs, id)
		}
	}
}

type leaseStorePair struct {
	replicaA LeaseStore
	replicaB LeaseStore
}

func newTestRedisNamespace(t *testing.T, addr string) (*redisstate.Client, string) {
	t.Helper()
	client, err := redisstate.NewClient(redisstate.Config{Address: addr, PoolSize: 20, Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	prefix := fmt.Sprintf("test:scheduled:%d:%s:", time.Now().UnixNano(), strings.ReplaceAll(t.Name(), "/", "_"))
	t.Cleanup(func() {
		defer client.Close()
		ctx := context.Background()
		var cursor uint64
		for {
			keys, next, err := client.Redis().Scan(ctx, cursor, prefix+"*", 1000).Result()
			if err != nil {
				t.Error(err)
				return
			}
			if len(keys) > 0 {
				if err := client.Redis().Del(ctx, keys...).Err(); err != nil {
					t.Error(err)
				}
			}
			cursor = next
			if cursor == 0 {
				return
			}
		}
	})
	return client, prefix
}

func forEachLeaseStore(t *testing.T, fn func(t *testing.T, pair leaseStorePair)) {
	t.Run("memory", func(t *testing.T) {
		s := newMemLeaseStore(100)
		fn(t, leaseStorePair{replicaA: s, replicaB: s})
	})
	if addr := os.Getenv("TEST_REDIS_ADDR"); addr != "" {
		t.Run("redis", func(t *testing.T) {
			client, prefix := newTestRedisNamespace(t, addr)
			fn(t, leaseStorePair{
				replicaA: NewRedisStore(client, prefix, 100, 168*time.Hour),
				replicaB: NewRedisStore(client, prefix, 100, 168*time.Hour),
			})
		})
	}
}

func waitUntil(t *testing.T, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(10 * time.Second)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(15 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for %s", what)
}

func TestLeaseStore_CrossReplicaReadListAndCancel(t *testing.T) {
	forEachLeaseStore(t, func(t *testing.T, pair leaseStorePair) {
		keyHash := auth.HashKey("sk-cross-replica-token")
		apiKey := &auth.APIKey{
			ID:       "key-1",
			KeyHash:  keyHash,
			Metadata: map[string]string{"org_id": "org-a"},
		}
		job := &ScheduledJob{
			ID:            NewJobID(),
			Principal:     "org:org-a",
			Submitter:     apiKey.ScheduledIdentity(),
			SubmitterHash: keyHash,
			ClientIP:      "203.0.113.10",
			Headers:       map[string]string{"x-agentcc-session-id": "sess-1"},
			Status:        StatusPending,
			ScheduledAt:   time.Now().Add(time.Hour),
			CreatedAt:     time.Now(),
			UpdatedAt:     time.Now(),
			Request:       json.RawMessage(`{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`),
			Model:         "gpt-4o",
			MaxAttempts:   3,
			WebhookURL:    "https://example.com/hook",
			Metadata:      map[string]string{"team": "platform"},
		}
		if err := pair.replicaA.Create(job); err != nil {
			t.Fatalf("Create on replica A: %v", err)
		}

		// Replica B reads the job with identical authorization metadata.
		got, err := pair.replicaB.GetForPrincipal(job.ID, "org:org-a")
		if err != nil {
			t.Fatalf("GetForPrincipal on replica B: %v", err)
		}
		if got.ID != job.ID || got.Status != StatusPending || got.Submitter != apiKey.ScheduledIdentity() ||
			got.ClientIP != "203.0.113.10" || got.Headers["x-agentcc-session-id"] != "sess-1" ||
			got.Metadata["team"] != "platform" || got.WebhookURL != "https://example.com/hook" {
			t.Fatalf("job round-trip mismatch: got %+v", got)
		}

		// Replica B lists the job for its owner only.
		listed, err := pair.replicaB.ListByPrincipal("org:org-a", StatusPending, 10)
		if err != nil || len(listed) != 1 || listed[0].ID != job.ID {
			t.Fatalf("ListByPrincipal on replica B = (%v, %v), want [%s]", listed, err, job.ID)
		}
		otherList, err := pair.replicaB.ListByPrincipal("org:org-b", "", 10)
		if err != nil || len(otherList) != 0 {
			t.Fatalf("foreign ListByPrincipal = (%v, %v), want empty", otherList, err)
		}

		// Another principal gets ErrJobNotFound on read and cancel, leaving job pending.
		if _, err := pair.replicaB.GetForPrincipal(job.ID, "org:org-b"); !errors.Is(err, ErrJobNotFound) {
			t.Fatalf("foreign GetForPrincipal = %v, want ErrJobNotFound", err)
		}
		if _, err := pair.replicaB.CancelForPrincipal(job.ID, "org:org-b"); !errors.Is(err, ErrJobNotFound) {
			t.Fatalf("foreign CancelForPrincipal = %v, want ErrJobNotFound", err)
		}

		// Owner cancels on replica B; replica A immediately observes cancelled status.
		cancelled, err := pair.replicaB.CancelForPrincipal(job.ID, "org:org-a")
		if err != nil || cancelled.Status != StatusCancelled || cancelled.ExpiresAt.IsZero() {
			t.Fatalf("CancelForPrincipal on replica B = (%+v, %v)", cancelled, err)
		}
		seenA, err := pair.replicaA.GetForPrincipal(job.ID, "org:org-a")
		if err != nil || seenA.Status != StatusCancelled {
			t.Fatalf("GetForPrincipal on replica A after cancel = (%+v, %v)", seenA, err)
		}
		if _, err := pair.replicaA.CancelForPrincipal(job.ID, "org:org-a"); !errors.Is(err, ErrJobNotCancellable) {
			t.Fatalf("second cancel = %v, want ErrJobNotCancellable", err)
		}
	})
}

func TestLeaseStore_SingleRunnerClaimAndFencing(t *testing.T) {
	forEachLeaseStore(t, func(t *testing.T, pair leaseStorePair) {
		future := pendingJob(NewJobID())
		future.ScheduledAt = time.Now().Add(time.Hour)
		if err := pair.replicaA.Create(future); err != nil {
			t.Fatal(err)
		}
		if _, _, ok, err := pair.replicaB.ClaimLease(future.ID, "replica-b", time.Second); err != nil || ok {
			t.Fatalf("ClaimLease on future job = (%v, %v), want false", ok, err)
		}

		due := pendingJob(NewJobID())
		if err := pair.replicaA.Create(due); err != nil {
			t.Fatal(err)
		}

		// 16 concurrent claimants across both handles: exactly one wins.
		const racers = 16
		var (
			wg      sync.WaitGroup
			wins    atomic.Int32
			mu      sync.Mutex
			winner  Lease
			claimed *ScheduledJob
		)
		start := make(chan struct{})
		for i := 0; i < racers; i++ {
			wg.Add(1)
			go func(idx int) {
				defer wg.Done()
				<-start
				st := pair.replicaA
				if idx%2 == 1 {
					st = pair.replicaB
				}
				j, l, ok, err := st.ClaimLease(due.ID, fmt.Sprintf("replica-%d", idx), time.Second)
				if err != nil {
					t.Errorf("ClaimLease %d error: %v", idx, err)
					return
				}
				if ok {
					wins.Add(1)
					mu.Lock()
					winner = l
					claimed = j
					mu.Unlock()
				}
			}(i)
		}
		close(start)
		wg.Wait()

		if got := wins.Load(); got != 1 {
			t.Fatalf("concurrent ClaimLease winners = %d, want 1", got)
		}
		if claimed.Status != StatusRunning || winner.Fence != 1 {
			t.Fatalf("claimed = (%+v, %+v)", claimed, winner)
		}

		// Cancelling a running job fails with ErrJobNotCancellable.
		if _, err := pair.replicaB.CancelForPrincipal(due.ID, due.Principal); !errors.Is(err, ErrJobNotCancellable) {
			t.Fatalf("cancel running job = %v, want ErrJobNotCancellable", err)
		}

		// Valid lease renews; wrong owner or wrong fence fails with ErrLeaseLost.
		if err := pair.replicaA.RenewLease(winner, time.Second); err != nil {
			t.Fatalf("RenewLease valid: %v", err)
		}
		wrongOwner := Lease{ID: winner.ID, Owner: "other-replica", Fence: winner.Fence}
		if err := pair.replicaB.RenewLease(wrongOwner, time.Second); !errors.Is(err, ErrLeaseLost) {
			t.Fatalf("RenewLease wrong owner = %v, want ErrLeaseLost", err)
		}
		staleFence := Lease{ID: winner.ID, Owner: winner.Owner, Fence: winner.Fence + 1}
		claimed.Status = StatusCompleted
		claimed.Response = json.RawMessage(`{"ok":true}`)
		claimed.ExpiresAt = time.Now().Add(time.Hour)
		if err := pair.replicaB.FinishLease(staleFence, claimed); !errors.Is(err, ErrLeaseLost) {
			t.Fatalf("FinishLease stale fence = %v, want ErrLeaseLost", err)
		}
		if err := pair.replicaA.FinishLease(winner, claimed); err != nil {
			t.Fatalf("FinishLease valid: %v", err)
		}
		got, err := pair.replicaB.Get(due.ID)
		if err != nil || got.Status != StatusCompleted {
			t.Fatalf("Get after FinishLease = (%+v, %v)", got, err)
		}
	})
}

func TestScheduler_ExactlyOneReplicaRunsDueJob(t *testing.T) {
	forEachLeaseStore(t, func(t *testing.T, pair leaseStorePair) {
		var runs atomic.Int32
		exec := func(job *ScheduledJob) (json.RawMessage, error) {
			runs.Add(1)
			time.Sleep(40 * time.Millisecond)
			return json.RawMessage(`{"answer":"once"}`), nil
		}
		sA := newSchedulerWithTimings(pair.replicaA, exec, time.Hour, 50*time.Millisecond, 2, false,
			time.Second, 100*time.Millisecond, 20*time.Millisecond, 100*time.Millisecond)
		sB := newSchedulerWithTimings(pair.replicaB, exec, time.Hour, 50*time.Millisecond, 2, false,
			time.Second, 100*time.Millisecond, 20*time.Millisecond, 100*time.Millisecond)
		t.Cleanup(func() {
			sA.Stop()
			sB.Stop()
		})

		job := pendingJob(NewJobID())
		if err := pair.replicaA.Create(job); err != nil {
			t.Fatal(err)
		}
		waitUntil(t, "job completion", func() bool {
			got, err := pair.replicaB.Get(job.ID)
			return err == nil && got.Status == StatusCompleted
		})
		// Give both schedulers a couple of extra ticks to prove no duplicate run.
		time.Sleep(80 * time.Millisecond)
		if got := runs.Load(); got != 1 {
			t.Fatalf("execution count = %d, want 1", got)
		}
		gotA, err := pair.replicaA.Get(job.ID)
		if err != nil || gotA.Status != StatusCompleted || string(gotA.Response) != `{"answer":"once"}` {
			t.Fatalf("replica A saw %+v, %v", gotA, err)
		}
	})
}

func TestScheduler_JobRunsOnceAfterOwningReplicaRestarts(t *testing.T) {
	forEachLeaseStore(t, func(t *testing.T, pair leaseStorePair) {
		var runsA, runsB atomic.Int32
		sA := newSchedulerWithTimings(pair.replicaA, func(*ScheduledJob) (json.RawMessage, error) {
			runsA.Add(1)
			return json.RawMessage(`{"replica":"A"}`), nil
		}, time.Hour, 50*time.Millisecond, 1, false,
			time.Second, 100*time.Millisecond, 20*time.Millisecond, 100*time.Millisecond)

		job := pendingJob(NewJobID())
		job.ScheduledAt = time.Now().Add(150 * time.Millisecond)
		if err := pair.replicaA.Create(job); err != nil {
			t.Fatal(err)
		}
		// Owning replica stops/restarts before the job becomes due.
		sA.Stop()

		sB := newSchedulerWithTimings(pair.replicaB, func(*ScheduledJob) (json.RawMessage, error) {
			runsB.Add(1)
			return json.RawMessage(`{"replica":"B"}`), nil
		}, time.Hour, 50*time.Millisecond, 1, false,
			time.Second, 100*time.Millisecond, 20*time.Millisecond, 100*time.Millisecond)
		t.Cleanup(sB.Stop)

		waitUntil(t, "surviving replica to complete job", func() bool {
			got, err := pair.replicaB.Get(job.ID)
			return err == nil && got.Status == StatusCompleted
		})
		if runsA.Load() != 0 || runsB.Load() != 1 {
			t.Fatalf("runsA=%d runsB=%d, want 0 and 1", runsA.Load(), runsB.Load())
		}
	})
}

func TestScheduler_ExpiredLeaseReapedAndStaleWriterFenced(t *testing.T) {
	forEachLeaseStore(t, func(t *testing.T, pair leaseStorePair) {
		job := pendingJob(NewJobID())
		if err := pair.replicaA.Create(job); err != nil {
			t.Fatal(err)
		}

		// Simulate replica A claiming the job and crashing before heartbeating.
		claimed, lease, ok, err := pair.replicaA.ClaimLease(job.ID, "crashed-replica", 120*time.Millisecond)
		if err != nil || !ok {
			t.Fatalf("ClaimLease = (%v, %v)", ok, err)
		}
		// While the lease is alive, reaping leaves the running job untouched.
		if reaped, err := pair.replicaB.ReapExpiredLeases(time.Now()); err != nil || reaped != 0 {
			t.Fatalf("ReapExpiredLeases while leased = (%d, %v), want 0", reaped, err)
		}

		// After the lease expires, replica B reaps it as failed (never re-run).
		waitUntil(t, "expired lease to be reaped", func() bool {
			n, err := pair.replicaB.ReapExpiredLeases(time.Now())
			return err == nil && n == 1
		})
		got, err := pair.replicaB.Get(job.ID)
		if err != nil || got.Status != StatusFailed || !strings.Contains(got.Error, "interrupted") {
			t.Fatalf("after reap = (%+v, %v), want failed interrupted", got, err)
		}

		// A stale write from the stalled replica is rejected by fencing.
		claimed.Status = StatusCompleted
		claimed.Response = json.RawMessage(`{"stale":true}`)
		claimed.ExpiresAt = time.Now().Add(time.Hour)
		if err := pair.replicaA.FinishLease(lease, claimed); !errors.Is(err, ErrLeaseLost) {
			t.Fatalf("stale FinishLease = %v, want ErrLeaseLost", err)
		}
		after, err := pair.replicaB.Get(job.ID)
		if err != nil || after.Status != StatusFailed {
			t.Fatalf("stale write mutated reaped job: %+v, %v", after, err)
		}
	})
}

func TestScheduler_RetryRunsOnSurvivingReplica(t *testing.T) {
	forEachLeaseStore(t, func(t *testing.T, pair leaseStorePair) {
		var attemptsA, attemptsB atomic.Int32
		sA := newSchedulerWithTimings(pair.replicaA, func(*ScheduledJob) (json.RawMessage, error) {
			attemptsA.Add(1)
			return nil, errors.New("transient upstream failure")
		}, time.Hour, 80*time.Millisecond, 1, false,
			time.Second, 100*time.Millisecond, 20*time.Millisecond, 100*time.Millisecond)

		job := pendingJob(NewJobID())
		job.MaxAttempts = 2
		if err := pair.replicaA.Create(job); err != nil {
			t.Fatal(err)
		}
		waitUntil(t, "first attempt to return to pending", func() bool {
			got, err := pair.replicaA.Get(job.ID)
			return err == nil && got.Status == StatusPending && got.Attempts == 1
		})
		sA.Stop()

		sB := newSchedulerWithTimings(pair.replicaB, func(*ScheduledJob) (json.RawMessage, error) {
			attemptsB.Add(1)
			return json.RawMessage(`{"retry":"succeeded"}`), nil
		}, time.Hour, 80*time.Millisecond, 1, false,
			time.Second, 100*time.Millisecond, 20*time.Millisecond, 100*time.Millisecond)
		t.Cleanup(sB.Stop)

		waitUntil(t, "retry completion on replica B", func() bool {
			got, err := pair.replicaB.Get(job.ID)
			return err == nil && got.Status == StatusCompleted
		})
		got, err := pair.replicaB.Get(job.ID)
		if err != nil || got.Attempts != 2 || attemptsA.Load() != 1 || attemptsB.Load() != 1 {
			t.Fatalf("retry result = (%+v, %v) attemptsA=%d attemptsB=%d", got, err, attemptsA.Load(), attemptsB.Load())
		}
	})
}

func TestRedisStore_ErrorSanitizationAndCrossReplicaLimit(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR unset")
	}
	client, prefix := newTestRedisNamespace(t, addr)

	// Cross-replica maxPendingJobs enforcement.
	storeA := NewRedisStore(client, prefix, 2, time.Hour)
	storeB := NewRedisStore(client, prefix, 2, time.Hour)
	j1 := pendingJob(NewJobID())
	j1.ScheduledAt = time.Now().Add(time.Hour)
	j2 := pendingJob(NewJobID())
	j2.ScheduledAt = time.Now().Add(time.Hour)
	j3 := pendingJob(NewJobID())
	j3.ScheduledAt = time.Now().Add(time.Hour)
	if err := storeA.Create(j1); err != nil {
		t.Fatal(err)
	}
	if err := storeB.Create(j2); err != nil {
		t.Fatal(err)
	}
	if err := storeB.Create(j3); !errors.Is(err, ErrOrgLimitExceeded) {
		t.Fatalf("third job across replicas = %v, want ErrOrgLimitExceeded", err)
	}
	if _, err := storeB.CancelForPrincipal(j1.ID, j1.Principal); err != nil {
		t.Fatal(err)
	}
	if err := storeA.Create(j3); err != nil {
		t.Fatalf("create after cancel on replica B: %v", err)
	}

	// StoreError hides raw Redis errors, key prefixes, and job IDs.
	broken := NewRedisStore(client, prefix, 10, time.Hour)
	broken.exec = func(func(redis.UniversalClient) error) error {
		return fmt.Errorf("ERR secret-prefix=%s job=%s prompt-secret", prefix, j1.ID)
	}
	_, err := broken.Get(j1.ID)
	var storeErr *StoreError
	if !errors.As(err, &storeErr) {
		t.Fatalf("broken Get err = %T (%v), want *StoreError", err, err)
	}
	for _, secret := range []string{prefix, j1.ID, "prompt-secret"} {
		if strings.Contains(err.Error(), secret) {
			t.Errorf("StoreError leaked %q: %q", secret, err.Error())
		}
	}
}

func TestRedisStore_CreatePrunesMissingPendingJob(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR unset")
	}
	client, prefix := newTestRedisNamespace(t, addr)
	store := NewRedisStore(client, prefix, 1, time.Hour)
	ctx := context.Background()
	job := pendingJob(NewJobID())
	index := store.orgPendingKey(job.OrgID)
	if err := client.Redis().SAdd(ctx, index, "expired").Err(); err != nil {
		t.Fatal(err)
	}
	if err := store.Create(job); err != nil {
		t.Fatalf("create after expiry: %v", err)
	}
	ids, err := client.Redis().SMembers(ctx, index).Result()
	if err != nil || len(ids) != 1 || ids[0] != job.ID {
		t.Fatalf("pending ids = %v, err = %v, want only the live job", ids, err)
	}
	if err := store.Create(pendingJob(NewJobID())); !errors.Is(err, ErrOrgLimitExceeded) {
		t.Fatalf("create at capacity = %v, want organization limit", err)
	}
}

func TestRedisStore_CreateRollsBackPartialIndexes(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR unset")
	}
	client, prefix := newTestRedisNamespace(t, addr)
	store := NewRedisStore(client, prefix, 10, time.Hour)
	ctx := context.Background()
	job := pendingJob(NewJobID())
	// An incompatible org index makes one command fail. Redis still executes
	// the other pipeline commands, which must all be rolled back.
	if err := client.Redis().Set(ctx, store.orgKey(job.OrgID), "occupied", time.Minute).Err(); err != nil {
		t.Fatal(err)
	}
	if err := store.Create(job); err == nil {
		t.Fatal("expected the index write to fail")
	}
	for _, key := range []string{store.jobKey(job.ID), store.dueKey(), store.orgPendingKey(job.OrgID), store.principalKey(job.Principal)} {
		if exists, err := client.Redis().Exists(ctx, key).Result(); err != nil || exists != 0 {
			t.Fatalf("unexpected record after rollback: exists=%d, err=%v", exists, err)
		}
	}
}

func TestRedisStore_GetDueJobsRecoversRunningIndex(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR unset")
	}
	client, prefix := newTestRedisNamespace(t, addr)
	store := NewRedisStore(client, prefix, 10, time.Hour)

	job := pendingJob(NewJobID())
	if err := store.Create(job); err != nil {
		t.Fatal(err)
	}
	_, _, ok, err := store.ClaimLease(job.ID, "crashed", 120*time.Millisecond)
	if err != nil || !ok {
		t.Fatalf("ClaimLease = (%v, %v)", ok, err)
	}

	// Simulate a crash right after claimLeaseScript before index updates:
	// put the running job back in due and remove it from running.
	ctx := context.Background()
	if err := client.Redis().SRem(ctx, store.runningKey(), job.ID).Err(); err != nil {
		t.Fatal(err)
	}
	if err := client.Redis().ZAdd(ctx, store.dueKey(), redis.Z{Score: float64(job.ScheduledAt.UnixMilli()), Member: job.ID}).Err(); err != nil {
		t.Fatal(err)
	}

	due, err := store.GetDueJobs(time.Now(), 10)
	if err != nil || len(due) != 0 {
		t.Fatalf("GetDueJobs = (%v, %v), want empty (running job recovered)", due, err)
	}
	waitUntil(t, "recovered running job to be reaped", func() bool {
		n, err := store.ReapExpiredLeases(time.Now())
		return err == nil && n == 1
	})
	got, err := store.Get(job.ID)
	if err != nil || got.Status != StatusFailed {
		t.Fatalf("recovered job after reap = (%+v, %v), want failed", got, err)
	}
}

func TestRedisStore_ReapPreservesAndRecoversPendingRetry(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR unset")
	}

	t.Run("preserves pending retry already in due", func(t *testing.T) {
		client, prefix := newTestRedisNamespace(t, addr)
		store := NewRedisStore(client, prefix, 10, time.Hour)

		job := pendingJob(NewJobID())
		job.MaxAttempts = 2
		if err := store.Create(job); err != nil {
			t.Fatal(err)
		}
		claimed, lease, ok, err := store.ClaimLease(job.ID, "replica-a", time.Second)
		if err != nil || !ok {
			t.Fatalf("ClaimLease = (%v, %v)", ok, err)
		}
		claimed.Attempts = 1
		claimed.Status = StatusPending
		claimed.ScheduledAt = time.Now().Add(-time.Second)
		if err := store.FinishLease(lease, claimed); err != nil {
			t.Fatalf("FinishLease retry: %v", err)
		}

		// Simulate another replica's ReapExpiredLeases still seeing job.ID in
		// running while the retry is already indexed in due.
		ctx := context.Background()
		if err := client.Redis().SAdd(ctx, store.runningKey(), job.ID).Err(); err != nil {
			t.Fatal(err)
		}
		reaped, err := store.ReapExpiredLeases(time.Now())
		if err != nil || reaped != 0 {
			t.Fatalf("ReapExpiredLeases = (%d, %v), want (0, nil)", reaped, err)
		}
		due, err := store.GetDueJobs(time.Now(), 10)
		if err != nil || len(due) != 1 || due[0].ID != job.ID {
			t.Fatalf("GetDueJobs after reap = (%v, %v), want [%s]", due, err, job.ID)
		}
		if _, _, claimed2, err := store.ClaimLease(job.ID, "replica-b", time.Second); err != nil || !claimed2 {
			t.Fatalf("second ClaimLease = (%v, %v), want true", claimed2, err)
		}
	})

	t.Run("recovers pending retry missing from due after crash", func(t *testing.T) {
		client, prefix := newTestRedisNamespace(t, addr)
		store := NewRedisStore(client, prefix, 10, time.Hour)

		job := pendingJob(NewJobID())
		job.MaxAttempts = 2
		if err := store.Create(job); err != nil {
			t.Fatal(err)
		}
		claimed, lease, ok, err := store.ClaimLease(job.ID, "replica-a", time.Second)
		if err != nil || !ok {
			t.Fatalf("ClaimLease = (%v, %v)", ok, err)
		}
		claimed.Attempts = 1
		claimed.Status = StatusPending
		claimed.ScheduledAt = time.Now().Add(-time.Second)
		if err := store.FinishLease(lease, claimed); err != nil {
			t.Fatalf("FinishLease retry: %v", err)
		}

		// Simulate a crash right after finishLeaseScript before syncStatusIndexes:
		// job is pending in hash, still in running, and absent from due/orgPending.
		ctx := context.Background()
		if err := client.Redis().SAdd(ctx, store.runningKey(), job.ID).Err(); err != nil {
			t.Fatal(err)
		}
		if err := client.Redis().ZRem(ctx, store.dueKey(), job.ID).Err(); err != nil {
			t.Fatal(err)
		}
		if err := client.Redis().SRem(ctx, store.orgPendingKey(job.OrgID), job.ID).Err(); err != nil {
			t.Fatal(err)
		}
		if due, err := store.GetDueJobs(time.Now(), 10); err != nil || len(due) != 0 {
			t.Fatalf("control GetDueJobs before reap = (%v, %v), want empty", due, err)
		}

		reaped, err := store.ReapExpiredLeases(time.Now())
		if err != nil || reaped != 0 {
			t.Fatalf("ReapExpiredLeases = (%d, %v), want (0, nil)", reaped, err)
		}
		due, err := store.GetDueJobs(time.Now(), 10)
		if err != nil || len(due) != 1 || due[0].ID != job.ID {
			t.Fatalf("GetDueJobs after recovery = (%v, %v), want [%s]", due, err, job.ID)
		}
		if got := store.CountPendingByOrg(job.OrgID); got != 1 {
			t.Fatalf("CountPendingByOrg after recovery = %d, want 1", got)
		}
		if _, _, claimed2, err := store.ClaimLease(job.ID, "replica-b", time.Second); err != nil || !claimed2 {
			t.Fatalf("second ClaimLease after recovery = (%v, %v), want true", claimed2, err)
		}
	})
}
