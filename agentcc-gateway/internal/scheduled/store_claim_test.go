package scheduled

import (
	"encoding/json"
	"sync/atomic"
	"testing"
	"time"
)

func pendingJob(id string) *ScheduledJob {
	return &ScheduledJob{
		ID: id, Principal: "org:a", Status: StatusPending,
		ScheduledAt: time.Now().Add(-time.Second), CreatedAt: time.Now(),
		Request: json.RawMessage(`{"model":"m"}`), MaxAttempts: 1,
		Metadata: map[string]string{"k": "v"},
	}
}

func TestStoreReturnsCopies(t *testing.T) {
	s := NewMemoryStore(10)
	if err := s.Create(pendingJob("j1")); err != nil {
		t.Fatal(err)
	}
	got, _ := s.Get("j1")
	got.Status = StatusFailed
	got.Metadata["k"] = "changed"
	again, _ := s.Get("j1")
	if again.Status != StatusPending || again.Metadata["k"] != "v" {
		t.Fatal("a caller changed the stored job through a returned value")
	}
}

func TestClaimIsAnAtomicPendingToRunning(t *testing.T) {
	s := NewMemoryStore(10)
	if err := s.Create(pendingJob("j1")); err != nil {
		t.Fatal(err)
	}
	job, ok := s.Claim("j1")
	if !ok || job.Status != StatusRunning {
		t.Fatalf("first claim = %v, %v", job, ok)
	}
	if _, ok := s.Claim("j1"); ok {
		t.Fatal("a running job was claimed again")
	}
	if _, ok := s.Claim("missing"); ok {
		t.Fatal("a missing job was claimed")
	}
}

// A job back to pending to wait for a retry is not claimed by a stale pick
// before its time.
func TestClaimRefusesAJobNotYetDue(t *testing.T) {
	s := NewMemoryStore(10)
	j := pendingJob("j1")
	j.ScheduledAt = time.Now().Add(time.Hour)
	if err := s.Create(j); err != nil {
		t.Fatal(err)
	}
	if _, ok := s.Claim("j1"); ok {
		t.Fatal("a job not yet due was claimed")
	}
	if got, _ := s.Get("j1"); got.Status != StatusPending {
		t.Fatalf("status = %q, want pending", got.Status)
	}
}

// A cancel that lands after the scheduler picked the job (read it as due) but
// before it claimed it wins: the job is not claimed and never runs.
func TestCancelAfterPickWinsAndTheJobDoesNotRun(t *testing.T) {
	store := NewMemoryStore(10)
	var ran atomic.Int32
	// Built by hand so no background tick races the test.
	s := &Scheduler{
		store:     store,
		executeAs: func(*ScheduledJob) (json.RawMessage, error) { ran.Add(1); return json.RawMessage(`{}`), nil },
		workerCh:  make(chan *ScheduledJob, 4),
	}
	if err := store.Create(pendingJob("j1")); err != nil {
		t.Fatal(err)
	}
	picked, err := store.GetDueJobs(time.Now(), 10)
	if err != nil || len(picked) != 1 {
		t.Fatalf("due = %v, %v", picked, err)
	}
	if _, err := store.CancelForPrincipal("j1", "org:a"); err != nil {
		t.Fatal(err)
	}
	// A worker holding the stale pick claims it now; the cancel must win.
	if _, ok := store.Claim(picked[0].ID); ok {
		t.Fatal("a cancelled job was claimed")
	}
	s.processDueJobs() // sees no due job: cancelled
	if len(s.workerCh) != 0 || ran.Load() != 0 {
		t.Fatal("a cancelled job was handed to a worker")
	}
	got, _ := store.Get("j1")
	if got.Status != StatusCancelled {
		t.Fatalf("status = %q, want cancelled", got.Status)
	}
}

// A queued job has not started: it is still pending, so a cancel succeeds, and
// the worker that later takes it does not run it. Queuing twice is avoided.
func TestCancelWhileQueuedWinsAndTheWorkerSkipsTheJob(t *testing.T) {
	store := NewMemoryStore(10)
	var ran atomic.Int32
	s := &Scheduler{
		store:     store,
		executeAs: func(*ScheduledJob) (json.RawMessage, error) { ran.Add(1); return json.RawMessage(`{}`), nil },
		workerCh:  make(chan *ScheduledJob, 4),
		queued:    make(map[string]struct{}),
		stopCh:    make(chan struct{}),
	}
	if err := store.Create(pendingJob("j1")); err != nil {
		t.Fatal(err)
	}
	s.processDueJobs()
	s.processDueJobs() // still pending: not queued a second time
	if len(s.workerCh) != 1 {
		t.Fatalf("queued %d times, want once", len(s.workerCh))
	}
	if got, _ := store.Get("j1"); got.Status != StatusPending {
		t.Fatalf("queued job status = %q, want pending (claimed only by a worker)", got.Status)
	}
	if _, err := store.CancelForPrincipal("j1", "org:a"); err != nil {
		t.Fatalf("cancel of a queued job: %v", err)
	}
	// Run the real worker loop: it must take the queued job, fail to claim
	// it, and never execute it.
	s.wg.Add(1)
	go s.worker()
	deadline := time.Now().Add(5 * time.Second)
	for len(s.workerCh) > 0 {
		if time.Now().After(deadline) {
			t.Fatal("the worker never took the queued job")
		}
		time.Sleep(5 * time.Millisecond)
	}
	close(s.stopCh)
	s.wg.Wait()
	if ran.Load() != 0 {
		t.Fatal("a job cancelled while queued was run by the worker")
	}
	if got, _ := store.Get("j1"); got.Status != StatusCancelled {
		t.Fatalf("status = %q, want cancelled", got.Status)
	}
}

func TestCancelledJobGetsAnExpiryAndIsCollected(t *testing.T) {
	store := NewMemoryStore(10)
	store.SetResultTTL(time.Minute)
	if err := store.Create(pendingJob("j1")); err != nil {
		t.Fatal(err)
	}
	before := time.Now()
	job, err := store.CancelForPrincipal("j1", "org:a")
	if err != nil {
		t.Fatal(err)
	}
	if job.ExpiresAt.Before(before.Add(time.Minute)) || job.ExpiresAt.After(time.Now().Add(time.Minute)) {
		t.Fatalf("ExpiresAt = %v, want about now + 1m", job.ExpiresAt)
	}
	store.GarbageCollect(time.Now())
	if _, err := store.Get("j1"); err != nil {
		t.Fatal("collected before the expiry")
	}
	store.GarbageCollect(time.Now().Add(2 * time.Minute))
	if _, err := store.Get("j1"); err != ErrJobNotFound {
		t.Fatalf("Get after the expiry = %v, want ErrJobNotFound", err)
	}
}

func TestSchedulerSetsTheStoreResultTTL(t *testing.T) {
	store := NewMemoryStore(10)
	s := NewScheduler(store, nil, 2*time.Hour, 0, 1, false)
	defer s.Stop()
	j := pendingJob("j1")
	j.ScheduledAt = time.Now().Add(time.Hour) // not due: the running scheduler leaves it alone
	if err := store.Create(j); err != nil {
		t.Fatal(err)
	}
	job, _ := store.CancelForPrincipal("j1", "org:a")
	if d := time.Until(job.ExpiresAt); d < time.Hour+50*time.Minute || d > 2*time.Hour {
		t.Fatalf("cancelled job expires in %v, want about 2h", d)
	}
}
