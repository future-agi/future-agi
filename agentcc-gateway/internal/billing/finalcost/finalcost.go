// Package finalcost settles a call on Future AGI credits that ended before the
// provider reported its cost, but whose provider tells it later. The call waits in
// a Store with its hold. Workers ask for the cost and settle the call once: at the
// final cost, or at the fallback when there is none after the longest wait.
package finalcost

import (
	"context"
	"encoding/json"
	"errors"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// RecordVersion is the version of the records that this gateway writes, and the
// newest that it reads. Raise it when an older gateway would settle a new record
// wrongly.
const RecordVersion = 1

// Record is a call that waits for its cost. It never holds a key.
type Record struct {
	Version int `json:"version"` // set by Save

	OrgID  string `json:"org_id"`
	HoldID string `json:"hold_id"`
	// Fallback settles the call when no final cost comes. It includes the request's
	// other attempts.
	Fallback billing.Settlement `json:"fallback"`
	// AttemptID is the attempt in Fallback whose cost is asked for, and
	// AttemptLandedMicros its part of Fallback.LandedMicros. The two rates are its fees.
	AttemptID           string `json:"attempt_id"`
	AttemptLandedMicros int64  `json:"attempt_landed_micros"`
	UpstreamFeeBps      int    `json:"upstream_fee_bps"`
	ProcessingFeeBps    int    `json:"processing_fee_bps"`
	// Bookings is what each Booker needs to count the call later, by its name.
	Bookings map[string]json.RawMessage `json:"bookings,omitempty"`
	// Payer is what the request log needs to know about the request, to log its cost.
	Payer json.RawMessage `json:"payer,omitempty"`

	Provider     string `json:"provider"`
	GenerationID string `json:"generation_id"`
	// Credential is the fingerprint of the key that made the call
	// (models.CredentialFingerprint). Only that key may ask for the cost.
	Credential string    `json:"credential"`
	EndedAt    time.Time `json:"ended_at"`

	// LastMicros is the last cost that the provider told, 0 for none.
	LastMicros int64 `json:"last_micros,omitempty"`
	// RefusedFrom is when, after the longest wait, the provider first refused to look.
	RefusedFrom time.Time `json:"refused_from,omitzero"`
	// Decided is what the call is settled at. It is saved before the call is
	// settled, so that a worker that takes over settles the same.
	Decided *billing.Settlement `json:"decided,omitempty"`

	// Unsettled is set for a call from Marks: Fallback is what it is charged.
	Unsettled bool `json:"-"`
}

// Booker counts the cost of calls against a limit of its own, such as a budget. It
// leaves a call that waits (models.BillingState.WaitsForCost) alone when the request
// ends, and is told the cost later.
type Booker interface {
	Name() string
	// Booking is what Keep and Book need for rc's call, nil when it does not count here.
	// It changes nothing: the call may still not wait.
	Booking(rc *models.RequestContext) (json.RawMessage, error)
	// Keep lets what the call holds here live for ttl from now, when that is longer.
	Keep(ctx context.Context, booking json.RawMessage, ttl time.Duration) error
	// Book counts micros, the call's cost, and releases what it holds here. It is
	// called with again when another gateway, or this one before, may have counted the call
	// id. Then only what all gateways share counts it, and only if it has not yet.
	Book(ctx context.Context, id string, again bool, booking json.RawMessage, micros int64) error
}

// Claim is a Record that one worker has until its lease ends. Token proves it.
type Claim struct {
	Record
	Token string
	// PausedUntil is the end of the last pause of the lookups at Provider.
	PausedUntil time.Time
}

var (
	// ErrFull is returned by Save when as many calls wait as may, and ErrOrgFull when as
	// many of the organization do, whether or not others could wait.
	ErrFull    = errors.New("finalcost: too many calls wait for their cost")
	ErrOrgFull = errors.New("finalcost: too many calls of the organization wait for their cost")
	// ErrLost is returned to a worker whose claim another worker has taken over.
	ErrLost = errors.New("finalcost: another worker has this call")
	// ErrNotReadable is returned by Claim for a call that this gateway cannot read. A
	// newer gateway may, so the call waits on until MaxAge.
	ErrNotReadable = errors.New("finalcost: this gateway cannot read the call")
)

// Mark says what a call that was sent is charged when nobody settles it.
type Mark struct {
	OrgID, HoldID string
	// Record is a Record as JSON with that charge as its Fallback. One of 0 charges
	// nothing.
	Record []byte
	SentAt time.Time
	// Due is when the call is charged. It is after the last try to settle the call.
	Due time.Time
	// Number orders the marks of one call: the store keeps the highest.
	Number int64
}

// Marks keeps the marks of the calls that run. The settlement of a call ends its mark
// (billing.Settlement.Marked), and so does Store.Save. One that is left over charges
// nothing: the ledger settles a hold once.
type Marks interface {
	Put(ctx context.Context, m Mark) error
	// Claim and End are those of Store.
	Claim(ctx context.Context, now, leaseEnd time.Time) (*Claim, error)
	End(ctx context.Context, c *Claim) error
}

// Limits are how many calls may wait, over all replicas.
type Limits struct {
	Pending       int
	PendingPerOrg int
}

// Store keeps the calls that wait. Every operation is atomic.
type Store interface {
	// Save adds rec, due at due, unless as many calls wait as limits allow. A second
	// Save of the same hold changes nothing. It ends the call's mark (Marks).
	Save(ctx context.Context, rec Record, due time.Time, limits Limits) error
	// Claim takes the call that is due first, or returns nil when none is due by
	// now. Another worker can take the call from leaseEnd on. It puts a call that it
	// cannot read back and returns ErrNotReadable.
	Claim(ctx context.Context, now, leaseEnd time.Time) (*Claim, error)
	// Update saves c.Record and makes it due at due.
	Update(ctx context.Context, c *Claim, due time.Time) error
	// Pause tells all replicas, with their next claim, not to look up at provider
	// before until. A pause never gets shorter.
	Pause(ctx context.Context, provider string, until time.Time) error
	// End removes the call.
	End(ctx context.Context, c *Claim) error
}
