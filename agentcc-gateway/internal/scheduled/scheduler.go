package scheduled

import (
	"bytes"
	"encoding/json"
	"errors"
	"log/slog"
	"net/http"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/netguard"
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
	executeAs    CredentialExecuteFunc
	resultTTL    time.Duration
	retryBackoff time.Duration
	workerCh     chan *ScheduledJob
	stopCh       chan struct{}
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
	if resultTTL <= 0 {
		resultTTL = 24 * time.Hour
	}
	if retryBackoff <= 0 {
		retryBackoff = 30 * time.Second
	}
	if workerCount <= 0 {
		workerCount = 4
	}

	// Cancelled jobs expire on the same clock as finished ones.
	if st, ok := store.(interface{ SetResultTTL(time.Duration) }); ok {
		st.SetResultTTL(resultTTL)
	}

	s := &Scheduler{
		store:        store,
		executeAs:    executeAs,
		resultTTL:    resultTTL,
		retryBackoff: retryBackoff,
		workerCh:     make(chan *ScheduledJob, workerCount*2),
		queued:       make(map[string]struct{}),
		stopCh:       make(chan struct{}),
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

	// Start GC.
	s.wg.Add(1)
	go s.gc()

	return s
}

func (s *Scheduler) run() {
	defer s.wg.Done()
	ticker := time.NewTicker(1 * time.Second)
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
		case picked, ok := <-s.workerCh:
			if !ok {
				return
			}
			// Compare and swap, now that a worker is free: a cancel that landed
			// before this point wins, and the job is not run. Claim before
			// unqueueing, so a tick in between cannot queue the job again.
			job, claimed := s.store.Claim(picked.ID)
			s.unqueue(picked.ID)
			if !claimed {
				continue
			}
			s.executeJob(job)
		case <-s.stopCh:
			return
		}
	}
}

func (s *Scheduler) executeJob(job *ScheduledJob) {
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
	} else {
		// A refusal (of the key, by a policy gate, or of tool settings the
		// gateway cannot carry) fails the same way on every attempt, and a run
		// that stopped after it was sent may have completed upstream: neither
		// is re-queued.
		terminal := errors.Is(err, ErrNotAuthorized) || errors.Is(err, ErrRefusedByPolicy) ||
			errors.Is(err, ErrOutcomeUnknown) || isToolRefusal(err)
		if !terminal && job.Attempts < job.MaxAttempts {
			job.Status = StatusPending
			job.ScheduledAt = time.Now().Add(s.retryBackoff * time.Duration(job.Attempts))
			slog.Warn("scheduler: job failed, will retry",
				append([]any{"job_id", job.ID, "attempt", job.Attempts}, failureAttrs(err, secrets...)...)...)
		} else {
			job.Status = StatusFailed
			// The error is stored, served to the job's owner and posted to the
			// job's webhook, so it carries no credential an upstream quoted.
			job.Error = models.RedactSecrets(err.Error(), secrets...)
			job.ExpiresAt = time.Now().Add(s.resultTTL)
			slog.Error("scheduler: job failed permanently",
				append([]any{"job_id", job.ID, "attempts", job.Attempts}, failureAttrs(err, secrets...)...)...)
		}
	}

	if updateErr := s.store.Update(job); updateErr != nil {
		slog.Error("scheduler: failed to update job", "job_id", job.ID, "error", updateErr)
	}

	// Fire webhook if configured.
	if job.WebhookURL != "" && job.IsTerminal() {
		go s.fireWebhook(job)
	}
}

// isToolRefusal reports a 400 the gateway raised itself before any upstream
// call because the request's tool settings cannot be carried (models.ErrToolRefusal).
func isToolRefusal(err error) bool {
	var apiErr *models.APIError
	return errors.As(err, &apiErr) && apiErr.Status == http.StatusBadRequest && apiErr.IsToolRefusal()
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

// Stop shuts down the scheduler gracefully.
func (s *Scheduler) Stop() {
	close(s.stopCh)
	// Wait with timeout.
	done := make(chan struct{})
	go func() {
		s.wg.Wait()
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(30 * time.Second):
		slog.Warn("scheduler: shutdown timed out")
	}
}
