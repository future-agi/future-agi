package batch

import (
	"cmp"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"slices"
	"sort"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
)

// ErrNotFound is the answer for a batch that does not exist and for another
// org's batch alike, so neither reveals the other.
var ErrNotFound = errors.New("batch not found")

// ErrStateUnavailable means the shared batch state could not be read or
// written: a submission it refuses ran nothing, and a batch it hides is not
// known to be gone.
var ErrStateUnavailable = errors.New("batch state unavailable")

var errStopping = fmt.Errorf("%w: the gateway is stopping", ErrStateUnavailable)

// ErrRefused means that the shared store answered a write and did not take it,
// so asking again may not help. A store that cannot be asked gives another error.
var ErrRefused = errors.New("the batch store refused the write")

// MissingResults is the error of a final write after which the shared store does not
// have a result of each item: it lacks those of these items, and the batch has not ended.
type MissingResults []int

func (m MissingResults) Error() string {
	return fmt.Sprintf("the batch store has lost %d results", len(m))
}

// OwnerLost is the error code of a batch whose owner stopped holding its
// lease before the batch's outcome was stored. The batch reads as failed,
// stays failed, and no replica runs the items it had not started.
const OwnerLost = "owner_lost"

// SharedStore keeps batches where every replica of a cluster reads them (the
// gateway's Redis, redisstate.BatchStore). A batch has a record (identity,
// state and counts, never a credential), one result per item that ran, the
// lease of the replica that runs it, and a cancel request. Every write keeps
// the batch for ttl after it.
type SharedStore interface {
	// Create writes a new batch's record, its owner's lease (for lease) and
	// its listing entries (its org's and every org's), in one transaction.
	Create(ctx context.Context, id, orgID, owner string, record []byte, lease, ttl time.Duration) error
	// Save writes w while w.Owner holds the batch's lease; a final write also
	// ends the lease and any cancel request, or is MissingResults. Once the lease is gone, the
	// outcome every replica already reads stands: a processing record is
	// written as w.Lost, an ended one only when its status is w.Status, and
	// a batch that has expired is not written at all. kept is false when the
	// stored status is not w.Status.
	Save(ctx context.Context, w Write) (kept bool, err error)
	// Renew extends owner's lease on the batch: held is false once the lease
	// is gone. cancel reports a cancel request from any replica.
	Renew(ctx context.Context, id, orgID, owner string, lease, ttl time.Duration) (held, cancel bool, err error)
	// Load reads one batch, and leaves its results to ResultsFrom; found is
	// false when there is none.
	Load(ctx context.Context, id string) (stored StoredBatch, found bool, err error)
	// RequestCancel asks the batch's owner to cancel it.
	RequestCancel(ctx context.Context, id string, ttl time.Duration) error
	// List reads every batch of orgID, without results.
	List(ctx context.Context, orgID string) ([]StoredBatch, error)
	// ListAll reads every org's batches, without results.
	ListAll(ctx context.Context) ([]StoredBatch, error)
}

// Write is one write of a batch to a SharedStore by the replica that runs it.
type Write struct {
	ID, OrgID, Owner string
	// Status is Record's status. Lost is Record as failed with OwnerLost,
	// what a processing batch becomes once its owner's lease is gone.
	Status       string
	Record, Lost []byte
	// Total is how many items the batch has.
	Total int
	// Results are item results by index.
	Results map[int][]byte
	// Final ends the owner's lease and any cancel request.
	Final bool
	TTL   time.Duration
}

// StoredBatch is one batch as a SharedStore holds it.
type StoredBatch struct {
	Record []byte
	// ResultsFrom reads the item results in steps, as ReadResults does (Load
	// only).
	ResultsFrom func(ctx context.Context, from, total int) (map[int][]byte, int, error)
	// LeaseHeld reports that the owner still holds its lease.
	LeaseHeld bool
}

const (
	defaultOwnerLease = 10 * time.Second
	defaultLeaseRenew = time.Second
	// sharedStoreTimeout bounds one read or write of the shared store.
	sharedStoreTimeout = 2 * time.Second
	// unstoredLimit is how long a store may refuse a result of a batch that has
	// ended, while it takes the batch's record.
	unstoredLimit = 10 * time.Minute
)

// WithSharedStore keeps every batch in store, so any replica of a cluster
// gets, lists and cancels a batch another one runs; the replica that took a
// batch runs all of it. owner names this replica in the batches it runs (a
// random id when empty).
func WithSharedStore(store SharedStore, owner string) Option {
	return func(p *Processor) {
		if owner == "" {
			owner = randomOwner()
		}
		p.shared, p.owner = store, owner
	}
}

