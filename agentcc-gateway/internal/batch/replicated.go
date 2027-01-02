package batch

import (
	"cmp"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"math"
	"net/http"
	"slices"
	"strconv"
	"strings"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

var (
	ErrIdempotencyKeyReused  = errors.New("idempotency key already used with different request")
	ErrIdempotencyKeyExpired = errors.New("idempotency key expired")
	ErrCallerRefused         = errors.New("batch submitter is not eligible to resume this batch")
)

const (
	IdempotencyKeyMaxLen = 255
	defaultLeaseTTL      = 30 * time.Second
	defaultHeartbeat     = 2 * time.Second
	defaultReapEvery     = 10 * time.Second
	defaultBatchMaxAge   = 24 * time.Hour

	// interruptedMessage is the result of an item that was sent upstream by a
	// replica that then stopped. The item is never sent again: a second call
	// would be a second paid request.
	interruptedMessage = "interrupted: the replica running this item stopped; it was not retried"

	// lostRequestsMessage is the result of an item of a batch whose request
	// bodies are gone from the store (for example evicted) before it finished.
	lostRequestsMessage = "the batch's request bodies are no longer stored; this item was not run"

	// expiredMessage is the result of an item not started before the batch's
	// maximum age. The batch's keys expire at that age, so the batch is ended
	// with a readable result instead of vanishing.
	expiredMessage = "expired: the batch reached its maximum age before this item was started; it was not run"

	// timeoutMessage is the result of an item that was running when the batch
	// reached its maximum age. The item had been sent, so its outcome is unknown;
	// it is never sent again.
	timeoutMessage = "timeout: the batch reached its maximum age while this item was running; its outcome is unknown and it was not retried"

	// cancelledRunningMessage is the result of an item that was running when the
	// batch was cancelled. The item had been sent, so the provider may have
	// answered and charged for it.
	cancelledRunningMessage = "cancelled: the batch was cancelled while this item was running; its outcome and charge are unknown"

	// cancelledChargedMessage is cancelledRunningMessage for an item whose charge
	// is known: a call on credits is charged when it ends without an answer, and
	// costs nothing when it ended before its provider call.
	cancelledChargedMessage = "cancelled: the batch was cancelled while this item was running; it has no answer, and its cost is what it was charged"

	// callerUnavailableMessage is the result of an item of a batch whose
	// submitter the replica running it does not hold: a batch taken over from
	// the replica that accepted it (only that replica holds the caller), or one
	// whose record names no caller kind. The item is never run without its
	// submitter's identity. A resubmit under the same idempotency key answers
	// this batch again, so the requests go again under a new key.
	callerUnavailableMessage = "not run: this batch's submitter is not available on the replica that ran it; submit the requests again with a new Idempotency-Key"

	// callerRefusedMessage prefixes the result of the item that found the
	// batch's submitter can no longer run it (its key revoked or expired, or its
	// delegation withdrawn). The batch is cancelled then, so no later item runs.
	callerRefusedMessage = "cancelled: the key that submitted this batch can no longer run it: "

	// defaultItemCeiling is the longest one item is expected to run: provider
	// timeouts of up to five minutes, plus a retry or a failover attempt. No new
	// item is started within this long (plus the reserve) of the maximum age.
	defaultItemCeiling = 10 * time.Minute
	// defaultFinishReserve is kept free before the maximum age for an item's
	// result and the batch's finish to be written while its keys still exist.
	defaultFinishReserve = time.Minute
	// defaultDeadlineGrace is how long an item that ignores its context gets,
	// after the deadline, to return before a timeout result is written for it.
	defaultDeadlineGrace = 2 * time.Second

	// acceptWindow is how long after creation an unaccepted batch is left to its
	// submit, whose retried store steps end well within it. After it a read ends
	// the batch as not accepted. Safety does not rest on it: the confirm and the
	// discard are each one atomic step, and whichever is applied first wins.
	acceptWindow = time.Minute
)

// itemLimits are the two times that keep a batch from being deleted unfinished.
// No new item starts after cutoff; every item is answered by deadline, with its
// result or a timeout result, so Finish runs before the keys expire.
type itemLimits struct {
	cutoff, deadline time.Time
	unlimited        bool
}

func (p *Processor) limitsFor(createdAt time.Time) itemLimits {
	if createdAt.IsZero() {
		return itemLimits{unlimited: true} // creation time unknown: no limits
	}
	ceiling, reserve := p.itemCeiling, p.finishReserve
	if ceiling <= 0 {
		ceiling = defaultItemCeiling
	}
	if reserve <= 0 {
		reserve = defaultFinishReserve
	}
	// A very short maximum age (tests) keeps proportionate margins.
	if limit := p.maxAge / 10; ceiling > limit {
		ceiling = limit
	}
	if limit := p.maxAge / 20; reserve > limit {
		reserve = limit
	}
	end := createdAt.Add(p.maxAge)
	return itemLimits{cutoff: end.Add(-(ceiling + reserve)), deadline: end.Add(-reserve)}
}

// ErrOwnerRequired is returned when a new submission has no resolved owner.
// The gateway must supply either the explicit owner or the credential identity.
var ErrOwnerRequired = errors.New("batch owner is required")

// NewSharedProcessor creates a processor whose batches live in store, so every
// replica sees them. Exactly one replica executes a batch (the lease holder); if
// it stops, another replica resumes the batch without re-sending any item that
// was already sent. With WithSharedStore as well, SubmitFor's batches (the
// unkeyed ones) live in that shared store instead, as NewProcessor's do, and
// only SubmitWithKey and SubmitWithKeyAs batches live in store.
func NewSharedProcessor(handler BatchHandler, store ReplicatedStore, opts ...Option) *Processor {
	p := newSharedProcessor(handler, store, defaultLeaseTTL, defaultHeartbeat, defaultReapEvery)
	for _, opt := range opts {
		if opt != nil {
			opt(p)
		}
	}
	return p
}

// newSharedProcessor lets tests shorten the lease, heartbeat and reaper timings.
func newSharedProcessor(handler BatchHandler, store ReplicatedStore, leaseTTL, heartbeat, reapEvery time.Duration) *Processor {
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
		replicated: store,
		replicaID:  "replica-" + strings.TrimPrefix(generateBatchID(), "batch-"),
		leaseTTL:   leaseTTL,
		heartbeat:  heartbeat,
		reapEvery:  reapEvery,
		maxAge:     defaultBatchMaxAge,
	}
	p.ends, p.end = context.WithCancelCause(context.Background())
	p.unheldGrace = 3 * leaseTTL
	go p.cleanupLoop()
	go p.reapLoop()
	return p
}

// Drain stops p (StopWithin) and waits, up to the context deadline, until the
// batches that a store keeps have stored their end, or have given back the lease
// under which another replica goes on with them. Batches in memory only end with
// the gateway: it does not wait for them.
func (p *Processor) Drain(ctx context.Context) error {
	p.StopWithin(ctx)
	select {
	case <-p.drained:
		return nil
	case <-ctx.Done():
		select {
		case <-p.drained:
			return nil
		default:
			return ctx.Err()
		}
	}
}

