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
					"properties": fmt.Sprintf(`{"spans":%d,"source":"fi-collector","payload_bytes":%d,"raw_bytes":%d,"stored_bytes":%d}`, numSpans, payloadBytes, payloadBytes, payloadBytes),
				}
			}
			return nil
		}

		// events mode: bill on traces+spans while recording byte telemetry for
		// extended retention measurement (OME-1599) and byte-cap accounting (OME-1617).
		tracingUnits := numTraces + numSpans
		if tracingUnits > 0 {
			return map[string]any{
				"event_id":   billingEventID(dedupKey),
				"org_id":     orgID,
				"event_type": "tracing_event",
				"timestamp":  now,
				"amount":     strconv.Itoa(tracingUnits),
				"properties": fmt.Sprintf(`{"traces":%d,"source":"fi-collector","payload_bytes":%d,"raw_bytes":%d,"stored_bytes":%d}`, tracingUnits, payloadBytes, payloadBytes, payloadBytes),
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
