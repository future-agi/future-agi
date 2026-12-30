package auth

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"hash/maphash"
	"log/slog"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/redis/go-redis/v9"
)

const (
	usageStreamKey = "usage:events"
	// Eight batches absorb short stalls without growing process memory unboundedly.
	usageQueueSize      = 8 * usageBatchSize
	redisRequestTimeout = 100 * time.Millisecond
	// DefaultUsageMaxLen caps the stream when USAGE_EVENTS_MAX_LEN is unset:
	// at ~160 bytes an entry, ~160 MB while its consumer is behind or stopped.
	// The Python emitter's default (tfc/settings/settings.py) is the same.
	DefaultUsageMaxLen = 1_000_000
)

// UsageEmitter writes billing events to the Redis Stream consumed by
// the Temporal UsageConsumerWorkflow (Future AGI Cloud only). Same stream +
// schema as the Python emitter (ee/usage/services/emitter.py). Created
// unless USAGE_EVENTS_ENABLED=false, which every self-hosted install sets:
// without that consumer the stream only grows.
type UsageEmitter struct {
	rdb      *redis.Client
	pg       *pgxpool.Pool
	log      *slog.Logger
	maxLen   int64
	now      func() time.Time // dates request-time usage
	modeMu   sync.Mutex
	modeSeed maphash.Seed
	modes    [1024]cachedBillingMode
	worker   *usageWorker

	// Claimed events whose write failed outside the buffered worker: a
	// claimed storage record of EmitStorageBatch (the deferred drain path),
	// and a claimed event written synchronously because there is no worker.
	// Each is a loss reported with its own reason (noteClaimedLoss).
	claimedFailedStorage    atomic.Uint64
	claimedFailedUnbuffered atomic.Uint64
	// Claimed storage records the server's usage workers gave up at
	// shutdown (NoteClaimedShutdownInflight, NoteClaimedShutdownUndrained).
	claimedShutdownInflight  atomic.Uint64
	claimedShutdownUndrained atomic.Uint64

	billRawMu sync.Mutex
	billRaw   bool
	billRawAt time.Time
}

type cachedBillingMode struct {
	orgID string
	mode  string
	at    time.Time
}

// NewUsageEmitter creates an emitter. Returns nil if rdb is nil (disabled).
// pg (read pool) resolves the org's tracing billing mode; nil → storage default.
// maxLen caps the stream (approximately); <= 0 → DefaultUsageMaxLen.
func NewUsageEmitter(rdb *redis.Client, pg *pgxpool.Pool, log *slog.Logger, maxLen int64) *UsageEmitter {
	if rdb == nil {
		return nil
	}
	if maxLen <= 0 {
		maxLen = DefaultUsageMaxLen
	}
	return &UsageEmitter{rdb: rdb, pg: pg, log: log, maxLen: maxLen, now: time.Now, modeSeed: maphash.MakeSeed()}
}

// Namespace for deterministic billing event_ids (re-poll → same id → consumer dedups).
var billingDedupNS = uuid.MustParse("a7c3e1f0-5d29-4b6a-8c14-9f2b0e6d3a71")

// billingEventID is deterministic per dedupKey so re-polls dedup to a single
// event even if the org's billing mode flips between polls; empty dedupKey →
// random id (a request with several traces).
func billingEventID(dedupKey string) string {
	if dedupKey == "" {
		return uuid.New().String()
	}
	return uuid.NewSHA1(billingDedupNS, []byte(dedupKey)).String()
}

// UsageOwner is whom an event is for: the org that is billed, and the
// workspace of the key that sent the traces. The consumer keeps the workspace
// with the event, so that usage can be shown for each workspace; it reads it
// from properties.workspace_id, as the Python emitter writes it.
type UsageOwner struct {
	OrgID       string
	WorkspaceID string
	// Reservation, when set, held the request's bytes since it was admitted
	// (ReserveIngestBytes); it ends when they are counted, in the month they
	// were admitted in.
	Reservation *IngestReservation
}

