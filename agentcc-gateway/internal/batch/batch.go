package batch

import (
	"cmp"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"math"
	"slices"
	"strconv"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

// BatchHandler processes a single chat completion request through the pipeline.
// Returns the response, metadata (with "cost" subtotal, explicit "cost_known"
// and finalized attempt "billable" evidence when available, and
// MetaRequestID once the item ran), and error. ctx carries the trace id of the
// batch request that submitted the item (models.GetTraceID), when it had one.
type BatchHandler func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error)

// MetaRequestID is the metadata key a BatchHandler sets to the request id of
// the item's run: the id the request log keeps the item's entry under. It
// becomes the item's Result.RequestID.
const MetaRequestID = "request_id"

// Processor manages batch lifecycle.
type Processor struct {
	batches     sync.Map // batch_id → *Batch
	expiredKeys sync.Map // batch_id → time.Time (expired keyed batches on local path)
	handler     BatchHandler
	retention   time.Duration
	stopCh      chan struct{}
	ends        context.Context // ends when what still runs has to end (StopWithin)
	end         context.CancelCauseFunc
	left        atomic.Int64 // the time between that and the end of the gateway
	stopOnce    sync.Once
	// done is closed once the retention loop has returned.
	done chan struct{}
	// keyCheck supplies synced membership and grant revocation eligibility.
	// nil fails closed for every HTTP delegated batch.
	keyCheck *KeyCheck
	// shared, when set, keeps every batch where all replicas read it
	// (WithSharedStore); owner names this replica in the batches it runs,
	// and holds each one's lease, renewed every renewEvery on clock.
	shared     SharedStore
	owner      string
	lease      time.Duration
	renewEvery time.Duration
	clock      ownerClock
	// disk is shared when that is a DiskStore (WithDiskStore). keyed holds the
	// batch ids that lockKeyed has locked.
	disk  *DiskStore
	keyed sync.Map
	// refused are the organizations whose content was removed (RefuseOrg).
	refusedMu sync.Mutex
	refused   statedir.Refused

	// Replicated batch store mode (NewSharedProcessor).
	replicated    ReplicatedStore
	replicaID     string
	leaseTTL      time.Duration
	heartbeat     time.Duration
	reapEvery     time.Duration
	maxAge        time.Duration
	itemCeiling   time.Duration
	finishReserve time.Duration
	deadlineGrace time.Duration
	local         sync.Map
	callers       sync.Map // batch id → runAs, for the caller batches this replica accepted, until forgetCaller
	admissionMu   sync.Mutex
	work          sync.WaitGroup
	drained       chan struct{}
	// unheldGrace is how long a caller batch whose caller this replica does not
	// hold is left to the replica that accepted it before this one claims it;
	// unheldSince is when this replica first found each such batch unleased.
	unheldGrace time.Duration
	unheldSince sync.Map
	creditWait  creditWait // defaultCreditWait when zero
	reads       readTurns
	items       *sharedPlaces // nil: only its max_concurrency limits a batch
}

