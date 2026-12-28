package auth

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"hash/maphash"
	"log/slog"
	"strconv"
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
	return &UsageEmitter{rdb: rdb, pg: pg, log: log, maxLen: maxLen, modeSeed: maphash.MakeSeed()}
}

// Namespace for deterministic billing event_ids (re-poll → same id → consumer dedups).
var billingDedupNS = uuid.MustParse("a7c3e1f0-5d29-4b6a-8c14-9f2b0e6d3a71")

// billingEventID is deterministic per dedupKey so re-polls dedup to a single
// event even if the org's billing mode flips between polls; empty dedupKey →
// random id (SDK batches don't re-poll).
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
	nowTime := time.Now().UTC()
	now := nowTime.Format(time.RFC3339)
	var counter *ingestBytesDelta
	if payloadBytes > 0 {
		counter = &ingestBytesDelta{
			key:   ObserveIngestKey(orgID, nowTime),
			bytes: payloadBytes,
		}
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
	nowTime := time.Now().UTC()
	now := nowTime.Format(time.RFC3339)
	countedBytes := rawBytes
	if billDeduped && storedBytes > 0 {
		countedBytes = storedBytes
	}
	var counter *ingestBytesDelta
	if countedBytes > 0 {
		counter = &ingestBytesDelta{
			key:   ObserveIngestKey(orgID, nowTime),
			bytes: countedBytes,
		}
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
// SET KeyPrefix+org_id+":"+event_id "1" NX EX TTL (or KeyPrefix+event_id when
// org_id is empty). The claim is first when the SET wrote the key. Each claim
// is its own key and expires on its own; TTL must be positive.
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
// Each record that is billed (written, and FirstBilled) adds its amount to
// the org's monthly ingest byte counter (ObserveIngestKey for its AcceptedAt,
// INCRBY then EXPIRE NX, as EmitIngestion's counter), in one pipeline after
// the transaction, under the same ctx. A record that was not written, or
// whose claim was already held (a duplicate the consumer drops), adds
// nothing.
func (u *UsageEmitter) EmitStorageBatch(ctx context.Context, recs []StorageUsageRecord) []StorageEmitResult {
	res := make([]StorageEmitResult, len(recs))
	if u == nil || u.rdb == nil {
		for i := range res {
			res[i].Err = errNoUsageEmitter
		}
		return res
	}
	type recCmds struct {
		claim *redis.BoolCmd
		xadd  *redis.StringCmd
	}
	cmds := make([]recCmds, len(recs))
	pipe := u.rdb.TxPipeline()
	queued := 0
	for i, r := range recs {
		amount := r.Properties.Amount()
		if amount <= 0 {
			// Nothing is written. An event that should have claimed its
			// event_id did not, so it is not known to be first.
			res[i].FirstBilled = r.Claim == nil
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
		id := billingEventID(r.DedupKey)
		if r.Claim != nil {
			cmds[i].claim = pipe.SetNX(ctx, r.Claim.key(r.OrgID, id), "1", r.Claim.TTL)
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
		return res
	}
	_, execErr := pipe.Exec(ctx)
	counterTotals := make(map[string]int64)
	for i, r := range recs {
		c := cmds[i]
		if c.xadd == nil {
			continue
		}
		// A transport failure (e.g. the dial) can leave every command
		// without its own error, so an event counts as written only when
		// XADD returned its entry id.
		if err := c.xadd.Err(); err != nil || c.xadd.Val() == "" {
			if err == nil {
				err = execErr
			}
			if err == nil {
				err = errors.New("XADD returned no entry id")
			}
			res[i].Err = err
			continue
		}
		res[i].FirstBilled = claimFirst(c.claim)
		if res[i].FirstBilled {
			at := r.AcceptedAt
			if at.IsZero() {
				at = time.Now()
			}
			counterTotals[ObserveIngestKey(r.OrgID, at)] += r.Properties.Amount()
		}
	}
	if len(counterTotals) > 0 {
		u.flushIngestCounters(ctx, counterTotals)
	}
	if execErr != nil {
		u.log.Warn("usage event batch emit failed", "err", execErr, "records", queued)
	}
	// A claimed record is billing, as on the worker's paths: each one not
	// written is a loss reported with its reason. Unclaimed records keep the
	// caller's own accounting.
	var claimedFailed uint64
	for i, r := range recs {
		if r.Claim != nil && res[i].Err != nil {
			claimedFailed++
		}
	}
	u.noteClaimedLoss(&u.claimedFailedStorage, "claimed_storage_batch_write_failed", claimedFailed)
	return res
}

// claimFirst reports whether a claim made in a transaction was the first for
// its event_id. No claim: true.
func claimFirst(claim *redis.BoolCmd) bool {
	if claim == nil {
		return true
	}
	return claim.Err() == nil && claim.Val()
}

// EmitIngestionClaimed is EmitIngestion for a request that was not
// deduplicated while the trajectory store is active: the event is the one
// EmitIngestion writes, field for field. For a storage-mode org with a
// single-trace key the event_id is also claimed (BilledClaim) in the same
// MULTI/EXEC as the XADD, so a later export chunk of the same trace knows it
// is a duplicate. Events-mode orgs, empty keys and a nil claim take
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
// increment (ObserveIngestKey at acceptance, payloadBytes). It is added only
// when this event's claim was first and its XADD returned its entry id, so a
// duplicate claim or a refused write counts nothing. The branches above that
// take EmitIngestion count through it, as on dev.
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
	nowTime := time.Now().UTC()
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
		counter: &ingestBytesDelta{key: ObserveIngestKey(orgID, nowTime), bytes: payloadBytes},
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
