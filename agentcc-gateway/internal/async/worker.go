package async

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"log/slog"
	"net/http"
	"slices"
	"strconv"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// DefaultResultTTL is the default time-to-live for completed job results.
const DefaultResultTTL = 3600 * time.Second

// MaxResultTTL is the longest time-to-live a request may ask for its job's
// result: one year.
const MaxResultTTL = 365 * 24 * time.Hour

// DefaultMaxWorkers is the default number of concurrent async workers.
const DefaultMaxWorkers = 10

// DefaultMaxJobTimeout is the default for the longest a job may run.
const DefaultMaxJobTimeout = 120 * time.Second

// QueueCapacity is how many jobs may wait to run, across all orgs. One org
// may have half of them queued.
const QueueCapacity = 1000

// DefaultCleanupInterval is how often expired jobs are garbage collected.
const DefaultCleanupInterval = 5 * time.Minute

// ProviderFunc executes a queued async request when claimed from a shared Redis store.
type ProviderFunc func(ctx context.Context, req *models.ChatCompletionRequest, metadata map[string]string) (*models.ChatCompletionResponse, map[string]string, error)

// WorkerConfig bounds the worker pool. Every org's jobs share it, so these
// limits keep one org from holding it. A zero field takes its default.
type WorkerConfig struct {
	// MaxWorkers is how many jobs run at once, across all orgs.
	// Default DefaultMaxWorkers.
	MaxWorkers int
	// MaxWorkersPerOrg is how many jobs one org may have running at once.
	// Default half of MaxWorkers (at least 1); never more than MaxWorkers.
	MaxWorkersPerOrg int
	// MaxJobTimeout is the longest one job may run. The timeout its request
	// resolved (timeout_ms) can shorten it, never lengthen it. Default
	// DefaultMaxJobTimeout.
	MaxJobTimeout time.Duration
	// ProviderFn executes jobs claimed from a shared Redis store across replicas.
	ProviderFn ProviderFunc
}

func (c WorkerConfig) withDefaults() WorkerConfig {
	if c.MaxWorkers <= 0 {
		c.MaxWorkers = DefaultMaxWorkers
	}
	if c.MaxWorkersPerOrg <= 0 {
		c.MaxWorkersPerOrg = max(1, c.MaxWorkers/2)
	}
	c.MaxWorkersPerOrg = min(c.MaxWorkersPerOrg, c.MaxWorkers)
	if c.MaxJobTimeout <= 0 {
		c.MaxJobTimeout = DefaultMaxJobTimeout
	}
	return c
}

type callerMetadataKeysContextKey struct{}

// WithCallerMetadataKeys attaches the caller-supplied metadata key names from a
// queued job to ctx so a ProviderFunc can restore RequestContext.CustomMetadataKeys.
func WithCallerMetadataKeys(ctx context.Context, keys []string) context.Context {
	if len(keys) == 0 {
		return ctx
	}
	return context.WithValue(ctx, callerMetadataKeysContextKey{}, slices.Clone(keys))
}

// CallerMetadataKeysFromContext returns a fresh copy of the caller-supplied
// metadata key names carried on ctx, or nil if none were attached.
func CallerMetadataKeysFromContext(ctx context.Context) []string {
	if ctx == nil {
		return nil
	}
	keys, _ := ctx.Value(callerMetadataKeysContextKey{}).([]string)
	return slices.Clone(keys)
}

type routingOptionsContextKey struct{}

// WithRoutingOptions attaches the validated routing options from a queued job
// to ctx so a remote replica's ProviderFunc can restore RequestContext.Routing.
func WithRoutingOptions(ctx context.Context, routing *models.RoutingOptions) context.Context {
	if routing == nil {
		return ctx
	}
	return context.WithValue(ctx, routingOptionsContextKey{}, cloneRoutingOptions(routing))
}

// RoutingOptionsFromContext returns a fresh copy of the routing options carried
// on ctx, or nil if none were attached.
func RoutingOptionsFromContext(ctx context.Context) *models.RoutingOptions {
	if ctx == nil {
		return nil
	}
	routing, _ := ctx.Value(routingOptionsContextKey{}).(*models.RoutingOptions)
	return cloneRoutingOptions(routing)
}

// withCallerOptions attaches to ctx what job keeps of its caller's request for
// the provider call, the same for a job of either store.
func withCallerOptions(ctx context.Context, job *Job) context.Context {
	return WithRoutingOptions(WithCallerMetadataKeys(ctx, job.CallerMetadataKeys), job.Routing)
}