// Batch represents a group of requests processed together.
type Batch struct {
	ID        string `json:"batch_id"`
	Status    string `json:"status"`
	ErrorCode string `json:"error_code,omitempty"`
	// OrgID and KeyID identify the delegated principal (dlg_<jti>). Get and
	// cancel answer only for the batch's own org (GetForOrg, CancelForOrg).
	OrgID       string     `json:"org_id"`
	KeyID       string     `json:"key_id,omitempty"`
	Total       int        `json:"total"`
	Results     []*Result  `json:"results,omitempty"`
	MaxConc     int        `json:"max_concurrency"`
	CreatedAt   time.Time  `json:"created_at"`
	CompletedAt *time.Time `json:"completed_at,omitempty"`
	// ExpiresAt is until when a finished batch is kept, nil while unknown.
	ExpiresAt *time.Time `json:"expires_at,omitempty"`

	// Owner is the account the batch was submitted for (replicated mode).
	Owner       string `json:"-"`
	requestHash string
	keyPrint    string // see submittedBy

	cancel    context.CancelFunc
	cut       context.CancelCauseFunc // cancel with a cause (models.ErrBatchCut), or nil
	mu        sync.Mutex
	running   []bool        // the items that may have been sent; under mu
	halted    bool          // it starts no more items (halt); under mu
	halts     chan struct{} // closed by halt, nil for a batch that nobody halts
	completed atomic.Int32
	failed    atomic.Int32
	cancelled atomic.Int32
	// finished is closed once a batch this replica runs with a shared store
	// has finished (nil for any other batch). publishMu orders its writes to
	// the store, and finalStored ends them. storedStatus (under mu) is the
	// status the store last took for it, and written wakes whoever waits for
	// that (settledView).
	finished     chan struct{}
	publishMu    sync.Mutex
	finalStored  bool
	refused      map[int]time.Time // see write; only the goroutine of the owner uses it
	losing       time.Time         // since when each final write finds lost results; likewise
	storedStatus string
	written      sync.Cond
	// unstored (under mu) says that the DiskStore has no room for the batch:
	// this copy of it is the only one.
	unstored bool
	// stored reads the results that Results does not have, for EachResult; nil
	// when no store has the batch.
	stored *resultSteps
	room   Room // counts the results that memory keeps; nil when nothing is counted
}

// Result is the outcome of a single sub-request.
type Result struct {
	Index  int    `json:"index"`
	Status string `json:"status"` // success, error, cancelled
	// RequestID is the request id the item ran with (MetaRequestID), so its
	// request-log entry can be found from the batch; empty for an item that
	// never ran (cancelled, or refused before the pipeline).
	RequestID string                         `json:"request_id,omitempty"`
	Response  *models.ChatCompletionResponse `json:"response,omitempty"`
	Error     string                         `json:"error,omitempty"`
	Cost      float64                        `json:"cost,omitempty"`
	// CostKnown requires a complete finalized charge, regardless of outcome.
	CostKnown    bool `json:"cost_known"`
	Billable     bool `json:"billable"` // finalized attempt definition, not HTTP status
	InputTokens  int  `json:"input_tokens,omitempty"`
	OutputTokens int  `json:"output_tokens,omitempty"`

	text    json.RawMessage // see keepJSON
	inStore bool            // the shared store has the JSON, and this copy does not
}

// Summary holds aggregated batch metrics.
type Summary struct {
	CostKnown              bool    `json:"cost_known"`
	BillableFailedRequests int     `json:"billable_failed_requests"`
	TotalCost              float64 `json:"total_cost"`
	UnpricedRequests       int     `json:"unpriced_requests"`
	TotalInputTokens       int     `json:"total_input_tokens"`
	TotalOutputTokens      int     `json:"total_output_tokens"`
	Completed              int     `json:"completed"`
	Failed                 int     `json:"failed"`
	Cancelled              int     `json:"cancelled"`
}

const defaultBatchRetention = 1 * time.Hour

// maxLocalCopyAge is how long a replica holds a finished batch in memory when
// a shared store has it too.
const maxLocalCopyAge = time.Hour

// WithRetention sets how long a finished batch is kept: by default 1 hour.
func WithRetention(d time.Duration) Option {
	return func(p *Processor) {
		if d > 0 {
			p.retention = d
		}
	}
}

// Retention is how long a finished batch is kept.
func (p *Processor) Retention() time.Duration { return p.retention }

// NewProcessor creates a batch processor with the given handler. It removes
// a finished batch after its retention (WithRetention).
func NewProcessor(handler BatchHandler, opts ...Option) *Processor {
	p := &Processor{
		handler:    handler,
		retention:  defaultBatchRetention,
		stopCh:     make(chan struct{}),
		done:       make(chan struct{}),
		drained:    make(chan struct{}),
		lease:      defaultOwnerLease,
		renewEvery: defaultLeaseRenew,
		clock:      realClock{},
		reads:      readTurns{all: make(chan struct{}, largeReads)},
		refused:    make(statedir.Refused),
	}
	p.ends, p.end = context.WithCancelCause(context.Background())
	for _, opt := range opts {
		opt(p)
	}
	go p.cleanupLoop()
	return p
}