// withWorkspace adds the workspace to an event's properties, a JSON object.
// Without one the properties stay byte for byte as they are.
func withWorkspace(properties, workspaceID string) string {
	if workspaceID == "" {
		return properties
	}
	id, err := json.Marshal(workspaceID)
	if err != nil {
		return properties
	}
	return properties[:len(properties)-1] + `,"workspace_id":` + string(id) + "}"
}

// EmitIngestion is EmitIngestionFor without a workspace.
func (u *UsageEmitter) EmitIngestion(orgID string, numTraces, numSpans int, payloadBytes int64, dedupKey string) {
	u.EmitIngestionFor(UsageOwner{OrgID: orgID}, numTraces, numSpans, payloadBytes, dedupKey)
}

// EmitIngestionFor records usage for the ONE dimension the org is billed on,
// resolved from its tracing_billing_mode: storage mode → observe_add (bytes);
// events mode → tracing_event (traces+spans). Non-empty dedupKey → deterministic
// event_ids so re-exports bill once. Fire-and-forget; errors logged, not returned.
func (u *UsageEmitter) EmitIngestionFor(owner UsageOwner, numTraces, numSpans int, payloadBytes int64, dedupKey string) {
	orgID := owner.OrgID
	if u == nil {
		return
	}

	// Bind the billing dimension to acceptance, not to the time a queued
	// write reaches Redis. A fresh mode needs no network round-trip.
	mode := u.ingestionBillingMode(orgID)
	nowTime := u.now().UTC()
	now := nowTime.Format(time.RFC3339)
	var counter *ingestBytesDelta
	if payloadBytes > 0 {
		counter = newIngestBytesDelta(orgID, nowTime, payloadBytes, owner.Reservation)
	}
	u.submitWithCounter(func() map[string]any {
		if mode == "storage" {
			if payloadBytes > 0 {
				return map[string]any{
					"event_id":   billingEventID(dedupKey),
					"org_id":     orgID,
					"event_type": "observe_add",
					"timestamp":  now,
					"amount":     strconv.FormatInt(payloadBytes, 10),
					"properties": withWorkspace(fmt.Sprintf(`{"spans":%d,"source":"fi-collector","payload_bytes":%d,"raw_bytes":%d,"stored_bytes":%d}`, numSpans, payloadBytes, payloadBytes, payloadBytes), owner.WorkspaceID),
				}
			}
			return nil
		}

		// events mode: bill on traces+spans while recording byte telemetry for
		// extended retention measurement and byte-cap accounting.
		tracingUnits := numTraces + numSpans
		if tracingUnits > 0 {
			return map[string]any{
				"event_id":   billingEventID(dedupKey),
				"org_id":     orgID,
				"event_type": "tracing_event",
				"timestamp":  now,
				"amount":     strconv.Itoa(tracingUnits),
				"properties": withWorkspace(fmt.Sprintf(`{"traces":%d,"source":"fi-collector","payload_bytes":%d,"raw_bytes":%d,"stored_bytes":%d}`, tracingUnits, payloadBytes, payloadBytes, payloadBytes), owner.WorkspaceID),
			}
		}
		return nil
	}, counter)
}

// EmitIngestionDedup emits dedup-aware storage billing events alongside full
// raw/stored/saved/item telemetry in `properties`. When billDeduped is true,
// `amount` is storedBytes (lean spans + genuinely new unique trajectory items);
// when false, `amount` remains rawBytes ("raw_shadow") so operators can audit
// savings before enabling live dedup-adjusted billing. Events-mode orgs are
// unaffected.
func (u *UsageEmitter) EmitIngestionDedup(
	orgID string,
	numTraces, numSpans int,
	rawBytes, storedBytes, newItemBytes, savedBytes int64,
	newItems, reusedItems int,
	billDeduped bool,
	dedupKey string,
) {
	u.emitIngestionDedup(context.Background(), false, orgID, numTraces, numSpans, rawBytes,
		storedBytes, newItemBytes, savedBytes, newItems, reusedItems, billDeduped, dedupKey)
}