// WithOwnerLease sets how long a batch owner's lease lasts and how often the
// owner renews it and reads cancel requests: by default 10 s and 1 s. renew
// must be at most a third of lease, or the defaults stay. A cancel sent to
// another replica waits up to three renewals for the owner's answer.
func WithOwnerLease(lease, renew time.Duration) Option {
	return func(p *Processor) {
		if renew > 0 && lease >= 3*renew {
			p.lease, p.renewEvery = lease, renew
		}
	}
}

// Shared reports whether the processor keeps its batches in a shared store.
// A DiskStore is not one: only this gateway reads it.
func (p *Processor) Shared() bool {
	return p != nil && (p.replicated != nil || (p.shared != nil && p.disk == nil))
}

func randomOwner() string {
	b := make([]byte, 6)
	if _, err := rand.Read(b); err != nil {
		panic("crypto/rand.Read failed: " + err.Error())
	}
	return "replica-" + hex.EncodeToString(b)
}

// ownerClock is the time a batch owner's lease loop runs on.
type ownerClock interface {
	Now() time.Time
	NewTicker(every time.Duration) (ticks <-chan time.Time, stop func())
}

type realClock struct{}

func (realClock) Now() time.Time { return time.Now() }

func (realClock) NewTicker(every time.Duration) (<-chan time.Time, func()) {
	t := time.NewTicker(every)
	return t.C, t.Stop
}

// sharedRecord is what a shared store keeps of a batch besides its results:
// identity, state and counts, never a credential.
type sharedRecord struct {
	ID          string     `json:"batch_id"`
	Status      string     `json:"status"`
	ErrorCode   string     `json:"error_code,omitempty"`
	OrgID       string     `json:"org_id"`
	KeyID       string     `json:"key_id,omitempty"`
	Total       int        `json:"total"`
	MaxConc     int        `json:"max_concurrency"`
	CreatedAt   time.Time  `json:"created_at"`
	CompletedAt *time.Time `json:"completed_at,omitempty"`
	ExpiresAt   *time.Time `json:"expires_at,omitempty"`
	Counts      Counts     `json:"counts"`
	Owner       string     `json:"owner"`
	RequestHash string     `json:"request_hash,omitempty"`
	KeyPrint    string     `json:"key_print,omitempty"` // see submittedBy
}

// decodeRecord reads a stored record; one without an id or with a negative
// total cannot be read.
func decodeRecord(raw []byte) (sharedRecord, error) {
	var rec sharedRecord
	if err := json.Unmarshal(raw, &rec); err != nil {
		return rec, fmt.Errorf("%w: the stored record does not decode: %w", ErrStateUnavailable, err)
	}
	if rec.ID == "" || rec.Total < 0 {
		return rec, fmt.Errorf("%w: the stored record has no id or a negative total", ErrStateUnavailable)
	}
	return rec, nil
}

// observed is the state every replica reads for a stored batch: a
// processing batch whose owner no longer holds its lease has failed
// (OwnerLost). A cancel request alone changes nothing: a batch reads
// cancelled once its owner has stopped it and stored that.
func (rec *sharedRecord) observed(leaseHeld bool) (status, code string) {
	if rec.Status == "processing" && !leaseHeld {
		return "failed", OwnerLost
	}
	return rec.Status, rec.ErrorCode
}

// write is b's record for the shared store, as Status and as Lost. While more
// results are to follow, it does not say yet that b has ended: whoever reads
// the end finds every result.
func (b *Batch) write(owner string, ttl time.Duration, more bool) (Write, error) {
	b.mu.Lock()
	rec := sharedRecord{ID: b.ID, Status: b.Status, ErrorCode: b.ErrorCode, OrgID: b.OrgID, KeyID: b.KeyID, Total: b.Total, MaxConc: b.MaxConc, CreatedAt: b.CreatedAt, CompletedAt: b.CompletedAt, ExpiresAt: b.ExpiresAt, Owner: owner, RequestHash: b.requestHash, KeyPrint: b.keyPrint}
	if more {
		rec.CompletedAt, rec.ExpiresAt = nil, nil
		if b.storedStatus == "processing" {
			rec.Status, rec.ErrorCode = "processing", ""
		}
	}
	b.mu.Unlock()
	ends := time.Now().Add(ttl).UTC()
	if rec.Status != "processing" && rec.ExpiresAt == nil {
		rec.ExpiresAt = &ends // ended, and its last items still stop
	}
	rec.Counts = b.Counts()
	w := Write{ID: b.ID, OrgID: b.OrgID, Owner: owner, Status: rec.Status, Total: b.Total, TTL: ttl}
	var err error
	if w.Record, err = json.Marshal(rec); err != nil {
		return Write{}, err
	}
	rec.Status, rec.ErrorCode, rec.ExpiresAt = "failed", OwnerLost, &ends
	if w.Lost, err = json.Marshal(rec); err != nil {
		return Write{}, err
	}
	return w, nil
}

