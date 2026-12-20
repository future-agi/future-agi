package scheduled

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

const (
	defaultLeaseTTL  = 30 * time.Second
	defaultHeartbeat = 10 * time.Second
	defaultPollEvery = 1 * time.Second
	defaultReapEvery = 10 * time.Second
)

// ExecuteFunc is called by the scheduler to execute a scheduled job.
// It receives the raw request JSON and returns the raw response JSON.
type ExecuteFunc func(requestJSON json.RawMessage) (json.RawMessage, error)

// CredentialExecuteFunc executes the entire job with its submitter's current authority.
type CredentialExecuteFunc func(job *ScheduledJob) (json.RawMessage, error)

// ErrNotAuthorized is terminal: a later retry must not revive a refused job.
var ErrNotAuthorized = errors.New("scheduled request is not authorized")

// ErrRefusedByPolicy is terminal too: a guardrail, an upstream refusal or another
// policy gate declined the request; repeating it would be refused again.
var ErrRefusedByPolicy = errors.New("scheduled request was refused by policy")

// ErrOutcomeUnknown is terminal: the run stopped unexpectedly after the
// provider was called, so the call may have completed upstream and is not
// repeated.
var ErrOutcomeUnknown = errors.New("scheduled request stopped after it was sent")

// Scheduler picks up due jobs and executes them.
type Scheduler struct {
	store        Store
	leaseStore   LeaseStore // non-nil when store supports cross-replica leases
	replicaID    string
	executeAs    CredentialExecuteFunc
	resultTTL    time.Duration
	retryBackoff time.Duration
	leaseTTL     time.Duration
	heartbeat    time.Duration
	pollEvery    time.Duration
	reapEvery    time.Duration
	workerCh     chan *ScheduledJob
	stopOnce     sync.Once
	stopCh       chan struct{}
	doneCh       chan struct{}
	wg           sync.WaitGroup

	// queued holds the IDs sent to workerCh and not yet taken by a worker, so a
	// job that is still pending is not queued twice. A job is claimed (pending to
	// running) by the worker that takes it, not when it is queued: until then a
	// cancel still wins.
	queuedMu sync.Mutex
	queued   map[string]struct{}

	// client posts job outcomes to the job's webhook_url, which the API
	// caller chose.
	client atomic.Pointer[http.Client]

	// secretProvider optionally returns request-scoped secrets for a job so
	// failure logs, stored job errors, and webhook delivery failure logs
	// redact org credentials that have no recognised key shape.
	secretProvider atomic.Pointer[func(*ScheduledJob) []string]
}

// NewScheduler creates and starts a scheduler. Job webhooks go through
// netguard: a webhook_url that is or resolves to a loopback, link-local or
// metadata address (or a private one, unless allowPrivateWebhooks) is refused
// before anything is sent, redirects included.
func NewScheduler(store Store, executeFunc ExecuteFunc, resultTTL, retryBackoff time.Duration, workerCount int, allowPrivateWebhooks bool) *Scheduler {
	return NewCredentialScheduler(store, func(job *ScheduledJob) (json.RawMessage, error) {
		if job.Submitter.KeyID != "" {
			return nil, ErrNotAuthorized // the request-only executor cannot represent a key
		}
		return executeFunc(job.Request)
	}, resultTTL, retryBackoff, workerCount, allowPrivateWebhooks)
}

// NewCredentialScheduler passes the submitting identity to every execution attempt.
func NewCredentialScheduler(store Store, executeAs CredentialExecuteFunc, resultTTL, retryBackoff time.Duration, workerCount int, allowPrivateWebhooks bool) *Scheduler {
	return newSchedulerWithTimings(store, executeAs, resultTTL, retryBackoff, workerCount, allowPrivateWebhooks,
		defaultLeaseTTL, defaultHeartbeat, defaultPollEvery, defaultReapEvery)
}