// EmitIngestionDedupContext emits after the server's drain-time billing
// decision. It waits for a bounded queue slot under the drain-wide context so a
// healthy Redis burst larger than the queue is backpressured, not dropped.
func (u *UsageEmitter) EmitIngestionDedupContext(
	ctx context.Context,
	orgID string,
	numTraces, numSpans int,
	rawBytes, storedBytes, newItemBytes, savedBytes int64,
	newItems, reusedItems int,
	billDeduped bool,
	dedupKey string,
) {
	u.emitIngestionDedup(ctx, true, orgID, numTraces, numSpans, rawBytes,
		storedBytes, newItemBytes, savedBytes, newItems, reusedItems, billDeduped, dedupKey)
}

func (u *UsageEmitter) emitIngestionDedup(
	ctx context.Context,
	backpressure bool,
	orgID string,
	numTraces, numSpans int,
	rawBytes, storedBytes, newItemBytes, savedBytes int64,
	newItems, reusedItems int,
	billDeduped bool,
	dedupKey string,
) {
	if u == nil {
		return
	}
	if ctx == nil {
		ctx = context.Background()
	}
	if backpressure && ctx.Err() != nil {
		u.dropUsage()
		return
	}

	// Bind the billing dimension to acceptance, not to the time a queued
	// write reaches Redis. A fresh mode needs no network round-trip.
	mode := u.tracingBillingMode(ctx, orgID)
	if backpressure && ctx.Err() != nil {
		// Do not enqueue the cold-start "storage" fallback after the shared
		// drain deadline: the lookup was interrupted before proving this mode.
		u.dropUsage()
		return
	}
	nowTime := u.now().UTC()
	now := nowTime.Format(time.RFC3339)
	countedBytes := rawBytes
	if billDeduped && storedBytes > 0 {
		countedBytes = storedBytes
	}
	var counter *ingestBytesDelta
	if countedBytes > 0 {
		counter = newIngestBytesDelta(orgID, nowTime, countedBytes, nil)
	}
	emit := func() map[string]any {
		if mode == "storage" {
			amount := rawBytes
			basis := "raw_shadow"
			if billDeduped {
				amount = storedBytes
				basis = "deduped_storage"
			}
			if amount > 0 {
				return map[string]any{
					"event_id":   billingEventID(dedupKey),
					"org_id":     orgID,
					"event_type": "observe_add",
					"timestamp":  now,
					"amount":     strconv.FormatInt(amount, 10),
					"properties": fmt.Sprintf(
						`{"spans":%d,"source":"fi-collector","billing_basis":%q,"raw_bytes":%d,"stored_bytes":%d,"new_item_bytes":%d,"dedup_saved_bytes":%d,"new_items":%d,"reused_items":%d}`,
						numSpans, basis, rawBytes, storedBytes, newItemBytes, savedBytes, newItems, reusedItems,
					),
				}
			}
			return nil
		}

		tracingUnits := numTraces + numSpans
		if tracingUnits > 0 {
			return map[string]any{
				"event_id":   billingEventID(dedupKey),
				"org_id":     orgID,
				"event_type": "tracing_event",
				"timestamp":  now,
				"amount":     strconv.Itoa(tracingUnits),
				"properties": fmt.Sprintf(`{"traces":%d,"source":"fi-collector","payload_bytes":%d,"raw_bytes":%d,"stored_bytes":%d}`, tracingUnits, rawBytes, rawBytes, storedBytes),
			}
		}
		return nil
	}
	if backpressure {
		u.submitContextWithCounter(ctx, emit, counter)
	} else {
		u.submitWithCounter(emit, counter)
	}
}

func (u *UsageEmitter) xaddArgs(fields map[string]any) *redis.XAddArgs {
	return &redis.XAddArgs{
		Stream: usageStreamKey,
		MaxLen: u.maxLen,
		Approx: true,
		Values: fields,
	}
}

var errNoEntryID = errors.New("XADD returned no entry id")

// xaddErr is nil only when Redis confirmed the event with its entry id. A
// command that got no reply can be without an error of its own.
func xaddErr(cmd *redis.StringCmd) error {
	if err := cmd.Err(); err != nil {
		return err
	}
	if strings.TrimSpace(cmd.Val()) == "" {
		return errNoEntryID
	}
	return nil
}

