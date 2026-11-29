package auth

import (
	"context"
	"fmt"
	"hash/maphash"
	"log/slog"
	"strconv"
	"sync"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/redis/go-redis/v9"
)

const (
	usageStreamKey      = "usage:events"
	usageQueueSize      = 256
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

// EmitIngestion records usage for the ONE dimension the org is billed on,
// resolved from its tracing_billing_mode: storage mode → observe_add (bytes);
// events mode → tracing_event (traces+spans). Non-empty dedupKey → deterministic
// event_ids so re-exports bill once. Fire-and-forget; errors logged, not returned.
func (u *UsageEmitter) EmitIngestion(orgID string, numTraces, numSpans int, payloadBytes int64, dedupKey string) {
	if u == nil {
		return
	}

	// Bind the billing dimension to acceptance, not to the time a queued
	// write reaches Redis. A fresh mode needs no network round-trip.
	mode := u.ingestionBillingMode(orgID)
	now := time.Now().UTC().Format(time.RFC3339)
	u.submit(func(ctx context.Context) {
		if mode == "storage" {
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
	})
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
	if u == nil {
		return
	}

	// Bind the billing dimension to acceptance, not to the time a queued
	// write reaches Redis. A fresh mode needs no network round-trip.
	mode := u.ingestionBillingMode(orgID)
	now := time.Now().UTC().Format(time.RFC3339)
	u.submit(func(ctx context.Context) {
		if mode == "storage" {
			amount := rawBytes
			basis := "raw_shadow"
			if billDeduped {
				amount = storedBytes
				basis = "deduped_storage"
			}
			if amount > 0 {
				u.xadd(ctx, map[string]any{
					"event_id":   billingEventID(dedupKey),
					"org_id":     orgID,
					"event_type": "observe_add",
					"timestamp":  now,
					"amount":     strconv.FormatInt(amount, 10),
					"properties": fmt.Sprintf(
						`{"spans":%d,"source":"fi-collector","billing_basis":%q,"raw_bytes":%d,"stored_bytes":%d,"new_item_bytes":%d,"dedup_saved_bytes":%d,"new_items":%d,"reused_items":%d}`,
						numSpans, basis, rawBytes, storedBytes, newItemBytes, savedBytes, newItems, reusedItems,
					),
				})
			}
			return
		}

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
	})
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
