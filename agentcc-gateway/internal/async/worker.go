package async

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"log/slog"
	"strconv"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// DefaultResultTTL is the default time-to-live for completed job results.
const DefaultResultTTL = 3600 * time.Second

// DefaultMaxWorkers is the default number of concurrent async workers.
const DefaultMaxWorkers = 10

// DefaultCleanupInterval is how often expired jobs are garbage collected.
const DefaultCleanupInterval = 5 * time.Minute

// ProviderFunc is the function that actually calls the provider for a chat completion.
// It receives a context and request, returns the response and metadata.
type ProviderFunc func(ctx context.Context, req *models.ChatCompletionRequest, metadata map[string]string) (*models.ChatCompletionResponse, map[string]string, error)

// Worker processes async jobs from a queue.
type Worker struct {
	store        *Store
	queue        chan string
	providerFn   ProviderFunc
	maxWorkers   int
	ownerID      string
	leaseTTL     time.Duration
	pollInterval time.Duration
	reapInterval time.Duration
	claimReady   func() bool
	stopCh       chan struct{}
	stopOnce     sync.Once
	subCtx       context.Context
	subCancel    context.CancelFunc
	wg           sync.WaitGroup
}

// NewWorker creates a new async worker.
func NewWorker(store *Store, providerFn ProviderFunc, maxWorkers int) *Worker {
	if maxWorkers <= 0 {
		maxWorkers = DefaultMaxWorkers
	}
	subCtx, subCancel := context.WithCancel(context.Background())
	return &Worker{
		store:        store,
		queue:        make(chan string, 1000),
		providerFn:   providerFn,
		maxWorkers:   maxWorkers,
		ownerID:      generateOwnerID(),
		leaseTTL:     defaultLeaseTTL,
		pollInterval: defaultPollInterval,
		reapInterval: defaultReapInterval,
		stopCh:       make(chan struct{}),
		subCtx:       subCtx,
		subCancel:    subCancel,
	}
}

// SetLeaseTiming overrides the lease TTL, queue poll interval, and expired-lease
// reap interval for shared Redis stores. Call before Start.
func (w *Worker) SetLeaseTiming(leaseTTL, pollInterval, reapInterval time.Duration) {
	if leaseTTL > 0 {
		w.leaseTTL = leaseTTL
	}
	if pollInterval > 0 {
		w.pollInterval = pollInterval
	}
	if reapInterval > 0 {
		w.reapInterval = reapInterval
	}
}

// SetClaimReady sets an optional readiness predicate that must return true
// before this worker claims shared Redis async jobs. Call before Start.
func (w *Worker) SetClaimReady(fn func() bool) {
	w.claimReady = fn
}

// Start begins processing jobs.
func (w *Worker) Start() {
	// Start worker goroutines.
	for i := 0; i < w.maxWorkers; i++ {
		w.wg.Add(1)
		go func() {
			defer w.wg.Done()
			w.processLoop()
		}()
	}

	if w.store != nil && w.store.Shared() {
		w.wg.Add(3)
		go func() {
			defer w.wg.Done()
			w.sharedPollLoop()
		}()
		go func() {
			defer w.wg.Done()
			w.reapLoop()
		}()
		go func() {
			defer w.wg.Done()
			w.store.redis.subscribeCancels(w.subCtx, w.store.invokeLocalCancel)
		}()
	} else {
		// Start cleanup goroutine for in-memory stores.
		w.wg.Add(1)
		go func() {
			defer w.wg.Done()
			w.cleanupLoop()
		}()
	}

	slog.Info("async worker started",
		"max_workers", w.maxWorkers,
		"shared", w.store != nil && w.store.Shared(),
	)
}

// Stop signals workers to stop accepting new jobs. Idempotent.
func (w *Worker) Stop() {
	w.stopOnce.Do(func() {
		w.subCancel()
		close(w.stopCh)
	})
}

// Drain stops accepting new jobs and waits for in-flight jobs to finish until
// ctx expires.
func (w *Worker) Drain(ctx context.Context) error {
	w.Stop()
	done := make(chan struct{})
	go func() {
		w.wg.Wait()
		close(done)
	}()
	select {
	case <-done:
		return nil
	case <-ctx.Done():
		return ctx.Err()
	}
}

// Submit queues a job for processing.
func (w *Worker) Submit(job *Job) {
	_ = w.SubmitErr(job)
}

