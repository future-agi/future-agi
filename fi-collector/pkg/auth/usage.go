package auth

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"strconv"
	"sync"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/redis/go-redis/v9"
)

const (
	usageStreamKey = "usage:events"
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
	rdb    *redis.Client
	pg     *pgxpool.Pool
	log    *slog.Logger
	maxLen int64

	billRawMu sync.Mutex
	billRaw   bool
	billRawAt time.Time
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
	return &UsageEmitter{rdb: rdb, pg: pg, log: log, maxLen: maxLen}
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

// EmitIngestion records usage for the ONE dimension the org is billed on,
// resolved from its tracing_billing_mode: storage mode → observe_add (bytes);
// events mode → tracing_event (traces+spans). Non-empty dedupKey → deterministic
// event_ids so re-exports bill once. Fire-and-forget; errors logged, not returned.
func (u *UsageEmitter) EmitIngestion(orgID string, numTraces, numSpans int, payloadBytes int64, dedupKey string) {
	if u == nil {
		return
	}

	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()

	now := time.Now().UTC().Format(time.RFC3339)

	if u.tracingBillingMode(ctx, orgID) == "storage" {
		if payloadBytes > 0 {
			u.xadd(ctx, map[string]any{
				"event_id":   billingEventID(dedupKey),
				"org_id":     orgID,
				"event_type": "observe_add",
				"timestamp":  now,
				"amount":     strconv.FormatInt(payloadBytes, 10),
				"properties": fmt.Sprintf(`{"spans":%d,"source":"fi-collector"}`, numSpans),
			})
		}
		return
	}

	// events mode: payloadBytes intentionally ignored (span storage isn't billed here).
	tracingUnits := numTraces + numSpans
	if tracingUnits > 0 {
		u.xadd(ctx, map[string]any{
			"event_id":   billingEventID(dedupKey),
			"org_id":     orgID,
			"event_type": "tracing_event",
			"timestamp":  now,
			"amount":     strconv.Itoa(tracingUnits),
			"properties": fmt.Sprintf(`{"traces":%d,"source":"fi-collector"}`, tracingUnits),
		})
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
// exists, without a deploy (the trajectory_store_gate command sets it). The
// collector reads it at most every billRawCacheTTL.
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
}

// Amount is the billed amount for the properties' basis.
func (p StorageUsageProperties) Amount() int64 {
	if p.BillingBasis == BasisDedupedStorage {
		return p.StoredBytes
	}
	return p.RawBytes
}

// BilledClaim makes a storage event claim "first billed" for its event_id in
// the same MULTI/EXEC as its XADD: the claim succeeds when no key of
// ReadKeys holds the event_id and HSETNX WriteKey event_id succeeds.
// WriteKey expires at ExpireAt.
type BilledClaim struct {
	WriteKey string
	ReadKeys []string
	ExpireAt time.Time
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
	// claim: always true). A later duplicate is dropped by the consumer, so
	// its bytes are never billed.
	FirstBilled bool
}

var errNoUsageEmitter = errors.New("usage emitter disabled")

// EmitStorageBatch writes storage-mode observe_add events in one MULTI/EXEC
// (claims and XADDs together, so the stream order is the claim order) under
// the caller's ctx deadline. The records' billing mode was resolved when the
// request was accepted. A record with a zero amount writes nothing and
// succeeds. Results are in record order.
func (u *UsageEmitter) EmitStorageBatch(ctx context.Context, recs []StorageUsageRecord) []StorageEmitResult {
	res := make([]StorageEmitResult, len(recs))
	if u == nil || u.rdb == nil {
		for i := range res {
			res[i].Err = errNoUsageEmitter
		}
		return res
	}
	type recCmds struct {
		reads []*redis.BoolCmd
		claim *redis.BoolCmd
		xadd  *redis.StringCmd
	}
	cmds := make([]recCmds, len(recs))
	pipe := u.rdb.TxPipeline()
	queued := 0
	for i, r := range recs {
		amount := r.Properties.Amount()
		if amount <= 0 {
			res[i].FirstBilled = true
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
			for _, k := range r.Claim.ReadKeys {
				cmds[i].reads = append(cmds[i].reads, pipe.HExists(ctx, k, id))
			}
			cmds[i].claim = pipe.HSetNX(ctx, r.Claim.WriteKey, id, "1")
			pipe.ExpireAt(ctx, r.Claim.WriteKey, r.Claim.ExpireAt)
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
	for i := range recs {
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
		res[i].FirstBilled = claimFirst(c.claim, c.reads)
	}
	if execErr != nil {
		u.log.Warn("usage event batch emit failed", "err", execErr, "records", queued)
	}
	return res
}

// claimFirst reports whether a claim made in a transaction was the first for
// its event_id. No claim: true.
func claimFirst(claim *redis.BoolCmd, reads []*redis.BoolCmd) bool {
	if claim == nil {
		return true
	}
	if claim.Err() != nil || !claim.Val() {
		return false
	}
	for _, r := range reads {
		if r.Err() != nil || r.Val() {
			return false
		}
	}
	return true
}

// EmitIngestionClaimed is EmitIngestion for a request that was not
// deduplicated while the trajectory store is active: the event is the one
// EmitIngestion writes, field for field. For a storage-mode org with a
// single-trace key the event_id is also claimed (BilledClaim) in the same
// MULTI/EXEC as the XADD, so a later export chunk of the same trace knows it
// is a duplicate. Events-mode orgs, empty keys and a nil claim take
// EmitIngestion itself.
func (u *UsageEmitter) EmitIngestionClaimed(orgID string, numTraces, numSpans int, payloadBytes int64, dedupKey string, claim *BilledClaim) {
	if u == nil {
		return
	}
	if claim == nil || dedupKey == "" {
		u.EmitIngestion(orgID, numTraces, numSpans, payloadBytes, dedupKey)
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	if u.tracingBillingMode(ctx, orgID) != "storage" {
		u.EmitIngestion(orgID, numTraces, numSpans, payloadBytes, dedupKey)
		return
	}
	if payloadBytes <= 0 {
		return
	}
	now := time.Now().UTC().Format(time.RFC3339)
	id := billingEventID(dedupKey)
	pipe := u.rdb.TxPipeline()
	for _, k := range claim.ReadKeys {
		pipe.HExists(ctx, k, id)
	}
	pipe.HSetNX(ctx, claim.WriteKey, id, "1")
	pipe.ExpireAt(ctx, claim.WriteKey, claim.ExpireAt)
	pipe.XAdd(ctx, &redis.XAddArgs{
		Stream: usageStreamKey,
		MaxLen: u.maxLen,
		Approx: true,
		Values: map[string]any{
			"event_id":   id,
			"org_id":     orgID,
			"event_type": "observe_add",
			"timestamp":  now,
			"amount":     strconv.FormatInt(payloadBytes, 10),
			"properties": fmt.Sprintf(`{"spans":%d,"source":"fi-collector"}`, numSpans),
		},
	})
	if _, err := pipe.Exec(ctx); err != nil {
		u.log.Warn("usage event emit failed", "err", err)
	}
}

// ResolveTracingBillingMode resolves the org's tracing billing mode as
// EmitIngestion does. known is false only when no cached value exists and
// Postgres failed (EmitIngestion then bills storage, and does not cache it).
func (u *UsageEmitter) ResolveTracingBillingMode(orgID string) (mode string, known bool) {
	if u == nil {
		return "storage", true
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	return u.tracingBillingModeKnown(ctx, orgID)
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

func (u *UsageEmitter) xadd(ctx context.Context, fields map[string]any) {
	err := u.rdb.XAdd(ctx, &redis.XAddArgs{
		Stream: usageStreamKey,
		MaxLen: u.maxLen,
		Approx: true,
		Values: fields,
	}).Err()
	if err != nil {
		u.log.Warn("usage event emit failed", "err", err)
	}
}