// newSchedulerWithTimings lets tests shorten polling, lease, heartbeat, and
// reaper intervals without altering production defaults.
func newSchedulerWithTimings(
	store Store,
	executeAs CredentialExecuteFunc,
	resultTTL, retryBackoff time.Duration,
	workerCount int,
	allowPrivateWebhooks bool,
	leaseTTL, heartbeat, pollEvery, reapEvery time.Duration,
) *Scheduler {
	if resultTTL <= 0 {
		resultTTL = 24 * time.Hour
	}
	if retryBackoff <= 0 {
		retryBackoff = 30 * time.Second
	}
	if workerCount <= 0 {
		workerCount = 4
	}
	if leaseTTL <= 0 {
		leaseTTL = defaultLeaseTTL
	}
	if heartbeat <= 0 || heartbeat >= leaseTTL {
		heartbeat = max(leaseTTL/3, time.Millisecond)
	}
	if pollEvery <= 0 {
		pollEvery = defaultPollEvery
	}
	if reapEvery <= 0 {
		reapEvery = defaultReapEvery
	}

	// Cancelled jobs expire on the same clock as finished ones.
	if st, ok := store.(interface{ SetResultTTL(time.Duration) }); ok {
		st.SetResultTTL(resultTTL)
	}

	leaseStore, _ := store.(LeaseStore)
	s := &Scheduler{
		store:        store,
		leaseStore:   leaseStore,
		replicaID:    "replica-" + strings.TrimPrefix(NewJobID(), "sched-"),
		executeAs:    executeAs,
		resultTTL:    resultTTL,
		retryBackoff: retryBackoff,
		leaseTTL:     leaseTTL,
		heartbeat:    heartbeat,
		pollEvery:    pollEvery,
		reapEvery:    reapEvery,
		workerCh:     make(chan *ScheduledJob, workerCount*2),
		queued:       make(map[string]struct{}),
		stopCh:       make(chan struct{}),
		doneCh:       make(chan struct{}),
	}
	s.client.Store(&http.Client{
		Timeout:   5 * time.Second,
		Transport: netguard.SharedTransport(allowPrivateWebhooks),
	})

	// Start workers.
	for i := 0; i < workerCount; i++ {
		s.wg.Add(1)
		go s.worker()
	}

	// Start ticker.
	s.wg.Add(1)
	go s.run()

	// Start lease reaper when backed by a shared store.
	if s.leaseStore != nil {
		s.wg.Add(1)
		go s.reap()
	}

	// Start GC.
	s.wg.Add(1)
	go s.gc()

	return s
}

func (s *Scheduler) run() {
	defer s.wg.Done()
	poll := s.pollEvery
	if poll <= 0 {
		poll = defaultPollEvery
	}
	ticker := time.NewTicker(poll)
	defer ticker.Stop()
	for {
		select {
		case <-ticker.C:
			s.processDueJobs()
		case <-s.stopCh:
			return
		}
	}
}

func (s *Scheduler) reap() {
	defer s.wg.Done()
	reapOnce := func() {
		reaped, err := s.leaseStore.ReapExpiredLeases(time.Now())
		if err != nil {
			slog.Warn("scheduler: failed to reap expired leases", "error", err)
		} else if reaped > 0 {
			slog.Warn("scheduler: marked jobs with expired leases as failed", "count", reaped)
		}
	}
	reapOnce()
	ticker := time.NewTicker(s.reapEvery)
	defer ticker.Stop()
	for {
		select {
		case <-ticker.C:
			reapOnce()
		case <-s.stopCh:
			return
		}
	}
}

func (s *Scheduler) processDueJobs() {
	due, err := s.store.GetDueJobs(time.Now(), 10)
	if err != nil {
		slog.Error("scheduler: failed to get due jobs", "error", err)
		return
	}

	for _, picked := range due {
		s.queuedMu.Lock()
		if s.queued == nil {
			s.queued = make(map[string]struct{})
		}
		_, already := s.queued[picked.ID]
		if !already {
			s.queued[picked.ID] = struct{}{}
		}
		s.queuedMu.Unlock()
		if already {
			continue
		}
		// Non-blocking send: if workers are busy the job stays pending, and a
		// cancel still wins, until the next tick. The claim happens in the
		// worker that takes it.
		select {
		case s.workerCh <- picked:
		default:
			s.unqueue(picked.ID)
		}
	}
}

func (s *Scheduler) unqueue(id string) {
	s.queuedMu.Lock()
	delete(s.queued, id)
	s.queuedMu.Unlock()
}