// Stop halts the background cleanup goroutine. It is safe to call more than
// once. With a shared store, a batch this replica still runs starts no more
// items: those that have not started are cancelled, those that run may end, and
// then the batch has failed (OwnerLost), unless every item had started.
func (p *Processor) Stop() {
	p.stopOnce.Do(func() {
		p.admissionMu.Lock()
		close(p.stopCh)
		p.admissionMu.Unlock()
		go func() {
			p.work.Wait()
			close(p.drained)
		}()
	})
}

// longestCut is the time that StopWithin leaves at most for the results of what it cuts.
// A batch waits for them for half of it, and at least for shortestCut.
const (
	longestCut  = 3 * time.Second
	shortestCut = 100 * time.Millisecond
)

// StopWithin is Stop for a gateway that ends with ctx: the items that still run
// shortly before are cut, so that their results are stored.
func (p *Processor) StopWithin(ctx context.Context) {
	p.Stop()
	if ends, ok := ctx.Deadline(); ok {
		all := time.Until(ends)
		left := min(all/10, longestCut)
		time.AfterFunc(all-left, func() {
			p.left.CompareAndSwap(0, int64(left))
			p.end(models.ErrBatchCut)
		})
	}
}

// Done is closed once the background cleanup goroutine has returned.
func (p *Processor) Done() <-chan struct{} {
	return p.done
}

func (p *Processor) cleanupLoop() {
	defer close(p.done)
	ticker := time.NewTicker(5 * time.Minute)
	defer ticker.Stop()
	for {
		select {
		case <-ticker.C:
			p.evictExpiredLocal(time.Now())
		case <-p.stopCh:
			return
		}
	}
}

const maxLocalExpiredKeys = 100000

func (p *Processor) expiredKeyTTL() time.Duration {
	if p.maxAge > 0 {
		return p.maxAge
	}
	if p.retention > 24*time.Hour {
		return p.retention
	}
	return 24 * time.Hour
}

func (p *Processor) evictExpiredLocal(now time.Time) {
	keep := p.retention
	if p.shared != nil {
		keep = min(keep, maxLocalCopyAge)
	}
	p.batches.Range(func(_, val any) bool {
		b := val.(*Batch)
		if ct := b.GetCompletedAt(); ct != nil && now.Sub(*ct) > keep {
			p.expire(b, now)
		}
		return true
	})
	if p.disk != nil {
		for id, keyed := range p.disk.Expired(now) {
			unlock := p.lockKeyed(id)
			if keyed {
				p.expiredKeys.Store(id, now)
			}
			p.disk.Remove(id)
			unlock()
		}
		p.disk.Sweep(now)
	}

	ttl := p.expiredKeyTTL()
	kept := 0
	p.expiredKeys.Range(func(key, val any) bool {
		ts, ok := val.(time.Time)
		if !ok || now.Sub(ts) > ttl || kept >= maxLocalExpiredKeys {
			p.expiredKeys.Delete(key)
			return true
		}
		kept++
		return true
	})
}

// expire removes b, which has ended, from memory. Its idempotency key stays used.
func (p *Processor) expire(b *Batch, now time.Time) {
	defer p.lockKeyed(b.ID)()
	if stored := p.onDisk(b); !stored && b.requestHash != "" {
		p.expiredKeys.Store(b.ID, now)
	}
	p.forget(b)
}

// forget takes b out of memory, and what its results count for out of its room.
func (p *Processor) forget(b *Batch) {
	p.batches.CompareAndDelete(b.ID, b)
	if b.room != nil {
		b.room.Forget()
	}
}