// beginWork admits a submit or reap pass. It remains counted until any
// executor it launches has itself been added to work.
func (p *Processor) beginWork() bool {
	p.admissionMu.Lock()
	defer p.admissionMu.Unlock()
	select {
	case <-p.stopCh:
		return false
	default:
		p.work.Add(1)
		return true
	}
}

// SubmitCtx creates a batch for owner and starts it. In memory mode it is Submit.
//
// In shared mode the batch is written to the store in one atomic step, as
// unaccepted: no replica can claim it and the reaper skips it. Only after it is
// registered for the reaper and then confirmed is it claimable and run. When
// the write or the registration fails the batch may still have been written
// (the reply can be lost after Redis applied it): it is discarded, best effort,
// and because it was never confirmed it is never run even when that cleanup
// cannot reach the store; it expires with its keys. The caller then gets the
// store error and no batch id, and may resubmit. A submit with an idempotency
// key gets that plain error only when the discard was applied; otherwise the id
// may name an earlier submit's accepted batch, and it is answered from that
// batch or as an *UnknownOutcomeError (see unconfirmedSubmitFailed).
//
// A failed confirmation is different: its outcome is unknown. The confirm may
// have been applied with its reply lost, and the accepted batch may then already
// be claimed and running (or finished) on any replica. The discard decides, in
// one step with the check: it ends the batch only if it was never accepted (and
// has no lease, no started item and has not ended), and a later confirm then
// refuses it. Only that outcome lets the caller resubmit. Any other outcome
// (refused, not found, or the discard itself failed) is an *UnknownOutcomeError
// carrying the batch id: the caller must read the batch before ever submitting
// again.
// HasReplicatedStore reports whether the processor uses a ReplicatedStore.
func (p *Processor) HasReplicatedStore() bool {
	return p.replicated != nil
}

// KeepsUnkeyedInReplicatedStore reports whether an unkeyed batch lives in the
// replicated store too: a processor with a replicated store and no shared one
// (WithSharedStore).
func (p *Processor) KeepsUnkeyedInReplicatedStore() bool {
	return p.replicated != nil && p.shared == nil
}

func (p *Processor) SubmitCtx(ctx context.Context, owner string, requests []*models.ChatCompletionRequest, maxConc int) (*Batch, error) {
	return p.SubmitWithKey(ctx, owner, "", requests, maxConc)
}

// SubmitWithKey is SubmitCtx with an optional idempotency key. With a key the
// batch id is derived from owner and key, and the store creates that id at most
// once, in one step with the check (see ReplicatedStore.Create): a resubmit with the
// same key, on any replica, returns the batch already submitted (or its
// *UnknownOutcomeError) and runs nothing new. The one exception is a batch that
// ended without ever being accepted (a 503 or a "not_accepted" read): it never
// ran, so the resubmit replaces and runs it. The same key with other requests
// is ErrIdempotencyKeyReused; a key whose batch is no longer stored, within the
// batch's maximum age, is ErrIdempotencyKeyExpired. In memory mode the key holds
// while this replica keeps the batch.
func (p *Processor) SubmitWithKey(ctx context.Context, owner, key string, requests []*models.ChatCompletionRequest, maxConc int) (*Batch, error) {
	return p.submitWithKey(ctx, owner, key, runAs{}, requests, maxConc)
}

// runAs is who a batch's items run as: its submitter (CallerFor,
// CallerForAPIKey) and the trace id of the submit, both on each item's context.
// The zero value is an internal batch, which runs with no principal.
type runAs struct {
	caller   Caller
	traceID  string
	accepted time.Time
	// createdNs is the CreatedAt of the batch record it was stored for, so a
	// later batch under the same id never runs as this caller.
	createdNs int64
}

// itemContext puts the submitter and trace id on ctx, as SubmitFor does. An
// internal batch's items get no caller, as before.
func (a runAs) itemContext(ctx context.Context) context.Context {
	if a.traceID != "" {
		ctx = models.WithTraceID(ctx, a.traceID)
	}
	if a.caller.principal == nil && a.caller.KeyID == "" && a.caller.OrgID == "" {
		return ctx
	}
	return withCaller(ctx, a.caller)
}

// SubmitWithKeyAs is SubmitWithKey for a batch that runs as caller, with
// traceID on each item's context. Its owner is the caller's org, or its key id
// when it has none. Each item runs with the caller on its context and passes
// callerRejection before it starts, so the items of a key revoked (or a
// delegation withdrawn) after the submit do not run. The batch records the
// caller's key id and kind only. The replica that accepted it holds the caller
// and runs it. A matching delegated retry can attach that caller to a
// replica that claims the batch. A takeover without a caller answers its
// unstarted items with callerUnavailableMessage.
func (p *Processor) SubmitWithKeyAs(ctx context.Context, caller Caller, key, traceID string, requests []*models.ChatCompletionRequest, maxConc int) (*Batch, error) {
	return p.submitWithKey(ctx, p.ownerOf(caller), key, runAs{caller: caller, traceID: traceID}, requests, maxConc)
}

func (p *Processor) ownerOf(caller Caller) string {
	return cmp.Or(caller.OrgID, p.KeyName(auth.Identity{KeyID: caller.KeyID, KeyPrint: caller.keyPrint}))
}

// Repeats reports whether this gateway has, or had, the batch that caller submitted under
// key. A submit under it then starts none. It does not ask Redis.
func (p *Processor) Repeats(caller Caller, key string) bool {
	if key == "" {
		return false
	}
	id := keyedBatchID(p.ownerOf(caller), key)
	_, has := p.batches.Load(id)
	_, had := p.expiredKeys.Load(id)
	if !has && !had && p.disk != nil {
		_, has, _ = p.disk.Record(id)
	}
	return has || had
}

// ResumeAs attaches the verified submitter's caller to an unfinished replicated
// batch on this replica (for example after the replica that originally accepted
// it stopped) and attempts to claim and run its remaining unstarted items.
//
// Only the original submitter (matching owner, key id, and caller kind) whose
// credentials are currently active may resume the batch. A different submitter,
// mismatched caller kind, unaccepted record, or unknown batch returns
// ErrNotFound. A batch is never run without its submitter's identity. It holds the
// room that it has here since its submit, and else none.
func (p *Processor) ResumeAs(ctx context.Context, caller Caller, batchID, traceID string) (*Batch, error) {
	if p.replicated == nil || caller.storedKind() == callerKindInternal || caller.KeyID == "" {
		return nil, ErrNotFound
	}
	if !p.beginWork() {
		return nil, errors.New("batch processor is stopping")
	}
	defer p.work.Done()

	m, err := p.replicated.Meta(ctx, batchID)
	if err != nil {
		return nil, err
	}
	return p.resumeAs(ctx, m, runAs{caller: caller, traceID: traceID}, nil)
}