// Storage billing bases (observe_add properties.billing_basis). The amount is
// stored_bytes for BasisDedupedStorage and raw_bytes for every other basis.
const (
	// BasisRaw: an operator forced raw billing (BillRawKey).
	BasisRaw = "raw"
	// BasisRawFallback: the request's spans were stored inline (the items
	// insert failed, the gate closed, a pointer batch was refused and resent
	// inline, or a pointer row was dead-lettered as its inline copy).
	BasisRawFallback = "raw_fallback"
	// BasisRawShadow: dedup applied, bill_deduped_bytes is off; stored_bytes
	// is what the deduped bill would have been.
	BasisRawShadow = "raw_shadow"
	// BasisDedupedStorage: dedup applied and billed on stored bytes.
	BasisDedupedStorage = "deduped_storage"
	// BasisRawModeUnknown: the org's billing mode could not be read (no
	// cached value and a Postgres error); billed raw as observe_add, as dev
	// does, with no credit.
	BasisRawModeUnknown = "raw_mode_unknown"
)

// BillRawKey is the Redis key that forces raw storage billing while it
// exists, without a deploy (the trajectory_bill_raw management command sets
// and clears it). The collector reads it at most every billRawCacheTTL.
const BillRawKey = "fi:trajectory:bill_raw"

const billRawCacheTTL = 10 * time.Second

// StorageUsageProperties is the observe_add properties of a storage-mode
// request whose spans were deduplicated. Field order is the wire order.
type StorageUsageProperties struct {
	Spans             int      `json:"spans"`
	Source            string   `json:"source"`
	BillingBasis      string   `json:"billing_basis"`
	RawBytes          int64    `json:"raw_bytes"`
	StoredBytes       int64    `json:"stored_bytes"`
	NewItemBytes      int64    `json:"new_item_bytes"`
	DedupSavedBytes   int64    `json:"dedup_saved_bytes"`
	NewItems          int      `json:"new_items"`
	ReusedItems       int      `json:"reused_items"`
	SelfReusedBytes   int64    `json:"self_reused_bytes"`
	RefreshItems      int      `json:"refresh_items"`
	RefreshItemBytes  int64    `json:"refresh_item_bytes"`
	CuratedCopyBytes  int64    `json:"curated_copy_bytes"`
	ItemMetaBytes     int64    `json:"item_meta_bytes"`
	PromotedCopyBytes int64    `json:"promoted_copy_bytes"`
	ProjectIDs        []string `json:"project_ids"`
	WorkspaceID       string   `json:"workspace_id,omitempty"`
}

// Amount is the billed amount for the properties' basis.
func (p StorageUsageProperties) Amount() int64 {
	if p.BillingBasis == BasisDedupedStorage {
		return p.StoredBytes
	}
	return p.RawBytes
}

// BilledClaim makes a storage event claim "first billed" for its
// (org_id, event_id) in the same MULTI/EXEC as its XADD:
// SET KeyPrefix+org_id+":"+event_id value NX EX TTL (or KeyPrefix+event_id when
// org_id is empty). The value is the byte counter that the event's bytes belong
// to (eventClaim). The claim is first when the SET wrote the key. Each claim is
// its own key and expires on its own; TTL must be positive.
type BilledClaim struct {
	KeyPrefix string
	TTL       time.Duration
}

// key is the per-organisation claim key of event id.
func (c *BilledClaim) key(orgID, id string) string {
	if orgID == "" {
		return c.KeyPrefix + id
	}
	return c.KeyPrefix + orgID + ":" + id
}

// StorageUsageRecord is one storage-mode observe_add event.
type StorageUsageRecord struct {
	OrgID string
	// DedupKey is the event key (see billingEventID).
	DedupKey string
	// AcceptedAt is when the request was accepted; it is the event timestamp.
	AcceptedAt time.Time
	Properties StorageUsageProperties
	// Claim, when set, records whether this event is the first for its
	// event_id (StorageEmitResult.FirstBilled).
	Claim *BilledClaim
	// Reservation, when set, held the request's raw bytes since it was
	// admitted (ReserveIngestBytes). It ends when the record's amount is
	// counted, when there is nothing to count (a duplicate, a zero amount),
	// and when the event is not written.
	Reservation *IngestReservation
}