// resultMemory is what each result of a batch takes on top of its JSON, for which memory
// needs a tenth more than its length.
const resultMemory = 512

// roomForResults is the room of caller's batch, nil when Redis keeps the results.
func (p *Processor) roomForResults(caller Caller) Room {
	if p.shared != nil && p.disk == nil {
		return nil
	}
	return caller.room
}

func (b *Batch) keep(bytes int) {
	if b.room != nil {
		b.room.Keep(int64(bytes))
	}
}

// errResultsFull is the result of an item that was not sent: see Room.Start.
var errResultsFull = errors.New("The gateway has no memory left for more results of this batch. Send the remaining requests as smaller batches.")

// WasRead says that the client that submitted b has got all of its results, or, when all
// is false, asks for them. On a gateway that has them in memory alone, b can go some time
// after that, before its retention ends.
func (p *Processor) WasRead(b *Batch, all bool) {
	if b.room != nil && p.shared == nil {
		b.room.WasRead(all, func() { p.expire(b, time.Now()) })
	}
}

// Submit creates and starts processing a batch. Returns immediately.
func (p *Processor) Submit(requests []*models.ChatCompletionRequest, maxConc int) *Batch {
	return p.SubmitWithTraceID(requests, maxConc, "")
}

// SubmitWithTraceID is Submit for a batch request whose trace id is traceID:
// each item's handler gets it on its context (models.WithTraceID), so every
// item's run carries the trace id of the request that submitted it.
func (p *Processor) SubmitWithTraceID(requests []*models.ChatCompletionRequest, maxConc int, traceID string) *Batch {
	return p.SubmitAs(requests, maxConc, traceID, Caller{})
}

// SubmitAs is SubmitWithTraceID for a batch that runs as caller (CallerFor):
// the batch records the caller's org and key id, and each item's handler gets
// the caller on its context, which RunAsChatRequest sends as the item's
// credential and client address. It is nil when SubmitFor would refuse the
// batch.
func (p *Processor) SubmitAs(requests []*models.ChatCompletionRequest, maxConc int, traceID string, caller Caller) *Batch {
	b, _ := p.SubmitFor(requests, maxConc, traceID, caller)
	return b
}

// SubmitFor is SubmitAs that reports a batch it refused. With a shared
// store, the batch's record and this replica's lease on it are written
// before any item runs; when they cannot be, nothing runs and the error is
// ErrStateUnavailable. Without one it never fails. A processor with only a
// replicated store (NewSharedProcessor without WithSharedStore) submits it as
// SubmitWithKeyAs does, with no idempotency key.
func (p *Processor) SubmitFor(requests []*models.ChatCompletionRequest, maxConc int, traceID string, caller Caller) (_ *Batch, err error) {
	if p.KeepsUnkeyedInReplicatedStore() {
		return p.SubmitWithKeyAs(context.Background(), caller, "", traceID, requests, maxConc)
	}
	defer func() {
		if err != nil {
			caller.giveRoomBack()
		}
	}()
	maxConc = AtOnce(maxConc, len(requests))

	ctx, cut := context.WithCancelCause(context.Background())
	cancel := func() { cut(nil) }
	if traceID != "" {
		ctx = models.WithTraceID(ctx, traceID)
	}
	ctx = withCaller(ctx, caller)

	b := &Batch{
		ID:        generateBatchID(),
		Status:    "processing",
		OrgID:     caller.OrgID,
		KeyID:     caller.KeyID,
		Total:     len(requests),
		Results:   make([]*Result, len(requests)),
		MaxConc:   maxConc,
		CreatedAt: time.Now(),
		cancel:    cancel,
		cut:       cut,
		keyPrint:  caller.keyPrint,
		room:      p.roomForResults(caller),
	}

	// Pre-initialize results.
	for i := range b.Results {
		b.Results[i] = &Result{Index: i, Status: "pending"}
	}

	leased := p.clock.Now()
	if err := p.admit(b); err != nil {
		cancel()
		return nil, err
	}

	if p.disk == nil { // admitToDisk has done it
		p.batches.Store(b.ID, b)
		if p.refuses(b.OrgID) {
			p.forget(b)
			cancel()
			if b.finished != nil {
				p.work.Done()
			}
			return nil, errOrgRemoved
		}
	}
	p.launch(ctx, b, requests, leased)
	return b, nil
}