// missing is every result of b that the shared store does not have, the
// smallest first: one that the store refuses for its size holds back no other.
// With a status it is those that have it.
func (b *Batch) missing(status string) ([]*Result, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	var results []*Result
	for i, r := range b.Results {
		if r.inStore || status != "" && r.Status != status {
			continue
		}
		if r.text == nil { // it never ran, or notStored
			text, err := json.Marshal(r)
			if err != nil {
				return nil, err
			}
			withText := *r
			withText.text = text
			r, b.Results[i] = &withText, &withText
		}
		results = append(results, r)
	}
	slices.SortStableFunc(results, func(a, b *Result) int { return cmp.Compare(len(a.text), len(b.text)) })
	return results, nil
}

// storeHas drops the JSON of results that the shared store took.
func (b *Batch) storeHas(results []*Result) {
	b.mu.Lock()
	defer b.mu.Unlock()
	for _, r := range results {
		if b.Results[r.Index] == r { // an item that still ran at the end has another one since
			counted := *r
			counted.text, counted.inStore = nil, true
			b.Results[r.Index] = &counted
		}
	}
}

// notStored is for items whose result the shared store lost, or refuses: it is to be
// stored again. An answer that is lost, or refused, becomes an error; its cost stays.
// A refused error gets the fixed text too, and so does a lost one whose text has gone.
func (b *Batch) notStored(items []int, refused bool) {
	b.mu.Lock()
	defer b.mu.Unlock()
	for _, i := range items {
		r := *b.Results[i]
		if r.Status == "success" {
			b.completed.Add(-1)
			b.failed.Add(1)
		}
		if r.Status == "success" || r.Status == "error" && (refused || r.Error == "") {
			r.fail(notStoredMessage)
		}
		r.text, r.inStore = nil, false
		b.Results[i] = &r
	}
	b.Status = endStatus(b.Status, int(b.failed.Load()), b.Total)
}

// settled reports that every replica reads b's status as this replica holds
// it: b is processing, or its status is the one last stored, or no store has
// it. b.mu is held.
func (b *Batch) settled() bool {
	return b.unstored || b.Status == "processing" || b.Status == b.storedStatus
}

// settledView is a copy of b, taken in the same locked read that finds b
// settled; ok is false when it is not. The copy never changes, so an answer
// built from it holds no outcome the shared store has not taken, even when
// b's run ends while the answer is written. With a DiskStore it waits until b
// is settled: the write is this process's own, and has begun.
func (p *Processor) settledView(b *Batch) (view *Batch, ok bool) {
	b.mu.Lock()
	defer b.mu.Unlock()
	for p.disk != nil && !b.settled() {
		if b.written.L == nil {
			b.written.L = &b.mu
		}
		b.written.Wait()
	}
	if !b.settled() {
		return nil, false
	}
	view = &Batch{ID: b.ID, Status: b.Status, ErrorCode: b.ErrorCode, OrgID: b.OrgID, KeyID: b.KeyID, Total: b.Total, Results: append([]*Result(nil), b.Results...), MaxConc: b.MaxConc, CreatedAt: b.CreatedAt, CompletedAt: b.CompletedAt, ExpiresAt: b.ExpiresAt, keyPrint: b.keyPrint, cancel: func() {}}
	view.completed.Store(b.completed.Load())
	view.failed.Store(b.failed.Load())
	view.cancelled.Store(b.cancelled.Load())
	return view, true
}

// settledRow is b's listing row if keep accepts its org and b is settled,
// both checked in the same locked read as the row's fields.
func (b *Batch) settledRow(keep func(orgID string) bool) (ListRow, bool) {
	return b.rowIf(func() bool { return keep(b.OrgID) && b.settled() })
}

// storedAs records that the shared store took b with status.
func (b *Batch) storedAs(status string) {
	b.mu.Lock()
	b.storedStatus = status
	b.mu.Unlock()
	b.written.Broadcast()
}