// StorageEmitResult is the outcome of one StorageUsageRecord.
type StorageEmitResult struct {
	// Err is non-nil when the event was not written to the stream.
	Err error
	// FirstBilled reports that the event is the first for its event_id (no
	// claim: true for every written or zero-amount record; a zero-amount
	// record with a claim writes nothing and is false). A later duplicate is
	// dropped by the consumer, so its bytes are never billed.
	FirstBilled bool
}

var errNoUsageEmitter = errors.New("usage emitter disabled")

// EmitStorageBatch writes storage-mode observe_add events in one MULTI/EXEC
// (claims and XADDs together, so the stream order is the claim order) under
// the caller's ctx deadline. The records' billing mode was resolved when the
// request was accepted. A record with a zero amount writes nothing and
// succeeds (FirstBilled only without a claim). Results are in record order.
//
// Each record that was written adds its amount to the org's monthly ingest byte
// counter, as EmitIngestion does: the one its Reservation is held against, or
// ObserveIngestKey for its AcceptedAt without one. That happens in one pipeline
// after the transaction, under the same ctx. A record that was not written adds
// nothing, and neither does a duplicate, whose event_id is already counted. One
// that finds the claim of a write that failed, or whose answer was lost, is not
// FirstBilled, but it does add its amount (ingestTotals.addWritten).
//
// The reservations of the records that were not written are released at the end,
// under a short deadline of their own (releaseReservations).
func (u *UsageEmitter) EmitStorageBatch(ctx context.Context, recs []StorageUsageRecord) []StorageEmitResult {
	res := make([]StorageEmitResult, len(recs))
	if u == nil || u.rdb == nil {
		for i := range res {
			res[i].Err = errNoUsageEmitter
		}
		return res
	}
	type recCmds struct {
		claim   *eventClaim
		xadd    *redis.StringCmd
		counter *ingestBytesDelta
	}
	cmds := make([]recCmds, len(recs))
	counterTotals := &ingestTotals{}
	pipe := u.rdb.TxPipeline()
	queued := 0
	for i, r := range recs {
		amount := r.Properties.Amount()
		if amount <= 0 {
			// Nothing is written. An event that should have claimed its
			// event_id did not, so it is not known to be first.
			res[i].FirstBilled = r.Claim == nil
			counterTotals.settle(&ingestBytesDelta{reservation: r.Reservation})
			continue
		}
		props := r.Properties
		if props.ProjectIDs == nil {
			props.ProjectIDs = []string{}
		}
		body, err := json.Marshal(props)
		if err != nil {
			res[i].Err = err
			continue
		}
		at := r.AcceptedAt
		if at.IsZero() {
			at = time.Now()
		}
		cmds[i].counter = newIngestBytesDelta(r.OrgID, at, amount, r.Reservation)
		id := billingEventID(r.DedupKey)
		if r.Claim != nil {
			cmds[i].claim = queueClaim(ctx, pipe, r.Claim.key(r.OrgID, id), r.Claim.TTL, cmds[i].counter)
		}
		cmds[i].xadd = pipe.XAdd(ctx, &redis.XAddArgs{
			Stream: usageStreamKey,
			MaxLen: u.maxLen,
			Approx: true,
			Values: map[string]any{
				"event_id":   id,
				"org_id":     r.OrgID,
				"event_type": "observe_add",
				"timestamp":  r.AcceptedAt.UTC().Format(time.RFC3339),
				"amount":     strconv.FormatInt(amount, 10),
				"properties": string(body),
			},
		})
		queued++
	}
	if queued == 0 {
		u.flushIngestCounters(ctx, counterTotals)
		return res
	}
	_, execErr := pipe.Exec(ctx)
	for i, c := range cmds {
		if c.xadd == nil {
			continue
		}
		// A transport failure (e.g. the dial) can leave every command
		// without its own error, so an event counts as written only when
		// XADD returned its entry id.
		if err := xaddErr(c.xadd); err != nil {
			if errors.Is(err, errNoEntryID) && execErr != nil {
				err = execErr
			}
			res[i].Err = err
			continue
		}
		res[i].FirstBilled = c.claim.first()
		counterTotals.addWritten(c.claim, c.counter)
	}
	u.flushIngestCounters(ctx, counterTotals)
	if execErr != nil {
		u.log.Warn("usage event batch emit failed", "err", execErr, "records", queued)
	}
	// A claimed record is billing, as on the worker's paths: each one not
	// written is a loss reported with its reason. Unclaimed records keep the
	// caller's own accounting. The caller does not write a record again: a
	// request that sends the same chunk later has its own reservation.
	var claimedFailed uint64
	givenUp := &ingestTotals{}
	for i, r := range recs {
		if res[i].Err == nil {
			continue
		}
		givenUp.settle(&ingestBytesDelta{reservation: r.Reservation})
		if r.Claim != nil {
			claimedFailed++
		}
	}
	u.releaseReservations(givenUp)
	u.noteClaimedLoss(&u.claimedFailedStorage, "claimed_storage_batch_write_failed", claimedFailed)
	return res
}

