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

// Scheduler picks up due jobs and executes them.
type Scheduler struct {
	store        Store
	executeFunc  ExecuteFunc
	resultTTL    time.Duration
	retryBackoff time.Duration
	workerCh     chan *ScheduledJob
	stopCh       chan struct{}
	wg           sync.WaitGroup

	// client posts job outcomes to the job's webhook_url, which the API
	// caller chose.
	client atomic.Pointer[http.Client]
}

// NewScheduler creates and starts a scheduler. Job webhooks go through
// netguard: a webhook_url that is or resolves to a loopback, link-local or
// metadata address (or a private one, unless allowPrivateWebhooks) is refused
// before anything is sent, redirects included.
func NewScheduler(store Store, executeFunc ExecuteFunc, resultTTL, retryBackoff time.Duration, workerCount int, allowPrivateWebhooks bool) *Scheduler {
	if resultTTL <= 0 {
		resultTTL = 24 * time.Hour
	}
	if retryBackoff <= 0 {
		retryBackoff = 30 * time.Second
	}
	if workerCount <= 0 {
		workerCount = 4
	}

	s := &Scheduler{
		store:        store,
		executeFunc:  executeFunc,
		resultTTL:    resultTTL,
		retryBackoff: retryBackoff,
		workerCh:     make(chan *ScheduledJob, workerCount*2),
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

	for _, job := range due {
		job.Status = StatusRunning
		job.UpdatedAt = time.Now()
		if err := s.store.Update(job); err != nil {
			continue
		}

		// Non-blocking send — if workers are busy, skip this batch.
		select {
		case s.workerCh <- job:
		default:
			// Workers busy, revert status and try next tick.
			job.Status = StatusPending
			_ = s.store.Update(job)
		}
	}
}

func (s *Scheduler) worker() {
	defer s.wg.Done()
	for {
		select {
		case job, ok := <-s.workerCh:
			if !ok {
				return
			}
			s.executeJob(job)
		case <-s.stopCh:
			return
		}
	}
}

func (s *Scheduler) executeJob(job *ScheduledJob) {
	slog.Info("scheduler: executing job", "job_id", job.ID, "model", job.Model, "attempt", job.Attempts+1)

	responseJSON, err := s.executeFunc(job.Request)
	job.Attempts++
	job.UpdatedAt = time.Now()

	if err == nil {
		job.Status = StatusCompleted
		job.Response = responseJSON
		job.ExpiresAt = time.Now().Add(s.resultTTL)
		slog.Info("scheduler: job completed", "job_id", job.ID)
	} else {
		// A request the gateway itself refused (its tool settings cannot be
		// carried) fails the same way on every attempt: do not re-queue it.
		if job.Attempts < job.MaxAttempts && !isToolRefusal(err) {
			job.Status = StatusPending
			job.ScheduledAt = time.Now().Add(s.retryBackoff * time.Duration(job.Attempts))
			slog.Warn("scheduler: job failed, will retry",
				append([]any{"job_id", job.ID, "attempt", job.Attempts}, failureAttrs(err)...)...)
		} else {
			job.Status = StatusFailed
			// The error is stored, served to the job's owner and posted to the
			// job's webhook, so it carries no credential an upstream quoted.
			job.Error = models.RedactSecrets(err.Error())
			job.ExpiresAt = time.Now().Add(s.resultTTL)
			slog.Error("scheduler: job failed permanently",
				append([]any{"job_id", job.ID, "attempts", job.Attempts}, failureAttrs(err)...)...)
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
func failureAttrs(err error) []any {
	var apiErr *models.APIError
	if errors.As(err, &apiErr) {
		return []any{"code", apiErr.Code, "status", apiErr.Status}
	}
	return []any{"error", models.RedactSecrets(err.Error())}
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
			"error", models.RedactSecrets(err.Error()))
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