// lose ends b as failed (OwnerLost), whatever this replica had decided, once
// its lease is gone and the store keeps it so; its workers stop.
func (b *Batch) lose() {
	b.mu.Lock()
	b.Status, b.ErrorCode, b.storedStatus = "failed", OwnerLost, "failed"
	b.cancelTheRest()
	b.mu.Unlock()
	b.cutOff()
	b.cancel()
}

// sharedView reads a stored batch, if it is orgID's, from the org check on:
// another org's batch is ErrNotFound before anything else of it is read.
// The view is a copy whose state is derived on read (observed) and never
// written back.
func sharedView(stored StoredBatch, orgID string) (*Batch, error) {
	rec, err := decodeRecord(stored.Record)
	if err != nil {
		return nil, err
	}
	if rec.OrgID != orgID {
		return nil, ErrNotFound
	}
	b := &Batch{ID: rec.ID, OrgID: rec.OrgID, KeyID: rec.KeyID, Total: rec.Total, MaxConc: rec.MaxConc, CreatedAt: rec.CreatedAt, CompletedAt: rec.CompletedAt, ExpiresAt: rec.ExpiresAt, requestHash: rec.RequestHash, keyPrint: rec.KeyPrint, cancel: func() {}}
	b.Status, b.ErrorCode = rec.observed(stored.LeaseHeld)
	b.count(rec.Counts)
	return b, nil
}

// listRowOf is a stored batch's listing row, if keep accepts its org, read
// from its record alone: a listing never builds item results.
func listRowOf(stored StoredBatch, keep func(orgID string) bool) (ListRow, bool, error) {
	rec, err := decodeRecord(stored.Record)
	if err != nil || !keep(rec.OrgID) {
		return ListRow{}, false, err
	}
	row := ListRow{ID: rec.ID, OrgID: rec.OrgID, KeyID: rec.KeyID, Total: rec.Total, Counts: rec.Counts, CreatedAt: rec.CreatedAt, CompletedAt: rec.CompletedAt, ExpiresAt: rec.ExpiresAt, keyPrint: rec.KeyPrint}
	row.Status, row.ErrorCode = rec.observed(stored.LeaseHeld)
	return row, true, nil
}

// issuedBatchID reports whether id has the shape of an id this gateway
// issues: "batch-" and twelve lowercase hex digits. With a shared store an id
// names Redis keys, so an id of any other shape is not found without a
// lookup: a path cannot name another key of the store's.
func issuedBatchID(id string) bool {
	digits, ok := strings.CutPrefix(id, "batch-")
	if !ok || (len(digits) != 12 && len(digits) != 32) {
		return false
	}
	for _, c := range digits {
		if (c < '0' || c > '9') && (c < 'a' || c > 'f') {
			return false
		}
	}
	return true
}

// GetFor is GetForOrg that tells a batch that does not exist (ErrNotFound,
// also for another org's batch and for an id this gateway never issues) from
// shared state it could not read (ErrStateUnavailable). With a shared store,
// a batch this replica runs is answered from a copy of it taken while every
// replica reads it so (settledView); otherwise, and for another replica's
// batch, from the shared store. EachResult reads the results.
func (p *Processor) GetFor(batchID, orgID string) (*Batch, error) {
	return p.GetForContext(context.Background(), batchID, orgID)
}

// GetForContext is GetFor for a caller that may leave.
func (p *Processor) GetForContext(ctx context.Context, batchID, orgID string) (*Batch, error) {
	return p.get(ctx, batchID, orgID, true)
}

// get is GetForContext. Without results it reads the stored state alone, so it
// never waits for a place among the large reads.
func (p *Processor) get(ctx context.Context, batchID, orgID string, results bool) (*Batch, error) {
	if p.replicated != nil {
		b, err := p.lookup(ctx, orgID, batchID, results)
		if err == nil || !errors.Is(err, ErrNotFound) || p.shared == nil {
			return b, err
		}
	}
	if p.shared != nil && !issuedBatchID(batchID) {
		return nil, ErrNotFound
	}
	var own []*Result // of a batch of this replica that ended while its last items still stop
	if b, ok := p.Get(batchID); ok {
		if b.OrgID != orgID {
			return nil, ErrNotFound
		}
		if p.shared == nil {
			return b, nil
		}
		if view, ok := p.settledView(b); ok {
			if p.disk != nil || !results || view.Status == "processing" {
				return view, nil
			}
			own = view.Results
		}
	} else if p.shared == nil {
		return nil, ErrNotFound
	}
	loadCtx, cancel := context.WithTimeout(ctx, sharedStoreTimeout)
	defer cancel()
	stored, found, err := p.shared.Load(loadCtx, batchID)
	if err != nil {
		return nil, fmt.Errorf("%w: %w", ErrStateUnavailable, err)
	}
	if !found {
		return nil, ErrNotFound
	}
	b, err := sharedView(stored, orgID)
	if err != nil || !results {
		return b, err
	}
	b.Results = own
	b.stored = &resultSteps{read: stored.ResultsFrom, total: b.Total, owner: orgID, turns: &p.reads}
	return b, nil
}