// SubmitErr persists and queues a job, returning a *StoreError if the shared
// backend cannot store it.
func (w *Worker) SubmitErr(job *Job) error {
	if w.store.Shared() {
		if err := w.store.PutErr(job); err != nil {
			return err
		}
		select {
		case w.queue <- job.ID:
		default:
			// Already persisted in Redis queued index; pollers will claim it.
		}
		return nil
	}

	w.store.Put(job)

	select {
	case w.queue <- job.ID:
	default:
		// Queue full — mark job as failed via store update.
		w.store.Update(job.ID, func(j *Job) {
			now := time.Now()
			j.Status = StatusFailed
			j.CompletedAt = &now
			j.Error = models.ErrInternal("async job queue is full")
		})
		slog.Warn("async job queue full, rejecting job", "job_id", job.ID)
	}
	return nil
}

func (w *Worker) processLoop() {
	for {
		select {
		case <-w.stopCh:
			return
		case jobID := <-w.queue:
			select {
			case <-w.stopCh:
				return
			default:
			}
			if w.store.Shared() {
				w.processSharedJob(jobID)
			} else {
				w.processJob(jobID)
			}
		}
	}
}

func (w *Worker) sharedPollLoop() {
	ticker := time.NewTicker(w.pollInterval)
	defer ticker.Stop()

	batchLimit := int64(w.maxWorkers * 2)
	if batchLimit < 16 {
		batchLimit = 16
	}

	for {
		select {
		case <-w.stopCh:
			return
		case <-ticker.C:
			if w.claimReady != nil && !w.claimReady() {
				continue
			}
			ids, err := w.store.redis.listQueued(batchLimit)
			if err != nil {
				continue
			}
			for _, id := range ids {
				select {
				case w.queue <- id:
				case <-w.stopCh:
					return
				default:
					// Local worker buffer is full; retry on next tick.
				}
			}
		}
	}
}

func (w *Worker) reapLoop() {
	ticker := time.NewTicker(w.reapInterval)
	defer ticker.Stop()

	for {
		select {
		case <-w.stopCh:
			return
		case <-ticker.C:
			reaped, err := w.store.redis.reapExpiredLeases(time.Now())
			if err == nil && reaped > 0 {
				slog.Warn("reaped expired async job leases", "count", reaped)
			}
		}
	}
}

func (w *Worker) processSharedJob(jobID string) {
	if w.claimReady != nil && !w.claimReady() {
		return
	}
	lease, snap, err := w.store.redis.claimLease(jobID, w.ownerID, w.leaseTTL)
	if err != nil || snap == nil {
		return
	}

	timeoutMs := 120000 // default 2 minutes
	if v, ok := snap.Metadata["timeout_ms"]; ok {
		if parsed, parseErr := strconv.Atoi(v); parseErr == nil && parsed > 0 {
			timeoutMs = parsed
		}
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Duration(timeoutMs)*time.Millisecond)
	ctx = withSubmitter(ctx, snap.SubmitterKeyID, snap.SubmitterOrgID, snap.SubmitterHash)
	w.store.registerLocalCancel(jobID, cancel)
	defer func() {
		w.store.unregisterLocalCancel(jobID)
		cancel()
	}()

	// Renew lease while provider call is in flight; cancel execution if the
	// lease is lost or the job is cancelled on another replica.
	hbDone := make(chan struct{})
	hbExited := make(chan struct{})
	renewEvery := w.leaseTTL / 3
	if renewEvery < 20*time.Millisecond {
		renewEvery = 20 * time.Millisecond
	}
	go func() {
		defer close(hbExited)
		ticker := time.NewTicker(renewEvery)
		defer ticker.Stop()
		for {
			select {
			case <-hbDone:
				return
			case <-ctx.Done():
				return
			case <-ticker.C:
				ok, renewErr := w.store.redis.renewLease(lease, w.leaseTTL)
				if renewErr == nil && !ok {
					cancel()
					return
				}
			}
		}
	}()

	model := ""
	if snap.Request != nil {
		model = snap.Request.Model
	}
	slog.Debug("processing async job", "job_id", jobID, "model", model)

	resp, respMeta, callErr := w.providerFn(ctx, snap.Request, snap.Metadata)

	close(hbDone)
	<-hbExited

	completedAt := time.Now()
	snap.CompletedAt = &completedAt
	if callErr != nil {
		snap.Status = StatusFailed
		if apiErr, ok := callErr.(*models.APIError); ok {
			snap.Error = apiErr
		} else {
			snap.Error = models.ErrInternal(callErr.Error())
		}
	} else {
		snap.Status = StatusCompleted
		snap.Response = resp
		if respMeta != nil {
			if snap.Metadata == nil {
				snap.Metadata = make(map[string]string, len(respMeta))
			}
			for k, v := range respMeta {
				snap.Metadata[k] = v
			}
		}
	}

	ttl := snap.TTL
	if ttl <= 0 {
		ttl = DefaultResultTTL
	}
	snap.ExpiresAt = completedAt.Add(ttl)

	if finishErr := w.store.redis.finishLease(lease, snap); finishErr != nil && !errors.Is(finishErr, ErrLeaseLost) {
		slog.Warn("failed to persist async job completion", "job_id", jobID, "error", finishErr)
	}

	logAsyncOutcome(jobID, callErr)
}