// AtOnce is how many of its items a batch with this max_concurrency runs at once.
func AtOnce(maxConc, items int) int {
	if maxConc <= 0 {
		maxConc = 10
	}
	return min(maxConc, items)
}

// admit writes b to the shared store, if there is one, before any of its items
// runs.
func (p *Processor) admit(b *Batch) error {
	switch {
	case p.shared == nil:
		return nil
	case p.disk != nil:
		return p.admitToDisk(b)
	case !p.beginWork(): // until its end is stored (launch)
		return errStopping
	}
	if err := p.createShared(b); err != nil {
		p.work.Done()
		return err
	}
	b.finished, b.halts = make(chan struct{}), make(chan struct{})
	return nil
}

// launch runs b, which admit has accepted.
func (p *Processor) launch(ctx context.Context, b *Batch, requests []*models.ChatCompletionRequest, leased time.Time) {
	b.keep(b.Total * resultMemory)
	go p.processBatch(ctx, b, requests)
	if b.finished == nil {
		return
	}
	go func() {
		defer p.work.Done()
		p.ownBatch(b, leased)
	}()
}

// Get returns a batch this replica runs, by ID.
func (p *Processor) Get(batchID string) (*Batch, bool) {
	raw, ok := p.batches.Load(batchID)
	if !ok {
		return nil, false
	}
	return raw.(*Batch), true
}

// GetForOrg is Get for a caller acting for orgID: a batch of another org
// (or, for an orgID of "", any batch with an org) is not found. With a
// shared store it also finds another replica's batch (GetFor); state it
// cannot read is not found here.
func (p *Processor) GetForOrg(batchID, orgID string) (*Batch, bool) {
	b, err := p.GetFor(batchID, orgID)
	return b, err == nil
}

// CancelForOrg is Cancel for a caller acting for orgID: a batch of another
// org is not found and keeps running. With a shared store it also cancels
// another replica's batch (CancelFor).
func (p *Processor) CancelForOrg(batchID, orgID string) (*Batch, bool) {
	b, err := p.CancelFor(batchID, orgID)
	return b, err == nil
}

// Cancel cancels a batch this replica runs and returns its current state.
func (p *Processor) Cancel(batchID string) (*Batch, bool) {
	return p.cancelWithReason(batchID, "")
}

func (p *Processor) cancelWithReason(batchID, code string) (*Batch, bool) {
	b, ok := p.Get(batchID)
	if !ok {
		return nil, false
	}
	p.stop(b, "cancelled", code)
	return b, true
}

// stop ends b's run as status (cancelled, or failed for an owner that lost
// its lease) with code, unless the run has already ended, and wakes its
// workers.
func (p *Processor) stop(b *Batch, status, code string) {
	// Publish the terminal decision before waking workers: processBatch may
	// finish immediately on cancellation and must not win with "completed".
	b.mu.Lock()
	changed := b.Status == "processing"
	if changed {
		b.Status = status
		b.ErrorCode = code
		b.cancelTheRest()
	}
	// Publish the reason before waking queued items; repeated cancels must
	// not erase it. No grant or person claims are included in this code.
	b.mu.Unlock()
	// Signal outside the lock so workers can finish and record their results.
	if status == "failed" {
		b.cutOff()
	}
	b.cancel()
	if changed {
		p.publishProgress(b, nil)
	}
}