func (s *Scheduler) worker() {
	defer s.wg.Done()
	for {
		select {
		case <-s.stopCh:
			return
		default:
		}
		select {
		case <-s.stopCh:
			return
		case picked, ok := <-s.workerCh:
			if !ok {
				return
			}
			// Compare and swap, now that a worker is free: a cancel that landed
			// before this point wins, and the job is not run. Claim before
			// unqueueing, so a tick in between cannot queue the job again.
			if s.leaseStore != nil {
				job, lease, claimed, err := s.leaseStore.ClaimLease(picked.ID, s.replicaID, s.leaseTTL)
				s.unqueue(picked.ID)
				if err != nil {
					slog.Warn("scheduler: failed to claim job lease", "job_id", picked.ID, "error", err)
					continue
				}
				if !claimed {
					continue
				}
				s.executeLeasedJob(job, lease)
				continue
			}
			job, claimed := s.store.Claim(picked.ID)
			s.unqueue(picked.ID)
			if !claimed {
				continue
			}
			s.executeJob(job)
		}
	}
}

func (s *Scheduler) executeLeasedJob(job *ScheduledJob, lease Lease) {
	hbStop := make(chan struct{})
	hbDone := make(chan struct{})
	var leaseLost atomic.Bool
	go func() {
		defer close(hbDone)
		ticker := time.NewTicker(s.heartbeat)
		defer ticker.Stop()
		for {
			select {
			case <-ticker.C:
				if err := s.leaseStore.RenewLease(lease, s.leaseTTL); err != nil {
					if errors.Is(err, ErrLeaseLost) {
						leaseLost.Store(true)
						slog.Warn("scheduler: lost job lease during execution", "job_id", job.ID)
						return
					}
					slog.Warn("scheduler: failed to renew job lease", "job_id", job.ID, "error", err)
				}
			case <-hbStop:
				return
			}
		}
	}()

	s.runExecution(job)
	close(hbStop)
	<-hbDone

	if leaseLost.Load() {
		return
	}

	var finishErr error
	for attempt := 0; attempt < 3; attempt++ {
		finishErr = s.leaseStore.FinishLease(lease, job)
		if finishErr == nil || errors.Is(finishErr, ErrLeaseLost) || errors.Is(finishErr, ErrJobNotFound) {
			break
		}
		time.Sleep(time.Duration(attempt+1) * 100 * time.Millisecond)
	}
	if finishErr != nil {
		if errors.Is(finishErr, ErrLeaseLost) {
			slog.Warn("scheduler: job lease lost before storing outcome", "job_id", job.ID)
			return
		}
		slog.Error("scheduler: failed to store leased job outcome", "job_id", job.ID, "error", finishErr)
		return
	}

	if job.WebhookURL != "" && job.IsTerminal() {
		go s.fireWebhook(job)
	}
}

func (s *Scheduler) executeJob(job *ScheduledJob) {
	s.runExecution(job)

	if updateErr := s.store.Update(job); updateErr != nil {
		slog.Error("scheduler: failed to update job", "job_id", job.ID, "error", updateErr)
	}

	// Fire webhook if configured.
	if job.WebhookURL != "" && job.IsTerminal() {
		go s.fireWebhook(job)
	}
}

func (s *Scheduler) runExecution(job *ScheduledJob) {
	slog.Info("scheduler: executing job", "job_id", job.ID, "model", job.Model, "attempt", job.Attempts+1)

	responseJSON, err := s.executeAs(job)
	job.Attempts++
	job.UpdatedAt = time.Now()
	secrets := s.jobSecrets(job)

	if err == nil {
		job.Status = StatusCompleted
		job.Response = responseJSON
		job.ExpiresAt = time.Now().Add(s.resultTTL)
		slog.Info("scheduler: job completed", "job_id", job.ID)
		return
	}

	// A refusal (of the key, by a policy gate, or of tool settings the
	// gateway cannot carry) fails the same way on every attempt, and a run
	// that stopped after it was sent may have completed upstream: neither
	// is re-queued.
	terminal := errors.Is(err, ErrNotAuthorized) || errors.Is(err, ErrRefusedByPolicy) ||
		errors.Is(err, ErrOutcomeUnknown) || isToolRefusal(err) || isMetadataRefusal(err)
	if !terminal && job.Attempts < job.MaxAttempts {
		job.Status = StatusPending
		job.ScheduledAt = time.Now().Add(s.retryBackoff * time.Duration(job.Attempts))
		slog.Warn("scheduler: job failed, will retry",
			append([]any{"job_id", job.ID, "attempt", job.Attempts}, failureAttrs(err, secrets...)...)...)
		return
	}
	job.Status = StatusFailed
	// The error is stored, served to the job's owner and posted to the
	// job's webhook, so it carries no credential an upstream quoted.
	job.Error = models.RedactSecrets(err.Error(), secrets...)
	job.ExpiresAt = time.Now().Add(s.resultTTL)
	slog.Error("scheduler: job failed permanently",
		append([]any{"job_id", job.ID, "attempts", job.Attempts}, failureAttrs(err, secrets...)...)...)
}