// eventClaim is an event's claim (BilledClaim) in the transaction that writes
// the event: the SET, and a GET of what the key holds after it. A nil one is an
// event without a claim.
type eventClaim struct {
	key  string
	ttl  time.Duration
	set  *redis.BoolCmd
	held *redis.StringCmd
}

// queueClaim queues the claim key of an event whose bytes are c on pipe. c's
// reservation is noted for the claim, so that a later try of the event, which
// can be another request's, ends it when this one fails (claimReservationsKey).
func queueClaim(ctx context.Context, pipe redis.Pipeliner, key string, ttl time.Duration, c *ingestBytesDelta) *eventClaim {
	value := "1"
	if c != nil {
		value = c.key
		if c.reservation != nil {
			tried := claimReservationsKey(c.key, key)
			pipe.SAdd(ctx, tried, c.reservation.member)
			pipe.PExpire(ctx, tried, ingestReservationTTL)
		}
	}
	return &eventClaim{key: key, ttl: ttl, set: pipe.SetNX(ctx, key, value, ttl), held: pipe.Get(ctx, key)}
}

// first reports whether the claim was the first for its event_id. No claim:
// true.
func (c *eventClaim) first() bool {
	return c == nil || c.set.Err() == nil && c.set.Val()
}

// counterKey is the byte counter that the claim names, which is this event's or
// that of an earlier try. It is empty when the claim could not be read, and for
// the "1" of a collector that names none. That one counted the bytes only after
// a write that Redis confirmed, so its claim alone does not tell that they are
// counted.
func (c *eventClaim) counterKey() string {
	if c.held.Err() != nil || !strings.HasPrefix(c.held.Val(), observeIngestKeyPrefix) {
		return ""
	}
	return c.held.Val()
}