// cutOff ends the calls that still run because this gateway stops or has lost b.
func (b *Batch) cutOff() {
	if b.cut != nil {
		b.cut(models.ErrBatchCut)
	}
}

// halt lets b start no more items: the gateway stops. Those that run go on, and the
// others are cancelled.
func (b *Batch) halt() {
	b.mu.Lock()
	defer b.mu.Unlock()
	if !b.halted && b.Status == "processing" {
		b.halted = true
		b.cancelTheRest()
		close(b.halts)
	}
}

// begins reports whether item idx may be sent now. Once b has ended or halts, the item is
// cancelled instead, in the step that decides it: no last write finds it undecided.
func (b *Batch) begins(ctx context.Context, idx int) bool {
	b.mu.Lock()
	defer b.mu.Unlock()
	if ctx.Err() != nil || b.halted || b.Status != "processing" {
		b.cancelItem(idx)
		return false
	}
	if b.running == nil {
		b.running = make([]bool, b.Total)
	}
	b.running[idx] = true
	return true
}

// waits says that item idx was not sent and waits to be sent again.
func (b *Batch) waits(idx int) {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.running[idx] = false
}

// takes makes result that of its item, unless b has ended without it (interrupt).
func (b *Batch) takes(result *Result) bool {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.Results[result.Index].Status != "pending" {
		return false
	}
	b.Results[result.Index] = result
	if result.Status == "error" {
		b.failed.Add(1)
	} else {
		b.completed.Add(1)
	}
	return true
}

// interrupt ends b and its items that were cut and have not come back: b is stored now,
// and kept for retention.
func (b *Batch) interrupt(retention time.Duration) {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.endsAt(time.Now(), retention)
	for i, r := range b.Results {
		if r.Status == "pending" {
			b.Results[i] = &Result{Index: i, Status: "error", Error: interruptedMessage}
			b.failed.Add(1)
		}
	}
}

// cancelTheRest cancels the items that do not run. b.mu is held.
func (b *Batch) cancelTheRest() {
	for i := range b.Results {
		b.cancelItem(i)
	}
}

// cancelItem cancels item idx, unless it runs or has a result. b.mu is held.
func (b *Batch) cancelItem(idx int) {
	if b.Results[idx].Status == "pending" && (b.running == nil || !b.running[idx]) {
		b.Results[idx] = &Result{Index: idx, Status: "cancelled", CostKnown: true}
		b.cancelled.Add(1)
	}
}