// resumeAs is shared by ResumeAs and matching keyed submissions. A keyed
// retry can transfer its room only after acquiring the lease.
func (p *Processor) resumeAs(ctx context.Context, m *Meta, as runAs, kept *bool) (*Batch, error) {
	caller := as.caller
	if !m.Accepted || m.Owner != p.ownerOf(caller) || m.KeyID != caller.KeyID || (m.KeyPrint != "" && m.KeyPrint != caller.keyPrint) || m.CallerKind != caller.storedKind() {
		return nil, ErrNotFound
	}
	if reason := p.callerRejection(withCaller(ctx, caller)); reason != "" {
		return nil, fmt.Errorf("%w: %s", ErrCallerRefused, reason)
	}
	if m.CompletedAt != nil || m.CancelRequested {
		return p.view(ctx, m, true)
	}

	var lease Lease
	var err error
	if kept != nil {
		if _, running := p.local.Load(m.ID); running {
			return p.snapshot(m), nil
		}
		lease, err = p.replicated.Claim(ctx, m.ID, p.replicaID, p.leaseTTL)
		if errors.Is(err, ErrLeaseHeld) {
			return p.snapshot(m), nil
		}
		if err != nil && !errors.Is(err, ErrNotFound) {
			return nil, &UnknownOutcomeError{ID: m.ID}
		}
		// Recheck the record the lease names. The batch could have finished
		// or its id could have been reused while the retry was in flight.
		latest, readErr := p.replicated.Meta(ctx, m.ID)
		if readErr != nil || !latest.CreatedAt.Equal(m.CreatedAt) {
			if err == nil {
				p.releaseResumeLease(lease)
			}
			return nil, &UnknownOutcomeError{ID: m.ID}
		}
		if latest.CompletedAt != nil || latest.CancelRequested {
			if err == nil {
				p.releaseResumeLease(lease)
			}
			return p.view(ctx, latest, false)
		}
		if err != nil {
			return nil, &UnknownOutcomeError{ID: m.ID}
		}
	}

	as.accepted, as.createdNs = time.Now(), m.CreatedAt.UnixNano()
	if prev, _ := p.runAsFor(m); kept == nil || prev.caller.room != nil {
		as.caller.room = prev.caller.room
	} else {
		*kept = true
	}
	if old, replaced := p.callers.Swap(m.ID, as); replaced && old.(runAs).createdNs != as.createdNs {
		old.(runAs).caller.giveRoomBack()
	}
	p.unheldSince.Delete(m.ID)
	if kept == nil {
		lease, err = p.replicated.Claim(ctx, m.ID, p.replicaID, p.leaseTTL)
	}
	if err == nil {
		p.work.Go(func() { p.runShared(lease) })
	}
	return p.view(ctx, m, true)
}

// releaseResumeLease hands back a lease acquired by a retry that has no work
// to start. It can release the lease even when the request has ended.
func (p *Processor) releaseResumeLease(lease Lease) {
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	_ = p.replicated.Release(ctx, lease)
}

func (p *Processor) submitWithKey(ctx context.Context, owner, key string, as runAs, requests []*models.ChatCompletionRequest, maxConc int) (*Batch, error) {
	kept := false // the batch has the room, and its end gives it back
	defer func() {
		if !kept {
			as.caller.giveRoomBack()
		}
	}()
	if owner == "" {
		return nil, ErrOwnerRequired
	}
	if p.replicated == nil {
		return p.submit(owner, key, as, requests, maxConc, &kept)
	}
	if !p.beginWork() {
		if key != "" {
			// Nothing was written by this submit, but the key's id may name a
			// batch an earlier submit under the key had accepted, running on
			// another replica: not a "try again", but the id to read.
			return nil, &UnknownOutcomeError{ID: keyedBatchID(owner, key)}
		}
		return nil, errors.New("batch processor is stopping")
	}
	defer p.work.Done()
	id, hash := generateBatchID(), ""
	if key != "" {
		var err error
		if hash, err = requestHash(requests, maxConc); err != nil {
			return nil, err
		}
		id = keyedBatchID(owner, key)
	}
	maxConc = AtOnce(maxConc, len(requests))
	m := Meta{ID: id, Owner: owner, Status: "processing", Total: len(requests), MaxConc: maxConc, CreatedAt: time.Now(), RequestHash: hash,
		KeyID: as.caller.KeyID, CallerKind: as.caller.storedKind(), KeyPrint: as.caller.keyPrint}
	if err := p.replicated.Create(ctx, m, requests, p.maxAge); err != nil {
		if key != "" && (errors.Is(err, ErrBatchExists) || errors.Is(err, ErrBatchIDUsed)) {
			return p.existingKeyedBatch(ctx, owner, as, id, hash, err, &kept)
		}
		return p.unconfirmedSubmitFailed(ctx, owner, as, key, hash, m.ID, err)
	}
	// Only this replica holds the caller, and it holds it before the batch can
	// be claimed (confirm), so its own reaper never finds the batch without it.
	if m.CallerKind != callerKindInternal {
		as.accepted, as.createdNs = time.Now(), m.CreatedAt.UnixNano()
		kept = true
		if old, replaced := p.callers.Swap(m.ID, as); replaced {
			old.(runAs).caller.giveRoomBack() // of a batch under the same key that never ran
		}
	}
	if err := p.register(m.ID); err != nil {
		p.forgetCaller(m.ID)
		return p.unconfirmedSubmitFailed(ctx, owner, as, key, hash, m.ID, err)
	}
	// Until this succeeds no replica can claim the batch, so a failure anywhere
	// above (even one whose write was applied and whose reply was lost, with the
	// cleanup unable to reach the store) leaves a batch that is never run. The
	// confirm is idempotent, so it is retried like the registration.
	if err := p.confirm(m.ID); err != nil {
		if p.discard(m.ID) {
			// Ended while never accepted: it never runs, so a resubmit is safe.
			p.forgetCaller(m.ID)
			return nil, err
		}
		// The confirm may have been applied, and the batch may run or have run.
		// Never tell the caller to resubmit: hand back the id to read first.
		return nil, &UnknownOutcomeError{ID: m.ID}
	}
	// This replica runs the batch it accepted. If it cannot take the lease now,
	// the reaper on some replica will.
	if lease, err := p.replicated.Claim(ctx, m.ID, p.replicaID, p.leaseTTL); err == nil {
		p.work.Go(func() { p.runShared(lease) })
	} else {
		slog.Warn("batch: could not claim a new batch; the reaper will", "batch_id", m.ID, "error", err)
	}
	return p.snapshot(&m), nil
}

// existingKeyedBatch answers a keyed submit whose id the store refused to create:
// the batch submitted before under the key. A matching delegated retry can
// resume an accepted batch with work remaining. An unaccepted batch returns
// an *UnknownOutcomeError with its id.
func (p *Processor) existingKeyedBatch(ctx context.Context, owner string, as runAs, id, hash string, createErr error, kept *bool) (*Batch, error) {
	m, err := p.replicated.Meta(ctx, id)
	switch {
	case errors.Is(err, ErrNotFound):
		if errors.Is(createErr, ErrBatchIDUsed) {
			return nil, ErrIdempotencyKeyExpired
		}
		// Gone between the create and this read: it may have run.
		return nil, &UnknownOutcomeError{ID: id}
	case err != nil:
		return nil, &UnknownOutcomeError{ID: id}
	}
	caller := as.caller
	if m.Owner != owner || m.RequestHash != hash || (m.KeyPrint != "" && m.KeyPrint != caller.keyPrint) {
		return nil, ErrIdempotencyKeyReused
	}
	if !m.Accepted {
		return nil, &UnknownOutcomeError{ID: id}
	}
	if kept != nil && caller.storedKind() == callerKindDelegated &&
		m.CallerKind == callerKindDelegated && m.KeyID == caller.KeyID &&
		m.CompletedAt == nil && !m.CancelRequested {
		return p.resumeAs(ctx, m, as, kept)
	}
	b, err := p.view(ctx, m, false)
	if err != nil {
		return nil, &UnknownOutcomeError{ID: id}
	}
	return b, nil
}