// Worker processes async jobs from a queue. It runs each job with the
// executor the job carries; it has no provider of its own.
type Worker struct {
	store         *Store
	queue         *fairQueue
	sharedQueue   chan string
	providerFn    ProviderFunc
	maxWorkers    int
	maxJobTimeout time.Duration
	ownerID       string
	leaseTTL      time.Duration
	pollInterval  time.Duration
	reapInterval  time.Duration
	claimReady    func() bool
	stopCh        chan struct{}
	stopOnce      sync.Once
	subCtx        context.Context
	subCancel     context.CancelFunc
	wg            sync.WaitGroup
}

// NewWorker creates a new async worker.
func NewWorker(store *Store, cfg WorkerConfig) *Worker {
	cfg = cfg.withDefaults()
	subCtx, subCancel := context.WithCancel(context.Background())
	return &Worker{
		store:         store,
		queue:         newFairQueue(QueueCapacity, QueueCapacity/2, cfg.MaxWorkersPerOrg),
		sharedQueue:   make(chan string, QueueCapacity),
		providerFn:    cfg.ProviderFn,
		maxWorkers:    cfg.MaxWorkers,
		maxJobTimeout: cfg.MaxJobTimeout,
		ownerID:       generateOwnerID(),
		leaseTTL:      defaultLeaseTTL,
		pollInterval:  defaultPollInterval,
		reapInterval:  defaultReapInterval,
		stopCh:        make(chan struct{}),
		subCtx:        subCtx,
		subCancel:     subCancel,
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
		"max_workers_per_org", w.queue.perOrgRunning,
		"max_job_timeout", w.maxJobTimeout,
		"shared", w.store != nil && w.store.Shared(),
	)
}

