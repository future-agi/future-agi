package batch

import (
	"context"
	"errors"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

var (
	// ErrLeaseHeld is returned when another replica is executing the batch.
	ErrLeaseHeld = errors.New("batch lease held")
	// ErrLeaseLost is returned when this replica no longer holds the batch's
	// lease, so it must stop writing for it.
	ErrLeaseLost = errors.New("batch lease lost")
	// ErrCancelled is returned by MarkStarted once the batch has been cancelled
	// (on any replica): no further item may be sent.
	ErrCancelled = errors.New("batch cancelled")
	// ErrNotDiscarded is returned by Discard for a batch it refused to end: one
	// that was accepted, has a lease or a started item, or had already ended.
	// It may have run (or may still run); it was not discarded.
	ErrNotDiscarded = errors.New("batch not discarded: it was accepted or has ended")
	// ErrBatchExists is returned by Create when a batch with the same id exists
	// and may have run (it is not replaced).
	ErrBatchExists = errors.New("batch id already exists")
	// ErrBatchIDUsed is returned by Create when the id was used by a batch that is
	// no longer stored. The id is not used again for the batch's maximum age.
	ErrBatchIDUsed = errors.New("batch id was used by a batch that is no longer stored")
)

// Meta is the shared, replica-independent state of a batch.
type Meta struct {
	ID string
	// Owner is the explicit organization or the defaulted credential identity.
	// Every shared batch has one; pre-ownership batches existed only in memory.
	Owner       string
	Status      string // processing, completed, cancelled
	Total       int
	MaxConc     int
	CreatedAt   time.Time
	CompletedAt *time.Time
	// ExpiresAt is until when an ended batch is kept; nil when the store does
	// not say.
	ExpiresAt       *time.Time
	CancelRequested bool
	// Accepted is set once Confirm accepted the batch. Only an accepted batch
	// can be claimed and run.
	Accepted bool
	// RequestHash identifies the submitted requests of a batch submitted with an
	// idempotency key ("" otherwise). A resubmit with the same key must carry the
	// same requests.
	RequestHash string
	// KeyID is the id of the key that submitted the batch, and CallerKind how it
	// was submitted (callerKindAPIKey, callerKindDelegated, or callerKindInternal
	// for a batch with no caller). An empty CallerKind is a batch whose record
	// does not say, which is never run. No credential or grant is ever stored:
	// the caller itself stays in the memory of the replica that accepted the
	// batch.
	KeyID      string
	CallerKind string
	KeyPrint   string // see submittedBy
	// Counts are the item tallies, zero when the record does not hold them.
	Counts Counts
}

// Lease proves that one replica is the batch's single executor. The fence
// grows on every takeover, so a replica that lost its lease cannot write.
type Lease struct {
	ID    string
	Owner string
	Fence int64
}

// ReplicatedStore keeps batch state where every replica can reach it. With it a
// batch is created, read and cancelled on any replica, exactly one replica
// executes its items (the lease holder), and an item is sent upstream at most
// once: it is marked started before the call, and a started item without a
// result is never sent again.
type ReplicatedStore interface {
	// Create stores a new batch with its requests, atomically. The batch is not
	// accepted: no replica can claim it and the reaper skips it until Confirm.
	// An unconfirmed batch is never run and expires with its keys. maxAge bounds
	// how long an unfinished batch is kept.
	//
	// Creating an id that exists is refused, in the same step as the check, with
	// ErrBatchExists, unless that batch ended without ever being accepted (it was
	// discarded, so it never ran and never will) and has the same RequestHash: it
	// is then replaced. ErrBatchIDUsed when the id was used by a batch whose keys
	// are gone, within maxAge of that batch's creation. A batch id derived from an
	// idempotency key therefore names at most one batch that can run.
	Create(ctx context.Context, m Meta, requests []*models.ChatCompletionRequest, maxAge time.Duration) error
	// Register adds a created batch to the list the reaper takes over from.
	Register(ctx context.Context, id string, maxAge time.Duration) error
	// Confirm accepts a created batch: from then on it can be claimed and run.
	// It is idempotent, so a lost reply is safe to retry. ErrNotFound when the
	// batch is missing or was discarded.
	Confirm(ctx context.Context, id string) error
	// Discard ends a batch that was never accepted, in one step with the check:
	// it becomes terminal, so no replica can claim it and Confirm refuses it, and
	// its requests are deleted. nil means exactly that happened now, so the batch
	// never runs. ErrNotDiscarded when the batch was accepted, has a lease or a
	// started item, or had already ended (it is then left as it is, and may have
	// run); ErrNotFound when it does not exist.
	Discard(ctx context.Context, id string, at time.Time, retention time.Duration) error
	// Meta returns the batch's state, or ErrNotFound.
	Meta(ctx context.Context, id string) (*Meta, error)
	// Results returns the JSON of the results written so far, by item index, in
	// steps: from index from on, and where the next step starts (total when it is
	// the last).
	Results(ctx context.Context, id string, from, total int) (map[int][]byte, int, error)
	// Started returns the indexes of items already sent upstream.
	Started(ctx context.Context, id string) (map[int]bool, error)
	// Requests returns the batch's requests, or ErrNotFound once the batch is
	// terminal (they are deleted then).
	Requests(ctx context.Context, id string) ([]*models.ChatCompletionRequest, error)

	// Claim makes owner the batch's executor. ErrLeaseHeld when another live
	// lease exists; ErrNotFound when the batch is missing, not yet confirmed, or
	// already terminal.
	Claim(ctx context.Context, id, owner string, ttl time.Duration) (Lease, error)
	// Renew extends the lease by ttl, capped along with the batch's keys at
	// CreatedAt + maxAge. It also refreshes the shared pending index's TTL.
	Renew(ctx context.Context, l Lease, ttl, maxAge time.Duration) error
	Release(ctx context.Context, l Lease) error
	// Unleased lists registered, confirmed, unfinished batches that currently have
	// no live lease.
	Unleased(ctx context.Context) ([]string, error)

	// MarkStarted records that item idx is about to be sent upstream. It is the
	// item's atomic claim, keyed by (batch id, item index) and made before the
	// call: at most one call ever returns true for an item, whichever replica or
	// lease makes it, so an item is sent, and charged, at most once. It
	// returns false when the item was already started (by anyone),
	// ErrLeaseLost when l is no longer current, and ErrCancelled once the batch
	// has been cancelled (the item is then not marked). maxAge refreshes the
	// key's TTL.
	MarkStarted(ctx context.Context, l Lease, idx int, maxAge time.Duration) (bool, error)
	// SetResult stores item idx's result. The first write wins.
	SetResult(ctx context.Context, l Lease, idx int, r *Result, maxAge time.Duration) error

	// Cancel flags the batch as cancelled (status "cancelled" while it is still
	// processing) and returns its state. Items not yet started then get a
	// cancelled result from the executor.
	Cancel(ctx context.Context, id string) (*Meta, error)
	// Finish marks the batch terminal ("completed" unless it was cancelled),
	// deletes its requests, releases the lease and keeps the rest for retention.
	Finish(ctx context.Context, l Lease, at time.Time, retention time.Duration) error
	// List returns metadata rows for accepted batches in the store: for owner
	// when non-empty, or across every owner when owner is "".
	List(ctx context.Context, owner string) ([]ListRow, error)
}