// EmitIngestionClaimed is EmitIngestion for a request that was not
// deduplicated while the trajectory store is active: the event is the one
// EmitIngestion writes, field for field. For a storage-mode org with a
// single-trace key the event_id is also claimed (BilledClaim) in the same
// MULTI/EXEC as the XADD, so the same export sent again knows it is a
// duplicate. Events-mode orgs, empty keys and a nil claim take
// EmitIngestion itself (best effort, dropped when the queue is full). Like
// EmitIngestion it binds the mode at acceptance and queues the write on the
// buffered usage worker. A claimed event is billing and is never dropped:
// when the queue is full or the worker is closing it is written
// synchronously by the caller (bounded by the usage write deadline), so
// during a Redis stall with a full queue the caller can wait up to that
// deadline.
//
// "Never dropped" means never discarded before a write is attempted, unless
// maxKeptUsage events wait for Redis already. When Redis does not take an event of
// the worker's batch, it waits in memory and is sent again (keptUsage), as ordinary
// usage is; on the other paths it is lost. Every loss is
// counted under the reason for the path whose write failed (ClaimedFailedBatch,
// ClaimedFailedInline, ClaimedFailedClose or, with no buffered worker,
// ClaimedFailedUnbuffered in UsageSnapshot) and logged as a "usage loss" line
// with that reason: by the loss reporter, or at once when there is no
// worker. With a worker it is also counted in Failed.
//
// The claimed event carries EmitIngestion's monthly ingest byte counter
// increment (ObserveIngestKey at acceptance, payloadBytes). It is added when an
// XADD of the event returned its entry id, once for its event_id, so a
// duplicate or a refused write counts nothing. The branches above that take
// EmitIngestion count through it, as on dev.
func (u *UsageEmitter) EmitIngestionClaimed(orgID string, numTraces, numSpans int, payloadBytes int64, dedupKey string, claim *BilledClaim) {
	u.EmitIngestionClaimedFor(UsageOwner{OrgID: orgID}, numTraces, numSpans, payloadBytes, dedupKey, claim)
}

// EmitIngestionClaimedFor is EmitIngestionClaimed with the workspace of the
// key, as EmitIngestionFor writes it.
func (u *UsageEmitter) EmitIngestionClaimedFor(owner UsageOwner, numTraces, numSpans int, payloadBytes int64, dedupKey string, claim *BilledClaim) {
	if u == nil {
		return
	}
	orgID := owner.OrgID
	if claim == nil || dedupKey == "" {
		u.EmitIngestionFor(owner, numTraces, numSpans, payloadBytes, dedupKey)
		return
	}
	if u.ingestionBillingMode(orgID) != "storage" {
		u.EmitIngestionFor(owner, numTraces, numSpans, payloadBytes, dedupKey)
		return
	}
	if payloadBytes <= 0 {
		return
	}
	nowTime := u.now().UTC()
	now := nowTime.Format(time.RFC3339)
	id := billingEventID(dedupKey)
	u.submitEntry(usageEntry{
		fields: func() map[string]any {
			return map[string]any{
				"event_id":   id,
				"org_id":     orgID,
				"event_type": "observe_add",
				"timestamp":  now,
				"amount":     strconv.FormatInt(payloadBytes, 10),
				"properties": withWorkspace(fmt.Sprintf(`{"spans":%d,"source":"fi-collector","payload_bytes":%d,"raw_bytes":%d,"stored_bytes":%d}`, numSpans, payloadBytes, payloadBytes, payloadBytes), owner.WorkspaceID),
			}
		},
		claimKey: claim.key(orgID, id),
		claimTTL: claim.TTL,
		// The monthly ingest byte counter EmitIngestion keeps.
		counter: newIngestBytesDelta(orgID, nowTime, payloadBytes, owner.Reservation),
	})
}

// ResolveTracingBillingMode resolves the org's tracing billing mode as
// EmitIngestion does (the same local cache and per-source deadlines). known
// is false only when no known mode exists for the org and Postgres failed
// (EmitIngestion then bills storage, and does not cache it).
func (u *UsageEmitter) ResolveTracingBillingMode(orgID string) (mode string, known bool) {
	if u == nil {
		return "storage", true
	}
	return u.tracingBillingModeKnown(context.Background(), orgID)
}

// BillRawForced reports whether BillRawKey exists. The answer is cached for
// billRawCacheTTL; a Redis error keeps the last answer.
func (u *UsageEmitter) BillRawForced(ctx context.Context) bool {
	if u == nil || u.rdb == nil {
		return false
	}
	u.billRawMu.Lock()
	defer u.billRawMu.Unlock()
	now := time.Now()
	if !u.billRawAt.IsZero() && now.Sub(u.billRawAt) < billRawCacheTTL {
		return u.billRaw
	}
	n, err := u.rdb.Exists(ctx, BillRawKey).Result()
	if err != nil {
		u.log.Warn("bill_raw key read failed", "err", err)
		return u.billRaw
	}
	u.billRaw, u.billRawAt = n > 0, now
	return u.billRaw
}