// CancelFor is CancelForOrg with GetFor's errors. A batch this replica runs
// stops here. A batch another replica runs gets a cancel request in the
// shared store, which its owner reads at its next lease renewal; the answer
// is the batch once its owner has stopped it, or still processing when the
// owner has not answered within three renewals. Another org's batch is not
// found, and keeps running with no request left.
func (p *Processor) CancelFor(batchID, orgID string) (*Batch, error) {
	if p.replicated != nil {
		b, err := p.CancelByID(context.Background(), orgID, batchID)
		if err == nil || !errors.Is(err, ErrNotFound) || p.shared == nil {
			return b, err
		}
	}
	if p.shared != nil && !issuedBatchID(batchID) {
		return nil, ErrNotFound
	}
	if b, ok := p.Get(batchID); ok {
		if b.OrgID != orgID {
			return nil, ErrNotFound
		}
		p.stop(b, "cancelled", "")
		return p.get(context.Background(), batchID, orgID, false)
	}
	b, err := p.get(context.Background(), batchID, orgID, false)
	if err != nil || b.GetStatus() != "processing" {
		return b, err
	}
	ctx, cancel := context.WithTimeout(context.Background(), sharedStoreTimeout)
	err = p.shared.RequestCancel(ctx, batchID, p.retention)
	cancel()
	if err != nil {
		return nil, fmt.Errorf("%w: %w", ErrStateUnavailable, err)
	}
	return p.awaitOwner(b, orgID)
}

// awaitOwner reads b, which another replica runs and was asked to cancel,
// until it is no longer processing or three lease renewals have passed, and
// returns it as last read.
func (p *Processor) awaitOwner(b *Batch, orgID string) (*Batch, error) {
	deadline := time.NewTimer(3 * p.renewEvery)
	defer deadline.Stop()
	poll := time.NewTicker(max(p.renewEvery/4, time.Millisecond))
	defer poll.Stop()
	for {
		select {
		case <-deadline.C:
			return b, nil
		case <-poll.C:
		}
		read, err := p.get(context.Background(), b.ID, orgID, false)
		if err != nil {
			return nil, err
		}
		if b = read; b.GetStatus() != "processing" {
			return b, nil
		}
	}
}

// ListFor is OrgInventory with GetFor's errors: with a shared or replicated
// store, the org's batches on every replica, sorted by id.
func (p *Processor) ListFor(orgID string) ([]ListRow, error) {
	if orgID == "" {
		return []ListRow{}, nil
	}
	return p.listMerged(orgID, func(org string) bool { return org == orgID }, func(ctx context.Context) ([]StoredBatch, error) {
		return p.shared.List(ctx, orgID)
	})
}

// GetForKey returns a batch only when key submitted it, in the key's org.
// Batches belonging to another org or another key return ErrNotFound.
func (p *Processor) GetForKey(ctx context.Context, batchID string, key auth.Identity) (*Batch, error) {
	return p.getForKey(ctx, batchID, key, true)
}

func (p *Processor) getForKey(ctx context.Context, batchID string, key auth.Identity, results bool) (*Batch, error) {
	if key.KeyID == "" {
		return nil, ErrNotFound
	}
	b, err := p.get(ctx, batchID, key.OrgID, results)
	if key.OrgID == "" && errors.Is(err, ErrNotFound) {
		// SubmitWithKeyAs owns the batch of a key with no org by the key's id.
		b, err = p.get(ctx, batchID, key.KeyID, results)
	}
	if err != nil {
		return nil, err
	}
	if !submittedBy(key, b.KeyID, b.keyPrint) {
		return nil, ErrNotFound
	}
	return b, nil
}

// keyOwner is the owner SubmitWithKeyAs gives a batch keyID submits in orgID:
// the org, or the key's id when it has none.
func keyOwner(orgID, keyID string) string {
	if orgID != "" {
		return orgID
	}
	return keyID
}