// unconfirmedSubmitFailed answers a submit whose create or registration failed,
// so this submit never confirmed the batch. The batch is discarded, best
// effort. Without a key the id is new to this submit: its batch can never be
// claimed, so the caller gets the plain store error and may resubmit.
//
// With a key the id may already name a batch submitted before under the same
// key (a store error says nothing about whether the id was taken), and that
// batch may be accepted, running or finished on any replica. So
// the plain error, which tells the caller to resubmit, is returned only when
// the discard was applied: the batch under the id then ended without ever being
// accepted and never runs. Otherwise the key's batch is read: the accepted
// batch itself, ErrIdempotencyKeyReused, or an *UnknownOutcomeError with the id
// when it cannot be read or is not accepted.
func (p *Processor) unconfirmedSubmitFailed(ctx context.Context, owner string, as runAs, key, hash, id string, err error) (*Batch, error) {
	if p.discard(id) || key == "" {
		return nil, err
	}
	return p.existingKeyedBatch(ctx, owner, as, id, hash, err, nil)
}

// discard ends an unacknowledged batch that was never accepted, and removes it
// from the reaper's list. Use a fresh context for this best-effort cleanup.
// It reports true only when the store confirmed that it ended a never-accepted
// batch now, so the batch never runs. It reports false when the batch was
// accepted, has a lease or a started item, or has ended (it may have run), when
// it is not found, and when the store could not be reached. The ended batch is
// kept for the retention period, so a caller given its id can read it.
func (p *Processor) discard(id string) bool {
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	if err := p.replicated.Discard(ctx, id, time.Now(), p.retention); err != nil {
		slog.Warn("batch: an unacknowledged batch was not discarded", "batch_id", id, "error", err)
		return false
	}
	return true
}

// UnknownOutcomeError is returned by SubmitCtx when it cannot tell whether the
// batch was accepted: it may run. It carries only the batch id, which the caller
// reads to learn the outcome. The text is fixed.
type UnknownOutcomeError struct{ ID string }

func (e *UnknownOutcomeError) Error() string {
	return "batch submission outcome unknown: read the batch before submitting again"
}

// register adds a created batch to the reaper's list, retrying briefly.
func (p *Processor) register(id string) error {
	return p.retryStore(func(ctx context.Context) error { return p.replicated.Register(ctx, id, p.maxAge) })
}

// confirm accepts the batch so it can be claimed, retrying briefly.
func (p *Processor) confirm(id string) error {
	return p.retryStore(func(ctx context.Context) error { return p.replicated.Confirm(ctx, id) })
}

func (p *Processor) retryStore(op func(ctx context.Context) error) error {
	var err error
	for attempt := 0; attempt < 3; attempt++ {
		if attempt > 0 {
			time.Sleep(time.Duration(attempt) * 50 * time.Millisecond)
		}
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		err = op(ctx)
		cancel()
		if err == nil {
			return nil
		}
	}
	return err
}

// lookupLocal preserves the pre-ownership rule for legacy in-memory batches:
// any administrator admitted by the network rules could access them by ID.
// Shared storage did not exist then, so a missing Redis owner still fails closed.
func (p *Processor) lookupLocal(owner, id string) (*Batch, error) {
	b, ok := p.Get(id)
	if !ok || (b.Owner != "" && b.Owner != owner) {
		return nil, ErrNotFound
	}
	return b, nil
}

// Lookup returns ErrNotFound for an unknown batch or a caller outside its owner
// scope. Other errors mean the store could not be read. A batch that was never
// accepted reads as "not_accepted" (see lookupUnaccepted).
func (p *Processor) Lookup(ctx context.Context, owner, id string) (*Batch, error) {
	return p.lookup(ctx, owner, id, true)
}

// lookup is Lookup. Without results it reads the batch's state alone.
func (p *Processor) lookup(ctx context.Context, owner, id string, withResults bool) (*Batch, error) {
	if owner == "" {
		return nil, ErrNotFound
	}
	if p.replicated == nil {
		return p.lookupLocal(owner, id)
	}
	m, err := p.replicated.Meta(ctx, id)
	if err != nil {
		return nil, err
	}
	if m.Owner == "" || m.Owner != owner {
		return nil, ErrNotFound
	}
	if !m.Accepted {
		return p.lookupUnaccepted(ctx, m)
	}
	return p.view(ctx, m, withResults)
}

// view is m's batch as its callers see it. EachResult reads its results, once
// it has ended. Without withResults they are read only when m does not count
// its items, so that nothing else tells whether all of them failed.
func (p *Processor) view(ctx context.Context, m *Meta, withResults bool) (*Batch, error) {
	b := p.snapshot(m)
	if m.Status == "processing" {
		return b, nil
	}
	b.stored = p.keyedResults(m.ID, m.Total)
	b.stored.owner, b.stored.turns = m.Owner, &p.reads
	counted := m.Counts.Completed+m.Counts.Failed+m.Counts.Cancelled == m.Total
	if !withResults && !counted && m.Status == "completed" {
		status, sum, err := b.EachResult(ctx, func([]byte) error { return nil })
		if err != nil {
			return nil, err
		}
		b.Status = status
		b.count(Counts{Completed: sum.Completed, Failed: sum.Failed, Cancelled: sum.Cancelled})
	}
	return b, nil
}

// keyedResults reads the results of a batch in the replicated store, without a
// place among the large reads.
func (p *Processor) keyedResults(id string, total int) *resultSteps {
	return &resultSteps{total: total, read: func(ctx context.Context, from, total int) (map[int][]byte, int, error) {
		return p.replicated.Results(ctx, id, from, total)
	}}
}

// lookupUnaccepted reads a batch that was not accepted: its submit failed, or
// answered outcome_unknown with this id. While its submit may still be
// accepting it, it reads as it is ("processing", no results). After that it is
// ended by the same atomic discard the submit uses, so no late confirm can
// accept it, and it reads as "not_accepted": it never ran and never will, and
// may be submitted again. If the confirm was applied first, the discard is
// refused and the batch reads as usual (it runs once). A store failure is
// returned, so the read answers 503 and not a status.
func (p *Processor) lookupUnaccepted(ctx context.Context, m *Meta) (*Batch, error) {
	if m.CompletedAt == nil {
		if m.CreatedAt.IsZero() || time.Since(m.CreatedAt) < acceptWindow {
			return p.snapshot(m), nil // its submit may still be accepting it
		}
		err := p.replicated.Discard(ctx, m.ID, time.Now(), p.retention)
		if err != nil && !errors.Is(err, ErrNotDiscarded) {
			return nil, err
		}
		if m, err = p.replicated.Meta(ctx, m.ID); err != nil {
			return nil, err
		}
		if m.Accepted || m.CompletedAt == nil {
			return p.view(ctx, m, true)
		}
	}
	// Ended without ever being accepted: discarded, so it never runs.
	m.Status = "not_accepted"
	return p.snapshot(m), nil
}