func (p *Processor) processBatch(ctx context.Context, b *Batch, requests []*models.ChatCompletionRequest) {
	if caller, ok := callerFrom(ctx); ok {
		defer caller.giveRoomBack()
	}
	free := newPlaces(b.MaxConc, p.creditWait)
	free.room, free.gate, free.tenant = b.room, p.items, cmp.Or(b.OrgID, b.KeyID)
	items := make([]int, len(requests))
	for i := range items {
		items[i] = i
	}

	if b.halts != nil { // the items that run may end, and this processor cuts them
		ctx = models.WithServerStop(ctx, p.ends)
	}
	requests = slices.Clone(requests)
	free.runAll(ctx, b.halts, items, func(idx int) {
		r := requests[idx]
		requests[idx] = nil // its text goes when the item ends, not with the batch

		row := &itemLog{}
		defer row.end()
		itemCtx := models.WithLogRowTaker(models.WithLogSecretBag(withItem(ctx, b.ID, idx)), row.take)
		var resp *models.ChatCompletionResponse
		var metadata map[string]string
		var err error
		stop := (<-chan struct{})(b.halts)
		var placed bool
		take := free.first
		for {
			placed = take(ctx, stop)
			// Check after acquiring capacity, not when the item was enqueued.
			// A dropped cancel RPC cannot let revoked or expired people keep
			// starting items. A stale/missing sync is also fail-closed.
			if placed {
				if reason := p.callerRejection(ctx); reason != "" {
					p.cancelWithReason(b.ID, string(reason))
				}
			}
			if !placed && ctx.Err() == nil && free.full.Load() {
				resp, metadata, err = nil, map[string]string{"cost": "0", "cost_known": "true"}, errResultsFull
				break
			}
			if !placed && err != nil && b.halts == nil && ctx.Err() == nil {
				break // the gateway stops, and nobody keeps b: the refusal is the result
			}
			if !b.begins(ctx, idx) {
				if placed {
					free.noResult()
					free.release(false)
				}
				return
			}
			row.drop()
			resp, metadata, err = p.handler(itemCtx, r)
			if metadata[metaCreditHeld] == "" || !free.refused() {
				// Held until the write of the result ends, so the places also limit the
				// answers that wait for it.
				defer free.release(metadata[metaCreditPaid] != "")
				break
			}
			row.wait()
			b.waits(idx)
			if take = free.take; b.halts == nil {
				stop = p.stopCh
			}
		}

		result := &Result{Index: idx, RequestID: metadata[MetaRequestID], Billable: metadata["billable"] == "true"}
		if costStr, ok := metadata["cost"]; ok {
			if cost, err := strconv.ParseFloat(costStr, 64); err == nil && !math.IsNaN(cost) && !math.IsInf(cost, 0) && cost >= 0 {
				result.Cost = cost
				result.CostKnown = metadata["cost_known"] == "true"
			}
		}
		if err != nil {
			result.Status = "error"
			// Kept with the batch and served until it expires: no
			// credential the upstream quoted back.
			result.Error = models.RedactForContext(itemCtx, itemErrorMessage(ctx, err, result.CostKnown))
		} else {
			result.Status = "success"
			result.Response = resp
			if resp != nil && resp.Usage != nil {
				result.InputTokens = resp.Usage.PromptTokens
				result.OutputTokens = resp.Usage.CompletionTokens
			}
		}
		result.keepJSON()
		if size := len(result.text) + len(result.text)/10; placed && b.room != nil {
			b.room.Ended(int64(size))
		} else {
			b.keep(size)
		}
		if b.takes(result) {
			p.publishProgress(b, result)
		}
	})
	free.logTries(b.ID)

	b.mu.Lock()
	switch {
	case b.Status != "processing":
	case b.halted && b.cancelled.Load() > 0:
		b.Status, b.ErrorCode = "failed", OwnerLost
	default:
		b.Status = endStatus("completed", int(b.failed.Load()), b.Total)
	}
	now := time.Now()
	b.endsAt(now, p.retention)
	b.mu.Unlock()
	if b.finished != nil {
		close(b.finished)
	}
}

// endsAt records when b finished and until when it is kept. b.mu is held.
func (b *Batch) endsAt(now time.Time, retention time.Duration) {
	if b.unstored {
		retention = min(retention, maxLocalCopyAge)
	}
	expires := now.Add(retention).UTC()
	b.CompletedAt, b.ExpiresAt = &now, &expires
}

// CompletedCount returns the number of completed sub-requests.
func (b *Batch) CompletedCount() int {
	return int(b.completed.Load())
}

// FailedCount returns the number of failed sub-requests.
func (b *Batch) FailedCount() int {
	return int(b.failed.Load())
}

// GetStatus returns the batch status under the lock.
func (b *Batch) GetStatus() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.Status
}

// GetCompletedAt returns the completion time under the lock.
func (b *Batch) GetCompletedAt() *time.Time {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.CompletedAt
}

// count sets how many items of b ended, and how.
func (b *Batch) count(c Counts) {
	b.completed.Store(int32(c.Completed))
	b.failed.Store(int32(c.Failed))
	b.cancelled.Store(int32(c.Cancelled))
}

func generateBatchID() string {
	b := make([]byte, 16)
	if _, err := rand.Read(b); err != nil {
		panic("crypto/rand.Read failed: %v" + err.Error())
	}
	return "batch-" + hex.EncodeToString(b)
}