// Stop signals workers to stop. Jobs still queued never run. It is safe to
// call more than once (a caller that stops the worker and then shuts the
// server down stops it twice): only the first call stops it.
func (w *Worker) Stop() {
	w.stopOnce.Do(func() {
		w.subCancel()
		close(w.stopCh)
		w.queue.close()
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

// Submit stores a job and queues it. When the queue refuses the job it
// stores nothing and returns the reason as an API error: 429 when the job's
// org already has its share of the queue queued, 503 when the queue is full
// or the worker is stopped.
func (w *Worker) Submit(job *Job) *models.APIError {
	err := w.SubmitErr(job)
	if err == nil {
		return nil
	}
	if apiErr, ok := err.(*models.APIError); ok {
		return apiErr
	}
	return &models.APIError{
		Status:  http.StatusServiceUnavailable,
		Type:    models.ErrTypeServer,
		Code:    "store_unavailable",
		Message: "async job store unavailable, try again",
	}
}

// SubmitErr persists and queues a job, returning a *StoreError if the shared
// backend cannot store it, or a *models.APIError if the local queue refuses it.
func (w *Worker) SubmitErr(job *Job) error {
	if w.store != nil && w.store.Shared() {
		if err := w.store.PutErr(job); err != nil {
			return err
		}
		select {
		case w.sharedQueue <- job.ID:
		default:
			// Already persisted in Redis queued index; pollers will claim it.
		}
		return nil
	}

	// Store first: a worker may take the job the moment it is queued.
	w.store.Put(job)
	err := w.queue.push(job.OrgID, job.ID)
	if err == nil {
		return nil
	}
	w.store.Delete(job.ID)
	slog.Warn("async job refused by the queue", "job_id", job.ID, "org_id", job.OrgID, "reason", err.Error())
	if errors.Is(err, errOrgQueueFull) {
		return &models.APIError{
			Status:  http.StatusTooManyRequests,
			Type:    models.ErrTypeRateLimit,
			Code:    "async_org_queue_full",
			Message: err.Error(),
		}
	}
	return &models.APIError{
		Status:  http.StatusServiceUnavailable,
		Type:    models.ErrTypeServer,
		Code:    "async_queue_full",
		Message: err.Error(),
	}
}

func (w *Worker) processLoop() {
	if w.store != nil && w.store.Shared() {
		for {
			select {
			case <-w.stopCh:
				return
			case jobID := <-w.sharedQueue:
				select {
				case <-w.stopCh:
					return
				default:
				}
				w.processSharedJob(jobID)
			}
		}
	}
	for {
		org, jobID, ok := w.queue.next()
		if !ok {
			return
		}
		w.runTurn(org, jobID)
	}
}

// runTurn processes one job taken from the queue, and gives its org's turn
// back however the job ends.
func (w *Worker) runTurn(org, jobID string) {
	defer w.queue.done(org)
	w.processJob(jobID)
}

// jobTimeout is how long a job may run: the timeout its request resolved
// (timeoutMs, from the request's timeout header, its org's or the operator's
// model timeout, or the server default) when that is shorter than the
// operator's cap, and the cap otherwise. Nothing a caller or an org sets can
// make a job hold a shared worker longer than the cap.
func (w *Worker) jobTimeout(timeoutMs string) time.Duration {
	ms, err := strconv.ParseInt(timeoutMs, 10, 64)
	if err == nil && ms > 0 && ms < w.maxJobTimeout.Milliseconds() {
		return time.Duration(ms) * time.Millisecond
	}
	return w.maxJobTimeout
}

// MetaGatewayTimeoutMS is the job metadata key for the timeout the gateway
// would have given the request had its caller set none, in milliseconds.
const MetaGatewayTimeoutMS = "gateway_timeout_ms"

// jobContext is the context a job runs on. A job that its caller's own time
// limit ends, sooner than the gateway would have, ends with that limit as its
// cause, as a synchronous request does (models.EndedByCaller).
func (w *Worker) jobContext(metadata map[string]string) (context.Context, context.CancelFunc) {
	timeout := w.jobTimeout(metadata["timeout_ms"])
	// A job records whether it was sent to a model, as a request does.
	scope, _ := models.WithRequestScope(context.Background(), "")
	ctx := models.WithGatewayTimeout(scope)
	var cause error
	if ms, err := strconv.ParseInt(metadata[MetaGatewayTimeoutMS], 10, 64); err == nil && ms > 0 {
		own := time.Duration(ms) * time.Millisecond
		models.SetGatewayTimeout(ctx, own)
		if timeout < min(own, w.maxJobTimeout) {
			cause = models.RequestTimeLimit(timeout)
		}
	}
	return context.WithTimeoutCause(ctx, timeout, cause)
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
				case w.sharedQueue <- id:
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

	ctx, cancel := w.jobContext(snap.Metadata)
	ctx = withSubmitter(ctx, snap.SubmitterKeyID, snap.SubmitterOrgID, snap.SubmitterHash)
	ctx = models.WithLogSecretBag(ctx)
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

	var resp *models.ChatCompletionResponse
	var respMeta map[string]string
	var callErr error
	if w.providerFn == nil {
		callErr = models.ErrInternal("async worker has no provider executor")
	} else {
		resp, respMeta, callErr = w.providerFn(withCallerOptions(ctx, snap), snap.Request, snap.Metadata)
	}

	close(hbDone)
	<-hbExited

	completedAt := time.Now()
	snap.CompletedAt = &completedAt
	if callErr != nil {
		snap.Status = StatusFailed
		var apiErr *models.APIError
		if errors.As(callErr, &apiErr) {
			snap.Error = redactedJobError(ctx, apiErr)
		} else {
			snap.Error = models.ErrInternal(models.RedactForContext(ctx, callErr.Error()))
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

	// A record that is too large gives up first what only the run needed, and then the result.
	snap.Request = nil
	finishErr := w.store.redis.finishLease(lease, snap)
	if errors.Is(finishErr, ErrPayloadTooLarge) {
		snap = endedJob(snap)
		finishErr = w.store.redis.finishLease(lease, snap)
	}
	if errors.Is(finishErr, ErrPayloadTooLarge) {
		if callErr == nil {
			snap.Status, snap.Response, snap.Error = StatusFailed, nil, errResultTooLarge()
			callErr = snap.Error
		} else {
			snap.Error = shortJobError(snap.Error)
		}
		finishErr = w.store.redis.finishLease(lease, snap)
	}

	switch {
	case finishErr == nil:
		logAsyncOutcome(ctx, jobID, callErr)
	case errors.Is(finishErr, ErrLeaseLost): // deleted, or taken for interrupted
		slog.Debug("async job outcome was not saved: its lease was lost", "job_id", jobID)
	default:
		slog.Warn("failed to persist async job completion", "job_id", jobID, "error", finishErr)
	}
}

// errResultTooLarge is the error of a job that ran, with an answer that the
// shared store has no room for.
func errResultTooLarge() *models.APIError {
	return &models.APIError{
		Status:  http.StatusInsufficientStorage,
		Type:    models.ErrTypeServer,
		Code:    "result_too_large",
		Message: "The job ran, but its result is larger than this gateway can store. Ask for a shorter answer, or send the request without async.",
	}
}

// maxStoredErrorText is how many characters of each text shortJobError keeps.
const maxStoredErrorText = 1024

// shortJobError is apiErr, a provider's error that the shared store has no room for, with
// its texts cut and its details left out. What a caller acts on stays: status, type, code
// and when to try again. Credentials go first, since half of one no longer reads as one.
func shortJobError(apiErr *models.APIError) *models.APIError {
	short := *apiErr
	for _, text := range []*string{&short.Message, &short.Type, &short.Code, &short.RetryAfter} {
		whole := models.RedactForCaller(*text)
		if *text = models.TruncateRunes(whole, maxStoredErrorText); *text != whole {
			*text += "..."
		}
	}
	short.Param, short.Metadata = nil, nil
	return &short
}

func (w *Worker) processJob(jobID string) {
	// Read the timeout from a snapshot; a job deleted since it was queued is
	// gone, and start below refuses it.
	snap := w.store.Get(jobID)
	if snap == nil {
		return
	}
	if snap.Status == StatusCancelled {
		return
	}
	ctx, cancel := w.jobContext(snap.Metadata)
	ctx = withSubmitter(ctx, snap.SubmitterKeyID, snap.SubmitterOrgID, snap.SubmitterHash)
	defer cancel()
	ctx = models.WithLogSecretBag(ctx)

	// Mark the job processing and register cancel in one step, so a delete
	// either stops the job before it runs or cancels ctx while it runs.
	exec, job, ok := w.store.start(jobID, cancel)
	if !ok {
		return
	}

	model := ""
	if job.Request != nil {
		model = job.Request.Model
	}
	slog.Debug("processing async job", "job_id", jobID, "model", model)

	var result *Execution
	var err error
	if exec == nil {
		err = models.ErrInternal("async job has no executor")
	} else {
		result, err = exec(withCallerOptions(ctx, snap))
	}
	if err == nil && (result == nil || result.Response == nil) {
		err = models.ErrInternal("no response from provider")
	}

	completedAt := time.Now()

	w.store.Update(jobID, func(job *Job) {
		job.CancelFn = nil
		if job.Status != StatusProcessing {
			return
		}
		job.CompletedAt = &completedAt
		if result != nil {
			job.Provider = result.Provider
			job.CredentialSource = result.CredentialSource
		}

		if err != nil {
			job.Status = StatusFailed
			var apiErr *models.APIError
			if errors.As(err, &apiErr) {
				job.Error = redactedJobError(ctx, apiErr)
			} else {
				job.Error = models.ErrInternal(models.RedactForContext(ctx, err.Error()))
			}
		} else {
			job.Status = StatusCompleted
			job.Response = result.Response
			for k, v := range result.Metadata {
				if job.Metadata == nil {
					job.Metadata = make(map[string]string)
				}
				job.Metadata[k] = v
			}
		}

		// Set expiry based on TTL.
		ttl := job.TTL
		if ttl <= 0 {
			ttl = DefaultResultTTL
		}
		job.ExpiresAt = completedAt.Add(ttl)
	})

	logAsyncOutcome(ctx, jobID, err)
}

func logAsyncOutcome(ctx context.Context, jobID string, err error) {
	if err != nil {
		var apiErr *models.APIError
		if errors.As(err, &apiErr) {
			slog.Debug("async job failed", "job_id", jobID, "code", apiErr.Code, "status", apiErr.Status)
		} else {
			slog.Debug("async job failed", "job_id", jobID,
				"error", models.RedactForContext(ctx, err.Error()))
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

// redactedJobError is apiErr as GET /v1/async/{id} may return it: its message
// type and code with credentials removed. The result is encoded as it is, not
// through models.WriteError, and an APIError a provider builds from an
// upstream body (not through a redacting constructor) can carry the URL it
// called, key included, and a type or code the upstream wrote. The caller's
// error is not modified.
func redactedJobError(ctx context.Context, apiErr *models.APIError) *models.APIError {
	message := models.RedactForContext(ctx, apiErr.Message)
	errType := models.RedactForContext(ctx, apiErr.Type)
	code := models.RedactForContext(ctx, apiErr.Code)
	if message == apiErr.Message && errType == apiErr.Type && code == apiErr.Code {
		return apiErr
	}
	redacted := *apiErr
	redacted.Message = message
	redacted.Type = errType
	redacted.Code = code
	return &redacted
}

func generateOwnerID() string {
	b := make([]byte, 8)
	if _, err := rand.Read(b); err != nil {
		panic("crypto/rand.Read failed: " + err.Error())
	}
	return "worker-" + hex.EncodeToString(b)
}