func (w *Worker) processJob(jobID string) {
	// Read initial state via snapshot to check status and extract params.
	snap := w.store.Get(jobID)
	if snap == nil {
		return
	}
	if snap.Status == StatusCancelled {
		return
	}

	// Create context with timeout from metadata.
	timeoutMs := 120000 // default 2 minutes
	if v, ok := snap.Metadata["timeout_ms"]; ok {
		if parsed, err := strconv.Atoi(v); err == nil && parsed > 0 {
			timeoutMs = parsed
		}
	}
	ctx, cancel := context.WithTimeout(context.Background(), time.Duration(timeoutMs)*time.Millisecond)
	ctx = withSubmitter(ctx, snap.SubmitterKeyID, snap.SubmitterOrgID, snap.SubmitterHash)
	defer cancel()

	if !w.store.start(jobID, cancel) {
		return
	}

	model := ""
	if snap.Request != nil {
		model = snap.Request.Model
	}
	slog.Debug("processing async job", "job_id", jobID, "model", model)

	// Call the provider function.
	resp, respMeta, err := w.providerFn(ctx, snap.Request, snap.Metadata)

	completedAt := time.Now()

	w.store.Update(jobID, func(job *Job) {
		job.CompletedAt = &completedAt

		if err != nil {
			job.Status = StatusFailed
			if apiErr, ok := err.(*models.APIError); ok {
				job.Error = apiErr
			} else {
				job.Error = models.ErrInternal(err.Error())
			}
		} else {
			job.Status = StatusCompleted
			job.Response = resp
			if respMeta != nil {
				for k, v := range respMeta {
					if job.Metadata == nil {
						job.Metadata = make(map[string]string)
					}
					job.Metadata[k] = v
				}
			}
		}

		// Set expiry based on TTL.
		ttl := job.TTL
		if ttl <= 0 {
			ttl = DefaultResultTTL
		}
		job.ExpiresAt = completedAt.Add(ttl)
	})

	logAsyncOutcome(jobID, err)
}

func logAsyncOutcome(jobID string, err error) {
	if err != nil {
		// Upstream error text stays out of this line; the engine's
		// provider-failure line records it with secrets removed.
		var apiErr *models.APIError
		if errors.As(err, &apiErr) {
			slog.Debug("async job failed", "job_id", jobID,
				"code", apiErr.Code, "status", apiErr.Status)
		} else {
			slog.Debug("async job failed", "job_id", jobID,
				"error", models.RedactSecrets(err.Error()))
		}
	} else {
		slog.Debug("async job completed", "job_id", jobID)
	}
}

func (w *Worker) cleanupLoop() {
	ticker := time.NewTicker(DefaultCleanupInterval)
	defer ticker.Stop()

	for {
		select {
		case <-w.stopCh:
			return
		case <-ticker.C:
			removed := w.store.CleanExpired()
			if removed > 0 {
				slog.Debug("cleaned expired async jobs",
					"removed", removed,
					"remaining", w.store.Count(),
				)
			}
		}
	}
}

// GenerateJobID creates a unique job ID using crypto/rand.
func GenerateJobID() string {
	b := make([]byte, 12)
	if _, err := rand.Read(b); err != nil {
		panic("crypto/rand.Read failed: " + err.Error())
	}
	return "async-" + hex.EncodeToString(b)
}

func generateOwnerID() string {
	b := make([]byte, 8)
	if _, err := rand.Read(b); err != nil {
		panic("crypto/rand.Read failed: " + err.Error())
	}
	return "worker-" + hex.EncodeToString(b)
}