// CancelByID cancels owner's batch from any replica and returns its state. A
// batch that belongs to another owner is ErrNotFound and is left untouched.
func (p *Processor) CancelByID(ctx context.Context, owner, id string) (*Batch, error) {
	if owner == "" {
		return nil, ErrNotFound
	}
	if p.replicated == nil {
		if _, err := p.lookupLocal(owner, id); err != nil {
			return nil, err
		}
		b, ok := p.Cancel(id)
		if !ok {
			return nil, ErrNotFound
		}
		return b, nil
	}
	current, err := p.replicated.Meta(ctx, id)
	if err != nil {
		return nil, err
	}
	if current.Owner == "" || current.Owner != owner {
		return nil, ErrNotFound
	}
	m, err := p.replicated.Cancel(ctx, id)
	if err != nil {
		return nil, err
	}
	// The executing replica also stops at once instead of at its next heartbeat.
	// (Another replica's executor is stopped by the store: it cannot mark an item
	// as started once the batch is cancelled.)
	if cancel, ok := p.local.Load(id); ok {
		cancel.(context.CancelFunc)()
	}
	return p.view(ctx, m, false)
}

// snapshot builds a read-only Batch from shared state, without results.
func (p *Processor) snapshot(m *Meta) *Batch {
	b := &Batch{
		ID:          m.ID,
		OrgID:       m.Owner,
		KeyID:       m.KeyID,
		Owner:       m.Owner,
		Status:      endStatus(m.Status, m.Counts.Failed, m.Total),
		Total:       m.Total,
		MaxConc:     m.MaxConc,
		CreatedAt:   m.CreatedAt,
		CompletedAt: m.CompletedAt,
		ExpiresAt:   m.ExpiresAt,
		keyPrint:    m.KeyPrint,
	}
	b.count(m.Counts)
	return b
}

func (p *Processor) reapLoop() {
	ticker := time.NewTicker(p.reapEvery)
	defer ticker.Stop()
	for {
		select {
		case <-ticker.C:
			p.reapOnce(context.Background())
		case <-p.stopCh:
			return
		}
	}
}

// reapOnce resumes every unfinished, registered batch that has no live executor.
func (p *Processor) reapOnce(ctx context.Context) {
	if !p.beginWork() {
		return
	}
	defer p.work.Done()
	p.forgetStaleCallers()
	ids, err := p.replicated.Unleased(ctx)
	if err != nil {
		slog.Warn("batch: could not list unclaimed batches", "error", err)
		return
	}
	unleased := make(map[string]bool, len(ids))
	for _, id := range ids {
		select {
		case <-p.stopCh:
			return
		default:
		}
		if _, mine := p.local.Load(id); mine {
			continue
		}
		unleased[id] = true
		if !p.mayClaim(ctx, id) {
			continue
		}
		lease, err := p.replicated.Claim(ctx, id, p.replicaID, p.leaseTTL)
		if err != nil {
			continue // held by another replica, finished, or the store is down
		}
		p.unheldSince.Delete(id)
		p.work.Go(func() { p.runShared(lease) })
	}
	p.giveBackEnded(ctx, unleased)
	// A batch no longer unleased (claimed, finished or gone) starts over.
	p.unheldSince.Range(func(id, _ any) bool {
		if !unleased[id.(string)] {
			p.unheldSince.Delete(id)
		}
		return true
	})
}

// mayClaim reports whether this replica may claim the unleased batch id now.
// A batch submitted by a key, whose caller this replica does not hold, is left
// to the replica that accepted it (its own claim, or its reaper after a
// handback) for unheldGrace from when this replica first found it unleased.
// After that its replica is taken to be gone, and the claim answers its
// unstarted items as not run. A batch whose state cannot be read now is left
// for the next pass.
func (p *Processor) mayClaim(ctx context.Context, id string) bool {
	m, err := p.replicated.Meta(ctx, id)
	if err != nil {
		return false
	}
	if _, runs := p.runAsFor(m); runs {
		return true // an internal batch, or one whose caller this replica holds
	}
	first, _ := p.unheldSince.LoadOrStore(id, time.Now())
	return time.Since(first.(time.Time)) >= p.unheldGrace
}