// CancelForKey cancels a batch only when GetForKey finds it for key.
// Ownership is verified before stopping a local batch or posting a shared
// cancel request, so another key's batch keeps running untouched.
func (p *Processor) CancelForKey(batchID string, key auth.Identity) (*Batch, error) {
	orgID, keyID := key.OrgID, key.KeyID
	if keyID == "" {
		return nil, ErrNotFound
	}
	if p.replicated != nil {
		// A batch in the replicated store (one submitted with an idempotency
		// key) is cancelled there, as CancelFor does, once it is keyID's.
		owner := keyOwner(orgID, keyID)
		b, err := p.lookup(context.Background(), owner, batchID, false)
		switch {
		case err == nil && !submittedBy(key, b.KeyID, b.keyPrint):
			return nil, ErrNotFound
		case err == nil:
			return p.CancelByID(context.Background(), owner, batchID)
		case !errors.Is(err, ErrNotFound) || p.shared == nil:
			return nil, err
		}
	}
	if p.shared != nil && !issuedBatchID(batchID) {
		return nil, ErrNotFound
	}
	if b, ok := p.Get(batchID); ok {
		if (b.OrgID != orgID && b.OrgID != keyOwner(orgID, keyID)) || !submittedBy(key, b.KeyID, b.keyPrint) {
			return nil, ErrNotFound
		}
		p.stop(b, "cancelled", "")
		return p.getForKey(context.Background(), batchID, key, false)
	}
	b, err := p.getForKey(context.Background(), batchID, key, false)
	if err != nil || b.GetStatus() != "processing" {
		return b, err
	}
	ctx, cancel := context.WithTimeout(context.Background(), sharedStoreTimeout)
	err = p.shared.RequestCancel(ctx, batchID, p.retention)
	cancel()
	if err != nil {
		return nil, fmt.Errorf("%w: %w", ErrStateUnavailable, err)
	}
	return p.awaitOwner(b, orgID)
}

// ListForKey returns metadata rows for the batches that key submitted within its
// org (including none, for standalone keys), sorted by batch id.
func (p *Processor) ListForKey(key auth.Identity) ([]ListRow, error) {
	orgID, keyID := key.OrgID, key.KeyID
	if keyID == "" {
		return []ListRow{}, nil
	}
	owner := keyOwner(orgID, keyID)
	keep := func(org string) bool {
		if orgID == "" {
			return org == "" || org == keyID
		}
		return org == orgID
	}
	rows, err := p.listMerged(owner, keep, func(ctx context.Context) ([]StoredBatch, error) {
		if orgID == "" {
			return p.shared.ListAll(ctx)
		}
		return p.shared.List(ctx, orgID)
	})
	if err != nil {
		return nil, err
	}
	filtered := make([]ListRow, 0, len(rows))
	for _, row := range rows {
		if submittedBy(key, row.KeyID, row.keyPrint) {
			filtered = append(filtered, row)
		}
	}
	return filtered, nil
}

// ClusterInventory is Inventory with GetFor's errors: with a shared or
// replicated store, every org's batches on every replica, sorted by id.
func (p *Processor) ClusterInventory() ([]ListRow, error) {
	return p.listMerged("", func(string) bool { return true }, func(ctx context.Context) ([]StoredBatch, error) {
		return p.shared.ListAll(ctx)
	})
}

// listMerged lists batches of the orgs keep accepts across replicated, shared,
// and local state, deduplicated by batch id and sorted by id. A batch this
// replica runs in shared mode is read from memory while it is settled
// (settledRow).
func (p *Processor) listMerged(repOwner string, keep func(orgID string) bool, readShared func(context.Context) ([]StoredBatch, error)) ([]ListRow, error) {
	if p.shared == nil && p.replicated == nil {
		return p.listRows(keep), nil
	}
	byID := make(map[string]ListRow)
	if p.replicated != nil {
		ctx, cancel := context.WithTimeout(context.Background(), sharedStoreTimeout)
		repRows, err := p.replicated.List(ctx, repOwner)
		cancel()
		if err != nil {
			return nil, fmt.Errorf("%w: %w", ErrStateUnavailable, err)
		}
		for _, row := range repRows {
			if keep(row.OrgID) {
				byID[row.ID] = row
			}
		}
	}
	if p.shared != nil {
		ctx, cancel := context.WithTimeout(context.Background(), sharedStoreTimeout)
		stored, err := readShared(ctx)
		cancel()
		if err != nil {
			return nil, fmt.Errorf("%w: %w", ErrStateUnavailable, err)
		}
		for _, s := range stored {
			row, ok, err := listRowOf(s, keep)
			if err != nil {
				return nil, err
			}
			if ok {
				byID[row.ID] = row
			}
		}
		p.batches.Range(func(_, value any) bool {
			if row, ok := value.(*Batch).settledRow(keep); ok {
				byID[row.ID] = row
			}
			return true
		})
	} else {
		for _, row := range p.listRows(keep) {
			byID[row.ID] = row
		}
	}
	rows := make([]ListRow, 0, len(byID))
	for _, row := range byID {
		rows = append(rows, row)
	}
	sort.Slice(rows, func(i, j int) bool { return rows[i].ID < rows[j].ID })
	return rows, nil
}