// isToolRefusal reports a 400 the gateway raised itself before any upstream
// call because the request's tool settings cannot be carried (models.ErrToolRefusal).
func isToolRefusal(err error) bool {
	var apiErr *models.APIError
	return errors.As(err, &apiErr) && apiErr.Status == http.StatusBadRequest && apiErr.IsToolRefusal()
}

func isMetadataRefusal(err error) bool {
	var apiErr *models.APIError
	return errors.As(err, &apiErr) && apiErr.Status == http.StatusBadRequest && apiErr.Code == "metadata_required"
}

// failureAttrs is what a log line records about a failed attempt. An API
// error is recorded as its code and status; the pipeline's own failure line
// already records its text with credentials removed. Any other error is
// recorded with credentials removed.
func failureAttrs(err error, secrets ...string) []any {
	var apiErr *models.APIError
	if errors.As(err, &apiErr) {
		return []any{"code", apiErr.Code, "status", apiErr.Status}
	}
	return []any{"error", models.RedactSecrets(err.Error(), secrets...)}
}

// SetSecretProvider configures a callback that returns request-scoped secrets
// for a scheduled job (such as the submitting org's provider credentials).
func (s *Scheduler) SetSecretProvider(fn func(*ScheduledJob) []string) {
	if fn == nil {
		s.secretProvider.Store(nil)
		return
	}
	s.secretProvider.Store(&fn)
}

func (s *Scheduler) jobSecrets(job *ScheduledJob) []string {
	if s == nil || job == nil {
		return nil
	}
	fnPtr := s.secretProvider.Load()
	if fnPtr == nil || *fnPtr == nil {
		return nil
	}
	return (*fnPtr)(job)
}

func (s *Scheduler) fireWebhook(job *ScheduledJob) {
	payload := map[string]interface{}{
		"job_id":   job.ID,
		"status":   job.Status,
		"metadata": job.Metadata,
	}
	if job.Status == StatusCompleted {
		payload["result"] = json.RawMessage(job.Response)
	} else {
		payload["error"] = job.Error
	}

	body, err := json.Marshal(payload)
	if err != nil {
		return
	}

	resp, err := s.client.Load().Post(job.WebhookURL, "application/json", bytes.NewReader(body))
	if err != nil {
		slog.Warn("scheduler: webhook delivery failed",
			"job_id", job.ID, "url", models.RedactCredentials(job.WebhookURL),
			"error", models.RedactSecrets(err.Error(), s.jobSecrets(job)...))
		return
	}
	resp.Body.Close()
}

// SetWebhookClient replaces the client that posts job outcomes. It is safe to
// call while the scheduler runs; tests use it to reach a local server.
func (s *Scheduler) SetWebhookClient(c *http.Client) {
	s.client.Store(c)
}

func (s *Scheduler) gc() {
	defer s.wg.Done()
	ticker := time.NewTicker(5 * time.Minute)
	defer ticker.Stop()
	for {
		select {
		case <-ticker.C:
			s.store.GarbageCollect(time.Now())
		case <-s.stopCh:
			return
		}
	}
}

// BeginStop stops polling and claiming new jobs without waiting for in-flight
// workers to finish. Safe to call multiple times.
func (s *Scheduler) BeginStop() {
	s.stopOnce.Do(func() {
		if s.stopCh != nil {
			close(s.stopCh)
		}
		if s.doneCh != nil {
			go func() {
				s.wg.Wait()
				close(s.doneCh)
			}()
		}
	})
}

// Drain stops claiming new jobs and waits until all in-flight workers finish
// writing their outcomes or ctx expires.
func (s *Scheduler) Drain(ctx context.Context) error {
	s.BeginStop()
	if s.doneCh == nil {
		return nil
	}
	select {
	case <-s.doneCh:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

// Stop shuts down the scheduler gracefully. Safe to call multiple times.
func (s *Scheduler) Stop() {
	s.BeginStop()
	if s.doneCh == nil {
		return
	}
	select {
	case <-s.doneCh:
	case <-time.After(30 * time.Second):
		slog.Warn("scheduler: shutdown timed out")
	}
}