// runShared executes the batch the lease is for, until it is finished, cancelled,
// halted (shutdown or a store failure) or the lease is lost. Items with a result
// are skipped; items already started without a result get an "interrupted" error
// and are not sent again; the rest run.
//
// Two ways to stop, kept apart. Cancelling (ctx) is for a user cancel and a lost
// lease: it aborts the calls in flight. Halting only stops new items from being
// started: the calls already in flight (already paid for) finish and write their
// results while the lease is still held, and the batch is then handed back.
//
// The batch keeps its room when it is handed back, so that it can always go on here. It
// gives it back when it has ended here or its lease is lost.
func (p *Processor) runShared(l Lease) {
	bg := context.Background()
	runCtx, cut := context.WithCancelCause(models.WithServerStop(bg, p.ends))
	cancel := func() { cut(nil) }
	defer cancel()
	p.local.Store(l.ID, context.CancelFunc(cancel))
	defer p.local.Delete(l.ID)

	requests, err := p.replicated.Requests(bg, l.ID)
	if err != nil {
		if errors.Is(err, ErrNotFound) {
			p.settleWithoutRequests(l)
			return
		}
		slog.Warn("batch: could not read the batch; it will be retried", "batch_id", l.ID, "error", err)
		_ = p.replicated.Release(bg, l)
		return
	}
	results, err := p.keyedResults(l.ID, len(requests)).indexes(bg)
	if err != nil {
		slog.Warn("batch: could not read results; the batch will be retried", "batch_id", l.ID, "error", err)
		_ = p.replicated.Release(bg, l)
		return
	}
	started, err := p.replicated.Started(bg, l.ID)
	if err != nil {
		slog.Warn("batch: could not read started items; the batch will be retried", "batch_id", l.ID, "error", err)
		_ = p.replicated.Release(bg, l)
		return
	}
	m, err := p.replicated.Meta(bg, l.ID)
	if err != nil {
		slog.Warn("batch: could not read the batch state; it will be retried", "batch_id", l.ID, "error", err)
		_ = p.replicated.Release(bg, l)
		return
	}
	if m.CompletedAt != nil {
		p.forgetCaller(l.ID)
		_ = p.replicated.Release(bg, l)
		return
	}
	if m.CancelRequested {
		cancel()
	}
	// Each item runs as the batch's submitter. A batch submitted by a key is
	// run only by a replica holding its caller. A replica without the caller
	// answers its unstarted items without running them.
	as, held := p.runAsFor(m)
	ctx := as.itemContext(runCtx)

	var lost, halted atomic.Bool
	halt := func() { halted.Store(true) }

	// Heartbeat: keep the lease and the batch's keys alive, and stop the calls in
	// flight when the batch is cancelled on another replica.
	stopHB := make(chan struct{})
	hbDone := make(chan struct{})
	go func() {
		defer close(hbDone)
		interval := p.heartbeat
		if interval <= 0 {
			interval = defaultHeartbeat
		}
		ticker := time.NewTicker(interval)
		defer ticker.Stop()
		shutdown, ends := p.stopCh, p.ends.Done()
		for {
			select {
			case <-stopHB:
				return
			case <-shutdown:
				halt()         // shutdown: start nothing new, let what is in flight finish
				shutdown = nil // a closed channel is always ready; act once
			case <-ends: // that has to end too now
				halt()
				cut(models.ErrBatchCut)
				ends = nil
			case <-ticker.C:
				if err := p.replicated.Renew(bg, l, p.leaseTTL, p.maxAge); errors.Is(err, ErrLeaseLost) {
					lost.Store(true)
					cut(models.ErrBatchCut)
					return
				}
				if cur, err := p.replicated.Meta(bg, l.ID); err == nil && cur.CancelRequested {
					cancel()
				}
			}
		}
	}()

	limits := p.limitsFor(m.CreatedAt)
	free := newPlaces(maxInt(1, minInt(len(requests), p.concurrency(l.ID))), p.creditWait)
	free.gate, free.tenant = p.items, cmp.Or(m.Owner, m.KeyID)
	var items []int
	for i := range requests {
		if results[i] {
			continue
		}
		if started[i] {
			p.writeResult(l, i, &Result{Index: i, Status: "error", Error: interruptedMessage}, &lost, halt)
			continue
		}
		if !held {
			p.writeResult(l, i, &Result{Index: i, Status: "error", Error: callerUnavailableMessage}, &lost, halt)
			continue
		}
		items = append(items, i)
	}
	requests = slices.Clone(requests)
	free.runAll(ctx, p.stopCh, items, func(idx int) {
		r := requests[idx]
		requests[idx] = nil // as in processBatch
		p.runItem(ctx, cancel, l, idx, r, free, limits, &lost, &halted, halt)
	})
	free.logTries(l.ID)
	close(stopHB)
	<-hbDone

	if lost.Load() {
		// The replica that took over finishes the batch, without this caller.
		p.forgetCaller(l.ID)
		return
	}
	if halted.Load() {
		_ = p.replicated.Release(bg, l) // let another replica resume it
		return
	}
	if err := p.replicated.Finish(bg, l, time.Now(), p.retention); err != nil && !errors.Is(err, ErrLeaseLost) && !errors.Is(err, ErrNotFound) {
		slog.Warn("batch: could not finish the batch; it will be finished by the next replica that claims it", "batch_id", l.ID, "error", err)
		return
	}
	p.forgetCaller(l.ID)
}

// runAsFor is who the items of the batch m run as on this replica, and whether
// they may run here. An internal batch runs as before, with no caller. A batch
// submitted by a key runs only with the caller this replica stored for that
// record at acceptance or on resume.
func (p *Processor) runAsFor(m *Meta) (runAs, bool) {
	if m.CallerKind == callerKindInternal {
		return runAs{}, true
	}
	if m.CallerKind == "" {
		return runAs{}, false
	}
	if v, ok := p.callers.Load(m.ID); ok && v.(runAs).createdNs == m.CreatedAt.UnixNano() {
		return v.(runAs), true
	}
	return runAs{}, false
}

// forgetStaleCallers drops the callers of batches this replica accepted that
// are past their maximum age: another replica finished them, or they ended.
func (p *Processor) forgetStaleCallers() {
	maxAge := p.maxAge
	if maxAge <= 0 {
		maxAge = defaultBatchMaxAge
	}
	p.callers.Range(func(id, v any) bool {
		if time.Since(v.(runAs).accepted) > maxAge {
			p.forgetCaller(id.(string))
		}
		return true
	})
}

// forgetCaller drops the caller of a batch that this replica runs no more, and gives the
// batch's room back.
func (p *Processor) forgetCaller(id string) {
	if v, ok := p.callers.LoadAndDelete(id); ok {
		v.(runAs).caller.giveRoomBack()
	}
}

// giveBackEnded forgets each batch that holds room here and ended without this replica:
// another one finished it, it was never accepted, or it is no longer stored, also when a
// later batch has its id. One that is only leased keeps its room. The lease can be this
// replica's own from before the store was away, and then the batch goes on here.
func (p *Processor) giveBackEnded(ctx context.Context, unleased map[string]bool) {
	p.callers.Range(func(key, v any) bool {
		id := key.(string)
		if _, mine := p.local.Load(id); mine || unleased[id] || v.(runAs).caller.room == nil {
			return true
		}
		m, err := p.replicated.Meta(ctx, id)
		if err == nil && !m.Accepted {
			_, _ = p.lookupUnaccepted(ctx, m) // ends it when its submit is over; the next pass sees that
		}
		if errors.Is(err, ErrNotFound) || err == nil && (m.CompletedAt != nil || m.CreatedAt.UnixNano() != v.(runAs).createdNs) {
			// A new submit under the same key can have replaced it since.
			if now, ok := p.callers.Load(id); ok && now.(runAs).createdNs == v.(runAs).createdNs {
				p.forgetCaller(id)
			}
		}
		return true
	})
}

// settleWithoutRequests finishes a batch whose request bodies are gone while it
// was unfinished: the items without a result get an error result, and the batch
// ends. Without this it would be claimed again on every reap, forever.
func (p *Processor) settleWithoutRequests(l Lease) {
	bg := context.Background()
	m, err := p.replicated.Meta(bg, l.ID)
	if err != nil || m.CompletedAt != nil {
		_ = p.replicated.Release(bg, l) // gone, finished, or unreadable now: nothing to settle
		return
	}
	results, err := p.keyedResults(l.ID, m.Total).indexes(bg)
	if err != nil {
		_ = p.replicated.Release(bg, l)
		return
	}
	for i := 0; i < m.Total; i++ {
		if results[i] {
			continue
		}
		if err := p.replicated.SetResult(bg, l, i, &Result{Index: i, Status: "error", Error: lostRequestsMessage}, p.maxAge); err != nil {
			_ = p.replicated.Release(bg, l)
			return
		}
	}
	slog.Warn("batch: the request bodies of an unfinished batch are gone; ending it", "batch_id", l.ID)
	if err := p.replicated.Finish(bg, l, time.Now(), p.retention); err != nil && !errors.Is(err, ErrLeaseLost) && !errors.Is(err, ErrNotFound) {
		_ = p.replicated.Release(bg, l)
		return
	}
	p.forgetCaller(l.ID)
}

// concurrency returns the batch's MaxConc, defaulting when it cannot be read.
func (p *Processor) concurrency(id string) int {
	if m, err := p.replicated.Meta(context.Background(), id); err == nil && m.MaxConc > 0 {
		return m.MaxConc
	}
	return 10
}