// createShared writes b's record and this replica's lease on it, before any
// of its items runs.
func (p *Processor) createShared(b *Batch) error {
	w, err := b.write(p.owner, p.retention, false)
	if err != nil {
		return fmt.Errorf("%w: %w", ErrStateUnavailable, err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), sharedStoreTimeout)
	defer cancel()
	if err := p.shared.Create(ctx, b.ID, b.OrgID, p.owner, w.Record, p.lease, p.retention); err != nil {
		return fmt.Errorf("%w: %w", ErrStateUnavailable, err)
	}
	b.storedAs(w.Status)
	return nil
}

// publish writes b's record to the shared store, one write at a time per batch,
// and nothing once its final write has been stored. result is that of an item
// that has just run. A final write takes every result that the store does not
// have, and ends this replica's lease. When the store keeps another outcome
// because the lease is gone, b takes it: failed (OwnerLost). A DiskStore that
// does not take a new status or the end is not asked again: memory keeps that
// batch.
func (p *Processor) publish(b *Batch, result *Result, final bool) error {
	b.publishMu.Lock()
	defer b.publishMu.Unlock()
	var results []*Result
	if result != nil {
		results = []*Result{result}
	}
	err := p.write(b, results, final)
	if err != nil && p.disk != nil && (final || result == nil) {
		p.keepInMemory(b, err)
		return nil
	}
	return err
}

// storeCancelled stores the items of b that the stop has cancelled, while others still
// run. A gateway that is killed then has told which items were never sent.
func (p *Processor) storeCancelled(b *Batch) {
	b.publishMu.Lock()
	defer b.publishMu.Unlock()
	results, err := b.missing("cancelled")
	if err == nil && len(results) > 0 {
		err = p.write(b, results, false)
	}
	if err != nil { // the last write has them too
		slog.Warn("batch progress not stored", "batch_id", b.ID, "error", err)
	}
}

// write is publish of results with b.publishMu held. It sends them in steps, and
// memory drops those of each step that Redis took: a later try goes on after
// them. The file of a DiskStore can still go before the end, so there memory
// keeps them until then.
//
// A final write goes on after a step that the store refuses, and b.refused then has
// the results of such steps and since when. That counts only while the store takes the
// record alone: else it is away, and these results are not the reason. What the store
// lost since it took it is stored again, once in each try.
func (p *Processor) write(b *Batch, results []*Result, final bool) (err error) {
	if b.finalStored {
		return nil
	}
	var refused map[int]time.Time
	var refusal error
	losing := false
	if final {
		defer func() {
			b.refused = refused
			if !losing {
				b.losing = time.Time{}
			}
		}()
		if results, err = b.missing(""); err != nil {
			return err
		}
	}
	// All steps of one try share this time: the owner renews its lease between
	// two tries.
	ctx, cancel := context.WithTimeout(context.Background(), sharedStoreTimeout)
	defer cancel()
	for repaired := false; ; {
		n, size := 0, 0
		step := make(map[int][]byte)
		for ; n < len(results) && (n == 0 || size+len(results[n].text) <= readStepBytes); n++ {
			step[results[n].Index] = results[n].text
			size += len(results[n].text)
		}
		more := n < len(results) || refusal != nil
		w, err := b.write(p.owner, p.retention, more)
		if err != nil {
			return err
		}
		w.Results, w.Final = step, final && !more
		kept, err := p.shared.Save(ctx, w)
		var lost MissingResults
		switch {
		case errors.As(err, &lost):
			slog.Error("the shared store has lost results of a batch", "batch_id", b.ID, "results", len(lost))
			if losing = true; b.losing.IsZero() {
				b.losing = p.clock.Now()
			}
			b.storeHas(results[:n])
			b.notStored(lost, false)
			if repaired {
				return err
			}
			repaired = true
			if results, err = b.missing(""); err != nil {
				return err
			}
			continue
		case final && n > 0 && errors.Is(err, ErrRefused):
			if refusal == nil {
				alone, err := b.write(p.owner, p.retention, true)
				if err != nil {
					return err
				}
				if _, err := p.shared.Save(ctx, alone); err != nil {
					return err
				}
				refused = make(map[int]time.Time)
			}
			refusal = err
			for i := range step {
				if refused[i] = b.refused[i]; refused[i].IsZero() {
					refused[i] = p.clock.Now()
				}
			}
		case err != nil:
			return err
		default:
			if kept {
				b.storedAs(w.Status)
			} else {
				b.lose()
			}
			if p.disk == nil {
				b.storeHas(results[:n])
			}
		}
		if results = results[n:]; len(results) > 0 {
			continue
		}
		b.finalStored = final && refusal == nil
		return refusal
	}
}