func (p *Processor) runItem(ctx context.Context, cancel context.CancelFunc, l Lease, idx int, r *models.ChatCompletionRequest, free *places, limits itemLimits, lost, halted *atomic.Bool, halt func()) {
	row := &itemLog{}
	defer row.end()
	refusal := p.tryItem(ctx, cancel, l, idx, r, free, limits, lost, halted, halt, row, nil)
	for refusal != nil {
		row.wait()
		refusal = p.tryItem(ctx, cancel, l, idx, r, free, limits, lost, halted, halt, row, refusal)
	}
}

// tryItem runs the item once it has a place. It returns the item's refusal when
// it is to be tried again (places.refused), else nil. refusal is that of the last
// try: no other executor runs an item that is marked as started, so when this one
// starts nothing more, the refusal is the item's result.
func (p *Processor) tryItem(ctx context.Context, cancel context.CancelFunc, l Lease, idx int, r *models.ChatCompletionRequest, free *places, limits itemLimits, lost, halted *atomic.Bool, halt func(), row *itemLog, refusal *Result) (again *Result) {
	bg := context.Background()
	keepRefusal := func() {
		if refusal != nil {
			p.writeResult(l, idx, refusal, lost, halt)
		}
	}
	take := free.take
	if refusal == nil {
		take = free.first
	}
	if !take(ctx, p.stopCh) {
		if ctx.Err() != nil {
			p.writeCancelled(l, idx, lost, halt)
			return nil
		}
		halt() // the gateway stops; leave the item for the next executor
		keepRefusal()
		return nil
	}
	paid := false
	released := false
	defer func() {
		if again == nil && !released {
			free.release(paid)
		}
	}()
	if lost.Load() || halted.Load() {
		keepRefusal()
		return nil // not started: the next executor runs it
	}
	if ctx.Err() != nil {
		p.writeCancelled(l, idx, lost, halt)
		return nil
	}
	if !limits.unlimited && !time.Now().Before(limits.cutoff) {
		// Too close to the maximum age to start it: answer it, so the batch can
		// finish while its results are still stored.
		p.writeResult(l, idx, &Result{Index: idx, Status: "error", Error: expiredMessage}, lost, halt)
		return nil
	}
	// As processBatch: the submitter is checked when the item has its slot, not
	// when it was queued, so a key revoked or a delegation withdrawn since the
	// submit starts nothing more. The batch is cancelled on every replica.
	if reason := p.callerRejection(ctx); reason != "" {
		if _, err := p.replicated.Cancel(bg, l.ID); err != nil {
			slog.Warn("batch: could not record the cancel of a batch whose submitter was refused", "batch_id", l.ID, "error", err)
		}
		cancel()
		if !lost.Load() {
			p.writeResult(l, idx, &Result{Index: idx, Status: "cancelled", Error: callerRefusedMessage + string(reason)}, lost, halt)
		}
		return nil
	}

	// Record the item as started before sending it, so no replica ever sends it
	// again: this atomic claim on (batch id, item index) is what keeps an item to
	// one upstream call and one charge. The store refuses once the batch is
	// cancelled, on any replica, so a cancel stops new sends at once and not at
	// the next heartbeat. An item refused for held credit was not sent and has its
	// claim already; it asks again for the cancel and the lease.
	ok, err := p.replicated.MarkStarted(bg, l, idx, p.maxAge)
	switch {
	case errors.Is(err, ErrCancelled):
		cancel()
		p.writeCancelled(l, idx, lost, halt)
		return nil
	case errors.Is(err, ErrLeaseLost):
		lost.Store(true)
		cancel()
		return nil
	case err != nil:
		// Nothing was sent for this item. Start nothing new; the items already in
		// flight finish and write their results, and the batch is handed back.
		slog.Warn("batch: could not record an item as started; handing the batch back after the running items finish", "batch_id", l.ID, "error", err)
		halt()
		keepRefusal()
		return nil
	}
	if !ok && refusal == nil {
		return nil
	}

	row.drop()
	itemCtx := models.WithLogRowTaker(models.WithLogSecretBag(withItem(ctx, l.ID, idx)), row.take)
	resp, metadata, err, timedOut := p.callWithinDeadline(itemCtx, r, limits)
	// The item's request id, billable flag and charge, as processBatch records
	// them.
	result := &Result{Index: idx, RequestID: metadata[MetaRequestID], Billable: metadata["billable"] == "true"}
	if costStr, ok := metadata["cost"]; ok {
		if cost, err := strconv.ParseFloat(costStr, 64); err == nil && !math.IsNaN(cost) && !math.IsInf(cost, 0) && cost >= 0 {
			result.Cost = cost
			result.CostKnown = metadata["cost_known"] == "true"
		}
	}
	if timedOut {
		result.Status = "error"
		result.Error = timeoutMessage
	} else if err != nil {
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
	if metadata[metaCreditHeld] != "" && free.refused() {
		return result
	}
	paid = metadata[metaCreditPaid] != ""
	// Hand the place to the next ready item of this batch before writing the
	// result to the shared store, so a competing batch does not take the freed
	// credit during result persistence.
	free.release(paid)
	released = true
	if lost.Load() {
		return nil // another replica holds the batch now; it reports this item interrupted
	}
	// Written even when halted: the lease is still held and the write is fenced.
	p.writeResult(l, idx, result, lost, halt)
	return nil
}

// itemErrorMessage is the message of an item whose call failed with err. A
// call that the end of its batch cut off fails as if the provider could not be
// reached, so it gets the batch's reason instead. A provider's own answer is kept,
// and so is a refusal by the gateway: a 4xx or 503 with a known charge. Its own
// request_timeout (models.ErrEndedBeforeCall) is no refusal: the cancel ended the call.
func itemErrorMessage(batchCtx context.Context, err error, chargeKnown bool) string {
	var apiErr *models.APIError
	answered := errors.As(err, &apiErr) && apiErr.ProviderStatus > 0
	refused := chargeKnown && apiErr != nil && apiErr.Code != "request_timeout" &&
		(apiErr.Status < http.StatusInternalServerError || apiErr.Status == http.StatusServiceUnavailable)
	if errors.Is(batchCtx.Err(), context.Canceled) && !answered && !refused {
		switch {
		case errors.Is(context.Cause(batchCtx), models.ErrBatchCut):
			return interruptedMessage
		case chargeKnown:
			return cancelledChargedMessage
		}
		return cancelledRunningMessage
	}
	return err.Error()
}

// callWithinDeadline runs the item's call with a context that ends at the
// batch's deadline, so an item that is still running when the batch must end
// writes a timeout result instead of leaving the batch to be deleted. A handler
// that ignores its context gets a short grace, then is answered for: its late
// return is dropped (the item was sent once and is never sent again).
func (p *Processor) callWithinDeadline(ctx context.Context, r *models.ChatCompletionRequest, limits itemLimits) (*models.ChatCompletionResponse, map[string]string, error, bool) {
	if limits.unlimited {
		resp, md, err := p.handler(ctx, r)
		return resp, md, err, false
	}
	itemCtx, cancelItem := context.WithDeadline(ctx, limits.deadline)
	defer cancelItem()
	type outcome struct {
		resp *models.ChatCompletionResponse
		md   map[string]string
		err  error
	}
	done := make(chan outcome, 1)
	go func() {
		resp, md, err := p.handler(itemCtx, r)
		done <- outcome{resp, md, err}
	}()
	pastDeadline := func() bool { return !time.Now().Before(limits.deadline) }
	timer := time.NewTimer(time.Until(limits.deadline))
	defer timer.Stop()
	select {
	case o := <-done:
		if o.err != nil && pastDeadline() {
			return nil, nil, o.err, true // aborted by the deadline
		}
		return o.resp, o.md, o.err, false
	case <-timer.C:
	}
	grace := p.deadlineGrace
	if grace <= 0 {
		grace = defaultDeadlineGrace
	}
	select {
	case o := <-done:
		if o.err != nil {
			return nil, nil, o.err, true
		}
		return o.resp, o.md, nil, false // finished in time, just at the deadline
	case <-time.After(grace):
		return nil, nil, nil, true
	}
}

func (p *Processor) writeCancelled(l Lease, idx int, lost *atomic.Bool, halt func()) {
	if lost.Load() {
		return
	}
	p.writeResult(l, idx, &Result{Index: idx, Status: "cancelled"}, lost, halt)
}

// writeResult stores a result, retrying briefly. When it still cannot be stored
// no new item is started, and the next executor reports the item interrupted.
func (p *Processor) writeResult(l Lease, idx int, r *Result, lost *atomic.Bool, halt func()) {
	var err error
	for attempt := 0; attempt < 3; attempt++ {
		if err = p.replicated.SetResult(context.Background(), l, idx, r, p.maxAge); err == nil {
			return
		}
		if errors.Is(err, ErrLeaseLost) {
			lost.Store(true)
			return
		}
		time.Sleep(time.Duration(attempt+1) * 100 * time.Millisecond)
	}
	slog.Warn("batch: could not store an item result; handing the batch back after the running items finish", "batch_id", l.ID, "error", err)
	halt()
}

func minInt(a, b int) int {
	if a < b {
		return a
	}
	return b
}

func maxInt(a, b int) int {
	if a > b {
		return a
	}
	return b
}

// submit is submitWithKey without a replicated store. It sets kept once b runs.
func (p *Processor) submit(owner, key string, as runAs, requests []*models.ChatCompletionRequest, maxConc int, kept *bool) (*Batch, error) {
	id, hash := generateBatchID(), ""
	if key != "" {
		var err error
		if hash, err = requestHash(requests, maxConc); err != nil {
			return nil, err
		}
		id = keyedBatchID(owner, key)
	}
	maxConc = AtOnce(maxConc, len(requests))

	// Each item runs as the submitter, and processBatch checks it before each
	// item starts.
	runCtx, cut := context.WithCancelCause(context.Background())
	cancel := func() { cut(nil) }
	ctx := as.itemContext(runCtx)

	orgID := owner
	if as.caller.KeyID != "" {
		orgID = as.caller.OrgID
	}
	b := &Batch{
		ID:          id,
		Status:      "processing",
		OrgID:       orgID,
		KeyID:       as.caller.KeyID,
		Total:       len(requests),
		Results:     make([]*Result, len(requests)),
		MaxConc:     maxConc,
		CreatedAt:   time.Now(),
		Owner:       owner,
		requestHash: hash,
		cancel:      cancel,
		cut:         cut,
		keyPrint:    as.caller.keyPrint,
		room:        p.roomForResults(as.caller),
	}

	// Pre-initialize results.
	for i := range b.Results {
		b.Results[i] = &Result{Index: i, Status: "pending"}
	}

	if p.disk != nil {
		defer p.lockKeyed(id)()
	}
	if key != "" {
		if _, expired := p.expiredKeys.Load(id); expired {
			cancel()
			return nil, ErrIdempotencyKeyExpired
		}
	}
	if p.disk != nil {
		if prev, err := p.storedOrAdmitted(b); prev != nil || err != nil {
			cancel()
			return prev, err
		}
	}

	if prev, loaded := p.batches.LoadOrStore(b.ID, b); loaded && prev != any(b) {
		// Only an id derived from an idempotency key can be taken already.
		cancel()
		existing := prev.(*Batch)
		if ct := existing.GetCompletedAt(); ct != nil && time.Since(*ct) > p.retention {
			p.expiredKeys.Store(existing.ID, time.Now())
			p.forget(existing)
			return nil, ErrIdempotencyKeyExpired
		}
		if existing.Owner != owner || existing.requestHash != hash {
			return nil, ErrIdempotencyKeyReused
		}
		return existing, nil
	}

	if p.disk == nil && p.refuses(b.OrgID) {
		p.forget(b)
		cancel()
		return nil, errOrgRemoved
	}

	// Re-check expiredKeys after winning LoadOrStore to close the TOCTOU window
	// where evictExpiredLocal stored the tombstone and deleted the old batch
	// between our initial Load and LoadOrStore.
	if key != "" {
		if _, expired := p.expiredKeys.Load(id); expired {
			p.forget(b)
			cancel()
			return nil, ErrIdempotencyKeyExpired
		}
	}

	*kept = true
	p.launch(ctx, b, requests, p.clock.Now())
	return b, nil
}

// keyedBatchID derives the id of a batch submitted with an idempotency key from
// its owner and the key, so every replica, and every resubmit with the same key,
// names the same batch. It is as hard to guess as the key, and a read still
// needs the owner.
func keyedBatchID(owner, key string) string {
	sum := sha256.Sum256([]byte("agentcc-batch-idempotency\x00" + owner + "\x00" + key))
	return "batch-" + hex.EncodeToString(sum[:16])
}

// requestHash identifies a submit's requests and concurrency, so a resubmit with
// the same key is told apart from another request that reuses the key.
func requestHash(requests []*models.ChatCompletionRequest, maxConc int) (string, error) {
	body, err := json.Marshal(requests)
	if err != nil {
		return "", errEncode
	}
	h := sha256.New()
	h.Write(body)
	h.Write([]byte("\x00" + strconv.Itoa(maxConc)))
	return hex.EncodeToString(h.Sum(nil)), nil
}

type itemContextKey struct{}

type itemRef struct {
	batchID string
	index   int
}

func withItem(ctx context.Context, batchID string, index int) context.Context {
	return context.WithValue(ctx, itemContextKey{}, itemRef{batchID: batchID, index: index})
}

// ItemRequestID returns the request id of the batch item a BatchHandler call is
// for: "<batch id>-item-<index>". It is the same on every replica and for every
// run of the item, so the item's usage record (the request log, which the
// control plane stores once per organization and request id and meters only
// when stored) is kept and charged once per item. "" outside a batch item.
func ItemRequestID(ctx context.Context) string {
	ref, ok := ctx.Value(itemContextKey{}).(itemRef)
	if !ok {
		return ""
	}
	return ref.batchID + "-item-" + strconv.Itoa(ref.index)
}