// giveUp makes errors of the results that the store has refused for unstoredLimit, so
// that b ends with the others.
func (p *Processor) giveUp(b *Batch) {
	var items []int
	for i, since := range b.refused {
		if p.clock.Now().Sub(since) >= unstoredLimit {
			items = append(items, i)
			delete(b.refused, i)
		}
	}
	if len(items) > 0 {
		slog.Error("batch results given up: the shared store does not take them", "batch_id", b.ID, "results", len(items))
		b.notStored(items, true)
	}
}

// publishProgress writes b's record after a change, with result when an
// item ran. A write that fails is logged: the final write carries what is
// missing. For a DiskStore without room, settle logs it once.
func (p *Processor) publishProgress(b *Batch, result *Result) {
	if b.finished == nil {
		return
	}
	if err := p.publish(b, result, false); err != nil && p.disk == nil {
		slog.Warn("batch progress not stored", "batch_id", b.ID, "error", err)
	}
}

// ownBatch holds this replica's lease on b while b runs, from leased (when
// Create sent it), and writes b's final record once b has finished, trying
// again at each renewal until the store takes it. Each renewal also reads
// cancel requests from other replicas. The owner stops b (failed,
// OwnerLost) when the lease is gone, and when it has not renewed it for all
// but two renewals of the lease, so b stops starting items before any
// replica can read it as lost. When the processor stops, b only halts: the
// items that run go on, and their answers belong to b. What runs when the
// gateway has to end (StopWithin) is cut, and b fails. Results that the store
// refuses for unstoredLimit become errors. When the store goes on losing
// results for as long, the owner drops b.
func (p *Processor) ownBatch(b *Batch, leased time.Time) {
	ticks, stopTicks := p.clock.NewTicker(p.renewEvery)
	defer stopTicks()
	renewed, finished, stopping := leased, b.finished, p.stopCh
	for {
		select {
		case <-stopping:
			stopping = nil
			b.halt()
			// Beside this loop, which has to cut in time also when the store is slow.
			p.work.Go(func() { p.storeCancelled(b) })
		case <-p.ends.Done():
			p.stop(b, "failed", OwnerLost)
			select { // b takes the results of the items that were running with it
			case <-b.finished:
			case <-time.After(max(time.Duration(p.left.Load())/2, shortestCut)):
				b.interrupt(p.retention)
			}
			p.settle(b)
			return
		case <-finished:
			finished = nil
			if p.settle(b) {
				return
			}
		case <-ticks:
			if finished == nil {
				p.giveUp(b)
				if p.settle(b) {
					return
				}
				if !b.losing.IsZero() && p.clock.Now().Sub(b.losing) >= unstoredLimit {
					slog.Error("batch given up: the shared store goes on losing its results", "batch_id", b.ID)
					p.forget(b)
					return // once the lease has run out, b reads as lost, or as cancelled if it was
				}
			}
			if p.clock.Now().Sub(renewed) >= p.lease-2*p.renewEvery {
				p.stop(b, "failed", OwnerLost)
			}
			sent := p.clock.Now()
			held, cancelRequested, err := p.renew(b)
			switch {
			case err != nil:
				slog.Warn("batch lease not renewed", "batch_id", b.ID, "error", err)
			case !held:
				p.stop(b, "failed", OwnerLost)
			default:
				renewed = sent
				if cancelRequested {
					p.stop(b, "cancelled", "")
				}
			}
		}
	}
}

func (p *Processor) renew(b *Batch) (held, cancelRequested bool, err error) {
	ctx, cancel := context.WithTimeout(context.Background(), p.renewEvery)
	defer cancel()
	return p.shared.Renew(ctx, b.ID, b.OrgID, p.owner, p.lease, p.retention)
}
